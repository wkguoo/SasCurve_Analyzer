"""Comprehensive tests for GPU + multi-core CPU acceleration in SasCurve_Analyzer."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import app.core.compute as compute_mod
from app.core.auto_batch import run_auto_batch
from app.core.auto_batch_schema import AnalysisEnvelope, AnalysisStatus, AutoBatchConfig
from app.core.batch_cache import config_fingerprint, load_run_checkpoint, save_run_checkpoint
from app.core.compute import (
    ComputeCapabilities,
    ComputeExecutionStats,
    GpuDeviceInfo,
    classify_gpu_device,
    detect_compute_capabilities,
    format_hardware_banner,
    gpu_bootstrap_linear_batch,
    gpu_cosine_transform,
    gpu_matvec,
    gpu_normal_equations,
    gpu_pairwise_distances,
    gpu_screen_model_grid,
    gpu_sinc_kernel,
    gpu_svd_or_pca,
    hardware_summary,
    pin_single_thread_blas,
    rank_gpu_devices,
    resolve_compute_policy,
    resolve_gpu_vram_budget_bytes,
    resolve_gpu_worker_limit,
    resolve_process_pool_workers,
    resolve_workers,
    run_compute_benchmark,
    track_compute_execution,
)
from app.core.correlation import compute_correlation_function
from app.core.data_model import CurveData
from app.core.deep_analysis import DeepAnalysisOptions, run_deep_analysis, run_deep_analysis_with_runtime
from app.core.model_fitting import fit_shape_model_complete, screen_model_initial_grid
from app.core.pr_analysis import compute_pr
from app.core.shape_models import evaluate_model, teubner_strey_model
from app.core.spinodal_analysis import fit_teubner_strey_1d
from app.core.uncertainty_analysis import bootstrap_fit, bootstrap_linear_fit


def _has_live_gpu() -> bool:
    policy = resolve_compute_policy(backend="gpu")
    return policy.resolved_backend in {"cupy", "torch", "opencl"} and policy.selected_gpu is not None


# ---------------------------------------------------------------------------
# 1. Discrete-GPU-over-iGPU ranking & RTX 5060 Ti (sm_120) forward-compat
# ---------------------------------------------------------------------------


def test_discrete_nvidia_strictly_outranks_gfx1036_and_igpus() -> None:
    # Simulate AMD Ryzen 9 9950X3D iGPU (gfx1036, 1 CU, 36899 MB shared RAM!)
    # alongside NVIDIA GTX 1070 and RTX 5060 Ti (Blackwell sm_120).
    gfx1036_cls = classify_gpu_device("gfx1036", vendor="AMD", platform_name="AMD Accelerated Parallel Processing", compute_units=1, vram_mb=36899.0)
    assert gfx1036_cls == (False, True, False)

    uhd_cls = classify_gpu_device("Intel(R) UHD Graphics 770", vendor="Intel", compute_units=32, vram_mb=16384.0)
    assert uhd_cls == (False, True, False)

    rtx5060_cls = classify_gpu_device("NVIDIA GeForce RTX 5060 Ti", vendor="NVIDIA Corporation", platform_name="NVIDIA CUDA", compute_units=36, vram_mb=16384.0)
    assert rtx5060_cls == (True, False, True)

    gfx1036 = GpuDeviceInfo(
        backend="opencl",
        device_id="1:0",
        platform_index=1,
        device_index=0,
        platform_name="AMD Accelerated Parallel Processing",
        name="gfx1036",
        vendor="Advanced Micro Devices, Inc.",
        device_type="gpu",
        is_discrete=False,
        is_integrated=True,
        is_nvidia=False,
        compute_units=1,
        vram_mb=36899.0,
        fp64_supported=True,
        smoke_test_ok=True,
    )
    amd_discrete = GpuDeviceInfo(
        backend="opencl",
        device_id="2:0",
        platform_index=2,
        device_index=0,
        platform_name="AMD Accelerated Parallel Processing",
        name="AMD Radeon RX 7900 XT",
        vendor="AMD",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=False,
        compute_units=84,
        vram_mb=20480.0,
        fp64_supported=True,
        smoke_test_ok=True,
    )
    gtx1070 = GpuDeviceInfo(
        backend="opencl",
        device_id="0:0",
        platform_index=0,
        device_index=0,
        platform_name="NVIDIA CUDA",
        name="NVIDIA GeForce GTX 1070",
        vendor="NVIDIA Corporation",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=True,
        compute_units=15,
        vram_mb=8191.0,
        fp64_supported=True,
        smoke_test_ok=True,
    )
    rtx5060_torch_mismatch = GpuDeviceInfo(
        backend="torch",
        device_id="cuda:0",
        platform_index=None,
        device_index=0,
        platform_name="NVIDIA CUDA (PyTorch)",
        name="NVIDIA GeForce RTX 5060 Ti",
        vendor="NVIDIA",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=True,
        compute_units=36,
        vram_mb=16384.0,
        fp64_supported=True,
        cuda_arch="sm_120",
        smoke_test_ok=False,
        smoke_test_error="CUDA error: no kernel image is available for execution on the device",
    )
    rtx5060_opencl = GpuDeviceInfo(
        backend="opencl",
        device_id="0:0",
        platform_index=0,
        device_index=0,
        platform_name="NVIDIA CUDA",
        name="NVIDIA GeForce RTX 5060 Ti",
        vendor="NVIDIA Corporation",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=True,
        compute_units=36,
        vram_mb=16384.0,
        fp64_supported=True,
        smoke_test_ok=True,
    )

    ranked = rank_gpu_devices([gfx1036, amd_discrete, gtx1070, rtx5060_torch_mismatch, rtx5060_opencl])
    assert ranked[0].name == "NVIDIA GeForce RTX 5060 Ti"
    assert ranked[0].backend == "opencl"
    assert ranked[1].name == "NVIDIA GeForce GTX 1070"
    assert ranked[2].name == "AMD Radeon RX 7900 XT"
    assert ranked[3].name == "gfx1036"
    # Arch-mismatched PyTorch sm_120 fails smoke test and ranks dead last!
    assert ranked[-1].backend == "torch"
    assert ranked[-1].smoke_test_ok is False

    # Policy on RTX 5060 Ti with broken PyTorch wheel falls back seamlessly to OpenCL driver JIT!
    caps_blackwell = ComputeCapabilities(
        cpu_physical_cores=16,
        cpu_logical_threads=32,
        cpu_brand="AMD Ryzen 9 9950X3D",
        ram_total_gb=64.0,
        cupy_available=False,
        torch_cuda_available=False,
        pyopencl_available=True,
        devices=tuple(rank_gpu_devices([gfx1036, rtx5060_torch_mismatch, rtx5060_opencl])),
        preferred_gpu=rtx5060_opencl,
    )
    pol = resolve_compute_policy(backend="auto", capabilities=caps_blackwell, env={})
    assert pol.resolved_backend == "opencl"
    assert pol.selected_gpu is not None
    assert "RTX 5060 Ti" in pol.selected_gpu.name
    assert pol.workers == 14

    # Policy when ONLY 1-CU gfx1036 iGPU exists must NEVER select gfx1036 in auto mode -> CPU!
    caps_igpu_only = ComputeCapabilities(
        cpu_physical_cores=16,
        cpu_logical_threads=32,
        cpu_brand="AMD Ryzen 9 9950X3D",
        ram_total_gb=64.0,
        cupy_available=False,
        torch_cuda_available=False,
        pyopencl_available=True,
        devices=(gfx1036,),
        preferred_gpu=None,
    )
    pol_igpu = resolve_compute_policy(backend="auto", capabilities=caps_igpu_only, env={})
    assert pol_igpu.resolved_backend == "cpu"
    assert pol_igpu.selected_gpu is None
    assert pol_igpu.fallback_reason is not None

    # Unified env contract: SAXS_COMPUTE_BACKEND, SAXS_GPU_DEVICE, SAXS_WORKERS
    pol_env_cpu = resolve_compute_policy(
        capabilities=caps_blackwell,
        env={"SAXS_COMPUTE_BACKEND": "cpu", "SAXS_WORKERS": "6"},
    )
    assert pol_env_cpu.resolved_backend == "cpu"
    assert pol_env_cpu.workers == 6

    pol_substr = resolve_compute_policy(
        capabilities=caps_blackwell,
        env={"SAXS_COMPUTE_BACKEND": "gpu", "SAXS_GPU_DEVICE": "5060"},
    )
    assert pol_substr.resolved_backend == "opencl"
    assert pol_substr.selected_gpu is not None and "5060" in pol_substr.selected_gpu.name

    # When CuPy is available and passes smoke test on RTX 5060 Ti, CuPy outranks OpenCL.
    rtx5060_cupy = GpuDeviceInfo(
        backend="cupy",
        device_id="cuda:0",
        platform_index=None,
        device_index=0,
        platform_name="NVIDIA CUDA (CuPy)",
        name="NVIDIA GeForce RTX 5060 Ti",
        vendor="NVIDIA",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=True,
        compute_units=36,
        vram_mb=16384.0,
        fp64_supported=True,
        cuda_arch="sm_120",
        smoke_test_ok=True,
    )
    caps_cupy = ComputeCapabilities(
        cpu_physical_cores=16,
        cpu_logical_threads=32,
        cpu_brand="AMD Ryzen 9 9950X3D",
        ram_total_gb=64.0,
        cupy_available=True,
        torch_cuda_available=False,
        pyopencl_available=True,
        devices=tuple(rank_gpu_devices([gfx1036, rtx5060_opencl, rtx5060_cupy])),
        preferred_gpu=rtx5060_cupy,
    )
    pol_cupy = resolve_compute_policy(backend="auto", capabilities=caps_cupy, env={})
    assert pol_cupy.resolved_backend == "cupy"
    assert pol_cupy.selected_gpu is not None and pol_cupy.selected_gpu.cuda_arch == "sm_120"


def test_resolve_workers_and_blas_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_workers("auto", physical_cores=16) == 14
    assert resolve_workers("auto", n_tasks=4, physical_cores=16) == 4
    assert resolve_workers(3, physical_cores=16) == 3
    assert resolve_workers("5", physical_cores=16) == 5
    with pytest.raises(ValueError):
        resolve_workers(0)
    with pytest.raises(ValueError):
        resolve_workers("bogus")

    applied = pin_single_thread_blas()
    assert applied["OMP_NUM_THREADS"] == "1"
    assert applied["MKL_NUM_THREADS"] == "1"
    assert applied["OPENBLAS_NUM_THREADS"] == "1"
    assert applied["NUMEXPR_NUM_THREADS"] == "1"


def test_live_host_probe_never_picks_integrated_igpu() -> None:
    caps = detect_compute_capabilities()
    assert caps.cpu_physical_cores >= 1
    assert caps.cpu_logical_threads >= caps.cpu_physical_cores
    policy = resolve_compute_policy(backend="auto", capabilities=caps, env={})
    if policy.selected_gpu is not None:
        assert policy.selected_gpu.is_discrete is True
        assert policy.selected_gpu.is_integrated is False
        assert "gfx1036" not in policy.selected_gpu.name.lower()
    banner = format_hardware_banner()
    assert "Compute:" in banner
    assert "Batch workers:" in banner


# ---------------------------------------------------------------------------
# 2. Live GPU vs CPU numerical parity across all scientific kernels
# ---------------------------------------------------------------------------


def test_pr_sinc_kernel_and_compute_pr_gpu_vs_cpu_parity() -> None:
    q = np.linspace(0.008, 0.35, 320, dtype=np.float64)
    r = np.linspace(0.0, 140.0, 120, dtype=np.float64)
    dr = float(r[1] - r[0])

    k_cpu = gpu_sinc_kernel(q, r, dr=dr, backend="cpu")
    k_gpu = gpu_sinc_kernel(q, r, dr=dr, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(k_gpu, k_cpu, rtol=1e-12, atol=1e-13)

    x = np.linspace(0.1, 2.0, r.size, dtype=np.float64)
    mv_cpu = gpu_matvec(k_cpu, x, backend="cpu")
    mv_gpu = gpu_matvec(k_gpu, x, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(mv_gpu, mv_cpu, rtol=1e-12, atol=1e-12)

    ata_cpu, atb_cpu = gpu_normal_equations(k_cpu, mv_cpu, backend="cpu")
    ata_gpu, atb_gpu = gpu_normal_equations(k_gpu, mv_gpu, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(ata_gpu, ata_cpu, rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(atb_gpu, atb_cpu, rtol=1e-11, atol=1e-11)

    intensity = 100.0 * np.exp(-(24.0 ** 2) * (q ** 2) / 3.0)
    curve = CurveData.create(name="pr_gpu_parity", q=q, intensity=intensity)
    res_cpu = compute_pr(curve, (float(q.min()), float(q.max())), dmax=120.0, regularization=0.01, r_points=100, compute_backend="cpu")
    res_gpu = compute_pr(curve, (float(q.min()), float(q.max())), dmax=120.0, regularization=0.01, r_points=100, compute_backend="gpu", force_gpu=True)
    np.testing.assert_allclose(res_gpu.results["P(r)"], res_cpu.results["P(r)"], rtol=1e-10, atol=1e-10)
    np.testing.assert_allclose(res_gpu.results["fit_I"], res_cpu.results["fit_I"], rtol=1e-10, atol=1e-10)
    assert res_gpu.results["Rg_from_pr"] == pytest.approx(res_cpu.results["Rg_from_pr"], rel=1e-10)


def test_correlation_cosine_transform_gpu_vs_cpu_parity() -> None:
    q = np.linspace(0.02, 0.8, 512, dtype=np.float64)
    intensity = 0.5 + 15.0 * np.exp(-0.5 * ((q - 0.14) / 0.018) ** 2) + 4.0 * np.exp(-0.5 * ((q - 0.28) / 0.025) ** 2)
    r = np.linspace(0.0, 180.0, 200, dtype=np.float64)

    g_cpu, d_cpu = gpu_cosine_transform(q, intensity, r, backend="cpu")
    g_gpu, d_gpu = gpu_cosine_transform(q, intensity, r, backend="gpu", force_gpu=True)
    assert d_gpu == pytest.approx(d_cpu, rel=1e-13)
    np.testing.assert_allclose(g_gpu, g_cpu, rtol=1e-11, atol=1e-12)

    curve = CurveData.create(name="corr_gpu_parity", q=q, intensity=intensity)
    res_cpu = compute_correlation_function(curve, (float(q.min()), float(q.max())), {"r_max": 180.0, "r_points": 200, "compute_backend": "cpu"})
    res_gpu = compute_correlation_function(curve, (float(q.min()), float(q.max())), {"r_max": 180.0, "r_points": 200, "compute_backend": "gpu", "force_gpu": True})
    np.testing.assert_allclose(res_gpu.results["correlation"], res_cpu.results["correlation"], rtol=1e-11, atol=1e-12)
    assert res_gpu.results["first_peak_r"] == pytest.approx(res_cpu.results["first_peak_r"], rel=1e-12)


def test_batched_bootstrap_linear_gpu_vs_cpu_parity() -> None:
    rng = np.random.default_rng(42)
    x = np.linspace(0.0001, 0.02, 160, dtype=np.float64)
    y = 5.5 - 180.0 * x + rng.normal(0.0, 0.015, size=x.size)
    weights = 1.0 / (0.01 + 0.05 * x) ** 2
    idx_matrix = rng.integers(0, x.size, size=(500, x.size), dtype=np.int32)
    # Force one degenerate resample (all same index) to verify NaN parity!
    idx_matrix[0, :] = 3

    sl_c, ic_c, r2_c = gpu_bootstrap_linear_batch(x, y, idx_matrix, weights=weights, backend="cpu")
    sl_g, ic_g, r2_g = gpu_bootstrap_linear_batch(x, y, idx_matrix, weights=weights, backend="gpu", force_gpu=True)
    assert np.isnan(sl_c[0]) and np.isnan(sl_g[0])
    np.testing.assert_allclose(sl_g[1:], sl_c[1:], rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(ic_g[1:], ic_c[1:], rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(r2_g[1:], r2_c[1:], rtol=1e-11, atol=1e-11)

    # Full UncertaintySummary parity between GPU-batched bootstrap_linear_fit and serial callback bootstrap_fit
    def serial_guinier_cb(indices: np.ndarray) -> dict[str, float]:
        xs = x[indices]
        ys = y[indices]
        if np.var(xs) <= 1e-30:
            return {"converged": False}
        slope, intercept = np.polyfit(xs, ys, 1)
        return {"slope": float(slope), "intercept": float(intercept)}

    serial_summary = bootstrap_fit(serial_guinier_cb, included_indices=np.arange(x.size), sample_count=250, seed=99)
    gpu_summary = bootstrap_linear_fit(
        x,
        y,
        sample_count=250,
        seed=99,
        parameter_transform=lambda sl, ic, _r2: {"slope": sl, "intercept": ic},
        compute_backend="gpu",
        force_gpu=True,
    )
    assert gpu_summary.status == "completed"
    assert gpu_summary.success_count == serial_summary.success_count
    for param in ("slope", "intercept"):
        for q_key in ("p2_5", "p50", "p97_5"):
            assert gpu_summary.parameter_quantiles[param][q_key] == pytest.approx(
                serial_summary.parameter_quantiles[param][q_key], rel=1e-10, abs=1e-10
            )


def test_pairwise_distances_svd_and_model_grid_screening_gpu_vs_cpu_parity() -> None:
    rng = np.random.default_rng(77)
    X = rng.normal(size=(96, 48))
    Y = rng.normal(size=(32, 48))
    d_cpu = gpu_pairwise_distances(X, Y, backend="cpu")
    d_gpu = gpu_pairwise_distances(X, Y, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(d_gpu, d_cpu, rtol=1e-12, atol=1e-12)

    u_c, s_c, vt_c = gpu_svd_or_pca(X, n_components=6, backend="cpu")
    u_g, s_g, vt_g = gpu_svd_or_pca(X, n_components=6, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(s_g, s_c, rtol=1e-10, atol=1e-10)
    # Reconstruction matches independent of singular vector sign
    rec_c = (u_c * s_c) @ vt_c
    rec_g = (u_g * s_g) @ vt_g
    np.testing.assert_allclose(rec_g, rec_c, rtol=1e-9, atol=1e-9)

    q = np.linspace(0.02, 0.8, 256, dtype=np.float64)
    model_cases = {
        "teubner_strey": np.column_stack([rng.uniform(15.0, 60.0, 128), rng.uniform(5.0, 30.0, 128), rng.uniform(5.0, 40.0, 128), rng.uniform(0.0, 0.2, 128)]),
        "sphere": np.column_stack([rng.uniform(8.0, 40.0, 128), rng.uniform(1.0, 30.0, 128), rng.uniform(0.0, 0.5, 128)]),
        "gaussian_chain": np.column_stack([rng.uniform(8.0, 40.0, 128), rng.uniform(1.0, 20.0, 128), rng.uniform(0.0, 0.3, 128)]),
        "dab": np.column_stack([rng.uniform(5.0, 40.0, 128), rng.uniform(1.0, 20.0, 128), rng.uniform(0.0, 0.3, 128)]),
        "mass_fractal": np.column_stack([rng.uniform(1.2, 2.9, 128), rng.uniform(10.0, 80.0, 128), rng.uniform(0.001, 1.0, 128), rng.uniform(0.0, 0.2, 128)]),
        "surface_fractal": np.column_stack([rng.uniform(2.1, 2.9, 128), rng.uniform(0.001, 1.0, 128), rng.uniform(0.0, 0.2, 128)]),
        "core_shell_sphere": np.column_stack([rng.uniform(8.0, 25.0, 64), rng.uniform(2.0, 8.0, 64), rng.uniform(0.5, 2.0, 64), rng.uniform(0.1, 1.0, 64), rng.uniform(1.0, 20.0, 64), rng.uniform(0.0, 0.2, 64)]),
    }
    for model_name, cand_params in model_cases.items():
        obs = evaluate_model(model_name, q, cand_params[0].tolist())
        costs_cpu = gpu_screen_model_grid(model_name, q, obs, cand_params, backend="cpu")
        costs_gpu = gpu_screen_model_grid(model_name, q, obs, cand_params, backend="gpu", force_gpu=True)
        np.testing.assert_allclose(costs_gpu, costs_cpu, rtol=1e-9, atol=1e-9)
        assert int(np.argmin(costs_gpu)) == 0

    # End-to-end model_fitting & spinodal_analysis integration
    ts_curve = CurveData.create(
        name="ts_gpu",
        q=q,
        intensity=teubner_strey_model(q, 32.0, 16.0, scale=20.0, background=0.04),
        q_unit="nm^-1",
        intensity_unit="cm^-1",
    )
    ts_res = fit_teubner_strey_1d(ts_curve, (0.02, 0.8), compute_backend="gpu", force_gpu=True)
    assert ts_res.results["d_ts"] == pytest.approx(32.0, rel=0.05)
    assert ts_res.results["xi_ts"] == pytest.approx(16.0, rel=0.08)

    ranked = screen_model_initial_grid(
        ts_curve, (0.02, 0.8), "teubner_strey", model_cases["teubner_strey"], compute_backend="gpu", force_gpu=True
    )
    assert len(ranked) == 128
    assert ranked[0]["cost"] <= ranked[-1]["cost"]

    sphere_q = np.linspace(0.005, 0.25, 100)
    sphere_curve = CurveData.create(name="sp", q=sphere_q, intensity=evaluate_model("sphere", sphere_q, [22.0, 15.0, 0.1]))
    fit_res = fit_shape_model_complete(sphere_curve, (0.005, 0.25), "sphere", screen_seed_grid=True, seed_grid_size=64)
    assert fit_res.results["converged"] is True
    assert any(row["source"] == "gpu_grid_screened" for row in fit_res.results["attempts"])


def test_graceful_cpu_fallback_when_gpu_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_caps = ComputeCapabilities(
        cpu_physical_cores=8,
        cpu_logical_threads=16,
        cpu_brand="TestCPU",
        ram_total_gb=32.0,
        cupy_available=False,
        torch_cuda_available=False,
        pyopencl_available=False,
        devices=(),
        preferred_gpu=None,
    )
    monkeypatch.setattr(compute_mod, "detect_compute_capabilities", lambda force_refresh=False: empty_caps)

    pol = resolve_compute_policy(backend="gpu")
    assert pol.resolved_backend == "cpu"
    assert pol.selected_gpu is None
    assert pol.fallback_reason is not None

    q = np.linspace(0.01, 0.2, 64)
    r = np.linspace(0.0, 100.0, 40)
    k = gpu_sinc_kernel(q, r, dr=float(r[1] - r[0]), backend="gpu", force_gpu=True)
    assert k.shape == (64, 40)
    assert np.all(np.isfinite(k))


# ---------------------------------------------------------------------------
# 3. Parallel multi-core run_auto_batch & run_deep_analysis determinism
# ---------------------------------------------------------------------------


def _write_synthetic_series(root: Path, n_curves: int = 6, n_points: int = 120) -> None:
    q = np.geomspace(0.005, 0.25, n_points)
    for idx in range(n_curves):
        radius = 18.0 + 1.5 * idx
        intensity = evaluate_model("sphere", q, [radius, 12.0 + idx, 0.08])
        err = 0.02 * intensity + 1e-4
        pd.DataFrame({"q_A_inv": q, "intensity_cm_inv": intensity, "error": err}).to_csv(
            root / f"series_{idx + 1:03d}.csv",
            index=False,
        )


def test_parallel_auto_batch_exact_deterministic_parity_vs_workers_1(tmp_path: Path) -> None:
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    _write_synthetic_series(data_dir, n_curves=6, n_points=120)

    common_kwargs = dict(
        batch_id="parity-batch",
        effective_q_range=(0.005, 0.25),
        enable_shape_models=True,
        allowed_models=["sphere", "dab"],
        allow_per_frame_range_fallback=True,
        enable_exploratory_statistics=True,
    )
    cfg_seq = AutoBatchConfig(**common_kwargs, workers=1, compute_backend="cpu")
    cfg_par = AutoBatchConfig(**common_kwargs, workers=4, compute_backend="auto")

    # Execution scheduling fields must NOT change job cache fingerprint
    assert config_fingerprint(cfg_seq) == config_fingerprint(cfg_par)

    parent_tid = threading.get_ident()
    callback_threads: set[int] = set()
    progress_events = []

    def track_progress(event) -> None:
        callback_threads.add(threading.get_ident())
        progress_events.append(event)

    cache_dir = tmp_path / "cache"
    run_seq = run_auto_batch(data_dir, cfg_seq)
    run_par = run_auto_batch(data_dir, cfg_par, progress_callback=track_progress, cache_dir=cache_dir)

    assert run_seq.workers_used == 1
    assert run_par.workers_used == 4
    # Small 120-point batch without P(r)/correlation executes 0 GPU kernels -> MUST honestly report "cpu"!
    assert run_par.compute_backend == "cpu"
    assert run_par.gpu_device is None
    assert run_par.config_snapshot["compute_runtime"]["gpu_ops_executed"] == 0
    assert run_par.config_snapshot["compute_runtime"]["execution_mode"] == "process_pool"
    assert callback_threads == {parent_tid}
    assert progress_events[-1].completed_units == progress_events[-1].total_units

    # Exact deterministic ordering & value parity across every envelope and audit row
    assert run_par.status == run_seq.status
    assert len(run_par.analyses) == len(run_seq.analyses)
    assert len(run_par.range_audit) == len(run_seq.range_audit)
    assert [r["curve_name"] for r in run_par.range_audit] == [r["curve_name"] for r in run_seq.range_audit]
    assert [r["method_id"] for r in run_par.range_audit] == [r["method_id"] for r in run_seq.range_audit]

    for env_p, env_s in zip(run_par.analyses, run_seq.analyses):
        assert env_p.curve_name == env_s.curve_name
        assert env_p.analysis_type == env_s.analysis_type
        assert env_p.status == env_s.status
        assert env_p.q_range == env_s.q_range
        assert [p.name for p in env_p.parameters] == [p.name for p in env_s.parameters]
        for pp, ps in zip(env_p.parameters, env_s.parameters):
            if isinstance(ps.value, float) and isinstance(pp.value, float):
                assert pp.value == pytest.approx(ps.value, rel=1e-9, abs=1e-10)
            else:
                assert pp.value == ps.value

    assert run_par.main_model == run_seq.main_model

    # Checkpoint round-trip preserves compute metadata
    save_run_checkpoint(cache_dir, run_par)
    restored = load_run_checkpoint(cache_dir)
    assert restored.compute_backend == run_par.compute_backend
    assert restored.gpu_device == run_par.gpu_device
    assert restored.workers_used == run_par.workers_used

    # Cache hit on second run with different workers count (workers=1 reuses workers=4 cache!)
    run_cached = run_auto_batch(data_dir, cfg_seq, cache_dir=cache_dir)
    assert any("Restored" in w and "cache" in w for w in run_cached.warnings)


def test_parallel_auto_batch_custom_non_picklable_runner_falls_back_to_threads(tmp_path: Path) -> None:
    data_dir = tmp_path / "custom"
    data_dir.mkdir()
    _write_synthetic_series(data_dir, n_curves=4, n_points=40)

    def custom_local_runner(curve: CurveData, method_id: str, q_range, config: AutoBatchConfig):
        if curve.name.endswith("002") and method_id == "guinier":
            raise RuntimeError("isolated thread-pool failure")
        return [
            AnalysisEnvelope(
                curve_id=curve.curve_id,
                curve_name=curve.name,
                analysis_id=f"{curve.curve_id}:{method_id}",
                analysis_type=method_id,
                status=AnalysisStatus.SUCCESS,
                q_range=q_range,
            )
        ]

    cfg = AutoBatchConfig(batch_id="custom-par", effective_q_range=(0.005, 0.25), workers=3, enable_shape_models=False)
    run = run_auto_batch(data_dir, cfg, analysis_runner=custom_local_runner)
    assert run.status == "partial_success"
    assert run.config_snapshot["compute_runtime"]["execution_mode"] == "thread_pool"
    assert run.workers_used == 3
    failures = [e for e in run.analyses if e.status is AnalysisStatus.FIT_FAILED]
    assert len(failures) == 1
    assert failures[0].invalid_reason == "isolated thread-pool failure"
    # Curve ordering must remain deterministic 001..004
    seen_names = []
    for e in run.analyses:
        if not seen_names or seen_names[-1] != e.curve_name:
            seen_names.append(e.curve_name)
    assert seen_names == ["series_001", "series_002", "series_003", "series_004"]


def test_deep_analysis_parallel_matches_sequential_order_and_values() -> None:
    q = np.geomspace(0.01, 0.3, 120)
    intensity = evaluate_model("sphere", q, [20.0, 15.0, 0.1])
    curve = CurveData.create(name="deep_curve", q=q, intensity=intensity)
    seq = run_deep_analysis(curve, DeepAnalysisOptions(sample_type="particle", shape_model="sphere", workers=1, compute_backend="cpu"))
    par = run_deep_analysis(curve, DeepAnalysisOptions(sample_type="particle", shape_model="sphere", workers="auto", compute_backend="auto"))
    assert [r.analysis_type for r in par] == [r.analysis_type for r in seq]
    assert len(par) == len(seq)


# ---------------------------------------------------------------------------
# 4. CLI hardware, benchmark, and run --compute/--workers + live benchmark
# ---------------------------------------------------------------------------


def test_cli_hardware_and_benchmark_need_no_qt() -> None:
    hw_cmd = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, app.cli; code = app.cli.main(['hardware']); assert not any(n.startswith('PySide6') for n in sys.modules); raise SystemExit(code)",
        ],
        capture_output=True,
        text=True,
    )
    assert hw_cmd.returncode == 0, hw_cmd.stderr
    hw_payload = json.loads(hw_cmd.stdout)
    assert hw_payload["schema_version"] == 1
    assert hw_payload["capabilities"]["cpu_physical_cores"] >= 1
    assert hw_payload["policy"]["resolved_backend"] in {"cupy", "torch", "opencl", "cpu"}

    bench_cmd = subprocess.run(
        [sys.executable, "-m", "app.cli", "benchmark", "--scale", "quick"],
        capture_output=True,
        text=True,
    )
    assert bench_cmd.returncode == 0, bench_cmd.stderr
    bench_payload = json.loads(bench_cmd.stdout)
    assert len(bench_payload["benchmarks"]) == 5
    for row in bench_payload["benchmarks"]:
        assert row["cpu_ms"] > 0.0
        assert row["max_abs_diff"] < 1e-8
        if _has_live_gpu():
            assert row["gpu_ms"] is not None and row["gpu_ms"] > 0.0
            assert row["gpu_backend"] in {"cupy", "torch", "opencl"}


def test_live_benchmark_function_direct() -> None:
    report = run_compute_benchmark(scale="quick")
    assert report["schema_version"] == 1
    assert len(report["benchmarks"]) == 5
    for row in report["benchmarks"]:
        assert row["max_abs_diff"] < 1e-8


# ---------------------------------------------------------------------------
# 5. Round-2 Honesty, Runtime Fallback, Dynamic Sizing & 2D Reduce Kernels
# ---------------------------------------------------------------------------


def test_honest_auto_batch_small_and_cpu_only_never_claims_gpu(tmp_path: Path) -> None:
    """Small-curve or CPU-only batches must NEVER falsely stamp compute_backend='opencl'."""
    data_dir = tmp_path / "small_inputs"
    data_dir.mkdir()
    _write_synthetic_series(data_dir, n_curves=4, n_points=80)

    # (a) CPU-only workload (Guinier/Porod/etc., no P(r) or K(r)): 0 GPU ops -> 'cpu'
    cfg_cpu_workload = AutoBatchConfig(
        batch_id="honest-cpu-only",
        effective_q_range=(0.005, 0.25),
        enable_shape_models=False,
        enable_pr=False,
        enable_correlation=False,
        workers=2,
        compute_backend="auto",
    )
    run_cpu_workload = run_auto_batch(data_dir, cfg_cpu_workload)
    rt_cpu = run_cpu_workload.config_snapshot["compute_runtime"]
    assert run_cpu_workload.compute_backend == "cpu"
    assert run_cpu_workload.gpu_device is None
    assert rt_cpu["actual_backend"] == "cpu"
    assert rt_cpu["gpu_ops_executed"] == 0
    assert rt_cpu["fallback_reason"] == "cpu_only_workload"
    if _has_live_gpu():
        assert rt_cpu["policy_backend"] in {"opencl", "cupy", "torch"}

    # (b) P(r) enabled on small curves (80 x 40 = 3,200 < GPU_SINC_MIN_ELEMENTS):
    #     must honestly report 'cpu' + 'below_gpu_threshold' in both sequential and parallel modes!
    for w in (1, 2):
        cfg_small_pr = AutoBatchConfig(
            batch_id=f"honest-small-pr-w{w}",
            effective_q_range=(0.005, 0.25),
            enable_shape_models=False,
            enable_pr=True,
            pr_dmax=100.0,
            pr_r_points=40,
            workers=w,
            compute_backend="auto",
        )
        run_small = run_auto_batch(data_dir, cfg_small_pr)
        rt_small = run_small.config_snapshot["compute_runtime"]
        assert run_small.compute_backend == "cpu"
        assert run_small.gpu_device is None
        assert rt_small["gpu_ops_executed"] == 0
        assert rt_small["cpu_ops_executed"] > 0
        assert rt_small["below_threshold_ops"] > 0
        assert "below_gpu_threshold" in str(rt_small["fallback_reason"])


def test_honest_auto_batch_large_curve_reports_actual_gpu(tmp_path: Path) -> None:
    """Large-curve batches crossing GPU thresholds honestly report the live GPU backend."""
    data_dir = tmp_path / "large_inputs"
    data_dir.mkdir()
    # 2,500 q-points: P(r) sinc = 2500 x 80 = 200,000 (>= 131,072);
    #                 K(r) cosine = 2500 x 200 = 500,000 (>= 320,000).
    _write_synthetic_series(data_dir, n_curves=2, n_points=2500)

    cfg_pr = AutoBatchConfig(
        batch_id="honest-large-pr",
        sample_type="unknown",
        effective_q_range=(0.005, 0.25),
        enable_shape_models=False,
        enable_pr=True,
        pr_dmax=100.0,
        pr_r_points=80,
        workers=2,
        compute_backend="auto",
    )
    run_pr = run_auto_batch(data_dir, cfg_pr)
    rt_pr = run_pr.config_snapshot["compute_runtime"]

    cfg_corr = AutoBatchConfig(
        batch_id="honest-large-corr",
        sample_type="two_phase",
        effective_q_range=(0.005, 0.25),
        enable_shape_models=False,
        enable_correlation=True,
        workers=2,
        compute_backend="auto",
    )
    run_corr = run_auto_batch(data_dir, cfg_corr)
    rt_corr = run_corr.config_snapshot["compute_runtime"]

    if _has_live_gpu():
        assert run_pr.compute_backend in {"opencl", "cupy", "torch"}
        assert run_pr.gpu_device is not None
        assert rt_pr["gpu_ops_executed"] == 2
        assert rt_pr["gpu_ops_by_kernel"].get("sinc_kernel", 0) == 2
        assert rt_pr["actual_gpu_device"] == run_pr.gpu_device
        assert rt_pr["heterogeneous_gpu_offload"] is True

        assert run_corr.compute_backend in {"opencl", "cupy", "torch"}
        assert run_corr.gpu_device is not None
        assert rt_corr["gpu_ops_executed"] == 2
        assert rt_corr["gpu_ops_by_kernel"].get("cosine_transform", 0) == 2
    else:
        assert run_pr.compute_backend == "cpu"
        assert rt_pr["gpu_ops_executed"] == 0
        assert run_corr.compute_backend == "cpu"
        assert rt_corr["gpu_ops_executed"] == 0


def test_simulated_runtime_opencl_failure_falls_back_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime OpenCL failure falls back cleanly to CPU and honestly records error reason."""
    fake_gpu = GpuDeviceInfo(
        backend="opencl",
        device_id="0:0",
        platform_index=0,
        device_index=0,
        platform_name="NVIDIA CUDA",
        name="Mock Discrete GPU",
        vendor="NVIDIA Corporation",
        device_type="gpu",
        is_discrete=True,
        is_integrated=False,
        is_nvidia=True,
        compute_units=16,
        vram_mb=8192.0,
        fp64_supported=True,
        smoke_test_ok=True,
    )
    fake_caps = ComputeCapabilities(
        cpu_physical_cores=8,
        cpu_logical_threads=16,
        cpu_brand="TestCPU",
        ram_total_gb=32.0,
        cupy_available=False,
        torch_cuda_available=False,
        pyopencl_available=True,
        devices=(fake_gpu,),
        preferred_gpu=fake_gpu,
    )
    monkeypatch.setattr(compute_mod, "detect_compute_capabilities", lambda force_refresh=False: fake_caps)

    def _boom_opencl(_p: int, _d: int):
        raise RuntimeError("simulated OpenCL CL_OUT_OF_RESOURCES")

    monkeypatch.setattr(compute_mod, "_get_opencl_runtime", _boom_opencl)

    # 1. Direct kernel tracker records CPU fallback + runtime error
    q_big = np.linspace(0.005, 0.25, 2000, dtype=np.float64)
    r_big = np.linspace(0.0, 120.0, 80, dtype=np.float64)
    with track_compute_execution() as direct_stats:
        k_out = gpu_sinc_kernel(q_big, r_big, dr=float(r_big[1] - r_big[0]), backend="opencl", force_gpu=True)
    assert k_out.shape == (2000, 80)
    assert np.all(np.isfinite(k_out))
    assert direct_stats.gpu_ops_executed == 0
    assert direct_stats.cpu_ops_executed == 1
    assert direct_stats.runtime_fallback_ops == 1
    assert any("CL_OUT_OF_RESOURCES" in err for err in direct_stats.runtime_errors)

    # 2. run_auto_batch (both sequential & hybrid parallel) honestly reports cpu + fallback_reason
    data_dir = tmp_path / "fail_inputs"
    data_dir.mkdir()
    _write_synthetic_series(data_dir, n_curves=2, n_points=2000)

    for w in (1, 2):
        cfg = AutoBatchConfig(
            batch_id=f"ocl-fail-w{w}",
            effective_q_range=(0.005, 0.25),
            enable_shape_models=False,
            enable_pr=True,
            pr_dmax=100.0,
            pr_r_points=80,
            workers=w,
            compute_backend="opencl",
        )
        run = run_auto_batch(data_dir, cfg)
        rt = run.config_snapshot["compute_runtime"]
        assert run.compute_backend == "cpu"
        assert run.gpu_device is None
        assert rt["policy_backend"] == "opencl"
        assert rt["gpu_ops_executed"] == 0
        assert rt["runtime_fallback_ops"] >= 2
        assert "CL_OUT_OF_RESOURCES" in str(rt["fallback_reason"])

    # 3. run_deep_analysis_with_runtime honestly reports cpu + fallback_reason
    curve = CurveData.create(
        name="deep_fail",
        q=q_big,
        intensity=evaluate_model("sphere", q_big, [20.0, 15.0, 0.1]),
    )
    deep_res, deep_rt = run_deep_analysis_with_runtime(
        curve,
        DeepAnalysisOptions(
            sample_type="particle",
            shape_model="none",
            dmax=100.0,
            workers=2,
            compute_backend="opencl",
        ),
    )
    assert len(deep_res) >= 1
    assert deep_rt["actual_backend"] == "cpu"
    assert deep_rt["gpu_device"] is None
    assert deep_rt["gpu_ops_executed"] == 0
    assert "CL_OUT_OF_RESOURCES" in str(deep_rt["fallback_reason"])


def test_deep_analysis_honest_runtime_small_vs_large() -> None:
    q_small = np.geomspace(0.01, 0.3, 120)
    c_small = CurveData.create(name="deep_small", q=q_small, intensity=evaluate_model("sphere", q_small, [20.0, 15.0, 0.1]))
    _, rt_small = run_deep_analysis_with_runtime(
        c_small,
        DeepAnalysisOptions(sample_type="particle", shape_model="none", dmax=100.0, workers="auto", compute_backend="auto"),
    )
    assert rt_small["actual_backend"] == "cpu"
    assert rt_small["gpu_device"] is None
    assert rt_small["gpu_ops_executed"] == 0
    assert "below_gpu_threshold" in str(rt_small["fallback_reason"])

    q_large = np.geomspace(0.005, 0.3, 2500)
    c_large = CurveData.create(name="deep_large", q=q_large, intensity=evaluate_model("sphere", q_large, [20.0, 15.0, 0.1]))
    res_large, rt_large = run_deep_analysis_with_runtime(
        c_large,
        DeepAnalysisOptions(sample_type="particle", shape_model="none", dmax=100.0, workers="auto", compute_backend="auto"),
    )
    assert res_large[0].parameters["compute_runtime"]["actual_backend"] == rt_large["actual_backend"]
    if _has_live_gpu():
        assert rt_large["actual_backend"] in {"opencl", "cupy", "torch"}
        assert rt_large["gpu_ops_executed"] >= 1
        assert rt_large["actual_gpu_device"] is not None
    else:
        assert rt_large["actual_backend"] == "cpu"


def test_dynamic_hardware_sizing_zero_cpu_gpu_probe_and_reduce_kernel_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Dynamic VRAM & worker sizing (no hardcoded 8GB/16GB GPU assumptions)
    dev_4g = GpuDeviceInfo("opencl", "0:0", 0, 0, "OpenCL", "GPU-4G", "NVIDIA", "gpu", True, False, True, 8, 4096.0, True)
    dev_8g = GpuDeviceInfo("opencl", "0:0", 0, 0, "OpenCL", "GPU-8G", "NVIDIA", "gpu", True, False, True, 15, 8192.0, True)
    dev_16g = GpuDeviceInfo("opencl", "0:0", 0, 0, "OpenCL", "GPU-16G", "NVIDIA", "gpu", True, False, True, 36, 16384.0, True)
    assert resolve_gpu_vram_budget_bytes(dev_4g) < resolve_gpu_vram_budget_bytes(dev_8g) <= resolve_gpu_vram_budget_bytes(dev_16g)
    assert 1 <= resolve_gpu_worker_limit(dev_4g, 14, shared_context=False) <= resolve_gpu_worker_limit(dev_16g, 14, shared_context=False)
    assert resolve_workers("auto", physical_cores=16, ram_total_gb=6.0) == 4
    assert resolve_workers("auto", physical_cores=16, ram_total_gb=64.0) == 14
    assert resolve_process_pool_workers(14, is_auto=True, avail_phys_gb=9.0, avail_commit_gb=9.0) <= 7
    assert resolve_process_pool_workers(14, is_auto=True, avail_phys_gb=50.0, avail_commit_gb=50.0) == 14
    # Explicit worker integer is preserved
    assert resolve_process_pool_workers(4, is_auto=False, avail_phys_gb=9.0, avail_commit_gb=9.0) == 4

    # 2. 2D cooperative OpenCL reduction kernels match CPU to FP64 machine precision
    rng = np.random.default_rng(2026)
    q = np.linspace(0.002, 0.9, 2500, dtype=np.float64)
    inten = 10.0 * np.exp(-0.5 * ((q - 0.14) / 0.025) ** 2) + 0.1 * (q ** -2.0)
    r = np.linspace(0.0, 200.0, 200, dtype=np.float64)
    g_cpu, _ = gpu_cosine_transform(q, inten, r, backend="cpu")
    g_gpu, _ = gpu_cosine_transform(q, inten, r, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(g_gpu, g_cpu, rtol=1e-11, atol=1e-12)

    cand_ts = np.column_stack([rng.uniform(15.0, 60.0, 48), rng.uniform(5.0, 30.0, 48), rng.uniform(5.0, 40.0, 48), rng.uniform(0.0, 0.2, 48)])
    c_cpu = gpu_screen_model_grid("teubner_strey", q, inten, cand_ts, log_residual=True, backend="cpu")
    c_gpu = gpu_screen_model_grid("teubner_strey", q, inten, cand_ts, log_residual=True, backend="gpu", force_gpu=True)
    np.testing.assert_allclose(c_gpu, c_cpu, rtol=1e-10, atol=1e-10)

    # 3. CPU backend and below-threshold calls must NEVER invoke detect_compute_capabilities()
    def _must_not_probe(force_refresh: bool = False):
        raise AssertionError("GPU capability probe must not run on CPU or below-threshold calls")

    monkeypatch.setattr(compute_mod, "detect_compute_capabilities", _must_not_probe)
    pol_cpu = resolve_compute_policy(backend="cpu")
    assert pol_cpu.resolved_backend == "cpu"
    q_tiny = np.linspace(0.01, 0.2, 50)
    r_tiny = np.linspace(0.0, 50.0, 20)
    with track_compute_execution() as tiny_stats:
        _ = gpu_sinc_kernel(q_tiny, r_tiny, dr=1.0, backend="auto")
    assert tiny_stats.gpu_ops_executed == 0
    assert tiny_stats.below_threshold_ops == 1

    # 4. Nested track_compute_execution merges cleanly without double counting
    with track_compute_execution() as outer:
        with track_compute_execution() as inner:
            _ = gpu_sinc_kernel(q_tiny, r_tiny, dr=1.0, backend="cpu")
        assert inner.cpu_ops_executed == 1
    assert outer.cpu_ops_executed == 1
    assert outer.gpu_ops_executed == 0
