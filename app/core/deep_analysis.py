from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from app.core.compute import (
    ComputeExecutionStats,
    resolve_compute_policy,
    resolve_workers,
    track_compute_execution,
)
from app.core.correlation import compute_correlation_function
from app.core.data_model import AnalysisResult, CurveData
from app.core.deep_scan import run_deep_scan
from app.core.fractal_analysis import fractal_analysis
from app.core.invariant_analysis import invariant_with_extrapolation
from app.core.lamellar_analysis import lamellar_analysis
from app.core.model_free import information_budget
from app.core.model_fitting import fit_shape_model
from app.core.porod_analysis import porod_deep_analysis
from app.core.pr_analysis import compute_pr
from app.core.shape_models import MODEL_SPECS


SAMPLE_TYPES = ["unknown", "particle", "polymer", "two_phase", "lamellar", "fractal"]
SHAPE_MODELS = ["none", *MODEL_SPECS.keys()]


@dataclass
class DeepAnalysisOptions:
    sample_type: str = "unknown"
    shape_model: str = "none"
    q_range: tuple[float, float] | None = None
    dmax: float | None = None
    regularization: float = 1e-2
    contrast: float | None = None
    volume_fraction: float | None = None
    absolute_intensity: bool = False
    fit_background: bool = True
    low_q_method: str = "disabled"
    high_q_method: str = "disabled"
    run_pr: bool = True
    run_correlation: bool = True
    run_lamellar: bool = True
    run_fractal: bool = True
    run_porod: bool = True
    run_invariant: bool = True
    run_information_budget: bool = True
    max_candidates: int = 8
    workers: int | str = "auto"
    compute_backend: str = "auto"
    gpu_device: str = "auto"


def default_dmax(curve: CurveData, q_range: tuple[float, float]) -> float:
    q_min = max(float(q_range[0]), 1e-12)
    q_max = max(float(q_range[1]), q_min)
    return float(max(2.0 * np.pi / q_min, 4.0 * np.pi / q_max))


def _run_tracked_task(task: Callable[[], AnalysisResult]) -> tuple[AnalysisResult, dict[str, Any]]:
    with track_compute_execution() as stats:
        result = task()
    return result, stats.to_dict()


def run_deep_analysis_with_runtime(
    curve: CurveData,
    options: DeepAnalysisOptions | dict | None = None,
) -> tuple[list[AnalysisResult], dict[str, Any]]:
    """Run deep analysis tasks and return ``(results, honest_compute_runtime)``."""
    if options is None:
        opts = DeepAnalysisOptions()
    elif isinstance(options, dict):
        opts = DeepAnalysisOptions(**options)
    else:
        opts = options
    if opts.sample_type not in SAMPLE_TYPES:
        raise ValueError(f"Unsupported sample_type: {opts.sample_type}")
    if opts.shape_model not in SHAPE_MODELS:
        raise ValueError(f"Unsupported shape_model: {opts.shape_model}")

    q_range = opts.q_range
    if q_range is None:
        from app.core.array_utils import finite_q_bounds

        bounds = finite_q_bounds(curve)
        if bounds is None:
            raise ValueError("Curve contains no finite q values for deep analysis.")
        q_range = bounds

    tasks: list[Callable[[], AnalysisResult]] = [
        lambda qr=q_range: run_deep_scan(curve, qr, max_candidates=opts.max_candidates)
    ]
    if opts.run_fractal and opts.sample_type in {"unknown", "fractal", "two_phase", "particle", "polymer"}:
        tasks.append(lambda qr=q_range: fractal_analysis(curve, qr))
    if opts.run_invariant:
        tasks.append(
            lambda qr=q_range: invariant_with_extrapolation(
                curve,
                qr,
                low_q_method=opts.low_q_method,
                high_q_method=opts.high_q_method,
                contrast=opts.contrast,
                absolute_intensity=opts.absolute_intensity,
            )
        )
    if opts.run_information_budget:
        tasks.append(lambda qr=q_range: information_budget(curve, qr))
    if opts.run_porod:
        tasks.append(
            lambda qr=q_range: porod_deep_analysis(
                curve,
                qr,
                contrast=opts.contrast,
                volume_fraction=opts.volume_fraction,
                absolute_intensity=opts.absolute_intensity,
            )
        )
    if opts.run_pr and opts.sample_type in {"unknown", "particle", "polymer"}:
        dmax = opts.dmax if opts.dmax is not None else default_dmax(curve, q_range)
        tasks.append(
            lambda qr=q_range, dm=dmax: compute_pr(
                curve,
                qr,
                dmax=dm,
                regularization=opts.regularization,
                compute_backend=opts.compute_backend,
                gpu_device=opts.gpu_device,
            )
        )
    if opts.run_lamellar and (opts.sample_type == "lamellar" or opts.shape_model == "lamellar_peak_stack"):
        tasks.append(lambda qr=q_range: lamellar_analysis(curve, qr))
    if opts.run_correlation and opts.sample_type in {"two_phase", "lamellar"}:
        rmax = opts.dmax or default_dmax(curve, q_range)
        tasks.append(
            lambda qr=q_range, rm=rmax: compute_correlation_function(
                curve,
                qr,
                {"r_max": rm, "compute_backend": opts.compute_backend, "gpu_device": opts.gpu_device},
            )
        )
    if opts.shape_model != "none":
        tasks.append(
            lambda qr=q_range: fit_shape_model(curve, qr, opts.shape_model, fit_background=opts.fit_background)
        )

    policy = resolve_compute_policy(
        backend=opts.compute_backend,
        gpu_device=opts.gpu_device,
        workers=opts.workers,
        n_tasks=max(1, len(tasks)),
    )
    eff_workers = resolve_workers(opts.workers, n_tasks=len(tasks))
    run_stats = ComputeExecutionStats()
    if eff_workers <= 1 or len(tasks) <= 1:
        execution_mode = "sequential"
        workers_used = 1
        results: list[AnalysisResult] = []
        for task in tasks:
            res, task_stats = _run_tracked_task(task)
            run_stats.merge(task_stats)
            results.append(res)
    else:
        execution_mode = "thread_pool"
        workers_used = eff_workers
        with ThreadPoolExecutor(max_workers=eff_workers) as executor:
            futures = [executor.submit(_run_tracked_task, task) for task in tasks]
            results = []
            for future in futures:
                res, task_stats = future.result()
                run_stats.merge(task_stats)
                results.append(res)

    runtime_summary = run_stats.resolve_runtime_summary(
        policy,
        execution_mode=execution_mode,
        workers_used=workers_used,
    )
    for res in results:
        res.parameters["compute_runtime"] = dict(runtime_summary)
    return results, runtime_summary


def run_deep_analysis(curve: CurveData, options: DeepAnalysisOptions | dict | None = None) -> list[AnalysisResult]:
    results, _runtime = run_deep_analysis_with_runtime(curve, options)
    return results
