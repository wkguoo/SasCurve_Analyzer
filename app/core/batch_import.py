from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

from app.core.data_model import CurveData, CurveGroup, HistoryRecord
from app.core.io import (
    QImportRangeFilterError,
    SourceSnapshotError,
    TableReadCache,
    apply_q_import_range_filter,
    extract_provenance_from_header_metadata,
    header_intensity_unit,
    header_q_unit,
    read_table,
    source_header_metadata_from_table,
)
from app.core.project import ProjectState
from app.core.transforms import convert_q_unit, normalize_q_unit
from app.core.uncertainty import SUPPORTED_UNCERTAINTY_KINDS, input_uncertainty_kind, prepare_input_uncertainty
from app.core.unit_checks import normalize_intensity_unit


Q_CANDIDATES = (
    "q",
    "Q",
    "q_A_inv",
    "Q_A_inv",
    "q_A^-1",
    "Q_A^-1",
    "q_A-1",
    "Q_A-1",
    "q(A^-1)",
    "q(A-1)",
    "q_inv_A",
    "q_nm_inv",
    "Q_nm_inv",
    "q_nm^-1",
    "Q_nm^-1",
    "q_nm-1",
    "Q_nm-1",
    "q(nm^-1)",
    "q(nm-1)",
    "q_inv_nm",
    "q_center",
)
I_CANDIDATES = (
    "I",
    "intensity",
    "Intensity",
    "I(q)",
    "intensity_cm_inv",
    "I_cm_inv",
    "I_cm^-1",
    "I_cm-1",
    "I_abs_cm_inv",
    "I_abs_cm^-1",
    "I_abs_cm-1",
    "I_abs",
    "I_abs_mean_cm^-1",
    "I_abs_mean_cm_inv",
    "I_abs_mean_cm-1",
    "mean_intensity",
    "raw_mean",
)
ERROR_CANDIDATES = (
    "Error_CombinedStandard",
    "Error_CombinedStandard_cm^-1",
    "Error_CombinedStandard_cm_inv",
    "Error_cm^-1",
    "Error_cm_inv",
    "u_I",
    "u_I_cm_inv",
    "u_I_cm^-1",
    "u_I_abs",
    "u_I_abs_cm_inv",
    "u_I_comb",
    "u_I_combined",
    "error",
    "sigma",
    "sigma_I",
    "sigma_I_cm_inv",
    "sigma_I_cm^-1",
    "err",
    "uncertainty",
    "dI",
    "d_i",
    "dI_cm^-1",
    "dI_cm_inv",
    "intensity_error",
    "Error_Statistical",
    "Error_Statistical_cm^-1",
    "Error_Statistical_cm_inv",
    "dI_stat_partial_cm^-1",
    "dI_stat_partial_cm_inv",
    "dI_stat_partial",
    "u_I_stat",
    "u_I_stat_cm_inv",
    "sigma_stat",
    "sem",
    "I_abs_std_cm^-1",
    "I_abs_std_cm_inv",
    "std_intensity",
    "std",
)

_NON_Q_AXIS_COLUMNS = frozenset(
    {
        "angle_deg",
        "angle",
        "chi",
        "chi_deg",
        "azimuth",
        "azimuth_deg",
        "phi_deg",
        "two_theta",
        "2theta",
        "two_theta_deg",
        "2theta_deg",
    }
)
_MULTI_SERIES_COLUMNS = ("frame_index", "frame_id", "sector_index", "curve_id")
_FALLBACK_ERROR_PREFIXES = ("u_i_", "sigma_i_", "di_stat", "error_")


@dataclass
class ColumnInference:
    q_column: str
    intensity_column: str
    error_column: str | None
    q_unit: str
    intensity_unit: str
    warnings: list[str] = field(default_factory=list)
    uncertainty_kind: str = "missing"
    q_unit_source: str = "default_assumption"
    intensity_unit_source: str = "default_assumption"
    uncertainty_all_nan: bool = False


@dataclass
class BatchImportResult:
    imported_curves: list[CurveData] = field(default_factory=list)
    failed_files: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    import_summary: dict[str, Any] = field(default_factory=dict)


def natural_sort_key(value: str | Path) -> list[Any]:
    text = Path(value).as_posix() if isinstance(value, Path) else str(value).replace("\\", "/")
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def parse_sequence_metadata(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    stem = file_path.stem
    # Numeric frame identifiers are whole underscore-delimited tokens. This
    # avoids reading alloy names such as Ti15 or unit suffixes such as cm-1 as
    # frame numbers.
    matches = list(re.finditer(r"(?<![^_])(\d+)(?=_|$)", stem))
    if len(matches) != 1:
        series_id = stem.split("_")[0] if "_" in stem else stem
        warning = None
        if len(matches) > 1:
            warning = "multiple standalone numeric tokens found; frame_index was left unset."
        return {
            "series_id": series_id,
            "frame_index": None,
            "frame_label": None,
            "source_stem": stem,
            "import_mode": "batch_in_situ_series",
            "sequence_parse_warning": warning,
        }
    match = matches[0]
    frame_label = match.group(1)
    prefix = stem[: match.start()].strip("_")
    series_id = prefix if prefix else stem[:match.start()].rstrip("_")
    return {
        "series_id": series_id,
        "frame_index": int(frame_label),
        "frame_label": frame_label,
        "source_stem": stem,
        "import_mode": "batch_in_situ_series",
    }


def _find_column(columns: Iterable[str], candidates: Iterable[str]) -> str | None:
    original = [str(column) for column in columns]
    normalized = {column.strip().lower(): column for column in original}
    for candidate in candidates:
        key = candidate.strip().lower()
        if key in normalized:
            return normalized[key]
    return None


def _find_all_error_columns(columns: Iterable[str]) -> list[str]:
    original = [str(column) for column in columns]
    normalized = {column.strip().lower(): column for column in original}
    found: list[str] = []
    seen: set[str] = set()
    for candidate in ERROR_CANDIDATES:
        key = candidate.strip().lower()
        if key in normalized and key not in seen:
            found.append(normalized[key])
            seen.add(key)
    for column in original:
        key = column.strip().lower()
        if key in seen:
            continue
        if any(key.startswith(prefix) for prefix in _FALLBACK_ERROR_PREFIXES):
            found.append(column)
            seen.add(key)
    return found


def _infer_q_unit(column: str) -> tuple[str, list[str]]:
    lower = column.strip().lower()
    if "nm" in lower:
        return "nm^-1", []
    if any(token in lower for token in ("_a_", "a_inv", "a^-1", "a-1", "(a", "inv_a", "å")):
        return "A^-1", []
    return "A^-1", [f"Could not infer q unit from column '{column}'; defaulted to A^-1."]


def _infer_intensity_unit(column: str) -> tuple[str, list[str]]:
    lower = column.strip().lower()
    if "cm" in lower:
        return "cm^-1", []
    return "a.u.", [f"Could not infer intensity unit from column '{column}'; defaulted to a.u."]


def _non_empty_unique_strings(series: pd.Series) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for item in series.dropna():
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            values.append(text)
    return values


def _validate_single_curve_table(df: pd.DataFrame, column_list: list[str], q_column: str) -> None:
    normalized = {column.strip().lower(): column for column in column_list}
    for group_key in _MULTI_SERIES_COLUMNS:
        actual = normalized.get(group_key)
        if actual is None:
            continue
        unique_values = _non_empty_unique_strings(df[actual])
        if len(unique_values) > 1:
            raise ValueError(
                f"Multi-frame or multi-series table detected ('{actual}' has {len(unique_values)} distinct values); "
                "split into individual single-curve 1D files before importing."
            )
    for axis_key in sorted(_NON_Q_AXIS_COLUMNS):
        actual = normalized.get(axis_key)
        if actual is None:
            continue
        unique_values = _non_empty_unique_strings(df[actual])
        if len(unique_values) > 1:
            raise ValueError(
                f"Non-Q or multi-angle table detected ('{actual}' has {len(unique_values)} distinct values); "
                "split or convert to a single 1D I(q) profile before importing."
            )
        q_numeric = pd.to_numeric(df[q_column], errors="coerce").to_numpy(dtype=float)
        finite_q = q_numeric[np.isfinite(q_numeric)]
        if finite_q.size > 0 and np.unique(finite_q).size <= 1 and len(unique_values) >= 1 and len(df) > 1:
            raise ValueError(
                f"Non-Q azimuthal or angular table detected ('{actual}' varies without a 1D q axis)."
            )


def _table_q_unit_from_df(df: pd.DataFrame, column_list: list[str]) -> str | None:
    actual = _find_column(column_list, ("q_unit", "q_units"))
    if actual is None:
        return None
    raw_values = _non_empty_unique_strings(df[actual])
    if not raw_values:
        return None
    canonical_values: set[str] = set()
    for value in raw_values:
        try:
            canonical_values.add(normalize_q_unit(value))
        except ValueError as exc:
            raise ValueError(
                f"Unsupported q_unit {value!r} in column '{actual}'; calibrated physical q units (A^-1 or nm^-1) are required."
            ) from exc
    if len(canonical_values) > 1:
        raise ValueError(f"Conflicting q_unit values in column '{actual}': {sorted(canonical_values)}.")
    return next(iter(canonical_values))


def _table_intensity_unit_from_df(df: pd.DataFrame, column_list: list[str]) -> str | None:
    actual = _find_column(column_list, ("intensity_unit", "i_unit", "intensity_units"))
    if actual is None:
        return None
    raw_values = _non_empty_unique_strings(df[actual])
    if not raw_values:
        return None
    normalized_values = {normalize_intensity_unit(value) for value in raw_values}
    if len(normalized_values) > 1:
        raise ValueError(f"Conflicting intensity_unit values in column '{actual}': {sorted(normalized_values)}.")
    return next(iter(normalized_values))


def infer_curve_columns(
    columns: Iterable[str],
    *,
    df: pd.DataFrame | None = None,
    header_metadata: Mapping[str, str] | None = None,
) -> ColumnInference:
    column_list = [str(column) for column in columns]
    lowered = {column.strip().lower(): column for column in column_list}
    header_meta = dict(header_metadata or {})
    if not header_meta and df is not None:
        header_meta = source_header_metadata_from_table(df)

    q_column = _find_column(column_list, Q_CANDIDATES)
    if q_column is None and "center" in lowered and (
        "q_unit" in lowered or ("edge_left" in lowered and "edge_right" in lowered)
    ):
        q_column = lowered["center"]

    if q_column is None:
        non_q_found = [lowered[key] for key in sorted(_NON_Q_AXIS_COLUMNS) if key in lowered]
        if non_q_found:
            raise ValueError(
                f"Non-Q table is not supported as a 1D I(q) curve (found non-Q axis columns: {non_q_found}). "
                f"Available columns: {column_list}"
            )

    intensity_column = _find_column(column_list, I_CANDIDATES)
    if intensity_column is None and "mean" in lowered and (
        (q_column is not None and q_column.strip().lower() in {"q_center", "center"}) or "q_unit" in lowered
    ):
        intensity_column = lowered["mean"]

    missing = []
    if q_column is None:
        missing.append("q")
    if intensity_column is None:
        missing.append("intensity")
    if missing:
        raise ValueError(f"Could not infer required columns: {', '.join(missing)}. Available columns: {column_list}")

    if df is not None:
        _validate_single_curve_table(df, column_list, q_column)

    q_unit, q_warnings = _infer_q_unit(q_column)
    q_unit_source = "column_header" if not q_warnings else "default_assumption"
    if q_warnings:
        raw_header_q = header_q_unit(header_meta)
        if raw_header_q is not None:
            try:
                q_unit = normalize_q_unit(raw_header_q)
            except ValueError as exc:
                raise ValueError(
                    f"Unsupported q_unit {raw_header_q!r} in header metadata; calibrated physical q units (A^-1 or nm^-1) are required."
                ) from exc
            q_warnings = []
            q_unit_source = "source_header_metadata"
        elif df is not None:
            table_q_unit = _table_q_unit_from_df(df, column_list)
            if table_q_unit is not None:
                q_unit = table_q_unit
                q_warnings = []
                q_unit_source = "table_unit_column"

    intensity_unit, intensity_warnings = _infer_intensity_unit(intensity_column)
    intensity_unit_source = "column_header" if not intensity_warnings else "default_assumption"
    if intensity_warnings:
        raw_header_i = header_intensity_unit(header_meta)
        if raw_header_i is not None:
            intensity_unit = raw_header_i
            intensity_warnings = []
            intensity_unit_source = "source_header_metadata"
        elif df is not None:
            table_i_unit = _table_intensity_unit_from_df(df, column_list)
            if table_i_unit is not None:
                intensity_unit = table_i_unit
                intensity_warnings = []
                intensity_unit_source = "table_unit_column"

    error_candidates = _find_all_error_columns(column_list)
    error_column: str | None = None
    uncertainty_all_nan = False
    uncertainty_warnings: list[str] = []
    if df is None:
        error_column = error_candidates[0] if error_candidates else None
        kind = input_uncertainty_kind(error_column, column_list)
    else:
        all_nan_skipped: list[str] = []
        kind = "missing"
        for candidate in error_candidates:
            values = pd.to_numeric(df[candidate], errors="coerce").to_numpy(dtype=float)
            if np.any(np.isfinite(values)):
                error_column = candidate
                kind = input_uncertainty_kind(candidate, column_list)
                if candidate.strip().lower() == "error":
                    header_kind = str(header_meta.get("uncertainty_kind", "")).strip()
                    if header_kind in SUPPORTED_UNCERTAINTY_KINDS and header_kind != "missing":
                        kind = header_kind
                if all_nan_skipped:
                    uncertainty_warnings.append(
                        f"Uncertainty column(s) {', '.join(all_nan_skipped)} contain only NaN values; "
                        f"fell back to '{candidate}' ({kind})."
                    )
                break
            all_nan_skipped.append(candidate)
        if error_column is None and all_nan_skipped:
            uncertainty_all_nan = True
            uncertainty_warnings.append(
                f"Uncertainty column(s) {', '.join(all_nan_skipped)} contain only NaN values; "
                "treated as missing uncertainty without fabricating sigma."
            )

    if kind == "partial_known_component" and error_column is not None:
        uncertainty_warnings.append(
            f"Column '{error_column}' represents partial statistical uncertainty (partial_known_component), "
            "not total combined measurement uncertainty."
        )
    elif kind in {"series_std", "unknown"} and error_column is not None:
        uncertainty_warnings.append(
            f"Column '{error_column}' is {kind}, not measured pointwise uncertainty; retained as metadata, not fitting sigma."
        )

    return ColumnInference(
        q_column=q_column,
        intensity_column=intensity_column,
        error_column=error_column,
        q_unit=q_unit,
        intensity_unit=intensity_unit,
        warnings=[*q_warnings, *intensity_warnings, *uncertainty_warnings],
        uncertainty_kind=kind,
        q_unit_source=q_unit_source,
        intensity_unit_source=intensity_unit_source,
        uncertainty_all_nan=uncertainty_all_nan,
    )


def import_in_situ_series(
    paths: Iterable[str | Path],
    *,
    limit_q_range: bool = False,
    q_min: float | None = None,
    q_max: float | None = None,
    source_q_unit_override: str | None = None,
    source_intensity_unit_override: str | None = None,
    target_q_unit: str | None = None,
    table_cache: TableReadCache | None = None,
) -> BatchImportResult:
    file_paths = sorted([Path(path) for path in paths], key=natural_sort_key)
    result = BatchImportResult()
    first_columns: ColumnInference | None = None
    series_id: str | None = None
    raw_total_points = 0
    imported_total_points = 0
    filtered_out_total_points = 0
    created_curve_total_points = 0
    failed_q_range_would_import_total_points = 0

    def accumulate_q_filter_diagnostics(diagnostics: dict[str, Any]) -> None:
        nonlocal raw_total_points, imported_total_points, filtered_out_total_points
        raw_total_points += int(diagnostics.get("raw_point_count", 0))
        imported_total_points += int(diagnostics.get("imported_point_count", 0))
        filtered_out_total_points += int(diagnostics.get("filtered_out_point_count", 0))

    for sequence_order, file_path in enumerate(file_paths):
        try:
            df = read_table(file_path) if table_cache is None else table_cache.read(file_path, read_table)
            header_metadata = source_header_metadata_from_table(df)
            columns = infer_curve_columns(df.columns, df=df, header_metadata=header_metadata)
            if first_columns is None:
                first_columns = columns
            metadata = parse_sequence_metadata(file_path)
            for key, value in extract_provenance_from_header_metadata(header_metadata).items():
                metadata.setdefault(key, value)
            if metadata["frame_index"] is None:
                warning = metadata.get("sequence_parse_warning") or "no standalone numeric frame token was found."
                result.warnings.append(f"{file_path.name}: {warning}")
            metadata["sequence_order"] = sequence_order
            if series_id is None:
                series_id = metadata.get("series_id")
            source_q_unit = source_q_unit_override or columns.q_unit
            source_intensity_unit = source_intensity_unit_override or columns.intensity_unit
            canonical_source_q_unit = normalize_q_unit(source_q_unit)
            destination_q_unit = normalize_q_unit(target_q_unit or canonical_source_q_unit)
            q_column = pd.to_numeric(df[columns.q_column], errors="coerce").to_numpy(dtype=float)
            intensity = pd.to_numeric(df[columns.intensity_column], errors="coerce").to_numpy(dtype=float)
            error = (
                None
                if columns.error_column is None
                else pd.to_numeric(df[columns.error_column], errors="coerce").to_numpy(dtype=float)
            )
            if q_column.shape != intensity.shape:
                raise ValueError("q and intensity columns must have the same length.")
            if error is not None and error.shape != q_column.shape:
                raise ValueError("error column must have the same length as q.")

            source_curve = CurveData.create(
                name=file_path.stem,
                q=q_column,
                intensity=intensity,
                error=error,
                q_unit=canonical_source_q_unit,
                intensity_unit=source_intensity_unit,
                source_file=file_path,
                metadata=metadata,
                processing_history=[
                    {
                        "action": "import",
                        "source_file": str(file_path),
                        "q_column": columns.q_column,
                        "intensity_column": columns.intensity_column,
                        "error_column": columns.error_column,
                    }
                ],
            )
            converted_curve = convert_q_unit(source_curve, destination_q_unit)
            factor = 1.0 if canonical_source_q_unit == destination_q_unit else (0.1 if canonical_source_q_unit == "nm^-1" else 10.0)
            metadata.update(
                {
                    "source_q_unit": source_q_unit,
                    "source_intensity_unit": source_intensity_unit,
                    "q_unit_source": "batch_config_override" if source_q_unit_override else columns.q_unit_source,
                    "intensity_unit_source": "batch_config_override" if source_intensity_unit_override else columns.intensity_unit_source,
                    "q_unit_target": destination_q_unit,
                    "q_unit_conversion_factor": factor,
                }
            )
            if columns.uncertainty_all_nan:
                metadata["uncertainty_all_nan"] = True
            if columns.error_column is not None and columns.uncertainty_kind != "missing":
                metadata["uncertainty_kind"] = columns.uncertainty_kind
            q, intensity, error, q_filter_diagnostics = apply_q_import_range_filter(
                converted_curve.q,
                converted_curve.intensity,
                converted_curve.error,
                limit_q_range=limit_q_range,
                q_min=q_min,
                q_max=q_max,
            )
            if limit_q_range:
                metadata["import_q_range_filter"] = {
                    "enabled": True,
                    "q_min": q_filter_diagnostics["q_range_filter_min"],
                    "q_max": q_filter_diagnostics["q_range_filter_max"],
                    "raw_point_count": q_filter_diagnostics["raw_point_count"],
                    "finite_qi_point_count": q_filter_diagnostics["finite_qi_point_count"],
                    "imported_point_count": q_filter_diagnostics["imported_point_count"],
                    "filtered_out_point_count": q_filter_diagnostics["filtered_out_point_count"],
                    "q_min_imported": q_filter_diagnostics["q_min_imported"],
                    "q_max_imported": q_filter_diagnostics["q_max_imported"],
                }
                converted_curve.processing_history.append(
                    {
                        "action": "filter_q_range",
                        "q_unit": destination_q_unit,
                        "q_range_filter_enabled": True,
                        "q_range_filter_min": q_filter_diagnostics["q_range_filter_min"],
                        "q_range_filter_max": q_filter_diagnostics["q_range_filter_max"],
                        "raw_point_count": q_filter_diagnostics["raw_point_count"],
                        "finite_qi_point_count": q_filter_diagnostics["finite_qi_point_count"],
                        "imported_point_count": q_filter_diagnostics["imported_point_count"],
                        "filtered_out_point_count": q_filter_diagnostics["filtered_out_point_count"],
                    }
                )
            error = prepare_input_uncertainty(error, columns.error_column, df.columns, metadata)
            curve = CurveData.create(
                name=file_path.stem,
                q=q,
                intensity=intensity,
                error=error,
                q_unit=destination_q_unit,
                intensity_unit=source_intensity_unit,
                source_file=file_path,
                metadata=metadata,
                processing_history=converted_curve.processing_history,
            )
            result.imported_curves.append(curve)
            result.warnings.extend(columns.warnings)
            q_filter = curve.metadata.get("import_q_range_filter")
            if q_filter:
                accumulate_q_filter_diagnostics(q_filter)
            else:
                raw_total_points += int(curve.q.size)
                imported_total_points += int(curve.q.size)
            created_curve_total_points += int(curve.q.size)
        except QImportRangeFilterError as exc:
            diagnostics = exc.diagnostics
            accumulate_q_filter_diagnostics(diagnostics)
            failed_q_range_would_import_total_points += int(diagnostics.get("imported_point_count", 0))
            result.failed_files.append(
                {
                    "file": file_path.name,
                    "error": f"q range filter failed for file {file_path.name}: {exc}",
                    "failure_type": "q_range_filter_too_few_points",
                    "q_range_filter_enabled": str(diagnostics.get("q_range_filter_enabled")),
                    "q_range_filter_min": str(diagnostics.get("q_range_filter_min")),
                    "q_range_filter_max": str(diagnostics.get("q_range_filter_max")),
                    "raw_point_count": str(diagnostics.get("raw_point_count")),
                    "would_import_point_count": str(diagnostics.get("imported_point_count")),
                    "filtered_out_point_count": str(diagnostics.get("filtered_out_point_count")),
                }
            )
        except SourceSnapshotError:
            raise  # A changed study source must stop publication, not drop one frame.
        except Exception as exc:
            result.failed_files.append({"file": file_path.name, "error": str(exc)})

    result.import_summary = {
        "total_files": len(file_paths),
        "imported_count": len(result.imported_curves),
        "failed_count": len(result.failed_files),
        "q_column": None if first_columns is None else first_columns.q_column,
        "intensity_column": None if first_columns is None else first_columns.intensity_column,
        "error_column": None if first_columns is None else first_columns.error_column,
        "q_unit": None if not result.imported_curves else result.imported_curves[0].q_unit,
        "intensity_unit": None if not result.imported_curves else result.imported_curves[0].intensity_unit,
        "source_q_unit": None if first_columns is None else (source_q_unit_override or first_columns.q_unit),
        "source_intensity_unit": None if first_columns is None else (source_intensity_unit_override or first_columns.intensity_unit),
        "series_id": series_id,
        "q_range_filter_enabled": bool(limit_q_range),
        "q_range_filter_min": q_min if limit_q_range else None,
        "q_range_filter_max": q_max if limit_q_range else None,
        "raw_total_points": raw_total_points,
        "imported_total_points": imported_total_points,
        "filtered_out_total_points": filtered_out_total_points,
        "created_curve_total_points": created_curve_total_points,
        "failed_q_range_would_import_total_points": failed_q_range_would_import_total_points,
    }
    return result


def create_in_situ_group(project: ProjectState, result: BatchImportResult) -> tuple[CurveGroup, HistoryRecord]:
    for curve in result.imported_curves:
        project.add_curve(curve)

    series_id = result.import_summary.get("series_id") or "series"
    group = CurveGroup.create(
        name=f"{series_id}_in_situ_series",
        curve_ids=[curve.curve_id for curve in result.imported_curves],
        metadata={
            "group_type": "in_situ_series",
            "series_id": series_id,
            "n_frames": len(result.imported_curves),
            "sort_key": "frame_index",
            "source": "batch_import",
        },
    )
    project.add_group(group)

    record = HistoryRecord.create(
        "batch_import_in_situ_series",
        input_ids=[curve.metadata.get("source_stem", curve.name) for curve in result.imported_curves],
        output_ids=[curve.curve_id for curve in result.imported_curves],
        parameters={**result.import_summary, "sort_mode": "natural_sort/frame_index", "group_id": group.group_id},
        warnings=result.warnings + [f"{item['file']}: {item['error']}" for item in result.failed_files],
    )
    project.add_history_record(record)
    return group, record
