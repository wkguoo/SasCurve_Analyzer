"""Read-only batch consensus selection for automatically detected q regions."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from math import exp, isfinite, log
from statistics import median
from typing import Any, Mapping

from app.core.auto_batch_schema import AutoBatchConfig
from app.core.batch_cache import curve_content_fingerprint
from app.core.auto_regions import detect_auto_regions
from app.core.compute import _worker_process_initializer, resolve_process_pool_workers, resolve_workers
from app.core.data_model import AnalysisResult, CurveData


_DEFAULT_DETECT_AUTO_REGIONS = detect_auto_regions


def _detect_regions_worker(args: tuple[CurveData, tuple[float, float]]) -> AnalysisResult:
    curve, q_range = args
    return _DEFAULT_DETECT_AUTO_REGIONS(curve, q_range=q_range)


LOG_Q_CENTER_CLUSTER_THRESHOLD = 0.35

DetectionResults = dict[tuple[int, str, str, str, tuple[float, float]], AnalysisResult | None]

_AUTO_REGION_TYPE_TO_CONSENSUS_TYPE = {
    "guinier_candidate": "guinier",
    "power_law_candidate": "power_law",
    "porod_candidate": "porod",
    "peak_candidate": "peak",
}


@dataclass(frozen=True)
class ConsensusRegion:
    """One batch-level q range supported by a group of individual curves.

    ``q_range`` is the strict common interval for every supporting candidate and
    is therefore safe to pass to later shared-range fits. ``log_median_q_range``
    is retained only as an audit statistic for the cluster's typical endpoints.
    """

    region_type: str
    q_range: tuple[float, float]
    coverage: float
    median_score: float
    supporting_curve_ids: tuple[str, ...]
    median_n_points: float = 0.0
    candidate_n_points_min: float = 0.0
    candidate_n_points_max: float = 0.0
    log_median_q_range: tuple[float, float] | None = None


@dataclass(frozen=True)
class _ReadyCandidate:
    curve_id: str
    q_start: float
    q_end: float
    score: float
    n_points: float

    @property
    def log_q_center(self) -> float:
        return (log(self.q_start) + log(self.q_end)) / 2.0


def _ready_candidate(row: Mapping[str, Any]) -> _ReadyCandidate | None:
    """Return a validated, fit-ready row without changing the source candidate."""

    if row.get("fit_ready") is not True:
        return None
    raw_curve_id = row.get("curve_id")
    if not isinstance(raw_curve_id, str):
        return None
    curve_id = raw_curve_id.strip()
    if not curve_id:
        return None
    try:
        q_start = float(row["q_start"])
        q_end = float(row["q_end"])
        score = float(row["score"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        n_points = float(row.get("n_points", 0.0))
    except (TypeError, ValueError):
        n_points = 0.0
    if not isfinite(n_points) or n_points < 0.0:
        n_points = 0.0
    if not all(isfinite(value) for value in (q_start, q_end, score)):
        return None
    if q_start <= 0.0 or q_end <= q_start:
        return None
    return _ReadyCandidate(curve_id=curve_id, q_start=q_start, q_end=q_end, score=score, n_points=n_points)


def _best_candidate_per_curve(rows: list[_ReadyCandidate]) -> list[_ReadyCandidate]:
    """Keep one deterministic, highest-scoring candidate for every curve ID."""

    selected: dict[str, _ReadyCandidate] = {}
    for row in sorted(rows, key=lambda item: (-item.score, -item.n_points, item.q_start, item.q_end, item.curve_id)):
        selected.setdefault(row.curve_id, row)
    return [selected[curve_id] for curve_id in sorted(selected)]


def _region_from_cluster(
    region_type: str,
    rows: list[_ReadyCandidate],
    *,
    curve_count: int,
    min_coverage: float,
) -> ConsensusRegion | None:
    if curve_count <= 0:
        return None
    unique_rows = _best_candidate_per_curve(rows)
    if not unique_rows or len(unique_rows) > curve_count:
        return None
    coverage = len(unique_rows) / curve_count
    if coverage < min_coverage:
        return None
    q_start = max(row.q_start for row in unique_rows)
    q_end = min(row.q_end for row in unique_rows)
    if q_start >= q_end:
        return None
    log_median_q_range = (
        exp(median([log(row.q_start) for row in unique_rows])),
        exp(median([log(row.q_end) for row in unique_rows])),
    )
    return ConsensusRegion(
        region_type=region_type,
        q_range=(q_start, q_end),
        coverage=coverage,
        median_score=float(median([row.score for row in unique_rows])),
        supporting_curve_ids=tuple(row.curve_id for row in unique_rows),
        median_n_points=float(median([row.n_points for row in unique_rows])),
        candidate_n_points_min=float(min(row.n_points for row in unique_rows)),
        candidate_n_points_max=float(max(row.n_points for row in unique_rows)),
        log_median_q_range=log_median_q_range,
    )


def candidate_consensus(
    region_type: str,
    candidates: list[dict[str, Any]],
    *,
    curve_count: int,
    min_coverage: float,
) -> ConsensusRegion | None:
    """Select the most broadly supported log-q candidate cluster.

    The selection is coverage-first, then median score. Ties use a stable q-range
    and curve-ID ordering so an input-list reorder does not change the result.
    """

    if not 0.0 < min_coverage <= 1.0:
        return None
    ready = [_ready_candidate(row) for row in candidates if isinstance(row, Mapping)]
    ready_rows = [row for row in ready if row is not None]
    if not ready_rows:
        return None

    regions: list[ConsensusRegion] = []
    for anchor in ready_rows:
        cluster = [
            row
            for row in ready_rows
            if abs(row.log_q_center - anchor.log_q_center) <= LOG_Q_CENTER_CLUSTER_THRESHOLD + 1e-12
        ]
        region = _region_from_cluster(
            region_type,
            cluster,
            curve_count=curve_count,
            min_coverage=min_coverage,
        )
        if region is not None:
            regions.append(region)
    if not regions:
        return None

    return min(
        regions,
        key=lambda item: (
            -item.coverage,
            -item.median_score,
            -item.median_n_points,
            item.q_range[0],
            item.q_range[1],
            item.supporting_curve_ids,
        ),
    )


def resolve_consensus_regions(
    curves: list[CurveData], config: AutoBatchConfig, *,
    detections: DetectionResults | None = None,
    executor: Any | None = None,
) -> dict[str, ConsensusRegion]:
    """Resolve supported batch q ranges from existing per-curve candidates.

    ``detect_auto_regions`` is called only to read temporary candidate data; this
    function does not alter curves, their metadata, or their source files.
    """

    grouped: dict[str, list[dict[str, Any]]] = {
        consensus_type: [] for consensus_type in _AUTO_REGION_TYPE_TO_CONSENSUS_TYPE.values()
    }
    curve_ids = {str(curve.curve_id) for curve in curves}
    raw_workers = getattr(config, "workers", "auto")
    effective_workers = resolve_workers(raw_workers, n_tasks=max(1, len(curves)))
    is_auto_workers = isinstance(raw_workers, str) and raw_workers.strip().lower() == "auto"
    pool_workers = resolve_process_pool_workers(
        effective_workers,
        is_auto=is_auto_workers,
        n_tasks=max(1, len(curves)),
    )
    total_points = sum(int(len(curve.q)) for curve in curves)
    can_parallel_process = (
        detect_auto_regions is _DEFAULT_DETECT_AUTO_REGIONS
        and pool_workers > 1
        and len(curves) >= 4
        and total_points >= 256
    )

    detection_results: list[AnalysisResult] = []
    if can_parallel_process:
        work_items = [(curve, config.effective_q_range) for curve in curves]
        if executor is not None:
            try:
                detection_results = list(executor.map(_detect_regions_worker, work_items))
            except Exception:
                detection_results = []
        else:
            try:
                with ProcessPoolExecutor(
                    max_workers=pool_workers,
                    initializer=_worker_process_initializer,
                    initargs=("cpu", getattr(config, "gpu_device", "auto")),
                ) as own_executor:
                    detection_results = list(own_executor.map(_detect_regions_worker, work_items))
            except Exception:
                detection_results = []

    for index, curve in enumerate(curves):
        key = None
        try:
            if detections is not None:
                key = (id(curve), curve.curve_id, curve.name, curve_content_fingerprint(curve), tuple(config.effective_q_range))
            if detection_results:
                detection = detection_results[index]
            else:
                detection = detect_auto_regions(curve, q_range=config.effective_q_range)
        except Exception:
            if detections is not None and key is not None:
                detections[key] = None
            raise
        if detections is not None and key is not None:
            detections[key] = detection
        candidates = detection.results.get("candidates", [])
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            if candidate.get("curve_id") != curve.curve_id:
                continue
            consensus_type = _AUTO_REGION_TYPE_TO_CONSENSUS_TYPE.get(str(candidate.get("region_type", "")))
            if consensus_type is not None:
                grouped[consensus_type].append(candidate)

    output: dict[str, ConsensusRegion] = {}
    for consensus_type, rows in grouped.items():
        region = candidate_consensus(
            consensus_type,
            rows,
            curve_count=len(curve_ids),
            min_coverage=config.consensus_min_coverage,
        )
        if region is not None:
            output[consensus_type] = region
    return output


__all__ = ["ConsensusRegion", "candidate_consensus", "resolve_consensus_regions"]
