from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.core.batch import average_replicates
from app.core.batch_import import import_in_situ_series, infer_curve_columns
from app.core.batch_inputs import discover_curve_files
from app.core.comparison import compare_curves, normalized_intensity
from app.core.data_model import CurveData
from app.core.export import build_feature_table, export_curve_csv
from app.core.import_preview import preview_curve_file
from app.core.invariant_analysis import invariant_with_extrapolation
from app.core.io import load_curve, read_table, source_header_metadata_from_table
from app.core.model_catalog import MODEL_CATALOG
from app.core.porod_analysis import porod_deep_analysis
from app.core.shape_models import teubner_strey_model
from app.core.spinodal_analysis import spinodal_interface_and_topology
from app.core.study import discover_study
from app.core.transforms import normalize_q_unit
from app.core.validation import validate_curve


def test_abssaxs_csv_and_tsv_provenance_and_error_fallback(tmp_path: Path) -> None:
    header = (
        "# SAXSAbs calibrated absolute 1D SAXS profile\n"
        "# intensity_state: absolute_cm^-1\n"
        "# intensity_unit: 1/cm\n"
        "# corrections_applied: dark,flat,transmission,thickness,k_factor\n"
        "# do_not_repeat: absolute_scale,thickness\n"
        "# uncertainty_model: combined_standard\n"
    )
    csv_combined = tmp_path / "sample_001.csv"
    csv_combined.write_text(
        header
        + "Q_A^-1,I_abs_cm^-1,Error_CombinedStandard,Error_Statistical\n"
        + "0.01,12.5,0.6,0.2\n"
        + "0.02,8.4,0.4,0.15\n"
        + "0.03,4.1,0.2,0.1\n",
        encoding="utf-8",
    )
    tsv_partial = tmp_path / "sample_002.tsv"
    tsv_partial.write_text(
        header
        + "Q_A^-1\tI_abs_cm^-1\tError_CombinedStandard\tError_Statistical\n"
        + "0.01\t12.5\tNaN\t0.2\n"
        + "0.02\t8.4\tNaN\t0.15\n"
        + "0.03\t4.1\tNaN\t0.1\n",
        encoding="utf-8",
    )
    tsv_all_nan = tmp_path / "sample_003.tsv"
    tsv_all_nan.write_text(
        header
        + "Q_A^-1\tI_abs_cm^-1\tError_CombinedStandard\tError_Statistical\n"
        + "0.01\t12.5\tNaN\tNaN\n"
        + "0.02\t8.4\tNaN\tNaN\n"
        + "0.03\t4.1\tNaN\tNaN\n",
        encoding="utf-8",
    )

    discovered = discover_curve_files(tmp_path)
    assert [p.name for p in discovered] == ["sample_001.csv", "sample_002.tsv", "sample_003.tsv"]
    study_samples = discover_study(tmp_path)
    assert len(study_samples) == 1
    assert len(study_samples[0].files) == 3

    result = import_in_situ_series(discovered)
    assert result.failed_files == []
    assert len(result.imported_curves) == 3

    c1, c2, c3 = result.imported_curves
    for curve in (c1, c2, c3):
        assert curve.q_unit == "A^-1"
        assert curve.intensity_unit == "cm^-1"
        assert curve.metadata["intensity_state"] == "absolute_cm^-1"
        assert curve.metadata["corrections_applied"] == "dark,flat,transmission,thickness,k_factor"
        assert curve.metadata["do_not_repeat"] == "absolute_scale,thickness"
        assert "calibration_status" not in curve.metadata

    assert c1.metadata["uncertainty_kind"] == "measurement"
    np.testing.assert_allclose(c1.error, [0.6, 0.4, 0.2])

    assert c2.metadata["uncertainty_kind"] == "partial_known_component"
    assert c2.metadata["uncertainty_is_partial"] is True
    np.testing.assert_allclose(c2.error, [0.2, 0.15, 0.1])

    assert c3.error is None
    assert c3.metadata["uncertainty_kind"] == "missing"
    assert c3.metadata["uncertainty_all_nan"] is True

    preview_all_nan = preview_curve_file(tsv_all_nan)
    assert preview_all_nan.can_import
    assert preview_all_nan.diagnostics["uncertainty_kind"] == "missing"
    assert preview_all_nan.diagnostics["uncertainty_all_nan"] is True
    assert preview_all_nan.diagnostics["intensity_state"] == "absolute_cm^-1"


def test_abssaxs_bl19b2_mean_profile_and_aisasfit_columns(tmp_path: Path) -> None:
    mean_profile = tmp_path / "mean_profile_001.csv"
    mean_profile.write_text(
        "q_A^-1,I_abs_mean_cm^-1,I_abs_std_cm^-1,n_frames\n"
        "0.01,10.0,0.8,25\n"
        "0.02,5.0,0.4,25\n",
        encoding="utf-8",
    )
    aisasfit_partial = tmp_path / "sasfit_001.csv"
    aisasfit_partial.write_text(
        "q_nm-1,I_abs_cm-1,dI_stat_partial_cm^-1\n"
        "0.1,10.0,0.2\n"
        "0.2,5.0,0.1\n",
        encoding="utf-8",
    )
    aisasfit_ui = tmp_path / "sasfit_002.csv"
    aisasfit_ui.write_text(
        "q_A-1,I_abs_cm_inv,u_I_cm_inv\n"
        "0.01,10.0,0.3\n"
        "0.02,5.0,0.15\n",
        encoding="utf-8",
    )

    r_mean = import_in_situ_series([mean_profile])
    c_mean = r_mean.imported_curves[0]
    assert c_mean.error is None
    assert c_mean.metadata["uncertainty_kind"] == "series_std"
    assert c_mean.metadata["non_measurement_error"]["values"] == [0.8, 0.4]

    r_partial = import_in_situ_series([aisasfit_partial])
    c_partial = r_partial.imported_curves[0]
    assert c_partial.q_unit == "nm^-1"
    assert c_partial.intensity_unit == "cm^-1"
    assert c_partial.metadata["uncertainty_kind"] == "partial_known_component"
    np.testing.assert_allclose(c_partial.error, [0.2, 0.1])

    r_ui = import_in_situ_series([aisasfit_ui])
    c_ui = r_ui.imported_curves[0]
    assert c_ui.q_unit == "A^-1"
    assert c_ui.intensity_unit == "cm^-1"
    assert c_ui.metadata["uncertainty_kind"] == "measurement"
    np.testing.assert_allclose(c_ui.error, [0.3, 0.15])


def test_wingsaxs_single_frame_empty_bins_and_spaces_preserved(tmp_path: Path) -> None:
    radial = tmp_path / "wingsaxs_radial_001.csv"
    radial.write_text(
        "bin_index,q_unit,edge_left,edge_right,center,raw_sum,raw_mean,count\n"
        "0,nm^-1,0.05,0.10,0.075,,,0\n"
        "1,nm^-1,0.10,0.15,0.125,120.0,12.0,10\n"
        "2,nm^-1,0.15,0.20,0.175,80.0,8.0,10\n",
        encoding="utf-8",
    )
    table = read_table(radial)
    assert list(table.columns) == ["bin_index", "q_unit", "edge_left", "edge_right", "center", "raw_sum", "raw_mean", "count"]
    assert pd.isna(table.loc[0, "raw_sum"])
    assert pd.isna(table.loc[0, "raw_mean"])
    assert int(table.loc[0, "count"]) == 0

    res = import_in_situ_series([radial])
    assert res.failed_files == []
    curve = res.imported_curves[0]
    assert curve.q_unit == "nm^-1"
    assert curve.metadata["q_unit_source"] == "table_unit_column"
    np.testing.assert_allclose(curve.q, [0.075, 0.125, 0.175])
    assert np.isnan(curve.intensity[0])
    np.testing.assert_allclose(curve.intensity[1:], [12.0, 8.0])

    # Single-frame radial_profiles.csv with q_center, mean, sem
    single_frame = tmp_path / "wingsaxs_single_001.csv"
    single_frame.write_text(
        "frame_index,frame_id,status,q_unit,bin_index,q_center,mean,std,sem,count,sem_kind\n"
        "0,f0,ok,nm^-1,0,0.10,20.0,2.0,0.4,25,bin_sem\n"
        "0,f0,ok,nm^-1,1,0.20,10.0,1.0,0.2,25,bin_sem\n",
        encoding="utf-8",
    )
    res_single = import_in_situ_series([single_frame])
    assert res_single.failed_files == []
    c_single = res_single.imported_curves[0]
    assert c_single.q_unit == "nm^-1"
    assert c_single.metadata["uncertainty_kind"] == "partial_known_component"
    np.testing.assert_allclose(c_single.q, [0.10, 0.20])
    np.testing.assert_allclose(c_single.intensity, [20.0, 10.0])
    np.testing.assert_allclose(c_single.error, [0.4, 0.2])

    # CSV cells containing spaces must not split across columns
    spaced = tmp_path / "spaced.csv"
    spaced.write_text("q,I,notes\n0.01,10.0,raw counts\n0.02,5.0,calibrated cm^-1\n", encoding="utf-8")
    spaced_df = read_table(spaced)
    assert list(spaced_df.columns) == ["q", "I", "notes"]
    assert spaced_df["notes"].tolist() == ["raw counts", "calibrated cm^-1"]


def test_fail_closed_on_multiframe_multisector_non_q_and_pixel_units(tmp_path: Path) -> None:
    multi_frame = tmp_path / "radial_profiles.csv"
    multi_frame.write_text(
        "frame_index,q_unit,q_center,mean\n"
        "0,nm^-1,0.10,20.0\n"
        "0,nm^-1,0.20,10.0\n"
        "1,nm^-1,0.10,18.0\n"
        "1,nm^-1,0.20,9.0\n",
        encoding="utf-8",
    )
    multi_sector = tmp_path / "sector_profiles.csv"
    multi_sector.write_text(
        "sector_index,angle_deg,q_unit,q_center,raw_mean\n"
        "0,0.0,nm^-1,0.10,20.0\n"
        "0,0.0,nm^-1,0.20,10.0\n"
        "1,90.0,nm^-1,0.10,15.0\n"
        "1,90.0,nm^-1,0.20,8.0\n",
        encoding="utf-8",
    )
    azimuthal = tmp_path / "azimuthal.csv"
    azimuthal.write_text("angle_deg,intensity\n0.0,100.0\n45.0,80.0\n90.0,60.0\n", encoding="utf-8")

    pixel_unit = tmp_path / "pixel_radial.csv"
    pixel_unit.write_text(
        "bin_index,q_unit,edge_left,edge_right,center,raw_mean\n"
        "0,pixel,10,20,15,100.0\n"
        "1,pixel,20,30,25,50.0\n",
        encoding="utf-8",
    )

    for bad_path in (multi_frame, multi_sector, azimuthal, pixel_unit):
        preview = preview_curve_file(bad_path)
        assert not preview.can_import, bad_path.name
        assert preview.status == "error", bad_path.name
        batch_res = import_in_situ_series([bad_path])
        assert batch_res.imported_curves == [], bad_path.name
        assert len(batch_res.failed_files) == 1, bad_path.name

    with pytest.raises(ValueError, match="Non-Q"):
        infer_curve_columns(["two_theta", "intensity"])


def test_export_curve_csv_preserves_units_provenance_and_round_trips(tmp_path: Path) -> None:
    curve = CurveData.create(
        name="sample_nm\ninjected",
        q=[0.1, 0.2, 0.3],
        intensity=[100.0, 40.0, 12.0],
        error=[2.0, np.nan, 0.5],
        q_unit="nm^-1",
        intensity_unit="cm^-1",
        metadata={
            "uncertainty_kind": "partial_known_component",
            "intensity_state": "absolute_cm^-1",
            "corrections_applied": "dark,flat,thickness",
        },
    )
    exported = export_curve_csv(curve, tmp_path / "exported.csv")
    raw_text = exported.read_text(encoding="utf-8")
    assert "# q_unit: nm^-1\n" in raw_text
    assert "# intensity_unit: cm^-1\n" in raw_text
    assert "# uncertainty_kind: partial_known_component\n" in raw_text
    assert "# intensity_state: absolute_cm^-1\n" in raw_text
    assert "# curve_name: sample_nm injected\n" in raw_text
    assert ",NaN\n" in raw_text

    # Single-curve load_curve round-trip inherits units & provenance without explicit overrides
    reloaded = load_curve(exported, error_column="error")
    assert reloaded.q_unit == "nm^-1"
    assert reloaded.intensity_unit == "cm^-1"
    assert reloaded.metadata["uncertainty_kind"] == "partial_known_component"
    assert reloaded.metadata["intensity_state"] == "absolute_cm^-1"
    np.testing.assert_allclose(reloaded.q, curve.q)
    np.testing.assert_allclose(reloaded.intensity, curve.intensity)
    np.testing.assert_allclose(reloaded.error[[0, 2]], [2.0, 0.5])
    assert np.isnan(reloaded.error[1])

    # Batch import round-trip also recognizes header provenance cleanly
    batch = import_in_situ_series([exported])
    assert batch.failed_files == []
    b_curve = batch.imported_curves[0]
    assert b_curve.q_unit == "nm^-1"
    assert b_curve.intensity_unit == "cm^-1"
    assert b_curve.metadata["q_unit_source"] == "source_header_metadata"
    assert b_curve.metadata["intensity_unit_source"] == "source_header_metadata"
    assert b_curve.metadata["uncertainty_kind"] == "partial_known_component"
    assert source_header_metadata_from_table(read_table(exported))["q_unit"] == "nm^-1"

    # Optional bare CSV mode omits comment headers
    bare = export_curve_csv(curve, tmp_path / "bare.csv", include_metadata_header=False)
    assert not bare.read_text(encoding="utf-8").startswith("#")


def test_contrast_unit_bridge_consistent_across_q_units_and_spinodal_topology() -> None:
    # Exact two-phase Teubner-Strey curve in A^-1 and nm^-1 with I in cm^-1.
    # For sharp interface: I(q) = K_p_true / q^4 at high q; S_V_A_inv = K_p_A_inv5 / (2*pi*drho^2).
    q_a = np.linspace(0.005, 0.45, 400)
    d_a, xi_a = 150.0, 60.0
    # Use a pure Teubner-Strey curve scaled in cm^-1; at high q, q^4 I(q) -> const
    intensity_cm = teubner_strey_model(q_a, d_a, xi_a, scale=50.0, background=0.0)
    curve_a = CurveData.create(name="ts_a", q=q_a, intensity=intensity_cm, q_unit="A^-1", intensity_unit="cm^-1")
    curve_nm = CurveData.create(name="ts_nm", q=q_a * 10.0, intensity=intensity_cm, q_unit="nm^-1", intensity_unit="cm^-1")

    # Contrast = 10 x 10^-6 A^-2 = 1e-5 A^-2
    porod_a = porod_deep_analysis(
        curve_a,
        (0.25, 0.45),
        contrast=10.0,
        contrast_unit="10^-6 A^-2",
        absolute_intensity=True,
        two_phase_confirmed=True,
    )
    porod_nm = porod_deep_analysis(
        curve_nm,
        (2.5, 4.5),
        contrast=10.0,
        contrast_unit="10^-6 A^-2",
        absolute_intensity=True,
        two_phase_confirmed=True,
    )
    assert porod_a.results["specific_surface_A_inv"] is not None
    assert porod_nm.results["specific_surface_A_inv"] == pytest.approx(porod_a.results["specific_surface_A_inv"], rel=1e-6)
    assert porod_nm.results["specific_surface_candidate"] == pytest.approx(porod_a.results["specific_surface_candidate"] * 10.0, rel=1e-6)
    assert porod_a.results["specific_surface_unit"] == "A^-1"
    assert porod_nm.results["specific_surface_unit"] == "nm^-1"

    inv_a = invariant_with_extrapolation(
        curve_a,
        (0.005, 0.45),
        low_q_method="disabled",
        high_q_method="disabled",
        contrast=10.0,
        contrast_unit="10^-6 A^-2",
        absolute_intensity=True,
    )
    inv_nm = invariant_with_extrapolation(
        curve_nm,
        (0.05, 4.5),
        low_q_method="disabled",
        high_q_method="disabled",
        contrast=10.0,
        contrast_unit="10^-6 A^-2",
        absolute_intensity=True,
    )
    assert inv_a.results["contrast_factor_phi_1_minus_phi"] is not None
    assert inv_nm.results["contrast_factor_phi_1_minus_phi"] == pytest.approx(
        inv_a.results["contrast_factor_phi_1_minus_phi"], rel=1e-6
    )
    assert inv_nm.results["Q_total_A_inv4"] == pytest.approx(inv_a.results["Q_total_A_inv4"], rel=1e-6)

    # Cross-check exact Porod identity: l_P = 4 * phi*(1-phi) / S_V against spinodal_interface_and_topology!
    topo_a = spinodal_interface_and_topology(
        curve_a,
        (0.005, 0.45),
        background_subtracted=True,
        absolute_intensity=True,
        porod_q_range=(0.25, 0.45),
    )
    phi_prod = inv_a.results["contrast_factor_phi_1_minus_phi"]
    sv_a = porod_a.results["specific_surface_A_inv"]
    l_p_from_bridge = 4.0 * phi_prod / sv_a
    assert topo_a.results["l_P"] == pytest.approx(l_p_from_bridge, rel=0.05)

    # Fail closed on non-cm^-1 intensity or unsupported contrast_unit
    curve_au = CurveData.create(name="ts_au", q=q_a, intensity=intensity_cm, q_unit="A^-1", intensity_unit="a.u.")
    porod_au = porod_deep_analysis(
        curve_au, (0.25, 0.45), contrast=10.0, contrast_unit="10^-6 A^-2", absolute_intensity=True, two_phase_confirmed=True
    )
    assert porod_au.results["specific_surface_candidate"] is None
    inv_bad = invariant_with_extrapolation(
        curve_a, (0.005, 0.45), contrast=10.0, contrast_unit="invalid_unit", absolute_intensity=True
    )
    assert inv_bad.results["contrast_factor_phi_1_minus_phi"] is None
    assert inv_bad.results["volume_fraction_status"] == "missing_prerequisite"


def test_core_hardening_q_aliases_catalog_nan_inf_and_feature_table() -> None:
    for alias, expected in (
        ("A^-1", "A^-1"),
        ("A-1", "A^-1"),
        ("A⁻¹", "A^-1"),
        ("Å-1", "A^-1"),
        ("A_inv", "A^-1"),
        ("inv_A", "A^-1"),
        ("1/angstrom", "A^-1"),
        ("nm^-1", "nm^-1"),
        ("nm-1", "nm^-1"),
        ("nm⁻¹", "nm^-1"),
        ("nm_inv", "nm^-1"),
        ("inv_nm", "nm^-1"),
    ):
        assert normalize_q_unit(alias) == expected

    ts_entry = MODEL_CATALOG.get("teubner_strey_model")
    assert ts_entry is not None
    assert "^" not in ts_entry.display_name

    # Validation catches inf values
    inf_curve = CurveData.create(
        name="inf",
        q=[0.01, np.inf, 0.03],
        intensity=[10.0, 5.0, -np.inf],
        error=[0.1, np.inf, 0.2],
    )
    report = validate_curve(inf_curve)
    codes = {issue.code for issue in report.issues}
    assert {"q_inf", "intensity_inf", "error_inf"}.issubset(codes)

    # Feature table & normalized_intensity & average_replicates & difference_curve stay safe with NaN
    c_nan1 = CurveData.create(name="nan1", q=[0.01, np.nan, 0.03, 0.05], intensity=[10.0, 8.0, 5.0, 2.0])
    c_nan2 = CurveData.create(name="nan2", q=[0.015, 0.03, 0.045], intensity=[9.0, 4.5, 2.5])
    table = build_feature_table([c_nan1], [])
    assert table.loc[0, "q_min"] == pytest.approx(0.01)
    assert table.loc[0, "q_max"] == pytest.approx(0.05)

    avg, _ = average_replicates([c_nan1, c_nan2], interpolate=True)
    assert np.all(np.isfinite(avg.q))
    assert np.all(np.isfinite(avg.intensity))

    diff = compare_curves(c_nan1, c_nan2, "difference")
    assert np.all(np.isfinite(diff.q))
    assert np.all(np.isfinite(diff.values))

    c_zero = CurveData.create(name="zero", q=[0.01, 0.02], intensity=[0.0, 0.0])
    norm_vals, norm_warnings = normalized_intensity(c_zero, "I/Imax")
    assert np.all(np.isnan(norm_vals))
    assert any("zero" in w.lower() for w in norm_warnings)
    assert math.isfinite(table.loc[0, "dynamic_range"])
