from __future__ import annotations

import re

import numpy as np

_UNIT_SUFFIX_RE = re.compile(
    r"(?:[_\s]*(?:\((?:cm\^-1|cm-1|1/cm|a\.u\.)\)|cm\^-1|cm-1|cm_inv|inv_cm|1/cm|a\.u\.))+$",
    re.IGNORECASE,
)

_MEASUREMENT_BASES = frozenset(
    {
        "error",
        "sigma",
        "sigma_i",
        "sigma_abs",
        "err",
        "uncertainty",
        "di",
        "dy",
        "d_i",
        "intensity_error",
        "error_combinedstandard",
        "error_combined",
        "combined_error",
        "u_i",
        "u_i_abs",
        "u_i_comb",
        "u_i_combined",
        "u_i_total",
    }
)

_PARTIAL_BASES = frozenset(
    {
        "error_statistical",
        "statistical_error",
        "di_stat",
        "di_stat_partial",
        "d_i_stat",
        "d_i_stat_partial",
        "u_i_stat",
        "u_i_statistical",
        "sigma_stat",
        "sigma_statistical",
    }
)

SUPPORTED_UNCERTAINTY_KINDS = frozenset(
    {"missing", "measurement", "partial_known_component", "series_std", "unknown", "assumed"}
)


def _uncertainty_base_name(column: object) -> str:
    raw = str(column).strip().lower()
    cleaned = _UNIT_SUFFIX_RE.sub("", raw).strip(" _")
    return cleaned or raw


def input_uncertainty_kind(column, columns=()) -> str:
    """Classify a column's declared meaning, without treating any third column as sigma."""
    if column is None:
        return "missing"
    name = str(column).strip().lower()
    base = _uncertainty_base_name(name)
    names = {str(value).strip().lower() for value in columns}
    has_series_mean_context = (
        "mean_intensity" in names
        or "n_frames" in names
        or any("mean" in item and ("i_" in item or "intensity" in item or "abs" in item) for item in names)
    )
    if name == "std_intensity" or base == "i_abs_std" or ("std" in base and has_series_mean_context):
        return "series_std"
    if base in _PARTIAL_BASES:
        return "partial_known_component"
    if base == "sem" and ("sem_kind" in names or "count" in names):
        return "partial_known_component"
    if base in _MEASUREMENT_BASES:
        return "measurement"
    if (base.startswith("u_i_") or base.startswith("sigma_i_") or base.startswith("di_")) and "std" not in base:
        if "stat" in base or "partial" in base:
            return "partial_known_component"
        return "measurement"
    return "unknown"


def prepare_input_uncertainty(error, column, columns, metadata):
    """Keep nonmeasurement columns as source data, outside the fitting sigma array."""
    inferred = input_uncertainty_kind(column, columns)
    if error is None:
        metadata["uncertainty_kind"] = "missing"
        metadata["uncertainty_column"] = None if column is None else str(column)
        return None
    error_array = np.asarray(error, dtype=float)
    if not np.any(np.isfinite(error_array)):
        metadata["uncertainty_kind"] = "missing"
        metadata["uncertainty_column"] = None if column is None else str(column)
        metadata["uncertainty_all_nan"] = True
        return None
    kind = metadata.get("uncertainty_kind", inferred)
    if kind not in SUPPORTED_UNCERTAINTY_KINDS:
        raise ValueError(f"Unsupported uncertainty_kind: {kind!r}")
    metadata["uncertainty_kind"] = kind
    metadata["uncertainty_column"] = None if column is None else str(column)
    if kind == "partial_known_component":
        metadata["uncertainty_is_partial"] = True
        return error_array
    if kind != "measurement":
        metadata["non_measurement_error"] = {
            "column": str(column),
            "kind": kind,
            "values": error_array.tolist(),
        }
        return None
    return error_array


def log_intensity_sigma(intensity, error, *, base: float = np.e):
    """Propagate intensity uncertainty to a logarithm with the given base."""

    intensity_array = np.asarray(intensity, dtype=float)
    error_array = np.asarray(error, dtype=float)
    log_base = float(np.log(base))
    if not np.isfinite(log_base) or log_base == 0.0:
        raise ValueError("Logarithm base must be finite, positive, and different from 1.")
    sigma = error_array / (intensity_array * log_base)
    sigma[~np.isfinite(sigma)] = np.nan
    return sigma
