# GPU & Multi-Core CPU Acceleration Guide

`SasCurve_Analyzer` supports automatic GPU + multi-core CPU acceleration while preserving 100% deterministic batch ordering, scientific precision (FP64), and graceful CPU fallback.

## Unified Cross-Project Environment Contract

All SAXS ecosystem tools share the same environment variables:

| Variable | Allowed Values | Default | Purpose |
| --- | --- | --- | --- |
| `SAXS_COMPUTE_BACKEND` | `auto`, `gpu`, `cuda`, `opencl`, `cpu` | `auto` | Preferred numerical backend |
| `SAXS_GPU_DEVICE` | `auto`, `<platform>:<device>`, `<cuda_idx>`, `<name_substr>` | `auto` | Explicit GPU selector (e.g., `0:0`, `cuda:0`, `5060`) |
| `SAXS_WORKERS` | `auto`, `<int >= 1>` | `auto` | Parallel CPU workers for `run_auto_batch` / `run_deep_analysis` |

### Discrete GPU Priority & RTX 5060 Ti (`sm_120`) Forward Compatibility

1. **Discrete NVIDIA GPUs strictly outrank integrated GPUs**: On multi-GPU hosts (such as AMD Ryzen 9 9950X3D with a 1-CU `gfx1036` iGPU + discrete NVIDIA GTX/RTX GPU), `app/core/compute.py` strictly ranks discrete NVIDIA GPUs above integrated GPUs regardless of shared system RAM size, checking compute units and FP64 (`cl_khr_fp64`) support. The 1-CU `gfx1036` iGPU is never selected automatically.
2. **Backend precedence**: `cupy` (CUDA 12/13) -> `torch.cuda` (with a live FP64 kernel smoke test that catches Blackwell `sm_120` wheel mismatches cleanly) -> `pyopencl` (driver JIT works on GTX 1070 today and RTX 5060 Ti day-1) -> `numpy` CPU fallback.
3. **Zero crashes**: Missing GPU libraries, busy devices, or incompatible CUDA builds fall back silently to deterministic NumPy FP64 CPU execution.

## Accelerated Kernels & Multi-Core Workflows

- **P(r) Indirect Fourier Transform (`app/core/pr_analysis.py`)**: GPU FP64 `sin(q*r)/(q*r)` kernel construction (`gpu_sinc_kernel`) and back-fit matrix-vector evaluation (`gpu_matvec`).
- **1D Correlation Function `K(r)` (`app/core/correlation.py`)**: Fused GPU FP64 cosine transform (`gpu_cosine_transform`) replacing the serial per-`r` Python loop.
- **Batched Bootstrap Uncertainty (`app/core/uncertainty_analysis.py`)**: `bootstrap_linear_fit` and `gpu_bootstrap_linear_batch` evaluate hundreds/thousands of weighted or unweighted linear resamples in one GPU launch with identical RNG streams.
- **Sequence PCA & Clustering (`app/core/sequence_analysis.py`)**: `gpu_svd_or_pca` and `gpu_pairwise_distances` accelerate large in-situ sequence matrices.
- **Multi-Start Model Grid Screening (`app/core/spinodal_analysis.py`, `app/core/model_fitting.py`)**: `gpu_screen_model_grid` and `screen_model_initial_grid` evaluate broad candidate parameter grids on GPU before SciPy nonlinear refinement.
- **Parallel Multi-Core Batch & Deep Analysis (`app/core/auto_batch.py`, `app/core/batch_consensus.py`, `app/core/deep_analysis.py`)**:
  - `AutoBatchConfig` defaults to `workers="auto"` and `compute_backend="auto"`.
  - Worker processes pin BLAS/OpenMP threads to 1 (`OMP/MKL/OPENBLAS/NUMEXPR_NUM_THREADS=1`) to avoid thread oversubscription.
  - Custom non-picklable `analysis_runner` callbacks fall back cleanly to `ThreadPoolExecutor` or sequential execution; `progress_callback`, `cancel_requested`, and atomic cache writes always execute on the parent thread.
  - Output ordering (`analyses`, `range_audit`, `rankings`, `sequence_results`) is 100% deterministic and matches `workers=1`.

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
