from __future__ import annotations

from collections import OrderedDict
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

from app.core.data_model import CurveData
from app.core.transforms import normalize_q_unit
from app.core.uncertainty import SUPPORTED_UNCERTAINTY_KINDS, prepare_input_uncertainty
from app.core.unit_checks import normalize_intensity_unit


COMMENT_PREFIXES = ("#", ";", "//")
TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "utf-16")
_SOURCE_HASH_ATTR = "_source_sha256"
_SOURCE_HEADER_METADATA_ATTR = "_source_header_metadata"
_COMMENT_KV_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_.-]{0,63})\s*[:=]\s*(.+)$")
_HEADER_PROVENANCE_KEYS = (
    "intensity_state",
    "corrections_applied",
    "do_not_repeat",
    "uncertainty_model",
    "uncertainty_type",
    "k_factor",
    "thickness_cm",
)


class QImportRangeFilterError(ValueError):
    """Raised when import-time q range filtering leaves too few points."""

    def __init__(self, message: str, diagnostics: dict[str, Any]):
        super().__init__(message)
        self.diagnostics = dict(diagnostics)


class SourceSnapshotError(ValueError):
    """Parsed source bytes could not be verified against a study snapshot."""


def read_text_with_encoding_fallback(path: str | Path) -> tuple[str, str]:
    file_path = Path(path)
    return _decode_text_with_encoding_fallback(file_path.read_bytes(), file_path)


def _decode_text_with_encoding_fallback(content: bytes, file_path: Path) -> tuple[str, str]:
    errors: list[str] = []
    for encoding in TEXT_ENCODINGS:
        try:
            # Match text-mode universal newlines while decoding the same bytes.
            text = content.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
            return text, encoding
        except UnicodeError as exc:
            errors.append(f"{encoding}: {exc}")
    tried = ", ".join(TEXT_ENCODINGS)
    raise UnicodeError(f"Could not decode {file_path} with supported encodings: {tried}. Details: {' | '.join(errors)}")


def parse_comment_metadata(comment_lines: list[str]) -> dict[str, str]:
    """Extract normalized ``key: value`` / ``key = value`` pairs from comment headers."""
    parsed: dict[str, str] = {}
    for line in comment_lines:
        stripped = line.strip()
        for prefix in COMMENT_PREFIXES:
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix) :].strip()
                break
        if not stripped:
            continue
        match = _COMMENT_KV_RE.match(stripped)
        if not match:
            continue
        key = match.group(1).strip().lower()
        value = match.group(2).strip()
        if key and value:
            parsed[key] = value
    return parsed


def source_header_metadata_from_table(df: pd.DataFrame) -> dict[str, str]:
    """Return a shallow copy of comment-header provenance parsed by ``read_table``."""
    raw = df.attrs.get(_SOURCE_HEADER_METADATA_ATTR)
    return dict(raw) if isinstance(raw, Mapping) else {}


def header_q_unit(header_metadata: Mapping[str, str]) -> str | None:
    """Return raw q unit declared in comment metadata, or ``None`` if absent."""
    for key in ("q_unit", "q_units"):
        value = str(header_metadata.get(key, "")).strip()
        if value:
            return value
    return None


def header_intensity_unit(header_metadata: Mapping[str, str]) -> str | None:
    """Return normalized intensity unit declared in comment metadata, or ``None``."""
    for key in ("intensity_unit", "i_unit", "intensity_units"):
        value = str(header_metadata.get(key, "")).strip()
        if value:
            return normalize_intensity_unit(value)
    return None


def extract_provenance_from_header_metadata(header_metadata: Mapping[str, str]) -> dict[str, Any]:
    """Build non-destructive provenance fields from parsed comment headers."""
    if not header_metadata:
        return {}
    provenance: dict[str, Any] = {"source_header_metadata": dict(header_metadata)}
    for key in _HEADER_PROVENANCE_KEYS:
        value = str(header_metadata.get(key, "")).strip()
        if value:
            provenance[key] = value
    return provenance


def _read_text_and_comments(path: Path) -> tuple[str, str, dict[str, str]]:
    kept_lines: list[str] = []
    comment_lines: list[str] = []
    content = path.read_bytes()
    text, _encoding = _decode_text_with_encoding_fallback(content, path)
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(stripped.startswith(prefix) for prefix in COMMENT_PREFIXES):
            comment_lines.append(stripped)
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines), sha256(content).hexdigest(), parse_comment_metadata(comment_lines)


def _read_text_without_comments(path: Path) -> tuple[str, str]:
    text, source_hash, _header_metadata = _read_text_and_comments(path)
    return text, source_hash


def _read_tabular_text(text: str, file_path: Path) -> pd.DataFrame:
    lines = text.splitlines()
    first_line = lines[0]
    sample_data = lines[1:6]
    suffix = file_path.suffix.lower()

    if suffix == ".tsv" and "\t" in first_line:
        table = pd.read_csv(StringIO(text), sep="\t")
    elif "," in first_line and (not sample_data or any("," in row for row in sample_data)):
        table = pd.read_csv(StringIO(text), sep=",", skipinitialspace=True)
    elif "\t" in first_line and (not sample_data or all("\t" in row for row in sample_data)):
        table = pd.read_csv(StringIO(text), sep="\t")
    else:
        table = pd.read_csv(StringIO(text), sep=r"\s+", engine="python")
    table.columns = [str(column).strip() for column in table.columns]
    return table


def read_table(path: str | Path) -> pd.DataFrame:
    file_path = Path(path)
    text, source_hash, header_metadata = _read_text_and_comments(file_path)
    if not text.strip():
        raise ValueError(f"No tabular data found in {file_path}")
    table = _read_tabular_text(text, file_path)
    table.attrs[_SOURCE_HASH_ATTR] = source_hash
    if header_metadata:
        table.attrs[_SOURCE_HEADER_METADATA_ATTR] = header_metadata
    return table


class TableReadCache:
    """Bounded, explicitly owned reuse of successful raw table parses.

    File signatures avoid another read during one task/window. They do not
    replace source/output content hashes at publication or cross-run reuse.
    Optional snapshot hashes authenticate the exact bytes of each parsed table.
    Consumers receive copies, so mapping/filtering cannot pollute later reads.
    """

    def __init__(
        self, max_entries: int = 32, max_bytes: int = 64 * 1024 * 1024,
        *, expected_hashes: dict[Path, str] | None = None,
    ) -> None:
        if max_entries < 1 or max_bytes < 1:
            raise ValueError("Table cache limits must be positive")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._expected_hashes = None if expected_hashes is None else {
            Path(path).resolve(): digest for path, digest in expected_hashes.items()
        }
        self._entries: OrderedDict[Path, tuple[tuple[int, ...], pd.DataFrame, int, Callable]] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def _signature(path: Path) -> tuple[int, ...]:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0

    def read(self, path: str | Path, loader: Callable[[Path], pd.DataFrame] | None = None) -> pd.DataFrame:
        parser = read_table if loader is None else loader
        source = Path(path).resolve(strict=True)
        signature = self._signature(source)
        cached = self._entries.pop(source, None)
        if cached is not None:
            if cached[0] == signature and cached[3] is parser:
                self._entries[source] = cached
                return cached[1].copy(deep=True)
            self._bytes -= cached[2]
        table = parser(source)
        if self._expected_hashes is not None:
            expected = self._expected_hashes.get(source)
            if expected is None or table.attrs.get(_SOURCE_HASH_ATTR) != expected:
                raise SourceSnapshotError(f"Parsed bytes do not match the source snapshot: {source}")
        size = int(table.memory_usage(index=True, deep=True).sum())
        # Do not reuse a partial read if a writer changed the file while parsing.
        if self._signature(source) == signature and size <= self.max_bytes:
            while self._entries and (len(self._entries) >= self.max_entries or self._bytes + size > self.max_bytes):
                _, (_, _, removed_size, _) = self._entries.popitem(last=False)
                self._bytes -= removed_size
            self._entries[source] = signature, table, size, parser
            self._bytes += size
            return table.copy(deep=True)
        return table


def _column_to_series(df: pd.DataFrame, column: str | int) -> pd.Series:
    if isinstance(column, int):
        return df.iloc[:, column]
    if column in df.columns:
        return df[column]

    normalized = {str(name).strip().lower(): name for name in df.columns}
    key = str(column).strip().lower()
    if key in normalized:
        return df[normalized[key]]
    raise KeyError(f"Column '{column}' was not found. Available columns: {list(df.columns)}")


def validate_q_import_range(
    limit_q_range: bool,
    q_min: float | None,
    q_max: float | None,
) -> tuple[float | None, float | None]:
    if not limit_q_range:
        return None, None
    if q_min is None or q_max is None:
        raise ValueError("q range filter requires both q_min and q_max.")
    try:
        q_min_value = float(q_min)
        q_max_value = float(q_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("q_min and q_max must be numeric finite values.") from exc
    if not np.isfinite(q_min_value) or not np.isfinite(q_max_value):
        raise ValueError("q_min and q_max must be finite values.")
    if q_min_value >= q_max_value:
        raise ValueError(f"q range is invalid: q_min={q_min_value} must be less than q_max={q_max_value}.")
    return q_min_value, q_max_value


def _finite_min_max(values: np.ndarray) -> tuple[float | None, float | None]:
    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return None, None
    return float(np.min(finite)), float(np.max(finite))


def apply_q_import_range_filter(
    q: Any,
    intensity: Any,
    error: Any | None = None,
    *,
    limit_q_range: bool,
    q_min: float | None,
    q_max: float | None,
    minimum_points: int = 2,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, dict[str, Any]]:
    q_array = np.asarray(q, dtype=float)
    intensity_array = np.asarray(intensity, dtype=float)
    error_array = None if error is None else np.asarray(error, dtype=float)

    if q_array.shape != intensity_array.shape:
        raise ValueError("q and intensity columns must have the same length.")
    if error_array is not None and error_array.shape != q_array.shape:
        raise ValueError("error column must have the same length as q.")

    q_min_value, q_max_value = validate_q_import_range(limit_q_range, q_min, q_max)
    raw_point_count = int(q_array.size)
    finite_qi_mask = np.isfinite(q_array) & np.isfinite(intensity_array)

    if limit_q_range:
        keep_mask = finite_qi_mask & (q_array >= q_min_value) & (q_array <= q_max_value)
        q_filtered = q_array[keep_mask]
        intensity_filtered = intensity_array[keep_mask]
        error_filtered = None if error_array is None else error_array[keep_mask]
    else:
        q_filtered = q_array
        intensity_filtered = intensity_array
        error_filtered = error_array

    if q_filtered.shape != intensity_filtered.shape:
        raise ValueError("q and intensity columns have different lengths after q range filtering.")
    if error_filtered is not None and error_filtered.shape != q_filtered.shape:
        raise ValueError("error column has a different length after q range filtering.")

    imported_point_count = int(q_filtered.size)
    imported_q_min, imported_q_max = _finite_min_max(q_filtered)
    diagnostics = {
        "q_range_filter_enabled": bool(limit_q_range),
        "q_range_filter_min": q_min_value,
        "q_range_filter_max": q_max_value,
        "raw_point_count": raw_point_count,
        "finite_qi_point_count": int(np.sum(finite_qi_mask)),
        "imported_point_count": imported_point_count,
        "filtered_out_point_count": raw_point_count - imported_point_count,
        "q_min_imported": imported_q_min,
        "q_max_imported": imported_q_max,
    }

    if limit_q_range and imported_point_count < minimum_points:
        message = (
            "q range filter kept "
            f"{imported_point_count} points. Check q_min={q_min_value} and q_max={q_max_value} "
            "or disable the import q-range filter."
        )
        raise QImportRangeFilterError(message, diagnostics)

    return q_filtered, intensity_filtered, error_filtered, diagnostics


def load_curve(
    path: str | Path,
    *,
    q_column: str | int = "q",
    intensity_column: str | int = "I",
    error_column: str | int | None = None,
    name: str | None = None,
    q_unit: str | None = None,
    intensity_unit: str | None = None,
    metadata: dict[str, Any] | None = None,
    limit_q_range: bool = False,
    q_min: float | None = None,
    q_max: float | None = None,
    table_cache: TableReadCache | None = None,
) -> CurveData:
    file_path = Path(path)
    df = read_table(file_path) if table_cache is None else table_cache.read(file_path, read_table)
    header_metadata = source_header_metadata_from_table(df)
    if isinstance(error_column, str) and not error_column.strip():
        error_column = None
    q = pd.to_numeric(_column_to_series(df, q_column), errors="coerce").to_numpy()
    intensity = pd.to_numeric(_column_to_series(df, intensity_column), errors="coerce").to_numpy()

    error = None
    if error_column is not None:
        error = pd.to_numeric(_column_to_series(df, error_column), errors="coerce").to_numpy()

    if q.shape != intensity.shape:
        raise ValueError("q and intensity columns must have the same length.")
    if error is not None and error.shape != q.shape:
        raise ValueError("error column must have the same length as q.")

    q, intensity, error, q_filter_diagnostics = apply_q_import_range_filter(
        q,
        intensity,
        error,
        limit_q_range=limit_q_range,
        q_min=q_min,
        q_max=q_max,
    )

    curve_metadata = dict(metadata or {})
    for key, value in extract_provenance_from_header_metadata(header_metadata).items():
        curve_metadata.setdefault(key, value)
    actual_error_column = (
        df.columns[error_column] if isinstance(error_column, int) else error_column
    )
    if (
        error is not None
        and "uncertainty_kind" not in curve_metadata
        and str(actual_error_column or "").strip().lower() == "error"
    ):
        header_kind = str(header_metadata.get("uncertainty_kind", "")).strip()
        if header_kind in SUPPORTED_UNCERTAINTY_KINDS and header_kind != "missing":
            curve_metadata["uncertainty_kind"] = header_kind
    error = prepare_input_uncertainty(error, actual_error_column, df.columns, curve_metadata)

    resolved_q_unit = (q_unit.strip() if isinstance(q_unit, str) else q_unit) or None
    if resolved_q_unit is None:
        raw_header_q_unit = header_q_unit(header_metadata)
        if raw_header_q_unit is not None:
            try:
                resolved_q_unit = normalize_q_unit(raw_header_q_unit)
            except ValueError:
                resolved_q_unit = raw_header_q_unit
        else:
            resolved_q_unit = "A^-1"

    resolved_intensity_unit = (intensity_unit.strip() if isinstance(intensity_unit, str) else intensity_unit) or None
    if resolved_intensity_unit is None:
        resolved_intensity_unit = header_intensity_unit(header_metadata) or "a.u."

    if limit_q_range:
        curve_metadata["import_q_range_filter"] = {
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

    history = [
        {
            "action": "import",
            "source_file": str(file_path),
            "q_column": q_column,
            "intensity_column": intensity_column,
            "error_column": error_column,
        }
    ]
    if limit_q_range:
        history[0].update(
            {
                "q_range_filter_enabled": True,
                "q_range_filter_min": q_filter_diagnostics["q_range_filter_min"],
                "q_range_filter_max": q_filter_diagnostics["q_range_filter_max"],
                "raw_point_count": q_filter_diagnostics["raw_point_count"],
                "finite_qi_point_count": q_filter_diagnostics["finite_qi_point_count"],
                "imported_point_count": q_filter_diagnostics["imported_point_count"],
                "filtered_out_point_count": q_filter_diagnostics["filtered_out_point_count"],
            }
        )
    return CurveData.create(
        name=name or file_path.stem,
        q=q,
        intensity=intensity,
        error=error,
        q_unit=resolved_q_unit,
        intensity_unit=resolved_intensity_unit,
        source_file=file_path,
        metadata=curve_metadata,
        processing_history=history,
    )
