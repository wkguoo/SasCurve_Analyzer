from __future__ import annotations

from collections.abc import Sequence
import math

from app.core.data_model import CurveData
from app.core.transforms import normalize_q_unit


_CM_INV_ALIASES = frozenset({"cm^-1", "cm-1", "1/cm", "cm⁻¹"})
_CONTRAST_UNIT_SCALES_TO_A_INV2: dict[str, tuple[float, str]] = {
    "a^-2": (1.0, "A^-2"),
    "a-2": (1.0, "A^-2"),
    "a⁻²": (1.0, "A^-2"),
    "å^-2": (1.0, "A^-2"),
    "å-2": (1.0, "A^-2"),
    "å⁻²": (1.0, "A^-2"),
    "1/a^2": (1.0, "A^-2"),
    "1/a2": (1.0, "A^-2"),
    "1/å^2": (1.0, "A^-2"),
    "angstrom^-2": (1.0, "A^-2"),
    "1/angstrom^2": (1.0, "A^-2"),
    "10^-6a^-2": (1.0e-6, "10^-6 A^-2"),
    "1e-6a^-2": (1.0e-6, "10^-6 A^-2"),
    "10^-6å^-2": (1.0e-6, "10^-6 A^-2"),
    "1e-6å^-2": (1.0e-6, "10^-6 A^-2"),
    "10^-6/a^2": (1.0e-6, "10^-6 A^-2"),
    "10^-6a-2": (1.0e-6, "10^-6 A^-2"),
    "1e-6a-2": (1.0e-6, "10^-6 A^-2"),
    "nm^-2": (1.0e-2, "nm^-2"),
    "nm-2": (1.0e-2, "nm^-2"),
    "nm⁻²": (1.0e-2, "nm^-2"),
    "1/nm^2": (1.0e-2, "nm^-2"),
    "cm^-2": (1.0e-16, "cm^-2"),
    "cm-2": (1.0e-16, "cm^-2"),
    "cm⁻²": (1.0e-16, "cm^-2"),
    "1/cm^2": (1.0e-16, "cm^-2"),
}


def _canonical_q_unit(unit: str) -> str:
    try:
        return normalize_q_unit(unit)
    except ValueError:
        return unit.strip()


def normalize_intensity_unit(unit: str | None) -> str:
    """Canonicalize cm^-1 aliases while preserving other unit strings verbatim."""
    raw = str(unit or "").strip()
    if not raw:
        return ""
    compact = "".join(raw.casefold().split())
    if compact in _CM_INV_ALIASES:
        return "cm^-1"
    return raw


def is_cm_inv_intensity_unit(unit: str | None) -> bool:
    return normalize_intensity_unit(unit) == "cm^-1"


def _canonical_intensity_unit(unit: str) -> str:
    normalized = normalize_intensity_unit(unit)
    return " ".join(normalized.strip().lower().split())


def contrast_to_a_inv2(contrast: float, contrast_unit: str) -> tuple[float | None, str | None, str | None]:
    """Convert a scattering-length-density contrast ``Delta rho`` into ``A^-2``."""
    compact = "".join(str(contrast_unit or "").strip().casefold().split())
    entry = _CONTRAST_UNIT_SCALES_TO_A_INV2.get(compact)
    if entry is None:
        return None, None, f"Unsupported contrast_unit {contrast_unit!r}; supported: A^-2, 10^-6 A^-2, nm^-2, cm^-2."
    scale, canonical = entry
    value = float(contrast) * scale
    if not math.isfinite(value) or value == 0.0:
        return None, canonical, "Converted scattering contrast in A^-2 is not finite and non-zero."
    return value, canonical, None


def invariant_q_to_a_inv4_factor(q_unit: str, intensity_unit: str) -> tuple[float | None, str | None]:
    """Return multiplier converting ``Q`` in ``(intensity_unit * q_unit^3)`` to ``A^-4``."""
    if not is_cm_inv_intensity_unit(intensity_unit):
        return None, f"Unit-bridged contrast requires intensity_unit='cm^-1', got {intensity_unit!r}."
    try:
        q_canon = normalize_q_unit(q_unit)
    except ValueError as exc:
        return None, str(exc)
    # 1 cm^-1 A^-3 = 1e-8 A^-4; 1 cm^-1 nm^-3 = 1e-11 A^-4
    return (1.0e-8 if q_canon == "A^-1" else 1.0e-11), None


def porod_kp_to_a_inv5_factor(q_unit: str, intensity_unit: str) -> tuple[float | None, str | None]:
    """Return multiplier converting ``K_p`` in ``(intensity_unit * q_unit^4)`` to ``A^-5``."""
    if not is_cm_inv_intensity_unit(intensity_unit):
        return None, f"Unit-bridged contrast requires intensity_unit='cm^-1', got {intensity_unit!r}."
    try:
        q_canon = normalize_q_unit(q_unit)
    except ValueError as exc:
        return None, str(exc)
    # 1 cm^-1 A^-4 = 1e-8 A^-5; 1 cm^-1 nm^-4 = 1e-12 A^-5
    return (1.0e-8 if q_canon == "A^-1" else 1.0e-12), None


def validate_compatible_curve_units(curves: Sequence[CurveData], *, operation: str) -> None:
    if not curves:
        return
    reference_q_unit = _canonical_q_unit(curves[0].q_unit)
    reference_intensity_unit = _canonical_intensity_unit(curves[0].intensity_unit)
    q_units = [_canonical_q_unit(curve.q_unit) for curve in curves]
    intensity_units = [_canonical_intensity_unit(curve.intensity_unit) for curve in curves]

    if any(unit != reference_q_unit for unit in q_units):
        display_units = ", ".join(curve.q_unit for curve in curves)
        raise ValueError(
            f"q units differ for {operation}: {display_units}. "
            "Convert all curves to the same q unit before averaging or comparison."
        )
    if any(unit != reference_intensity_unit for unit in intensity_units):
        display_units = ", ".join(curve.intensity_unit for curve in curves)
        raise ValueError(
            f"intensity units differ for {operation}: {display_units}. "
            "Use curves with the same intensity unit before averaging or comparison."
        )
