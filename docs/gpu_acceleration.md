# GPU & Multi-Core CPU Acceleration Guide

`SasCurve_Analyzer` supports automatic GPU + multi-core CPU acceleration while preserving 100% deterministic batch ordering, FP64 scientific precision, honest runtime execution telemetry, and graceful CPU fallback.

## Unified Cross-Project Environment Contract

All SAXS ecosystem tools share the same environment variables:

| Variable | Allowed Values | Default | Purpose |
| --- | --- | --- | --- |
| `SAXS_COMPUTE_BACKEND` | `auto`, `gpu`, `cuda`, `opencl`, `cpu` | `auto` | Preferred numerical backend |
| `SAXS_GPU_DEVICE` | `auto`, `<platform>:<device>`, `<cuda_idx>`, `<name_substr>` | `auto` | Explicit GPU selector (e.g., `0:0`, `cuda:0`, `1070`) |
| `SAXS_WORKERS` | `auto`, `<int >= 1>` | `auto` | Parallel CPU workers for `run_auto_batch` / `run_deep_analysis` |

## Dynamic Hardware Selection & Honest Runtime Telemetry

1. **Discrete NVIDIA GPUs strictly outrank integrated GPUs**: On multi-GPU hosts (for example, an AMD CPU with a 1-CU `gfx1036` iGPU alongside a discrete NVIDIA GPU), `app/core/compute.py` ranks discrete NVIDIA GPUs above integrated GPUs regardless of shared system RAM size, verifying FP64 (`cl_khr_fp64`) and a live kernel smoke test. Integrated 1-CU iGPUs are never selected automatically.
2. **Backend precedence**: `cupy` -> `torch.cuda` (skipping CPU-only PyTorch wheels via static `torch/version.py` inspection so CPU-only builds incur ~3 ms instead of multi-second DLL loads, and running a live FP64 kernel smoke test on CUDA wheels to catch architecture mismatches) -> `pyopencl` (driver JIT) -> `numpy` CPU fallback.
3. **Zero hardcoded hardware capacities**: Worker counts (`resolve_workers`, `resolve_process_pool_workers`), GPU buffer chunking budgets (`resolve_gpu_vram_budget_bytes`), and concurrent GPU worker caps (`resolve_gpu_worker_limit`) are derived dynamically from queried physical CPU cores, host RAM / OS virtual-commit headroom, device VRAM, and compute units — never hardcoded to a specific GPU VRAM size (8 GB vs 16 GB) or CPU SKU.
4. **Honest runtime backend reporting (`ComputeExecutionStats` / `track_compute_execution`)**:
   - `run.compute_backend` (and `compute_runtime["actual_backend"]`) reports a GPU backend (`"opencl"`, `"cupy"`, `"torch"`) **only when `gpu_ops_executed > 0`**.
   - Whenever 0 GPU kernels execute (CPU-only methods like Guinier/Porod, small arrays below calibrated GPU offload thresholds, cache-only runs, or runtime GPU exceptions falling back to CPU), `run.compute_backend == "cpu"`, `run.gpu_device is None`, and `run.config_snapshot["compute_runtime"]` records `policy_backend`, `gpu_ops_executed`, `cpu_ops_executed`, `below_threshold_ops`, `runtime_fallback_ops`, and an explicit `fallback_reason` (`"cpu_only_workload"`, `"below_gpu_threshold"`, `"runtime_gpu_fallback:..."`, etc.).
   - Explicit `backend="cpu"` and below-threshold kernel calls short-circuit in microseconds without probing GPU drivers or compiling OpenCL kernels.

## Accelerated Kernels, Calibrated Thresholds & Heterogeneous Multi-Core Execution

| Kernel (`app/core/compute.py`) | Calibrated Offload Threshold | Used By | Notes |
| --- | --- | --- | --- |
| `gpu_sinc_kernel` | `131,072` elements (`N_q * N_r`) | `app/core/pr_analysis.py` | FP64 `sin(q*r)/(q*r)` kernel matrix |
| `gpu_cosine_transform` | `320,000` elements (`N_q * N_r`) | `app/core/correlation.py` | 2D workgroup cooperative reduction in OpenCL FP64 |
| `gpu_bootstrap_linear_batch` | `100,000` elements (`B * N_pts`) | `app/core/uncertainty_analysis.py` | Identical RNG draw order as serial bootstrap |
| `gpu_screen_model_grid` | `262,144` elements (`N_cand * N_q`) | `app/core/spinodal_analysis.py`, `app/core/model_fitting.py` | Cooperative 2D reduction for broad candidate grids |
| `gpu_pairwise_distances` | `262,144` ops (`N_x * N_y * dim`) | `app/core/sequence_analysis.py` | Exact FP64 Euclidean distance matrix |
| `gpu_svd_or_pca` | `16,384` elements (`M * N`) | `app/core/sequence_analysis.py` | Exact Gram eigenproblem / SVD with deterministic signs |
| `gpu_matvec` | `16,777,216` elements (`M * N`) | `app/core/pr_analysis.py` | Kept on CPU BLAS for typical matrices (PCIe-bound) |
| `gpu_normal_equations` | `64,000,000` ops (`M * N^2`) | Utility kernel | Kept on CPU BLAS below threshold |

- **Heterogeneous CPU + GPU `run_auto_batch` (`app/core/auto_batch.py`)**:
  - `AutoBatchConfig` defaults to `workers="auto"` and `compute_backend="auto"` (inherited by both CLI and GUI `AutoBatchTab` / `DeepAnalysisTab`).
  - `ProcessPoolExecutor` workers pin BLAS/OpenMP threads to 1 and stay pure-CPU (zero redundant OpenCL contexts or VRAM duplication across worker processes), dynamically bounded by live OS virtual-commit headroom (`resolve_process_pool_workers`).
  - When GPU-eligible methods (`pr`, `correlation`) are enabled and a discrete GPU is available, they execute concurrently on a dedicated parent-process GPU lane sharing the single warm GPU context while CPU workers crunch all other methods in parallel.
  - Pool failures (`BrokenExecutor`) fall back cleanly to `ThreadPoolExecutor` without losing curves; `progress_callback`, `cancel_requested`, and atomic cache writes always execute on the parent thread.
  - Output ordering (`analyses`, `range_audit`, `rankings`, `sequence_results`) is 100% deterministic and matches `workers=1`.

## Verified Measurements vs. Unverified Target Hardware

### Verified on Current Host Hardware
- **Host**: Windows 10, 16 physical / 32 logical AMD cores, 61.4 GB RAM, **NVIDIA GeForce GTX 1070** (8,192 MiB VRAM, CC 6.1, Driver 582.78, OpenCL FP64) + AMD `gfx1036` iGPU (1 CU, skipped automatically).
- **Real SPring-8 BL19B2 1D SAXS Sequence** (`6#_NOHR_400-1`, ~5,350 finite q-points per curve after canonical effective q bounds, read-only):
  - **30-curve `run_auto_batch` (`P(r)` + bootstrap + PCA/clustering, `enable_shape_models=False`)**:
    - `workers=1, cpu`: **297.83 s** -> `workers="auto", auto` (14 CPU workers + GTX 1070 OpenCL): **33.00 s** (**9.02× speedup**).
    - Telemetry: `compute_backend="opencl"`, `gpu_device="NVIDIA GeForce GTX 1070 [opencl 0:0]"`, `gpu_ops_executed=30` (`sinc_kernel`), `heterogeneous_gpu_offload=True`.
    - Scientific parity across 450 envelopes / 2,515 scalars: `max_abs = 1.86e-09`, `max_rel = 2.70e-13`.
  - **20-curve `run_auto_batch` (`two_phase` `K(r)` correlation)**:
    - `workers=1, cpu`: **157.43 s** -> `workers="auto", auto`: **20.96 s** (**7.51× speedup**).
    - Telemetry: `compute_backend="opencl"`, `gpu_ops_executed=20` (`cosine_transform`), parity `max_rel = 0.00e+00`.
  - **Single heavy curve (`n_q = 5,378`, `P(r)` + `K(r)` + `1,000×625` bootstrap + Teubner-Strey)**:
    - Total: CPU **9.39 s** -> Auto **9.03 s** (`P(r)` max diff `5.33e-15`, `K(r)` max diff `3.33e-16`, bootstrap slope p50 diff `4.26e-14`, Teubner-Strey `d_ts` diff `0.00e+00`).
  - **Warm kernel speedups on real 5,500-pt curves (GTX 1070 OpenCL FP64 vs NumPy CPU)**:
    - `sinc_kernel` (`5500×80` to `5500×400`): **2.35× – 5.32×**
    - `cosine_transform` (`5500×200` to `5500×512`, 2D workgroup reduction): **3.75× – 4.56×** (`max_diff = 6.66e-16`)
    - `bootstrap_linear_batch` (`500×500` to `2000×500`): **4.33× – 13.54×**
    - `screen_model_grid` (`128×5500` Teubner-Strey, 2D workgroup reduction): **24.52×** (`max_rel = 3.16e-16`)
    - `pairwise_distances` (`512×512×128`): **35.24×**

### Unverified Target Hardware Readiness (Not Installed / Not Benchmarked Yet)
- **NVIDIA Blackwell GPUs (e.g., RTX 5060 Ti, `sm_120`)**: **Not present on the verification host and not benchmarked yet.**
- Forward-compatibility mechanisms implemented and unit-tested with mocked descriptors:
  - Dynamic VRAM/CU sizing (no hardcoded 8 GB / 16 GB assumptions).
  - Live FP64 kernel smoke tests for `cupy` and `torch.cuda` so wheels lacking `sm_120` kernels are rejected cleanly rather than crashing.
  - Automatic fallback to `pyopencl` (driver JIT) or deterministic NumPy CPU.

## Installation & CLI Diagnostics

Install optional GPU acceleration dependencies:

```powershell
python -m pip install -r requirements-gpu.txt
```

Inspect hardware & active policy:

```powershell
python -m app.cli hardware
python -m app.cli benchmark --scale standard
```

Run an unattended study with explicit compute/worker overrides:

```powershell
python -m app.cli run --input "D:\SAS\input" --output "D:\SAS\derived\run_001" --config examples/agent_study.json --compute auto --workers auto
```
