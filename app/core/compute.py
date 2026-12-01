"""Unified GPU + multi-core CPU compute backend for SasCurve_Analyzer.

Follows the cross-project SAXS compute contract:
- ``SAXS_COMPUTE_BACKEND=auto|gpu|cuda|opencl|cpu`` (default: ``auto``)
- ``SAXS_GPU_DEVICE=auto|<platform>:<device>|<cuda_idx>|<name_substr>`` (default: ``auto``)
- ``SAXS_WORKERS=auto|<int>`` (default: ``auto``)

Design guarantees:
- Discrete NVIDIA GPUs (GTX/RTX/Quadro/Tesla/Blackwell) strictly outrank integrated
  GPUs (e.g., AMD ``gfx1036`` 1-CU iGPU, Intel UHD/Iris), even when an iGPU reports
  large shared host memory.
- Forward-compatible with newer NVIDIA architectures (including Blackwell ``sm_120``
  targets): probes ``cupy`` -> ``torch.cuda`` (skipping CPU-only PyTorch wheels
  without paying multi-second import overhead, and running a live FP64 kernel smoke
  test on CUDA builds to catch arch mismatches cleanly) -> ``pyopencl`` (driver JIT)
  -> ``numpy`` CPU fallback.
- All worker limits and GPU allocation/chunking budgets derive dynamically from
  queried physical CPU cores, host RAM, device VRAM, and compute units — never
  hardcoded to a single GPU or CPU model.
- Honest runtime execution tracking (``ComputeExecutionStats`` /
  ``track_compute_execution``): reports GPU execution ONLY when GPU kernels actually
  execute, and records explicit fallback reasons otherwise.
- Never crashes when a GPU or optional library is absent, busy, or incompatible;
  falls back gracefully to deterministic NumPy CPU execution.
- Zero Qt imports and lazy optional GPU library imports so headless CLI startup
  remains lightweight.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import importlib.util
import math
import os
from pathlib import Path
import platform
import re
import sys
import threading
import time
import warnings as _warnings
from typing import Any, Iterator, Mapping

import numpy as np


ENV_COMPUTE_BACKEND = "SAXS_COMPUTE_BACKEND"
ENV_GPU_DEVICE = "SAXS_GPU_DEVICE"
ENV_WORKERS = "SAXS_WORKERS"

VALID_COMPUTE_BACKENDS = ("auto", "gpu", "cuda", "opencl", "cpu")

_BLAS_THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "BLIS_NUM_THREADS",
)

# Calibrated per-operation GPU offload thresholds (derived from real-curve FP64
# crossover measurements; small arrays remain zero-overhead on CPU unless
# explicitly forced via ``force_gpu=True``).
GPU_SINC_MIN_ELEMENTS = 131_072
GPU_MATVEC_MIN_ELEMENTS = 16_777_216
GPU_NORMAL_EQ_MIN_OPS = 64_000_000
GPU_COSINE_MIN_ELEMENTS = 320_000
GPU_BOOTSTRAP_MIN_ELEMENTS = 100_000
GPU_PAIRWISE_MIN_OPS = 262_144
GPU_SVD_MIN_ELEMENTS = 16_384
GPU_GRID_MIN_ELEMENTS = 262_144

_INTEGRATED_GPU_MARKERS = (
    "gfx1036",
    "gfx1035",
    "gfx1103",
    "gfx1150",
    "gfx90c",
    "radeon(tm) graphics",
    "amd radeon graphics",
    "amd radeon(tm) graphics",
    "vega 8",
    "vega 11",
    "intel(r) uhd",
    "intel uhd",
    "intel(r) iris",
    "intel iris",
    "intel(r) hd graphics",
    "intel hd graphics",
    "microsoft basic render",
    "llvmpipe",
    "swiftshader",
    "integrated",
)

_NVIDIA_DISCRETE_MARKERS = (
    "nvidia",
    "geforce",
    "rtx",
    "gtx",
    "quadro",
    "tesla",
    "titan",
    "blackwell",
    "l40",
    "a100",
    "h100",
    "h200",
    "b100",
    "b200",
)

_OTHER_DISCRETE_MARKERS = (
    "radeon rx",
    "radeon pro",
    "radeon vii",
    "instinct",
    "arc a",
    "arc b",
    "w6800",
    "w7900",
)

_MODEL_CODE_MAP = {
    "teubner_strey": 0,
    "teubner_strey_log": 1,
    "sphere": 2,
    "gaussian_chain": 3,
    "dab": 4,
    "mass_fractal": 5,
    "surface_fractal": 6,
    "core_shell_sphere": 7,
}

_OPENCL_KERNEL_SOURCE = r"""
#pragma OPENCL EXTENSION cl_khr_fp64 : enable

__kernel void smoke_test_fp64(
    __global const double *x,
    __global double *out,
    const int n
) {
    const int idx = get_global_id(0);
    if (idx < n) {
        out[idx] = sin(x[idx]) + 0.5 * cos(x[idx]);
    }
}

__kernel void sinc_kernel_matrix(
    __global const double *q,
    __global const double *r,
    __global double *out,
    const int n_q,
    const int n_r,
    const double scale
) {
    const int idx = get_global_id(0);
    const int total = n_q * n_r;
    if (idx >= total) return;
    const int i = idx / n_r;
    const int j = idx - i * n_r;
    const double qr = q[i] * r[j];
    const double val = (fabs(qr) > 1.0e-12) ? (sin(qr) / qr) : 1.0;
    out[idx] = val * scale;
}

__kernel void matvec_fp64(
    __global const double *A,
    __global const double *x,
    __global double *y,
    const int m,
    const int n
) {
    const int row = get_global_id(0);
    if (row >= m) return;
    double acc = 0.0;
    const int base = row * n;
    for (int j = 0; j < n; ++j) {
        acc += A[base + j] * x[j];
    }
    y[row] = acc;
}

__kernel void gram_ata_fp64(
    __global const double *A,
    __global double *G,
    const int m,
    const int n
) {
    const int idx = get_global_id(0);
    if (idx >= n * n) return;
    const int row = idx / n;
    const int col = idx - row * n;
    if (col < row) return;
    double acc = 0.0;
    for (int k = 0; k < m; ++k) {
        acc += A[k * n + row] * A[k * n + col];
    }
    G[row * n + col] = acc;
    G[col * n + row] = acc;
}

__kernel void gram_aat_fp64(
    __global const double *A,
    __global double *G,
    const int m,
    const int n
) {
    const int idx = get_global_id(0);
    if (idx >= m * m) return;
    const int row = idx / m;
    const int col = idx - row * m;
    if (col < row) return;
    double acc = 0.0;
    const int base_r = row * n;
    const int base_c = col * n;
    for (int k = 0; k < n; ++k) {
        acc += A[base_r + k] * A[base_c + k];
    }
    G[row * m + col] = acc;
    G[col * m + row] = acc;
}

__kernel void cosine_transform_fp64(
    __global const double *q,
    __global const double *weighted_trap,
    __global const double *r,
    __global double *gamma,
    const int n_q,
    const int n_r,
    const double inv_denom
) {
    const int j = get_global_id(0);
    if (j >= n_r) return;
    const double rv = r[j];
    double acc = 0.0;
    for (int i = 0; i < n_q; ++i) {
        acc += weighted_trap[i] * cos(q[i] * rv);
    }
    gamma[j] = acc * inv_denom;
}

__kernel void cosine_transform_reduce_fp64(
    __global const double *q,
    __global const double *weighted_trap,
    __global const double *r,
    __global double *gamma,
    const int n_q,
    const int n_r,
    const double inv_denom,
    __local double *scratch
) {
    const int j = get_group_id(0);
    const int lid = get_local_id(0);
    const int lsize = get_local_size(0);
    if (j >= n_r) return;
    const double rv = r[j];
    double acc = 0.0;
    for (int i = lid; i < n_q; i += lsize) {
        acc += weighted_trap[i] * cos(q[i] * rv);
    }
    scratch[lid] = acc;
    barrier(CLK_LOCAL_MEM_FENCE);
    for (int offset = lsize >> 1; offset > 0; offset >>= 1) {
        if (lid < offset) {
            scratch[lid] += scratch[lid + offset];
        }
        barrier(CLK_LOCAL_MEM_FENCE);
    }
    if (lid == 0) {
        gamma[j] = scratch[0] * inv_denom;
    }
}

__kernel void bootstrap_linear_batch_fp64(
    __global const double *x,
    __global const double *y,
    __global const double *w,
    __global const int *idx_matrix,
    __global double *slopes,
    __global double *intercepts,
    __global double *r2_out,
    const int n_samples,
    const int n_points,
    const int has_weights
) {
    const int b = get_global_id(0);
    if (b >= n_samples) return;
    const int base = b * n_points;
    double sw = 0.0;
    double sx = 0.0;
    double sy = 0.0;
    double x_min = x[idx_matrix[base]];
    double x_max = x_min;
    for (int i = 0; i < n_points; ++i) {
        const int k = idx_matrix[base + i];
        const double xv = x[k];
        const double wi = has_weights ? w[k] : 1.0;
        if (xv < x_min) x_min = xv;
        if (xv > x_max) x_max = xv;
        sw += wi;
        sx += wi * xv;
        sy += wi * y[k];
    }
    const double x_scale = fmax(1.0, fmax(fabs(x_min), fabs(x_max)));
    if (!(sw > 0.0) || !((x_max - x_min) > 1.0e-15 * x_scale)) {
        slopes[b] = NAN;
        intercepts[b] = NAN;
        r2_out[b] = NAN;
        return;
    }
    const double mx = sx / sw;
    const double my = sy / sw;
    double sxx = 0.0;
    double sxy = 0.0;
    double syy = 0.0;
    for (int i = 0; i < n_points; ++i) {
        const int k = idx_matrix[base + i];
        const double wi = has_weights ? w[k] : 1.0;
        const double dx = x[k] - mx;
        const double dy = y[k] - my;
        sxx += wi * dx * dx;
        sxy += wi * dx * dy;
        syy += wi * dy * dy;
    }
    const double var_tol = 1.0e-24 * sw * fmax(1.0, mx * mx);
    if (!(sxx > var_tol)) {
        slopes[b] = NAN;
        intercepts[b] = NAN;
        r2_out[b] = NAN;
        return;
    }
    const double slope = sxy / sxx;
    const double intercept = my - slope * mx;
    slopes[b] = slope;
    intercepts[b] = intercept;
    const double y_tol = 1.0e-24 * sw * fmax(1.0, my * my);
    if (syy > y_tol) {
        double sse = 0.0;
        for (int i = 0; i < n_points; ++i) {
            const int k = idx_matrix[base + i];
            const double wi = has_weights ? w[k] : 1.0;
            const double resid = y[k] - (slope * x[k] + intercept);
            sse += wi * resid * resid;
        }
        r2_out[b] = 1.0 - (sse / syy);
    } else {
        r2_out[b] = 1.0;
    }
}

__kernel void pairwise_euclidean_fp64(
    __global const double *X,
    __global const double *Y,
    __global double *D,
    const int n_x,
    const int n_y,
    const int dim
) {
    const int idx = get_global_id(0);
    if (idx >= n_x * n_y) return;
    const int i = idx / n_y;
    const int j = idx - i * n_y;
    double acc = 0.0;
    const int bx = i * dim;
    const int by = j * dim;
    for (int d = 0; d < dim; ++d) {
        const double diff = X[bx + d] - Y[by + d];
        acc += diff * diff;
    }
    D[idx] = sqrt(acc);
}

inline double _sphere_amp_fp64(const double qr) {
    if (fabs(qr) <= 1.0e-8) return 1.0;
    return 3.0 * (sin(qr) - qr * cos(qr)) / (qr * qr * qr);
}

__kernel void screen_model_grid_fp64(
    __global const double *q,
    __global const double *target,
    __global const double *inv_sigma,
    __global const double *params,
    __global double *costs,
    const int n_cand,
    const int n_q,
    const int n_params,
    const int model_code,
    const int log_residual
) {
    const int c = get_global_id(0);
    if (c >= n_cand) return;
    const int base = c * n_params;
    double sse = 0.0;
    const double TWO_PI = 6.28318530717958647692;

    if (model_code == 0 || model_code == 1) {
        double sc = 0.0;
        double d_val = 1.0;
        double xi_val = 1.0;
        double bkg = 0.0;
        if (model_code == 0) {
            d_val = fmax(params[base + 0], 1.0e-12);
            xi_val = fmax(params[base + 1], 1.0e-12);
            sc = params[base + 2];
            bkg = (n_params > 3) ? params[base + 3] : 0.0;
        } else {
            double log_sc = fmin(fmax(params[base + 0], -700.0), 700.0);
            sc = exp(log_sc);
            d_val = fmax(params[base + 1], 1.0e-12);
            xi_val = fmax(params[base + 2], 1.0e-12);
            bkg = (n_params > 3) ? params[base + 3] : 0.0;
        }
        const double k = TWO_PI / d_val;
        const double k2 = k * k;
        const double inv_xi2 = 1.0 / (xi_val * xi_val);
        const double a2 = (k2 + inv_xi2) * (k2 + inv_xi2);
        const double c_term = 4.0 * k2 * inv_xi2;
        for (int i = 0; i < n_q; ++i) {
            const double q2 = q[i] * q[i];
            const double diff_term = q2 - k2 + inv_xi2;
            const double denom = fmax(diff_term * diff_term + c_term, 1.0e-30);
            const double pred = sc * (a2 / denom) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 2) {
        const double radius = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = 0; i < n_q; ++i) {
            const double amp = _sphere_amp_fp64(q[i] * radius);
            const double pred = sc * amp * amp + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 3) {
        const double rg = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = 0; i < n_q; ++i) {
            const double x = (q[i] * rg) * (q[i] * rg);
            const double form = (x > 1.0e-8) ? (2.0 * (exp(-x) + x - 1.0) / (x * x)) : 1.0;
            const double pred = sc * form + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 4) {
        const double xi = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = 0; i < n_q; ++i) {
            const double x = q[i] * xi;
            const double denom = 1.0 + x * x;
            const double pred = sc / (denom * denom) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 5) {
        const double dim = fmin(fmax(params[base + 0], 1.0), 3.0);
        const double cutoff = fmax(params[base + 1], 1.0e-12);
        const double sc = params[base + 2];
        const double bkg = params[base + 3];
        const double inv_cut2 = 1.0 / (cutoff * cutoff);
        const double expo = -0.5 * dim;
        for (int i = 0; i < n_q; ++i) {
            const double qv = fmax(q[i], 1.0e-12);
            const double pred = sc * pow(qv * qv + inv_cut2, expo) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 6) {
        const double sdim = fmin(fmax(params[base + 0], 2.0), 3.0);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        const double expo = -(6.0 - sdim);
        for (int i = 0; i < n_q; ++i) {
            const double qv = fmax(q[i], 1.0e-12);
            const double pred = sc * pow(qv, expo) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 7) {
        const double r_core = fmax(params[base + 0], 1.0e-12);
        const double r_tot = r_core + fmax(params[base + 1], 1.0e-12);
        const double c_core = params[base + 2];
        const double c_shell = params[base + 3];
        const double sc = params[base + 4];
        const double bkg = params[base + 5];
        const double v_core = r_core * r_core * r_core;
        const double v_tot = r_tot * r_tot * r_tot;
        const double norm = fmax(v_tot * v_tot, 1.0e-24);
        for (int i = 0; i < n_q; ++i) {
            const double a_core = _sphere_amp_fp64(q[i] * r_core);
            const double a_tot = _sphere_amp_fp64(q[i] * r_tot);
            const double amp = c_core * v_core * a_core + c_shell * (v_tot * a_tot - v_core * a_core);
            const double pred = sc * ((amp * amp) / norm) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else {
        sse = NAN;
    }
    costs[c] = sse;
}

__kernel void screen_model_grid_reduce_fp64(
    __global const double *q,
    __global const double *target,
    __global const double *inv_sigma,
    __global const double *params,
    __global double *costs,
    const int n_cand,
    const int n_q,
    const int n_params,
    const int model_code,
    const int log_residual,
    __local double *scratch
) {
    const int c = get_group_id(0);
    const int lid = get_local_id(0);
    const int lsize = get_local_size(0);
    if (c >= n_cand) return;
    const int base = c * n_params;
    double sse = 0.0;
    int valid_code = 1;
    const double TWO_PI = 6.28318530717958647692;

    if (model_code == 0 || model_code == 1) {
        double sc = 0.0;
        double d_val = 1.0;
        double xi_val = 1.0;
        double bkg = 0.0;
        if (model_code == 0) {
            d_val = fmax(params[base + 0], 1.0e-12);
            xi_val = fmax(params[base + 1], 1.0e-12);
            sc = params[base + 2];
            bkg = (n_params > 3) ? params[base + 3] : 0.0;
        } else {
            double log_sc = fmin(fmax(params[base + 0], -700.0), 700.0);
            sc = exp(log_sc);
            d_val = fmax(params[base + 1], 1.0e-12);
            xi_val = fmax(params[base + 2], 1.0e-12);
            bkg = (n_params > 3) ? params[base + 3] : 0.0;
        }
        const double k = TWO_PI / d_val;
        const double k2 = k * k;
        const double inv_xi2 = 1.0 / (xi_val * xi_val);
        const double a2 = (k2 + inv_xi2) * (k2 + inv_xi2);
        const double c_term = 4.0 * k2 * inv_xi2;
        for (int i = lid; i < n_q; i += lsize) {
            const double q2 = q[i] * q[i];
            const double diff_term = q2 - k2 + inv_xi2;
            const double denom = fmax(diff_term * diff_term + c_term, 1.0e-30);
            const double pred = sc * (a2 / denom) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 2) {
        const double radius = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = lid; i < n_q; i += lsize) {
            const double amp = _sphere_amp_fp64(q[i] * radius);
            const double pred = sc * amp * amp + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 3) {
        const double rg = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = lid; i < n_q; i += lsize) {
            const double x = (q[i] * rg) * (q[i] * rg);
            const double form = (x > 1.0e-8) ? (2.0 * (exp(-x) + x - 1.0) / (x * x)) : 1.0;
            const double pred = sc * form + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 4) {
        const double xi = fmax(params[base + 0], 1.0e-12);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        for (int i = lid; i < n_q; i += lsize) {
            const double x = q[i] * xi;
            const double denom = 1.0 + x * x;
            const double pred = sc / (denom * denom) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 5) {
        const double dim = fmin(fmax(params[base + 0], 1.0), 3.0);
        const double cutoff = fmax(params[base + 1], 1.0e-12);
        const double sc = params[base + 2];
        const double bkg = params[base + 3];
        const double inv_cut2 = 1.0 / (cutoff * cutoff);
        const double expo = -0.5 * dim;
        for (int i = lid; i < n_q; i += lsize) {
            const double qv = fmax(q[i], 1.0e-12);
            const double pred = sc * pow(qv * qv + inv_cut2, expo) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 6) {
        const double sdim = fmin(fmax(params[base + 0], 2.0), 3.0);
        const double sc = params[base + 1];
        const double bkg = params[base + 2];
        const double expo = -(6.0 - sdim);
        for (int i = lid; i < n_q; i += lsize) {
            const double qv = fmax(q[i], 1.0e-12);
            const double pred = sc * pow(qv, expo) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else if (model_code == 7) {
        const double r_core = fmax(params[base + 0], 1.0e-12);
        const double r_tot = r_core + fmax(params[base + 1], 1.0e-12);
        const double c_core = params[base + 2];
        const double c_shell = params[base + 3];
        const double sc = params[base + 4];
        const double bkg = params[base + 5];
        const double v_core = r_core * r_core * r_core;
        const double v_tot = r_tot * r_tot * r_tot;
        const double norm = fmax(v_tot * v_tot, 1.0e-24);
        for (int i = lid; i < n_q; i += lsize) {
            const double a_core = _sphere_amp_fp64(q[i] * r_core);
            const double a_tot = _sphere_amp_fp64(q[i] * r_tot);
            const double amp = c_core * v_core * a_core + c_shell * (v_tot * a_tot - v_core * a_core);
            const double pred = sc * ((amp * amp) / norm) + bkg;
            const double val = log_residual ? log(fmax(pred, 1.0e-30)) : pred;
            const double r = (val - target[i]) * inv_sigma[i];
            sse += r * r;
        }
    } else {
        valid_code = 0;
    }

    scratch[lid] = valid_code ? sse : NAN;
    barrier(CLK_LOCAL_MEM_FENCE);
    for (int offset = lsize >> 1; offset > 0; offset >>= 1) {
        if (lid < offset) {
            scratch[lid] += scratch[lid + offset];
        }
        barrier(CLK_LOCAL_MEM_FENCE);
    }
    if (lid == 0) {
        costs[c] = valid_code ? scratch[0] : NAN;
    }
}
"""


@dataclass(frozen=True)
class GpuDeviceInfo:
    """Normalized descriptor for a discovered GPU across CUDA and OpenCL."""

    backend: str
    device_id: str
    platform_index: int | None
    device_index: int
    platform_name: str
    name: str
    vendor: str
    device_type: str
    is_discrete: bool
    is_integrated: bool
    is_nvidia: bool
    compute_units: int
    vram_mb: float
    fp64_supported: bool
    cuda_arch: str | None = None
    smoke_test_ok: bool = True
    smoke_test_error: str | None = None
    rank_score: float = 0.0

    def label(self) -> str:
        arch = f", {self.cuda_arch}" if self.cuda_arch else ""
        return f"{self.name} [{self.backend} {self.device_id}{arch}]"

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["label"] = self.label()
        return payload


@dataclass(frozen=True)
class ComputeCapabilities:
    """Cached host CPU + GPU hardware capability snapshot."""

    cpu_physical_cores: int
    cpu_logical_threads: int
    cpu_brand: str
    ram_total_gb: float
    cupy_available: bool
    torch_cuda_available: bool
    pyopencl_available: bool
    devices: tuple[GpuDeviceInfo, ...] = field(default_factory=tuple)
    preferred_gpu: GpuDeviceInfo | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_physical_cores": self.cpu_physical_cores,
            "cpu_logical_threads": self.cpu_logical_threads,
            "cpu_brand": self.cpu_brand,
            "ram_total_gb": round(self.ram_total_gb, 2),
            "cupy_available": self.cupy_available,
            "torch_cuda_available": self.torch_cuda_available,
            "pyopencl_available": self.pyopencl_available,
            "devices": [dev.to_dict() for dev in self.devices],
            "preferred_gpu": self.preferred_gpu.to_dict() if self.preferred_gpu is not None else None,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class ComputePolicy:
    """Resolved execution backend, selected GPU, and CPU worker policy."""

    requested_backend: str
    resolved_backend: str
    requested_gpu_device: str
    selected_gpu: GpuDeviceInfo | None
    gpu_device_label: str | None
    workers_requested: int | str
    workers: int
    fallback_reason: str | None = None
    fp64_available: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_backend": self.requested_backend,
            "resolved_backend": self.resolved_backend,
            "requested_gpu_device": self.requested_gpu_device,
            "selected_gpu": self.selected_gpu.to_dict() if self.selected_gpu is not None else None,
            "gpu_device_label": self.gpu_device_label,
            "workers_requested": self.workers_requested,
            "workers": self.workers,
            "fallback_reason": self.fallback_reason,
            "fp64_available": self.fp64_available,
        }


@dataclass
class ComputeExecutionStats:
    """Honest runtime counter of actual GPU vs CPU kernel executions.

    Tracks what *actually* ran on GPU versus CPU during a batch, deep analysis,
    or worker invocation, so callers never falsely report GPU usage when 0 GPU
    kernels executed.
    """

    gpu_ops_executed: int = 0
    cpu_ops_executed: int = 0
    actual_gpu_backend: str | None = None
    actual_gpu_device: str | None = None
    gpu_ops_by_kernel: dict[str, int] = field(default_factory=dict)
    cpu_ops_by_kernel: dict[str, int] = field(default_factory=dict)
    fallback_reasons: list[str] = field(default_factory=list)
    runtime_errors: list[str] = field(default_factory=list)
    below_threshold_ops: int = 0
    runtime_fallback_ops: int = 0

    def _add_unique(self, target: list[str], reason: str | None) -> None:
        if not reason:
            return
        text = str(reason).strip()
        if text and text not in target:
            target.append(text)

    def record_gpu_op(self, kernel_name: str, backend: str, device_label: str | None = None) -> None:
        self.gpu_ops_executed += 1
        self.gpu_ops_by_kernel[kernel_name] = int(self.gpu_ops_by_kernel.get(kernel_name, 0)) + 1
        if not self.actual_gpu_backend:
            self.actual_gpu_backend = str(backend)
        if device_label and not self.actual_gpu_device:
            self.actual_gpu_device = str(device_label)

    def record_cpu_op(
        self,
        kernel_name: str,
        *,
        reason: str | None = None,
        below_threshold: bool = False,
        runtime_error: str | None = None,
    ) -> None:
        self.cpu_ops_executed += 1
        self.cpu_ops_by_kernel[kernel_name] = int(self.cpu_ops_by_kernel.get(kernel_name, 0)) + 1
        if below_threshold:
            self.below_threshold_ops += 1
            self._add_unique(self.fallback_reasons, "below_gpu_threshold")
        if runtime_error:
            self.runtime_fallback_ops += 1
            self._add_unique(self.runtime_errors, runtime_error)
            self._add_unique(self.fallback_reasons, runtime_error)
        elif reason and reason != "cpu_requested":
            self._add_unique(self.fallback_reasons, reason)

    def merge(self, other: ComputeExecutionStats | Mapping[str, Any] | None) -> None:
        if other is None:
            return
        src = other if isinstance(other, ComputeExecutionStats) else ComputeExecutionStats.from_dict(other)
        self.gpu_ops_executed += int(src.gpu_ops_executed)
        self.cpu_ops_executed += int(src.cpu_ops_executed)
        self.below_threshold_ops += int(src.below_threshold_ops)
        self.runtime_fallback_ops += int(src.runtime_fallback_ops)
        if not self.actual_gpu_backend and src.actual_gpu_backend:
            self.actual_gpu_backend = src.actual_gpu_backend
        if not self.actual_gpu_device and src.actual_gpu_device:
            self.actual_gpu_device = src.actual_gpu_device
        for k, v in src.gpu_ops_by_kernel.items():
            self.gpu_ops_by_kernel[str(k)] = int(self.gpu_ops_by_kernel.get(str(k), 0)) + int(v)
        for k, v in src.cpu_ops_by_kernel.items():
            self.cpu_ops_by_kernel[str(k)] = int(self.cpu_ops_by_kernel.get(str(k), 0)) + int(v)
        for reason in src.fallback_reasons:
            self._add_unique(self.fallback_reasons, reason)
        for err in src.runtime_errors:
            self._add_unique(self.runtime_errors, err)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gpu_ops_executed": int(self.gpu_ops_executed),
            "cpu_ops_executed": int(self.cpu_ops_executed),
            "actual_gpu_backend": self.actual_gpu_backend,
            "actual_gpu_device": self.actual_gpu_device,
            "gpu_ops_by_kernel": {str(k): int(v) for k, v in self.gpu_ops_by_kernel.items()},
            "cpu_ops_by_kernel": {str(k): int(v) for k, v in self.cpu_ops_by_kernel.items()},
            "fallback_reasons": list(self.fallback_reasons),
            "runtime_errors": list(self.runtime_errors),
            "below_threshold_ops": int(self.below_threshold_ops),
            "runtime_fallback_ops": int(self.runtime_fallback_ops),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ComputeExecutionStats:
        return cls(
            gpu_ops_executed=int(payload.get("gpu_ops_executed", 0) or 0),
            cpu_ops_executed=int(payload.get("cpu_ops_executed", 0) or 0),
            actual_gpu_backend=payload.get("actual_gpu_backend"),
            actual_gpu_device=payload.get("actual_gpu_device"),
            gpu_ops_by_kernel={str(k): int(v) for k, v in (payload.get("gpu_ops_by_kernel") or {}).items()},
            cpu_ops_by_kernel={str(k): int(v) for k, v in (payload.get("cpu_ops_by_kernel") or {}).items()},
            fallback_reasons=[str(x) for x in (payload.get("fallback_reasons") or []) if x],
            runtime_errors=[str(x) for x in (payload.get("runtime_errors") or []) if x],
            below_threshold_ops=int(payload.get("below_threshold_ops", 0) or 0),
            runtime_fallback_ops=int(payload.get("runtime_fallback_ops", 0) or 0),
        )

    def resolve_runtime_summary(
        self,
        policy: ComputePolicy,
        *,
        execution_mode: str = "sequential",
        workers_used: int = 1,
        all_from_cache: bool = False,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the honest runtime report dict from actual executed ops."""
        if self.gpu_ops_executed > 0:
            actual_backend = self.actual_gpu_backend or policy.resolved_backend
            actual_device = self.actual_gpu_device or policy.gpu_device_label
            fallback_reason = "; ".join(self.runtime_errors) if self.runtime_errors else None
        else:
            actual_backend = "cpu"
            actual_device = None
            if policy.requested_backend == "cpu":
                fallback_reason = None
            elif self.runtime_errors:
                fallback_reason = "; ".join(self.runtime_errors)
            elif policy.fallback_reason:
                fallback_reason = policy.fallback_reason
            elif self.below_threshold_ops > 0 or "below_gpu_threshold" in self.fallback_reasons:
                fallback_reason = "; ".join(self.fallback_reasons) if self.fallback_reasons else "below_gpu_threshold"
            elif self.fallback_reasons:
                fallback_reason = "; ".join(self.fallback_reasons)
            elif all_from_cache and self.cpu_ops_executed == 0:
                fallback_reason = "all_jobs_from_cache"
            else:
                fallback_reason = "cpu_only_workload"

        reasons = list(self.fallback_reasons)
        if fallback_reason and fallback_reason not in reasons:
            reasons.append(fallback_reason)

        summary: dict[str, Any] = {
            "requested_backend": policy.requested_backend,
            "policy_backend": policy.resolved_backend,
            "resolved_backend": actual_backend,
            "actual_backend": actual_backend,
            "gpu_device": actual_device,
            "policy_gpu_device": policy.gpu_device_label,
            "actual_gpu_device": actual_device,
            "workers_requested": policy.workers_requested,
            "workers_used": int(max(1, workers_used)),
            "execution_mode": str(execution_mode),
            "gpu_ops_executed": int(self.gpu_ops_executed),
            "cpu_ops_executed": int(self.cpu_ops_executed),
            "gpu_ops_by_kernel": {str(k): int(v) for k, v in self.gpu_ops_by_kernel.items()},
            "cpu_ops_by_kernel": {str(k): int(v) for k, v in self.cpu_ops_by_kernel.items()},
            "below_threshold_ops": int(self.below_threshold_ops),
            "runtime_fallback_ops": int(self.runtime_fallback_ops),
            "fallback_reason": fallback_reason,
            "fallback_reasons": reasons,
            "runtime_errors": list(self.runtime_errors),
        }
        if extra:
            summary.update(extra)
        return summary


_TRACKER_LOCAL = threading.local()


def _tracker_stack() -> list[ComputeExecutionStats]:
    stack = getattr(_TRACKER_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _TRACKER_LOCAL.stack = stack
    return stack


def current_compute_tracker() -> ComputeExecutionStats | None:
    """Return the innermost active execution tracker on the current thread."""
    stack = _tracker_stack()
    return stack[-1] if stack else None


@contextmanager
def track_compute_execution() -> Iterator[ComputeExecutionStats]:
    """Context manager tracking actual GPU vs CPU kernel executions on this thread.

    Nested scopes merge cleanly into their enclosing scope upon exit without
    double-counting.
    """
    stats = ComputeExecutionStats()
    stack = _tracker_stack()
    stack.append(stats)
    try:
        yield stats
    finally:
        popped = stack.pop()
        if stack:
            stack[-1].merge(popped)


def _record_gpu_execution(kernel_name: str, backend: str, device_label: str | None) -> None:
    tracker = current_compute_tracker()
    if tracker is not None:
        tracker.record_gpu_op(kernel_name, backend, device_label)


def _record_cpu_execution(
    kernel_name: str,
    *,
    reason: str | None = None,
    below_threshold: bool = False,
    runtime_error: str | None = None,
) -> None:
    tracker = current_compute_tracker()
    if tracker is not None:
        tracker.record_cpu_op(
            kernel_name,
            reason=reason,
            below_threshold=below_threshold,
            runtime_error=runtime_error,
        )


def resolve_gpu_vram_budget_bytes(device: GpuDeviceInfo | None) -> int:
    """Derive a safe single-operation GPU buffer budget dynamically from VRAM.

    Never hardcodes 8 GB vs 16 GB capacity: allocates up to 5% of queried
    device VRAM (clamped to [16 MiB, 1024 MiB]) per chunked intermediate buffer.
    """
    min_budget = 16 * 1024 * 1024
    max_budget = 1024 * 1024 * 1024
    if device is None or device.vram_mb <= 0.0:
        return 64 * 1024 * 1024
    budget = int(float(device.vram_mb) * 0.05 * 1024.0 * 1024.0)
    return max(min_budget, min(max_budget, budget))


def resolve_gpu_worker_limit(
    device: GpuDeviceInfo | None,
    max_workers: int,
    *,
    shared_context: bool = True,
) -> int:
    """Derive safe concurrent GPU worker/thread count dynamically from device specs.

    - ``shared_context=True``: threads inside one process sharing a single GPU
      context (zero extra context VRAM; overlaps host work like SciPy NNLS with
      GPU launches).
    - ``shared_context=False``: separate processes each allocating a GPU driver
      context (~512 MiB conservative per-context headroom, capped by VRAM & CUs).
    """
    cap = max(1, int(max_workers))
    if device is None:
        return 1
    cus = max(1, int(device.compute_units))
    vram_mb = max(0.0, float(device.vram_mb))
    if shared_context:
        cu_slots = max(1, min(4, max(2, cus // 6)))
        vram_slots = max(1, int((vram_mb * 0.5) // 512.0)) if vram_mb > 0.0 else 2
        return max(1, min(cap, cu_slots, vram_slots, 4))
    vram_slots = max(1, int((vram_mb * 0.4) // 512.0)) if vram_mb > 0.0 else 1
    cu_slots = max(1, cus // 6)
    return max(1, min(cap, vram_slots, cu_slots, 4))


class _OpenCLRuntime:
    """Thread-safe cached OpenCL context, queue, and compiled FP64 kernels."""

    _KERNEL_NAMES = (
        "smoke_test_fp64",
        "sinc_kernel_matrix",
        "matvec_fp64",
        "gram_ata_fp64",
        "gram_aat_fp64",
        "cosine_transform_fp64",
        "cosine_transform_reduce_fp64",
        "bootstrap_linear_batch_fp64",
        "pairwise_euclidean_fp64",
        "screen_model_grid_fp64",
        "screen_model_grid_reduce_fp64",
    )

    def __init__(self, platform_index: int, device_index: int) -> None:
        import pyopencl as cl

        platforms = cl.get_platforms()
        plat = platforms[platform_index]
        dev = plat.get_devices()[device_index]
        self.cl = cl
        self.device = dev
        self.context = cl.Context([dev])
        self.queue = cl.CommandQueue(self.context)
        raw_wg = int(getattr(dev, "max_work_group_size", 64) or 64)
        local_mem = int(getattr(dev, "local_mem_size", 16384) or 16384)
        max_by_local_mem = max(1, local_mem // 16)  # conservative headroom for FP64 scratch
        wg = 1
        limit = min(64, raw_wg, max_by_local_mem)
        while wg * 2 <= limit:
            wg *= 2
        self.reduce_wg_size = max(1, wg)
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", cl.CompilerWarning)
            self.program = cl.Program(self.context, _OPENCL_KERNEL_SOURCE).build()
        self.kernels = {name: cl.Kernel(self.program, name) for name in self._KERNEL_NAMES}
        self.lock = threading.RLock()


_CAPABILITIES_LOCK = threading.RLock()
_CACHED_CAPABILITIES: ComputeCapabilities | None = None
_OPENCL_RUNTIMES: dict[tuple[int, int], _OpenCLRuntime] = {}
_OPENCL_RUNTIMES_LOCK = threading.RLock()


def clear_compute_cache() -> None:
    """Reset cached hardware capabilities and compiled GPU runtime handles."""
    global _CACHED_CAPABILITIES
    with _CAPABILITIES_LOCK:
        _CACHED_CAPABILITIES = None
    with _OPENCL_RUNTIMES_LOCK:
        _OPENCL_RUNTIMES.clear()


def normalize_compute_backend(backend: str | None, *, env: Mapping[str, str] | None = None) -> str:
    """Normalize and validate requested compute backend name."""
    source = env if env is not None else os.environ
    raw = backend if backend is not None and str(backend).strip() else source.get(ENV_COMPUTE_BACKEND, "auto")
    normalized = str(raw).strip().lower()
    if normalized not in VALID_COMPUTE_BACKENDS:
        raise ValueError(
            f"Unsupported compute backend {raw!r}; expected one of {list(VALID_COMPUTE_BACKENDS)}."
        )
    return normalized


def normalize_gpu_device_selector(
    gpu_device: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return normalized GPU device selector string (default ``'auto'``)."""
    source = env if env is not None else os.environ
    raw = gpu_device if gpu_device is not None and str(gpu_device).strip() else source.get(ENV_GPU_DEVICE, "auto")
    text = str(raw).strip()
    return text or "auto"


def classify_gpu_device(
    name: str,
    vendor: str = "",
    platform_name: str = "",
    compute_units: int = 0,
    vram_mb: float = 0.0,
) -> tuple[bool, bool, bool]:
    """Classify a GPU as ``(is_discrete, is_integrated, is_nvidia)``.

    Integrated GPUs such as AMD ``gfx1036`` (1 CU on Ryzen 9950X3D) or Intel
    UHD/Iris are strictly identified as integrated even when they report large
    shared system memory.
    """
    del vram_mb  # Shared RAM on iGPUs must never fool discrete classification.
    combined = f"{name} {vendor} {platform_name}".lower()
    name_low = str(name).lower()

    is_nvidia_vendor = "nvidia" in combined or any(
        token in name_low for token in ("geforce", "rtx", "gtx", "quadro", "tesla", "titan", "blackwell")
    )
    if any(marker in combined for marker in _INTEGRATED_GPU_MARKERS):
        return (False, True, is_nvidia_vendor)
    if is_nvidia_vendor or any(marker in combined for marker in _NVIDIA_DISCRETE_MARKERS):
        return (True, False, True)
    if any(marker in combined for marker in _OTHER_DISCRETE_MARKERS):
        return (True, False, False)
    if compute_units > 0 and compute_units <= 2:
        # Low-CU non-NVIDIA GPUs (e.g. Ryzen RDNA2/3 iGPUs) are integrated.
        return (False, True, False)
    return (True, False, False)


def gpu_device_rank_key(
    device: GpuDeviceInfo,
    *,
    requested_backend: str = "auto",
) -> tuple[int, int, int, int, int, int, float, int]:
    """Strict lexicographic ranking key (higher is better).

    Order of precedence:
    1. Runtime smoke test succeeded (arch-incompatible builds never win).
    2. Discrete GPU strictly beats integrated GPU (never pick 1-CU ``gfx1036``).
    3. Discrete NVIDIA GPU strictly outranks other discrete GPUs.
    4. FP64 double-precision support.
    5. Backend tier matching requested backend (``cupy`` > ``torch`` > ``opencl``).
    6. Compute units / SMs.
    7. Effective VRAM (shared iGPU memory capped to 512 MiB).
    8. Lower device index tie-breaker.
    """
    if requested_backend == "opencl":
        backend_priority = 3 if device.backend == "opencl" else 0
    elif requested_backend == "cuda":
        backend_priority = 3 if device.backend == "cupy" else (2 if device.backend == "torch" else 0)
    else:
        backend_priority = {"cupy": 3, "torch": 2, "opencl": 1}.get(device.backend, 0)

    effective_vram = float(device.vram_mb) if device.is_discrete else min(float(device.vram_mb), 512.0)
    return (
        1 if device.smoke_test_ok else 0,
        1 if (device.is_discrete and not device.is_integrated) else 0,
        1 if (device.is_nvidia and device.is_discrete) else 0,
        1 if device.fp64_supported else 0,
        backend_priority,
        int(max(0, device.compute_units)),
        round(max(0.0, effective_vram), 1),
        -int(device.device_index),
    )


def _rank_score_float(device: GpuDeviceInfo, *, requested_backend: str = "auto") -> float:
    key = gpu_device_rank_key(device, requested_backend=requested_backend)
    return float(
        key[0] * 1_000_000.0
        + key[1] * 100_000.0
        + key[2] * 20_000.0
        + key[3] * 5_000.0
        + key[4] * 1_000.0
        + min(key[5], 500) * 10.0
        + min(key[6], 65_536.0) / 100.0
    )


def rank_gpu_devices(
    devices: list[GpuDeviceInfo] | tuple[GpuDeviceInfo, ...],
    *,
    requested_backend: str = "auto",
) -> list[GpuDeviceInfo]:
    """Return devices sorted strictly from highest to lowest priority."""
    ordered = sorted(
        devices,
        key=lambda dev: gpu_device_rank_key(dev, requested_backend=requested_backend),
        reverse=True,
    )
    scored: list[GpuDeviceInfo] = []
    for dev in ordered:
        score = _rank_score_float(dev, requested_backend=requested_backend)
        scored.append(
            GpuDeviceInfo(
                backend=dev.backend,
                device_id=dev.device_id,
                platform_index=dev.platform_index,
                device_index=dev.device_index,
                platform_name=dev.platform_name,
                name=dev.name,
                vendor=dev.vendor,
                device_type=dev.device_type,
                is_discrete=dev.is_discrete,
                is_integrated=dev.is_integrated,
                is_nvidia=dev.is_nvidia,
                compute_units=dev.compute_units,
                vram_mb=dev.vram_mb,
                fp64_supported=dev.fp64_supported,
                cuda_arch=dev.cuda_arch,
                smoke_test_ok=dev.smoke_test_ok,
                smoke_test_error=dev.smoke_test_error,
                rank_score=score,
            )
        )
    return scored


def _cpu_info() -> tuple[int, int, str, float]:
    logical = int(os.cpu_count() or 1)
    physical = max(1, logical // 2) if logical > 1 else 1
    ram_gb = 0.0
    try:
        import psutil

        phys = psutil.cpu_count(logical=False)
        if phys and phys > 0:
            physical = int(phys)
        logi = psutil.cpu_count(logical=True)
        if logi and logi > 0:
            logical = int(logi)
        ram_gb = float(psutil.virtual_memory().total) / (1024.0 ** 3)
    except Exception:
        pass
    brand = platform.processor() or platform.machine() or "CPU"
    return physical, logical, brand, ram_gb


def _available_memory_gb() -> tuple[float, float]:
    """Return ``(avail_phys_gb, avail_commit_gb)`` dynamically from the OS."""
    avail_phys = 0.0
    avail_commit = 0.0
    try:
        import psutil

        avail_phys = float(psutil.virtual_memory().available) / (1024.0 ** 3)
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                avail_phys = float(stat.ullAvailPhys) / (1024.0 ** 3)
                avail_commit = float(stat.ullAvailPageFile) / (1024.0 ** 3)
        except Exception:
            pass
    if avail_commit <= 0.0:
        avail_commit = avail_phys
    return avail_phys, avail_commit


def resolve_process_pool_workers(
    workers: int,
    *,
    is_auto: bool = True,
    n_tasks: int | None = None,
    avail_phys_gb: float | None = None,
    avail_commit_gb: float | None = None,
) -> int:
    """Dynamically cap ``ProcessPoolExecutor`` size using live memory headroom.

    Prevents OS virtual-commit exhaustion (e.g., Windows ``ERROR_COMMITMENT_LIMIT``)
    when spawning Python scientific worker processes on hosts with active workloads.
    """
    resolved = max(1, int(workers))
    if n_tasks is not None:
        resolved = max(1, min(resolved, max(1, int(n_tasks))))
    if not is_auto or resolved <= 1:
        return resolved

    if avail_phys_gb is None or avail_commit_gb is None:
        det_phys, det_commit = _available_memory_gb()
        phys = det_phys if avail_phys_gb is None else float(avail_phys_gb)
        commit = det_commit if avail_commit_gb is None else float(avail_commit_gb)
    else:
        phys = float(avail_phys_gb)
        commit = float(avail_commit_gb)

    if os.name == "nt":
        # On Windows, ERROR_COMMITMENT_LIMIT ("paging file too small") is governed
        # by virtual commit headroom (ullAvailPageFile), whereas ullAvailPhys can
        # dip transiently due to reclaimable OS standby cache.
        headroom = commit if commit > 0.0 else phys
    else:
        positive = [v for v in (phys, commit) if v > 0.0]
        headroom = min(positive) if positive else 0.0
    if headroom > 0.0:
        reserve_gb = 4.0 if os.name == "nt" else 2.0
        per_worker_gb = 1.5 if os.name == "nt" else 0.75
        mem_cap = max(1, int(max(0.0, headroom - reserve_gb) // per_worker_gb))
        resolved = min(resolved, mem_cap)
    return max(1, resolved)


def _probe_cupy_devices() -> tuple[bool, list[GpuDeviceInfo], list[str]]:
    devices: list[GpuDeviceInfo] = []
    notes: list[str] = []
    if "cupy" not in sys.modules and importlib.util.find_spec("cupy") is None:
        return False, devices, notes
    try:
        import cupy as cp  # type: ignore[import-not-found]
    except Exception:
        return False, devices, notes

    try:
        count = int(cp.cuda.runtime.getDeviceCount())
    except Exception as exc:
        notes.append(f"CuPy installed but CUDA runtime unavailable: {exc}")
        return False, devices, notes

    any_ok = False
    for idx in range(count):
        try:
            props = cp.cuda.runtime.getDeviceProperties(idx)
            raw_name = props.get("name", f"CUDA Device {idx}")
            name = raw_name.decode("utf-8", errors="replace") if isinstance(raw_name, (bytes, bytearray)) else str(raw_name)
            vram_mb = float(props.get("totalGlobalMem", 0)) / (1024.0 ** 2)
            cus = int(props.get("multiProcessorCount", 0))
            major = int(props.get("major", 0))
            minor = int(props.get("minor", 0))
            cuda_arch = f"sm_{major}{minor}" if major > 0 else None
            is_discrete, is_integrated, is_nvidia = classify_gpu_device(
                name, vendor="NVIDIA", platform_name="CUDA", compute_units=cus, vram_mb=vram_mb
            )
            smoke_ok = False
            smoke_err: str | None = None
            try:
                with cp.cuda.Device(idx):
                    arr = cp.linspace(0.1, 1.0, 16, dtype=cp.float64)
                    val = float(cp.sum(cp.sin(arr)).get())
                    if math.isfinite(val):
                        smoke_ok = True
                        any_ok = True
                    else:
                        smoke_err = "CuPy FP64 smoke test returned non-finite result"
            except Exception as exc:
                smoke_err = f"CuPy kernel smoke test failed ({cuda_arch or 'unknown'}): {exc}"
                notes.append(smoke_err)
            devices.append(
                GpuDeviceInfo(
                    backend="cupy",
                    device_id=f"cuda:{idx}",
                    platform_index=None,
                    device_index=idx,
                    platform_name="NVIDIA CUDA (CuPy)",
                    name=name,
                    vendor="NVIDIA",
                    device_type="gpu",
                    is_discrete=is_discrete,
                    is_integrated=is_integrated,
                    is_nvidia=is_nvidia,
                    compute_units=cus,
                    vram_mb=vram_mb,
                    fp64_supported=True,
                    cuda_arch=cuda_arch,
                    smoke_test_ok=smoke_ok,
                    smoke_test_error=smoke_err,
                )
            )
        except Exception as exc:
            notes.append(f"Failed probing CuPy device {idx}: {exc}")
    return any_ok, devices, notes


def _torch_wheel_is_cpu_only() -> bool:
    """Fast (~3 ms) check avoiding multi-second import of CPU-only PyTorch wheels."""
    if "torch" in sys.modules:
        return False
    spec = importlib.util.find_spec("torch")
    if spec is None:
        return True
    origin = spec.origin
    if not origin:
        return False
    version_file = Path(origin).parent / "version.py"
    if not version_file.is_file():
        return False
    try:
        text = version_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    has_cuda_none = re.search(r"^\s*cuda(?:\s*:\s*[^=]+)?\s*=\s*None\s*$", text, re.MULTILINE) is not None
    has_hip_none = re.search(r"^\s*hip(?:\s*:\s*[^=]+)?\s*=\s*None\s*$", text, re.MULTILINE) is not None
    return has_cuda_none and has_hip_none


def _probe_torch_cuda_devices() -> tuple[bool, list[GpuDeviceInfo], list[str]]:
    devices: list[GpuDeviceInfo] = []
    notes: list[str] = []
    if _torch_wheel_is_cpu_only():
        return False, devices, notes
    try:
        import torch  # type: ignore[import-not-found]
    except Exception:
        return False, devices, notes

    try:
        if not torch.cuda.is_available():
            return False, devices, notes
        count = int(torch.cuda.device_count())
    except Exception as exc:
        notes.append(f"PyTorch CUDA probe failed: {exc}")
        return False, devices, notes

    any_ok = False
    for idx in range(count):
        try:
            props = torch.cuda.get_device_properties(idx)
            name = str(getattr(props, "name", f"CUDA Device {idx}"))
            vram_mb = float(getattr(props, "total_memory", 0)) / (1024.0 ** 2)
            cus = int(getattr(props, "multi_processor_count", 0))
            major = int(getattr(props, "major", 0))
            minor = int(getattr(props, "minor", 0))
            cuda_arch = f"sm_{major}{minor}" if major > 0 else None
            is_discrete, is_integrated, is_nvidia = classify_gpu_device(
                name, vendor="NVIDIA", platform_name="CUDA", compute_units=cus, vram_mb=vram_mb
            )
            smoke_ok = False
            smoke_err: str | None = None
            try:
                # Runtime kernel smoke test: catches Blackwell sm_120 mismatch on cu124/cu126 builds!
                t = torch.linspace(0.1, 1.0, 16, device=f"cuda:{idx}", dtype=torch.float64)
                val = float(torch.sin(t).sum().item())
                if math.isfinite(val):
                    smoke_ok = True
                    any_ok = True
                else:
                    smoke_err = "PyTorch CUDA FP64 smoke test returned non-finite result"
            except Exception as exc:
                smoke_err = f"PyTorch CUDA kernel smoke test failed ({cuda_arch or 'unknown'}): {exc}"
                notes.append(smoke_err)
            devices.append(
                GpuDeviceInfo(
                    backend="torch",
                    device_id=f"cuda:{idx}",
                    platform_index=None,
                    device_index=idx,
                    platform_name="NVIDIA CUDA (PyTorch)",
                    name=name,
                    vendor="NVIDIA",
                    device_type="gpu",
                    is_discrete=is_discrete,
                    is_integrated=is_integrated,
                    is_nvidia=is_nvidia,
                    compute_units=cus,
                    vram_mb=vram_mb,
                    fp64_supported=True,
                    cuda_arch=cuda_arch,
                    smoke_test_ok=smoke_ok,
                    smoke_test_error=smoke_err,
                )
            )
        except Exception as exc:
            notes.append(f"Failed probing PyTorch CUDA device {idx}: {exc}")
    return any_ok, devices, notes


def _get_opencl_runtime(platform_index: int, device_index: int) -> _OpenCLRuntime:
    key = (int(platform_index), int(device_index))
    with _OPENCL_RUNTIMES_LOCK:
        runtime = _OPENCL_RUNTIMES.get(key)
        if runtime is None:
            runtime = _OpenCLRuntime(key[0], key[1])
            _OPENCL_RUNTIMES[key] = runtime
        return runtime


def _smoke_test_opencl(platform_index: int, device_index: int) -> tuple[bool, str | None]:
    try:
        rt = _get_opencl_runtime(platform_index, device_index)
        cl = rt.cl
        x = np.linspace(0.1, 1.0, 16, dtype=np.float64)
        out = np.empty_like(x)
        with rt.lock:
            mf = cl.mem_flags
            x_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=x)
            out_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, out.nbytes)
            rt.kernels["smoke_test_fp64"](rt.queue, (x.size,), None, x_buf, out_buf, np.int32(x.size))
            cl.enqueue_copy(rt.queue, out, out_buf).wait()
        expected = np.sin(x) + 0.5 * np.cos(x)
        if np.all(np.isfinite(out)) and np.allclose(out, expected, rtol=1e-11, atol=1e-12):
            return True, None
        return False, "OpenCL FP64 smoke test numerical mismatch"
    except Exception as exc:
        return False, f"OpenCL FP64 smoke test failed: {exc}"


def _probe_opencl_devices() -> tuple[bool, list[GpuDeviceInfo], list[str]]:
    devices: list[GpuDeviceInfo] = []
    notes: list[str] = []
    try:
        import pyopencl as cl  # type: ignore[import-not-found]
    except Exception:
        return False, devices, notes

    try:
        platforms = cl.get_platforms()
    except Exception as exc:
        notes.append(f"PyOpenCL platform enumeration failed: {exc}")
        return False, devices, notes

    raw_candidates: list[GpuDeviceInfo] = []
    for p_idx, plat in enumerate(platforms):
        plat_name = str(getattr(plat, "name", f"OpenCL Platform {p_idx}")).strip()
        try:
            plat_devices = plat.get_devices()
        except Exception:
            continue
        for d_idx, dev in enumerate(plat_devices):
            try:
                is_gpu = bool(dev.type & cl.device_type.GPU)
                if not is_gpu:
                    continue
                name = str(getattr(dev, "name", f"OpenCL GPU {p_idx}:{d_idx}")).strip()
                vendor = str(getattr(dev, "vendor", "")).strip()
                cus = int(getattr(dev, "max_compute_units", 0) or 0)
                vram_mb = float(getattr(dev, "global_mem_size", 0) or 0) / (1024.0 ** 2)
                extensions = str(getattr(dev, "extensions", "") or "")
                fp64 = "cl_khr_fp64" in extensions
                is_discrete, is_integrated, is_nvidia = classify_gpu_device(
                    name, vendor=vendor, platform_name=plat_name, compute_units=cus, vram_mb=vram_mb
                )
                raw_candidates.append(
                    GpuDeviceInfo(
                        backend="opencl",
                        device_id=f"{p_idx}:{d_idx}",
                        platform_index=p_idx,
                        device_index=d_idx,
                        platform_name=plat_name,
                        name=name,
                        vendor=vendor,
                        device_type="gpu",
                        is_discrete=is_discrete,
                        is_integrated=is_integrated,
                        is_nvidia=is_nvidia,
                        compute_units=cus,
                        vram_mb=vram_mb,
                        fp64_supported=fp64,
                        cuda_arch=None,
                        smoke_test_ok=False,
                        smoke_test_error=None,
                    )
                )
            except Exception as exc:
                notes.append(f"Failed inspecting OpenCL device {p_idx}:{d_idx}: {exc}")

    # Smoke-test discrete FP64 GPUs immediately; avoid unnecessary JIT on 1-CU iGPUs
    # unless no discrete GPU exists.
    has_discrete = any(d.is_discrete and not d.is_integrated and d.fp64_supported for d in raw_candidates)
    any_ok = False
    for dev in raw_candidates:
        if not dev.fp64_supported:
            smoke_ok = False
            smoke_err = "Device lacks cl_khr_fp64 double-precision support"
        elif dev.is_integrated and has_discrete:
            smoke_ok = True
            smoke_err = "Skipped eager JIT on integrated GPU because discrete GPU is present"
        else:
            smoke_ok, smoke_err = _smoke_test_opencl(int(dev.platform_index or 0), dev.device_index)
            if smoke_ok:
                any_ok = True
            elif smoke_err:
                notes.append(f"OpenCL {dev.device_id} ({dev.name}): {smoke_err}")
        devices.append(
            GpuDeviceInfo(
                backend=dev.backend,
                device_id=dev.device_id,
                platform_index=dev.platform_index,
                device_index=dev.device_index,
                platform_name=dev.platform_name,
                name=dev.name,
                vendor=dev.vendor,
                device_type=dev.device_type,
                is_discrete=dev.is_discrete,
                is_integrated=dev.is_integrated,
                is_nvidia=dev.is_nvidia,
                compute_units=dev.compute_units,
                vram_mb=dev.vram_mb,
                fp64_supported=dev.fp64_supported,
                cuda_arch=dev.cuda_arch,
                smoke_test_ok=smoke_ok,
                smoke_test_error=smoke_err,
            )
        )
        if smoke_ok and dev.is_discrete:
            any_ok = True

    return any_ok, devices, notes


def detect_compute_capabilities(*, force_refresh: bool = False) -> ComputeCapabilities:
    """Thread-safe, cached probe of host CPU and GPU capabilities."""
    global _CACHED_CAPABILITIES
    with _CAPABILITIES_LOCK:
        if _CACHED_CAPABILITIES is not None and not force_refresh:
            return _CACHED_CAPABILITIES

        physical, logical, brand, ram_gb = _cpu_info()
        notes: list[str] = []
        cupy_ok, cupy_devs, cupy_notes = _probe_cupy_devices()
        torch_ok, torch_devs, torch_notes = _probe_torch_cuda_devices()
        ocl_ok, ocl_devs, ocl_notes = _probe_opencl_devices()
        notes.extend(cupy_notes)
        notes.extend(torch_notes)
        notes.extend(ocl_notes)

        all_devices = rank_gpu_devices([*cupy_devs, *torch_devs, *ocl_devs], requested_backend="auto")
        preferred = next(
            (dev for dev in all_devices if dev.smoke_test_ok and dev.is_discrete and not dev.is_integrated and dev.fp64_supported),
            None,
        )
        caps = ComputeCapabilities(
            cpu_physical_cores=physical,
            cpu_logical_threads=logical,
            cpu_brand=brand,
            ram_total_gb=ram_gb,
            cupy_available=cupy_ok,
            torch_cuda_available=torch_ok,
            pyopencl_available=ocl_ok,
            devices=tuple(all_devices),
            preferred_gpu=preferred,
            notes=tuple(notes),
        )
        _CACHED_CAPABILITIES = caps
        return caps


def resolve_workers(
    workers: int | str | None = None,
    n_tasks: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    physical_cores: int | None = None,
    ram_total_gb: float | None = None,
) -> int:
    """Resolve CPU worker count from explicit arg or ``SAXS_WORKERS``.

    ``auto`` derives workers dynamically from queried physical CPU cores
    (reserving 1-2 cores on higher-core CPUs so OS/parent orchestration remains
    responsive) and host RAM budget (~1.5 GiB per worker), then clamps to
    ``n_tasks`` when provided.
    """
    source = env if env is not None else os.environ
    raw: Any = workers
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = source.get(ENV_WORKERS, "auto")

    if isinstance(raw, bool):
        raise ValueError("workers must be 'auto' or a positive integer")
    if isinstance(raw, (int, np.integer)):
        resolved = int(raw)
        if resolved < 1:
            raise ValueError("workers must be >= 1")
    elif isinstance(raw, str):
        text = raw.strip().lower()
        if text == "auto":
            if physical_cores is None:
                cores, _logi, _brand, detected_ram = _cpu_info()
                eff_ram = ram_total_gb if ram_total_gb is not None else detected_ram
            else:
                cores = int(physical_cores)
                eff_ram = ram_total_gb
            if cores >= 12:
                resolved = cores - 2
            elif cores >= 6:
                resolved = cores - 1
            else:
                resolved = max(1, cores)
            if eff_ram is not None and float(eff_ram) > 0.0:
                ram_cap = max(1, int(float(eff_ram) // 1.5))
                resolved = min(resolved, ram_cap)
        else:
            if not re.fullmatch(r"\d+", text):
                raise ValueError(f"Invalid workers setting {raw!r}; expected 'auto' or a positive integer.")
            resolved = int(text)
            if resolved < 1:
                raise ValueError("workers must be >= 1")
    else:
        raise ValueError(f"Invalid workers setting {raw!r}; expected 'auto' or a positive integer.")

    if n_tasks is not None:
        task_count = max(1, int(n_tasks))
        return max(1, min(resolved, task_count))
    return max(1, resolved)


def pin_single_thread_blas() -> dict[str, str]:
    """Pin BLAS/OpenMP thread pools to 1 inside worker processes to avoid oversubscription."""
    applied: dict[str, str] = {}
    for var in _BLAS_THREAD_ENV_VARS:
        os.environ[var] = "1"
        applied[var] = "1"
    try:
        from threadpoolctl import threadpool_limits  # type: ignore[import-not-found]

        threadpool_limits(limits=1)
    except Exception:
        pass
    return applied


def _worker_process_initializer(compute_backend: str = "cpu", gpu_device: str = "auto") -> None:
    """Initializer for ``ProcessPoolExecutor`` worker processes."""
    pin_single_thread_blas()
    os.environ[ENV_COMPUTE_BACKEND] = compute_backend
    os.environ[ENV_GPU_DEVICE] = gpu_device


def _matches_gpu_selector(device: GpuDeviceInfo, selector: str) -> bool:
    sel = selector.strip().lower()
    if not sel or sel == "auto":
        return True
    if re.fullmatch(r"\d+:\d+", sel):
        p_str, d_str = sel.split(":", 1)
        return (
            device.backend == "opencl"
            and device.platform_index == int(p_str)
            and device.device_index == int(d_str)
        )
    if sel.startswith("cuda:"):
        idx_str = sel.split(":", 1)[1]
        if idx_str.isdigit():
            return device.backend in {"cupy", "torch"} and device.device_index == int(idx_str)
    if sel.isdigit() and len(sel) <= 2:
        return device.device_index == int(sel)
    haystack = f"{device.name} {device.platform_name} {device.vendor} {device.device_id}".lower()
    return sel in haystack


def resolve_compute_policy(
    backend: str | None = None,
    gpu_device: str | None = None,
    workers: int | str | None = None,
    *,
    n_tasks: int | None = None,
    capabilities: ComputeCapabilities | None = None,
    env: Mapping[str, str] | None = None,
) -> ComputePolicy:
    """Resolve effective compute backend, GPU device, and worker count.

    Never raises on unavailable or incompatible GPUs; falls back cleanly to CPU
    with an explicit ``fallback_reason``. When ``backend='cpu'``, returns
    immediately without probing GPU drivers or compiling OpenCL kernels.
    """
    req_backend = normalize_compute_backend(backend, env=env)
    req_gpu = normalize_gpu_device_selector(gpu_device, env=env)
    workers_req: int | str = workers if workers is not None else (env or os.environ).get(ENV_WORKERS, "auto")

    if req_backend == "cpu":
        if capabilities is not None:
            eff_workers = resolve_workers(
                workers,
                n_tasks=n_tasks,
                env=env,
                physical_cores=capabilities.cpu_physical_cores,
                ram_total_gb=capabilities.ram_total_gb,
            )
        else:
            eff_workers = resolve_workers(workers, n_tasks=n_tasks, env=env)
        return ComputePolicy(
            requested_backend=req_backend,
            resolved_backend="cpu",
            requested_gpu_device=req_gpu,
            selected_gpu=None,
            gpu_device_label=None,
            workers_requested=workers_req,
            workers=eff_workers,
            fallback_reason=None,
            fp64_available=True,
        )

    caps = capabilities if capabilities is not None else detect_compute_capabilities()
    eff_workers = resolve_workers(
        workers,
        n_tasks=n_tasks,
        env=env,
        physical_cores=caps.cpu_physical_cores,
        ram_total_gb=caps.ram_total_gb,
    )

    allowed_backends = {
        "auto": {"cupy", "torch", "opencl"},
        "gpu": {"cupy", "torch", "opencl"},
        "cuda": {"cupy", "torch"},
        "opencl": {"opencl"},
    }[req_backend]

    ranked = rank_gpu_devices(caps.devices, requested_backend=req_backend)
    explicit_selector = req_gpu.lower() != "auto"

    candidates = [
        dev
        for dev in ranked
        if dev.backend in allowed_backends
        and dev.smoke_test_ok
        and dev.fp64_supported
        and _matches_gpu_selector(dev, req_gpu)
    ]

    # Unless the user explicitly named an integrated GPU via SAXS_GPU_DEVICE,
    # NEVER pick an integrated 1-CU iGPU like AMD gfx1036!
    if not explicit_selector:
        discrete_candidates = [dev for dev in candidates if dev.is_discrete and not dev.is_integrated]
        candidates = discrete_candidates

    if candidates:
        chosen = candidates[0]
        # If an integrated GPU was explicitly requested and skipped eager JIT, verify it now.
        if (
            explicit_selector
            and chosen.backend == "opencl"
            and chosen.is_integrated
            and chosen.platform_index is not None
        ):
            ok, err = _smoke_test_opencl(chosen.platform_index, chosen.device_index)
            if not ok:
                return ComputePolicy(
                    requested_backend=req_backend,
                    resolved_backend="cpu",
                    requested_gpu_device=req_gpu,
                    selected_gpu=None,
                    gpu_device_label=None,
                    workers_requested=workers_req,
                    workers=eff_workers,
                    fallback_reason=f"Selected GPU {chosen.label()} failed OpenCL FP64 smoke test: {err}",
                    fp64_available=True,
                )
        return ComputePolicy(
            requested_backend=req_backend,
            resolved_backend=chosen.backend,
            requested_gpu_device=req_gpu,
            selected_gpu=chosen,
            gpu_device_label=chosen.label(),
            workers_requested=workers_req,
            workers=eff_workers,
            fallback_reason=None,
            fp64_available=chosen.fp64_supported,
        )

    reason = f"No usable FP64 discrete GPU matched backend={req_backend!r}, device={req_gpu!r}; fell back to CPU."
    return ComputePolicy(
        requested_backend=req_backend,
        resolved_backend="cpu",
        requested_gpu_device=req_gpu,
        selected_gpu=None,
        gpu_device_label=None,
        workers_requested=workers_req,
        workers=eff_workers,
        fallback_reason=reason,
        fp64_available=True,
    )


def _should_use_gpu(
    work_size: int,
    threshold: int,
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> tuple[bool, ComputePolicy | None, str | None]:
    req = normalize_compute_backend(backend)
    if req == "cpu" and not force_gpu:
        return False, None, "cpu_requested"
    if not force_gpu and work_size < threshold:
        return False, None, "below_gpu_threshold"
    effective_req = "gpu" if (force_gpu and req == "cpu") else req
    policy = resolve_compute_policy(effective_req, gpu_device)
    if policy.resolved_backend in {"cupy", "torch", "opencl"} and policy.selected_gpu is not None:
        return True, policy, None
    return False, policy, policy.fallback_reason or "no_usable_gpu"


# ---------------------------------------------------------------------------
# GPU-accelerated scientific numerical kernels (with seamless CPU fallback)
# ---------------------------------------------------------------------------


def gpu_sinc_kernel(
    q: np.ndarray,
    r: np.ndarray,
    *,
    dr: float | None = None,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> np.ndarray:
    """Compute the ``(N_q, N_r)`` ``sin(q*r)/(q*r)`` kernel matrix for P(r).

    Multiplies by ``dr`` when supplied. Accelerates via CuPy -> PyTorch CUDA ->
    PyOpenCL FP64 when ``N_q * N_r >= GPU_SINC_MIN_ELEMENTS`` or ``force_gpu=True``,
    falling back transparently to exact NumPy FP64.
    """
    q_arr = np.ascontiguousarray(np.asarray(q, dtype=np.float64).reshape(-1))
    r_arr = np.ascontiguousarray(np.asarray(r, dtype=np.float64).reshape(-1))
    scale = 1.0 if dr is None else float(dr)
    n_q, n_r = int(q_arr.size), int(r_arr.size)
    if n_q == 0 or n_r == 0:
        return np.empty((n_q, n_r), dtype=np.float64)

    use_gpu, policy, cpu_reason = _should_use_gpu(
        n_q * n_r,
        GPU_SINC_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(q_arr)) and np.all(np.isfinite(r_arr)):
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        q_g = cp.asarray(q_arr)
                        r_g = cp.asarray(r_arr)
                        qr = cp.outer(q_g, r_g)
                        out = cp.where(cp.abs(qr) > 1e-12, cp.sin(qr) / cp.where(cp.abs(qr) > 1e-12, qr, 1.0), 1.0)
                        if scale != 1.0:
                            out *= scale
                        res = cp.asnumpy(out)
                    _record_gpu_execution("sinc_kernel", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    q_t = torch.as_tensor(q_arr, dtype=torch.float64, device=device_str)
                    r_t = torch.as_tensor(r_arr, dtype=torch.float64, device=device_str)
                    qr = torch.outer(q_t, r_t)
                    safe_qr = torch.where(torch.abs(qr) > 1e-12, qr, torch.ones_like(qr))
                    out = torch.where(torch.abs(qr) > 1e-12, torch.sin(safe_qr) / safe_qr, torch.ones_like(qr))
                    if scale != 1.0:
                        out = out * scale
                    res = out.cpu().numpy()
                    _record_gpu_execution("sinc_kernel", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    out = np.empty((n_q, n_r), dtype=np.float64)
                    with rt.lock:
                        mf = cl.mem_flags
                        q_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=q_arr)
                        r_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=r_arr)
                        out_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, out.nbytes)
                        rt.kernels["sinc_kernel_matrix"](
                            rt.queue,
                            (n_q * n_r,),
                            None,
                            q_buf,
                            r_buf,
                            out_buf,
                            np.int32(n_q),
                            np.int32(n_r),
                            np.float64(scale),
                        )
                        cl.enqueue_copy(rt.queue, out, out_buf).wait()
                    _record_gpu_execution("sinc_kernel", policy.resolved_backend, policy.gpu_device_label)
                    return out
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:sinc_kernel:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "sinc_kernel",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        qr = np.outer(q_arr, r_arr)
        kernel = np.ones_like(qr)
        nonzero = np.abs(qr) > 1e-12
        kernel[nonzero] = np.sin(qr[nonzero]) / qr[nonzero]
        if scale != 1.0:
            kernel *= scale
    return kernel


def gpu_matvec(
    matrix: np.ndarray,
    vector: np.ndarray,
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> np.ndarray:
    """Compute FP64 matrix-vector product ``A @ x`` on GPU or CPU."""
    a_arr = np.ascontiguousarray(np.asarray(matrix, dtype=np.float64))
    x_arr = np.ascontiguousarray(np.asarray(vector, dtype=np.float64).reshape(-1))
    if a_arr.ndim != 2 or a_arr.shape[1] != x_arr.size:
        raise ValueError("Incompatible shapes for matrix-vector product")
    m, n = a_arr.shape
    use_gpu, policy, cpu_reason = _should_use_gpu(
        m * n,
        GPU_MATVEC_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(a_arr)) and np.all(np.isfinite(x_arr)):
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        res = cp.asnumpy(cp.asarray(a_arr) @ cp.asarray(x_arr))
                    _record_gpu_execution("matvec", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    res = (
                        torch.as_tensor(a_arr, dtype=torch.float64, device=device_str)
                        @ torch.as_tensor(x_arr, dtype=torch.float64, device=device_str)
                    ).cpu().numpy()
                    _record_gpu_execution("matvec", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    y = np.empty(m, dtype=np.float64)
                    with rt.lock:
                        mf = cl.mem_flags
                        a_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=a_arr)
                        x_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=x_arr)
                        y_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, y.nbytes)
                        rt.kernels["matvec_fp64"](rt.queue, (m,), None, a_buf, x_buf, y_buf, np.int32(m), np.int32(n))
                        cl.enqueue_copy(rt.queue, y, y_buf).wait()
                    _record_gpu_execution("matvec", policy.resolved_backend, policy.gpu_device_label)
                    return y
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:matvec:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "matvec",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    with np.errstate(over="ignore", invalid="ignore"):
        return a_arr @ x_arr


def gpu_normal_equations(
    matrix: np.ndarray,
    rhs: np.ndarray,
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute normal-equation matrices ``(A^T A, A^T b)`` in FP64 on GPU or CPU."""
    a_arr = np.ascontiguousarray(np.asarray(matrix, dtype=np.float64))
    b_arr = np.ascontiguousarray(np.asarray(rhs, dtype=np.float64).reshape(-1))
    if a_arr.ndim != 2 or a_arr.shape[0] != b_arr.size:
        raise ValueError("Incompatible shapes for normal equations")
    m, n = a_arr.shape
    use_gpu, policy, cpu_reason = _should_use_gpu(
        m * n * max(1, n),
        GPU_NORMAL_EQ_MIN_OPS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(a_arr)) and np.all(np.isfinite(b_arr)):
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        ag = cp.asarray(a_arr)
                        bg = cp.asarray(b_arr)
                        res = cp.asnumpy(ag.T @ ag), cp.asnumpy(ag.T @ bg)
                    _record_gpu_execution("normal_equations", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    at = torch.as_tensor(a_arr, dtype=torch.float64, device=device_str)
                    bt = torch.as_tensor(b_arr, dtype=torch.float64, device=device_str)
                    res = (at.T @ at).cpu().numpy(), (at.T @ bt).cpu().numpy()
                    _record_gpu_execution("normal_equations", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    ata = np.empty((n, n), dtype=np.float64)
                    atb = np.empty(n, dtype=np.float64)
                    a_t = np.ascontiguousarray(a_arr.T)
                    with rt.lock:
                        mf = cl.mem_flags
                        a_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=a_arr)
                        ata_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, ata.nbytes)
                        rt.kernels["gram_ata_fp64"](rt.queue, (n * n,), None, a_buf, ata_buf, np.int32(m), np.int32(n))
                        at_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=a_t)
                        b_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=b_arr)
                        atb_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, atb.nbytes)
                        rt.kernels["matvec_fp64"](rt.queue, (n,), None, at_buf, b_buf, atb_buf, np.int32(n), np.int32(m))
                        cl.enqueue_copy(rt.queue, ata, ata_buf)
                        cl.enqueue_copy(rt.queue, atb, atb_buf).wait()
                    _record_gpu_execution("normal_equations", policy.resolved_backend, policy.gpu_device_label)
                    return ata, atb
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:normal_equations:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "normal_equations",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    with np.errstate(over="ignore", invalid="ignore"):
        return a_arr.T @ a_arr, a_arr.T @ b_arr


def _trapezoid_weights(q: np.ndarray) -> np.ndarray:
    n = int(q.size)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    if n == 1:
        return np.zeros(1, dtype=np.float64)
    w = np.empty(n, dtype=np.float64)
    w[0] = 0.5 * (q[1] - q[0])
    if n > 2:
        w[1:-1] = 0.5 * (q[2:] - q[:-2])
    w[-1] = 0.5 * (q[-1] - q[-2])
    return w


def gpu_cosine_transform(
    q: np.ndarray,
    intensity: np.ndarray,
    r: np.ndarray,
    *,
    weighted: np.ndarray | None = None,
    denom: float | None = None,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> tuple[np.ndarray, float]:
    """Compute normalized 1D correlation cosine transform ``gamma(r)``.

    Evaluates::

        gamma(r) = int_q (q^2 * I(q) * cos(q * r) dq) / int_q (q^2 * I(q) dq)

    using exact trapezoidal integration weights in FP64. Returns ``(gamma, denom)``.
    """
    q_arr = np.ascontiguousarray(np.asarray(q, dtype=np.float64).reshape(-1))
    r_arr = np.ascontiguousarray(np.asarray(r, dtype=np.float64).reshape(-1))
    if weighted is None:
        i_arr = np.ascontiguousarray(np.asarray(intensity, dtype=np.float64).reshape(-1))
        with np.errstate(over="ignore", invalid="ignore"):
            w_signal = (q_arr ** 2) * i_arr
    else:
        w_signal = np.ascontiguousarray(np.asarray(weighted, dtype=np.float64).reshape(-1))

    if q_arr.size < 2 or r_arr.size == 0 or not np.all(np.isfinite(w_signal)):
        return np.full(r_arr.shape, np.nan, dtype=np.float64), float("nan")

    w_trap = _trapezoid_weights(q_arr)
    with np.errstate(over="ignore", invalid="ignore"):
        weighted_trap = np.ascontiguousarray(w_signal * w_trap, dtype=np.float64)
        norm_denom = float(np.sum(weighted_trap)) if denom is None else float(denom)

    if not (np.isfinite(norm_denom) and norm_denom != 0.0 and np.all(np.isfinite(weighted_trap))):
        return np.full(r_arr.shape, np.nan, dtype=np.float64), norm_denom

    inv_denom = 1.0 / norm_denom
    n_q, n_r = int(q_arr.size), int(r_arr.size)
    use_gpu, policy, cpu_reason = _should_use_gpu(
        n_q * n_r,
        GPU_COSINE_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(q_arr)) and np.all(np.isfinite(r_arr)):
            try:
                dev = policy.selected_gpu
                vram_budget_elems = max(1, resolve_gpu_vram_budget_bytes(dev) // 8)
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        q_g = cp.asarray(q_arr)
                        wt_g = cp.asarray(weighted_trap)
                        r_g = cp.asarray(r_arr)
                        chunk = max(1, min(n_r, vram_budget_elems // max(1, n_q)))
                        out_g = cp.empty(n_r, dtype=cp.float64)
                        for start in range(0, n_r, chunk):
                            stop = min(n_r, start + chunk)
                            out_g[start:stop] = (cp.cos(cp.outer(r_g[start:stop], q_g)) @ wt_g) * inv_denom
                        res = cp.asnumpy(out_g)
                    _record_gpu_execution("cosine_transform", policy.resolved_backend, policy.gpu_device_label)
                    return res, norm_denom
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    q_t = torch.as_tensor(q_arr, dtype=torch.float64, device=device_str)
                    wt_t = torch.as_tensor(weighted_trap, dtype=torch.float64, device=device_str)
                    r_t = torch.as_tensor(r_arr, dtype=torch.float64, device=device_str)
                    chunk = max(1, min(n_r, vram_budget_elems // max(1, n_q)))
                    out_t = torch.empty(n_r, dtype=torch.float64, device=device_str)
                    for start in range(0, n_r, chunk):
                        stop = min(n_r, start + chunk)
                        out_t[start:stop] = (torch.cos(torch.outer(r_t[start:stop], q_t)) @ wt_t) * inv_denom
                    res = out_t.cpu().numpy()
                    _record_gpu_execution("cosine_transform", policy.resolved_backend, policy.gpu_device_label)
                    return res, norm_denom
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    gamma = np.empty(n_r, dtype=np.float64)
                    with rt.lock:
                        mf = cl.mem_flags
                        q_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=q_arr)
                        wt_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=weighted_trap)
                        r_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=r_arr)
                        g_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, gamma.nbytes)
                        wg = rt.reduce_wg_size
                        if wg >= 2 and n_q >= 128:
                            rt.kernels["cosine_transform_reduce_fp64"](
                                rt.queue,
                                (n_r * wg,),
                                (wg,),
                                q_buf,
                                wt_buf,
                                r_buf,
                                g_buf,
                                np.int32(n_q),
                                np.int32(n_r),
                                np.float64(inv_denom),
                                cl.LocalMemory(wg * 8),
                            )
                        else:
                            rt.kernels["cosine_transform_fp64"](
                                rt.queue,
                                (n_r,),
                                None,
                                q_buf,
                                wt_buf,
                                r_buf,
                                g_buf,
                                np.int32(n_q),
                                np.int32(n_r),
                                np.float64(inv_denom),
                            )
                        cl.enqueue_copy(rt.queue, gamma, g_buf).wait()
                    _record_gpu_execution("cosine_transform", policy.resolved_backend, policy.gpu_device_label)
                    return gamma, norm_denom
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:cosine_transform:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "cosine_transform",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    # Vectorized chunked CPU fallback (identical to trapezoidal rule without Python per-r overhead).
    gamma_cpu = np.full(n_r, np.nan, dtype=np.float64)
    chunk = max(1, min(n_r, 4_000_000 // max(1, n_q)))
    with np.errstate(over="ignore", invalid="ignore"):
        for start in range(0, n_r, chunk):
            stop = min(n_r, start + chunk)
            vals = (np.cos(np.outer(r_arr[start:stop], q_arr)) @ weighted_trap) * inv_denom
            gamma_cpu[start:stop] = np.where(np.isfinite(vals), vals, np.nan)
    return gamma_cpu, norm_denom


gpu_correlation_kernel = gpu_cosine_transform


def gpu_bootstrap_linear_batch(
    x: np.ndarray,
    y: np.ndarray,
    idx_matrix: np.ndarray,
    weights: np.ndarray | None = None,
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate ``B`` bootstrap linear fits ``y = slope * x + intercept`` in parallel.

    Parameters
    ----------
    x, y:
        1D FP64 data vectors of equal length ``N_base``.
    idx_matrix:
        2D integer index matrix of shape ``(B, N_sample)`` with entries in ``[0, N_base)``.
    weights:
        Optional 1D non-negative weights aligned with ``x`` and ``y``.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        ``(slopes, intercepts, r2_values)`` each of shape ``(B,)`` in FP64.
        Degenerate resamples (zero x variance) return ``NaN``.
    """
    x_arr = np.ascontiguousarray(np.asarray(x, dtype=np.float64).reshape(-1))
    y_arr = np.ascontiguousarray(np.asarray(y, dtype=np.float64).reshape(-1))
    idx_arr = np.ascontiguousarray(np.asarray(idx_matrix, dtype=np.int32))
    if x_arr.size != y_arr.size:
        raise ValueError("x and y must have equal length")
    if idx_arr.ndim != 2:
        raise ValueError("idx_matrix must be 2D of shape (n_samples, n_points)")
    n_samples, n_points = idx_arr.shape
    if n_samples == 0 or n_points == 0:
        empty = np.empty(n_samples, dtype=np.float64)
        empty.fill(np.nan)
        return empty.copy(), empty.copy(), empty.copy()
    if idx_arr.min() < 0 or idx_arr.max() >= x_arr.size:
        raise IndexError("idx_matrix contains out-of-range point indices")

    has_weights = weights is not None
    if has_weights:
        w_arr = np.ascontiguousarray(np.asarray(weights, dtype=np.float64).reshape(-1))
        if w_arr.size != x_arr.size:
            raise ValueError("weights must match x and y length")
    else:
        w_arr = np.ones(1, dtype=np.float64)

    use_gpu, policy, cpu_reason = _should_use_gpu(
        n_samples * n_points,
        GPU_BOOTSTRAP_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        try:
            dev = policy.selected_gpu
            if policy.resolved_backend == "cupy":
                import cupy as cp  # type: ignore[import-not-found]

                with cp.cuda.Device(dev.device_index):
                    xg = cp.asarray(x_arr)[cp.asarray(idx_arr)]
                    yg = cp.asarray(y_arr)[cp.asarray(idx_arr)]
                    wg = cp.asarray(w_arr)[cp.asarray(idx_arr)] if has_weights else cp.ones_like(xg)
                    sw = cp.sum(wg, axis=1)
                    mx = cp.sum(wg * xg, axis=1) / cp.where(sw > 0.0, sw, 1.0)
                    my = cp.sum(wg * yg, axis=1) / cp.where(sw > 0.0, sw, 1.0)
                    dx = xg - mx[:, None]
                    dy = yg - my[:, None]
                    sxx = cp.sum(wg * dx * dx, axis=1)
                    sxy = cp.sum(wg * dx * dy, axis=1)
                    syy = cp.sum(wg * dy * dy, axis=1)
                    x_min = cp.min(xg, axis=1)
                    x_max = cp.max(xg, axis=1)
                    x_span_ok = (x_max - x_min) > (1e-15 * cp.maximum(1.0, cp.maximum(cp.abs(x_min), cp.abs(x_max))))
                    var_tol = 1e-24 * sw * cp.maximum(1.0, mx * mx)
                    valid = (sw > 0.0) & x_span_ok & (sxx > var_tol)
                    safe_sxx = cp.where(valid, sxx, 1.0)
                    slopes = cp.where(valid, sxy / safe_sxx, cp.nan)
                    intercepts = cp.where(valid, my - slopes * mx, cp.nan)
                    resid = yg - (slopes[:, None] * xg + intercepts[:, None])
                    sse = cp.sum(wg * resid * resid, axis=1)
                    y_tol = 1e-24 * sw * cp.maximum(1.0, my * my)
                    r2 = cp.where(valid, cp.where(syy > y_tol, 1.0 - sse / cp.where(syy > y_tol, syy, 1.0), 1.0), cp.nan)
                    res = cp.asnumpy(slopes), cp.asnumpy(intercepts), cp.asnumpy(r2)
                _record_gpu_execution("bootstrap_linear_batch", policy.resolved_backend, policy.gpu_device_label)
                return res
            if policy.resolved_backend == "torch":
                import torch  # type: ignore[import-not-found]

                device_str = f"cuda:{dev.device_index}"
                idx_t = torch.as_tensor(idx_arr, dtype=torch.long, device=device_str)
                xt = torch.as_tensor(x_arr, dtype=torch.float64, device=device_str)[idx_t]
                yt = torch.as_tensor(y_arr, dtype=torch.float64, device=device_str)[idx_t]
                wt = torch.as_tensor(w_arr, dtype=torch.float64, device=device_str)[idx_t] if has_weights else torch.ones_like(xt)
                sw = wt.sum(dim=1)
                safe_sw = torch.where(sw > 0.0, sw, torch.ones_like(sw))
                mx = (wt * xt).sum(dim=1) / safe_sw
                my = (wt * yt).sum(dim=1) / safe_sw
                dx = xt - mx.unsqueeze(1)
                dy = yt - my.unsqueeze(1)
                sxx = (wt * dx * dx).sum(dim=1)
                sxy = (wt * dx * dy).sum(dim=1)
                syy = (wt * dy * dy).sum(dim=1)
                x_min = xt.amin(dim=1)
                x_max = xt.amax(dim=1)
                x_span_ok = (x_max - x_min) > (1e-15 * torch.clamp(torch.maximum(x_min.abs(), x_max.abs()), min=1.0))
                var_tol = 1e-24 * sw * torch.clamp(mx * mx, min=1.0)
                valid = (sw > 0.0) & x_span_ok & (sxx > var_tol)
                nan_t = torch.full_like(sxx, float("nan"))
                safe_sxx = torch.where(valid, sxx, torch.ones_like(sxx))
                slopes = torch.where(valid, sxy / safe_sxx, nan_t)
                intercepts = torch.where(valid, my - slopes * mx, nan_t)
                resid = yt - (slopes.unsqueeze(1) * xt + intercepts.unsqueeze(1))
                sse = (wt * resid * resid).sum(dim=1)
                y_tol = 1e-24 * sw * torch.clamp(my * my, min=1.0)
                safe_syy = torch.where(syy > y_tol, syy, torch.ones_like(syy))
                r2 = torch.where(valid, torch.where(syy > y_tol, 1.0 - sse / safe_syy, torch.ones_like(syy)), nan_t)
                res = slopes.cpu().numpy(), intercepts.cpu().numpy(), r2.cpu().numpy()
                _record_gpu_execution("bootstrap_linear_batch", policy.resolved_backend, policy.gpu_device_label)
                return res
            if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                cl = rt.cl
                slopes = np.empty(n_samples, dtype=np.float64)
                intercepts = np.empty(n_samples, dtype=np.float64)
                r2 = np.empty(n_samples, dtype=np.float64)
                with rt.lock:
                    mf = cl.mem_flags
                    x_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=x_arr)
                    y_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=y_arr)
                    w_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=w_arr)
                    i_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=idx_arr)
                    s_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, slopes.nbytes)
                    c_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, intercepts.nbytes)
                    r_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, r2.nbytes)
                    rt.kernels["bootstrap_linear_batch_fp64"](
                        rt.queue,
                        (n_samples,),
                        None,
                        x_buf,
                        y_buf,
                        w_buf,
                        i_buf,
                        s_buf,
                        c_buf,
                        r_buf,
                        np.int32(n_samples),
                        np.int32(n_points),
                        np.int32(1 if has_weights else 0),
                    )
                    cl.enqueue_copy(rt.queue, slopes, s_buf)
                    cl.enqueue_copy(rt.queue, intercepts, c_buf)
                    cl.enqueue_copy(rt.queue, r2, r_buf).wait()
                _record_gpu_execution("bootstrap_linear_batch", policy.resolved_backend, policy.gpu_device_label)
                return slopes, intercepts, r2
        except Exception as exc:
            runtime_error = f"runtime_gpu_fallback:bootstrap_linear_batch:{type(exc).__name__}: {exc}"

    _record_cpu_execution(
        "bootstrap_linear_batch",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    # Vectorized NumPy FP64 fallback
    xs = x_arr[idx_arr]
    ys = y_arr[idx_arr]
    ws = w_arr[idx_arr] if has_weights else np.ones_like(xs)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        sw = np.sum(ws, axis=1)
        safe_sw = np.where(sw > 0.0, sw, 1.0)
        mx = np.sum(ws * xs, axis=1) / safe_sw
        my = np.sum(ws * ys, axis=1) / safe_sw
        dx = xs - mx[:, None]
        dy = ys - my[:, None]
        sxx = np.sum(ws * dx * dx, axis=1)
        sxy = np.sum(ws * dx * dy, axis=1)
        syy = np.sum(ws * dy * dy, axis=1)
        x_min = np.min(xs, axis=1)
        x_max = np.max(xs, axis=1)
        x_span_ok = (x_max - x_min) > (1e-15 * np.maximum(1.0, np.maximum(np.abs(x_min), np.abs(x_max))))
        var_tol = 1e-24 * sw * np.maximum(1.0, mx * mx)
        valid = (sw > 0.0) & x_span_ok & (sxx > var_tol)
        safe_sxx = np.where(valid, sxx, 1.0)
        slopes = np.where(valid, sxy / safe_sxx, np.nan)
        intercepts = np.where(valid, my - slopes * mx, np.nan)
        resid = ys - (slopes[:, None] * xs + intercepts[:, None])
        sse = np.sum(ws * resid * resid, axis=1)
        y_tol = 1e-24 * sw * np.maximum(1.0, my * my)
        safe_syy = np.where(syy > y_tol, syy, 1.0)
        r2 = np.where(valid, np.where(syy > y_tol, 1.0 - sse / safe_syy, 1.0), np.nan)
    return slopes, intercepts, r2


def gpu_pairwise_distances(
    x: np.ndarray,
    y: np.ndarray | None = None,
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> np.ndarray:
    """Compute exact pairwise Euclidean distances between rows of ``x`` and ``y``."""
    x_arr = np.ascontiguousarray(np.asarray(x, dtype=np.float64))
    y_arr = x_arr if y is None else np.ascontiguousarray(np.asarray(y, dtype=np.float64))
    if x_arr.ndim != 2 or y_arr.ndim != 2 or x_arr.shape[1] != y_arr.shape[1]:
        raise ValueError("x and y must be 2D matrices with matching feature dimension")
    n_x, dim = x_arr.shape
    n_y = y_arr.shape[0]
    if n_x == 0 or n_y == 0:
        return np.empty((n_x, n_y), dtype=np.float64)

    use_gpu, policy, cpu_reason = _should_use_gpu(
        n_x * n_y * max(1, dim),
        GPU_PAIRWISE_MIN_OPS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(x_arr)) and np.all(np.isfinite(y_arr)):
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        xg = cp.asarray(x_arr)
                        yg = cp.asarray(y_arr)
                        diff = xg[:, None, :] - yg[None, :, :]
                        res = cp.asnumpy(cp.sqrt(cp.sum(diff * diff, axis=2)))
                    _record_gpu_execution("pairwise_distances", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    xt = torch.as_tensor(x_arr, dtype=torch.float64, device=device_str)
                    yt = torch.as_tensor(y_arr, dtype=torch.float64, device=device_str)
                    res = torch.cdist(xt, yt, p=2.0).cpu().numpy()
                    _record_gpu_execution("pairwise_distances", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    dist = np.empty((n_x, n_y), dtype=np.float64)
                    with rt.lock:
                        mf = cl.mem_flags
                        x_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=x_arr)
                        y_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=y_arr)
                        d_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, dist.nbytes)
                        rt.kernels["pairwise_euclidean_fp64"](
                            rt.queue,
                            (n_x * n_y,),
                            None,
                            x_buf,
                            y_buf,
                            d_buf,
                            np.int32(n_x),
                            np.int32(n_y),
                            np.int32(dim),
                        )
                        cl.enqueue_copy(rt.queue, dist, d_buf).wait()
                    _record_gpu_execution("pairwise_distances", policy.resolved_backend, policy.gpu_device_label)
                    return dist
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:pairwise_distances:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "pairwise_distances",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    return np.linalg.norm(x_arr[:, None, :] - y_arr[None, :, :], axis=2)


def gpu_svd_or_pca(
    matrix: np.ndarray,
    *,
    n_components: int | None = None,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute thin SVD ``(U, S, Vt)`` with optional GPU acceleration.

    For OpenCL, builds the smaller Gram matrix (``A A^T`` or ``A^T A``) on GPU
    in FP64 and solves the exact symmetric eigenproblem, enforcing deterministic
    singular-vector signs (largest-magnitude entry in each left vector positive).
    """
    a_arr = np.ascontiguousarray(np.asarray(matrix, dtype=np.float64))
    if a_arr.ndim != 2:
        raise ValueError("matrix must be 2D")
    m, n = a_arr.shape
    k_full = min(m, n)
    k = k_full if n_components is None else max(1, min(int(n_components), k_full))
    if m == 0 or n == 0:
        return np.empty((m, 0), dtype=np.float64), np.empty(0, dtype=np.float64), np.empty((0, n), dtype=np.float64)

    use_gpu, policy, cpu_reason = _should_use_gpu(
        m * n,
        GPU_SVD_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if np.all(np.isfinite(a_arr)):
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "cupy":
                    import cupy as cp  # type: ignore[import-not-found]

                    with cp.cuda.Device(dev.device_index):
                        u_g, s_g, vt_g = cp.linalg.svd(cp.asarray(a_arr), full_matrices=False)
                        res = cp.asnumpy(u_g[:, :k]), cp.asnumpy(s_g[:k]), cp.asnumpy(vt_g[:k, :])
                    _record_gpu_execution("svd_or_pca", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "torch":
                    import torch  # type: ignore[import-not-found]

                    device_str = f"cuda:{dev.device_index}"
                    u_t, s_t, vt_t = torch.linalg.svd(
                        torch.as_tensor(a_arr, dtype=torch.float64, device=device_str), full_matrices=False
                    )
                    res = u_t[:, :k].cpu().numpy(), s_t[:k].cpu().numpy(), vt_t[:k, :].cpu().numpy()
                    _record_gpu_execution("svd_or_pca", policy.resolved_backend, policy.gpu_device_label)
                    return res
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    if m <= n:
                        gram = np.empty((m, m), dtype=np.float64)
                        with rt.lock:
                            mf = cl.mem_flags
                            a_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=a_arr)
                            g_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, gram.nbytes)
                            rt.kernels["gram_aat_fp64"](rt.queue, (m * m,), None, a_buf, g_buf, np.int32(m), np.int32(n))
                            cl.enqueue_copy(rt.queue, gram, g_buf).wait()
                        eigvals, eigvecs = np.linalg.eigh(gram)
                        order = np.argsort(eigvals)[::-1]
                        eigvals = np.maximum(eigvals[order], 0.0)
                        s_full = np.sqrt(eigvals)
                        u_full = eigvecs[:, order]
                        # Deterministic sign convention
                        for col in range(k):
                            pivot = int(np.argmax(np.abs(u_full[:, col])))
                            if u_full[pivot, col] < 0.0:
                                u_full[:, col] = -u_full[:, col]
                        u_k = u_full[:, :k]
                        s_k = s_full[:k]
                        vt_k = np.zeros((k, n), dtype=np.float64)
                        pos = s_k > 1e-15 * max(1.0, float(s_k[0]) if s_k.size else 1.0)
                        if np.any(pos):
                            vt_k[pos] = (u_k[:, pos].T @ a_arr) / s_k[pos, None]
                        _record_gpu_execution("svd_or_pca", policy.resolved_backend, policy.gpu_device_label)
                        return u_k, s_k, vt_k
                    else:
                        gram = np.empty((n, n), dtype=np.float64)
                        with rt.lock:
                            mf = cl.mem_flags
                            a_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=a_arr)
                            g_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, gram.nbytes)
                            rt.kernels["gram_ata_fp64"](rt.queue, (n * n,), None, a_buf, g_buf, np.int32(m), np.int32(n))
                            cl.enqueue_copy(rt.queue, gram, g_buf).wait()
                        eigvals, eigvecs = np.linalg.eigh(gram)
                        order = np.argsort(eigvals)[::-1]
                        eigvals = np.maximum(eigvals[order], 0.0)
                        s_full = np.sqrt(eigvals)
                        v_full = eigvecs[:, order]
                        s_k = s_full[:k]
                        v_k = v_full[:, :k]
                        u_k = np.zeros((m, k), dtype=np.float64)
                        pos = s_k > 1e-15 * max(1.0, float(s_k[0]) if s_k.size else 1.0)
                        if np.any(pos):
                            u_k[:, pos] = (a_arr @ v_k[:, pos]) / s_k[None, pos]
                        for col in range(k):
                            pivot = int(np.argmax(np.abs(u_k[:, col])))
                            if u_k[pivot, col] < 0.0:
                                u_k[:, col] = -u_k[:, col]
                                v_k[:, col] = -v_k[:, col]
                        _record_gpu_execution("svd_or_pca", policy.resolved_backend, policy.gpu_device_label)
                        return u_k, s_k, v_k.T
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:svd_or_pca:{type(exc).__name__}: {exc}"
        else:
            cpu_reason = "non_finite_input"

    _record_cpu_execution(
        "svd_or_pca",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    u, s, vt = np.linalg.svd(a_arr, full_matrices=False)
    return u[:, :k], s[:k], vt[:k, :]


def _eval_model_grid_cpu(
    model_name: str,
    q: np.ndarray,
    target: np.ndarray,
    inv_sigma: np.ndarray,
    params: np.ndarray,
    log_residual: bool,
) -> np.ndarray:
    """Vectorized NumPy FP64 reference evaluator for batched model screening."""
    n_cand = params.shape[0]
    costs = np.full(n_cand, np.inf, dtype=np.float64)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        if model_name in {"teubner_strey", "teubner_strey_log"}:
            if model_name == "teubner_strey":
                d_val = np.maximum(params[:, 0:1], 1e-12)
                xi_val = np.maximum(params[:, 1:2], 1e-12)
                sc = params[:, 2:3]
                bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
            else:
                sc = np.exp(np.clip(params[:, 0:1], -700.0, 700.0))
                d_val = np.maximum(params[:, 1:2], 1e-12)
                xi_val = np.maximum(params[:, 2:3], 1e-12)
                bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
            k2 = (2.0 * np.pi / d_val) ** 2
            inv_xi2 = 1.0 / (xi_val ** 2)
            a2 = (k2 + inv_xi2) ** 2
            q2 = (q ** 2)[None, :]
            denom = np.maximum((q2 - k2 + inv_xi2) ** 2 + 4.0 * k2 * inv_xi2, 1e-30)
            pred = sc * (a2 / denom) + bkg
        elif model_name == "sphere":
            qr = np.maximum(params[:, 0:1], 1e-12) * q[None, :]
            safe_qr = np.where(np.abs(qr) > 1e-8, qr, 1.0)
            amp = np.where(np.abs(qr) > 1e-8, 3.0 * (np.sin(safe_qr) - safe_qr * np.cos(safe_qr)) / (safe_qr ** 3), 1.0)
            pred = params[:, 1:2] * (amp ** 2) + params[:, 2:3]
        elif model_name == "gaussian_chain":
            x = (np.maximum(params[:, 0:1], 1e-12) * q[None, :]) ** 2
            safe_x = np.where(x > 1e-8, x, 1.0)
            form = np.where(x > 1e-8, 2.0 * (np.exp(-safe_x) + safe_x - 1.0) / (safe_x ** 2), 1.0)
            pred = params[:, 1:2] * form + params[:, 2:3]
        elif model_name == "dab":
            x = np.maximum(params[:, 0:1], 1e-12) * q[None, :]
            pred = params[:, 1:2] / ((1.0 + x ** 2) ** 2) + params[:, 2:3]
        elif model_name == "mass_fractal":
            dim = np.clip(params[:, 0:1], 1.0, 3.0)
            cutoff = np.maximum(params[:, 1:2], 1e-12)
            qv = np.maximum(q, 1e-12)[None, :]
            pred = params[:, 2:3] * ((qv ** 2 + (1.0 / cutoff) ** 2) ** (-0.5 * dim)) + params[:, 3:4]
        elif model_name == "surface_fractal":
            sdim = np.clip(params[:, 0:1], 2.0, 3.0)
            qv = np.maximum(q, 1e-12)[None, :]
            pred = params[:, 1:2] * (qv ** (-(6.0 - sdim))) + params[:, 2:3]
        elif model_name == "core_shell_sphere":
            r_core = np.maximum(params[:, 0:1], 1e-12)
            r_tot = r_core + np.maximum(params[:, 1:2], 1e-12)
            v_core = r_core ** 3
            v_tot = r_tot ** 3
            norm = np.maximum(v_tot ** 2, 1e-24)
            qc = r_core * q[None, :]
            qt = r_tot * q[None, :]
            sqc = np.where(np.abs(qc) > 1e-8, qc, 1.0)
            sqt = np.where(np.abs(qt) > 1e-8, qt, 1.0)
            ac = np.where(np.abs(qc) > 1e-8, 3.0 * (np.sin(sqc) - sqc * np.cos(sqc)) / (sqc ** 3), 1.0)
            at = np.where(np.abs(qt) > 1e-8, 3.0 * (np.sin(sqt) - sqt * np.cos(sqt)) / (sqt ** 3), 1.0)
            amp = params[:, 2:3] * v_core * ac + params[:, 3:4] * (v_tot * at - v_core * ac)
            pred = params[:, 4:5] * ((amp ** 2) / norm) + params[:, 5:6]
        else:
            from app.core.shape_models import evaluate_model

            for idx in range(n_cand):
                try:
                    pred_row = np.asarray(evaluate_model(model_name, q, params[idx].tolist()), dtype=np.float64)
                    val_row = np.log(np.maximum(pred_row, 1e-30)) if log_residual else pred_row
                    resid = (val_row - target) * inv_sigma
                    val_cost = float(np.sum(resid * resid))
                    costs[idx] = val_cost if math.isfinite(val_cost) else np.inf
                except Exception:
                    costs[idx] = np.inf
            return costs

        val = np.log(np.maximum(pred, 1e-30)) if log_residual else pred
        resid = (val - target[None, :]) * inv_sigma[None, :]
        costs = np.sum(resid * resid, axis=1)
        costs = np.where(np.isfinite(costs), costs, np.inf)
    return costs


def gpu_screen_model_grid(
    model_name: str,
    q: np.ndarray,
    observed: np.ndarray,
    candidate_params: np.ndarray,
    *,
    sigma: np.ndarray | None = None,
    log_residual: bool = False,
    backend: str | None = None,
    gpu_device: str | None = None,
    force_gpu: bool = False,
) -> np.ndarray:
    """Evaluate residual sum-of-squares for a batch of candidate parameter vectors.

    Used to pre-screen multi-start parameter grids on GPU before SciPy nonlinear
    refinement in ``spinodal_analysis.py`` and ``model_fitting.py``.
    """
    q_arr = np.ascontiguousarray(np.asarray(q, dtype=np.float64).reshape(-1))
    obs_arr = np.ascontiguousarray(np.asarray(observed, dtype=np.float64).reshape(-1))
    params_arr = np.ascontiguousarray(np.asarray(candidate_params, dtype=np.float64))
    if params_arr.ndim != 2:
        raise ValueError("candidate_params must be a 2D array of shape (n_candidates, n_params)")
    n_cand, n_params = params_arr.shape
    n_q = int(q_arr.size)
    if n_cand == 0 or n_q == 0:
        return np.empty(n_cand, dtype=np.float64)
    if obs_arr.size != n_q:
        raise ValueError("q and observed must have equal length")

    if sigma is not None:
        sig_arr = np.ascontiguousarray(np.asarray(sigma, dtype=np.float64).reshape(-1))
        if sig_arr.size != n_q:
            raise ValueError("sigma must have the same length as q")
        inv_sigma = np.ascontiguousarray(1.0 / np.maximum(sig_arr, 1e-30), dtype=np.float64)
    else:
        inv_sigma = np.ones(n_q, dtype=np.float64)

    target = np.ascontiguousarray(np.log(np.maximum(obs_arr, 1e-30)) if log_residual else obs_arr, dtype=np.float64)
    model_code = _MODEL_CODE_MAP.get(model_name)

    use_gpu, policy, cpu_reason = _should_use_gpu(
        n_cand * n_q,
        GPU_GRID_MIN_ELEMENTS,
        backend=backend,
        gpu_device=gpu_device,
        force_gpu=force_gpu,
    )
    runtime_error: str | None = None
    if use_gpu and policy is not None and policy.selected_gpu is not None:
        if model_code is None:
            cpu_reason = "unsupported_gpu_model"
        elif not (np.all(np.isfinite(q_arr)) and np.all(np.isfinite(target)) and np.all(np.isfinite(params_arr))):
            cpu_reason = "non_finite_input"
        else:
            try:
                dev = policy.selected_gpu
                if policy.resolved_backend == "opencl" and dev.platform_index is not None:
                    rt = _get_opencl_runtime(dev.platform_index, dev.device_index)
                    cl = rt.cl
                    costs = np.empty(n_cand, dtype=np.float64)
                    with rt.lock:
                        mf = cl.mem_flags
                        q_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=q_arr)
                        t_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=target)
                        s_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=inv_sigma)
                        p_buf = cl.Buffer(rt.context, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=params_arr)
                        c_buf = cl.Buffer(rt.context, mf.WRITE_ONLY, costs.nbytes)
                        wg = rt.reduce_wg_size
                        if wg >= 2 and n_cand <= 1024 and n_q >= 256:
                            rt.kernels["screen_model_grid_reduce_fp64"](
                                rt.queue,
                                (n_cand * wg,),
                                (wg,),
                                q_buf,
                                t_buf,
                                s_buf,
                                p_buf,
                                c_buf,
                                np.int32(n_cand),
                                np.int32(n_q),
                                np.int32(n_params),
                                np.int32(model_code),
                                np.int32(1 if log_residual else 0),
                                cl.LocalMemory(wg * 8),
                            )
                        else:
                            rt.kernels["screen_model_grid_fp64"](
                                rt.queue,
                                (n_cand,),
                                None,
                                q_buf,
                                t_buf,
                                s_buf,
                                p_buf,
                                c_buf,
                                np.int32(n_cand),
                                np.int32(n_q),
                                np.int32(n_params),
                                np.int32(model_code),
                                np.int32(1 if log_residual else 0),
                            )
                        cl.enqueue_copy(rt.queue, costs, c_buf).wait()
                    _record_gpu_execution("screen_model_grid", policy.resolved_backend, policy.gpu_device_label)
                    return np.where(np.isfinite(costs), costs, np.inf)
                if policy.resolved_backend in {"cupy", "torch"}:
                    if policy.resolved_backend == "cupy":
                        import cupy as cp  # type: ignore[import-not-found]

                        with cp.cuda.Device(dev.device_index):
                            xp = cp
                            qg = xp.asarray(q_arr)
                            tg = xp.asarray(target)
                            isg = xp.asarray(inv_sigma)
                            pg = xp.asarray(params_arr)
                            costs_g = _eval_model_grid_xp(xp, model_name, qg, tg, isg, pg, log_residual)
                            if costs_g is not None:
                                out_c = cp.asnumpy(costs_g)
                                _record_gpu_execution("screen_model_grid", policy.resolved_backend, policy.gpu_device_label)
                                return np.where(np.isfinite(out_c), out_c, np.inf)
                    else:
                        import torch  # type: ignore[import-not-found]

                        device_str = f"cuda:{dev.device_index}"
                        qt = torch.as_tensor(q_arr, dtype=torch.float64, device=device_str)
                        tt = torch.as_tensor(target, dtype=torch.float64, device=device_str)
                        ist = torch.as_tensor(inv_sigma, dtype=torch.float64, device=device_str)
                        pt = torch.as_tensor(params_arr, dtype=torch.float64, device=device_str)
                        costs_t = _eval_model_grid_torch(torch, model_name, qt, tt, ist, pt, log_residual)
                        if costs_t is not None:
                            out_c = costs_t.cpu().numpy()
                            _record_gpu_execution("screen_model_grid", policy.resolved_backend, policy.gpu_device_label)
                            return np.where(np.isfinite(out_c), out_c, np.inf)
            except Exception as exc:
                runtime_error = f"runtime_gpu_fallback:screen_model_grid:{type(exc).__name__}: {exc}"

    _record_cpu_execution(
        "screen_model_grid",
        reason=cpu_reason,
        below_threshold=(cpu_reason == "below_gpu_threshold"),
        runtime_error=runtime_error,
    )
    return _eval_model_grid_cpu(model_name, q_arr, target, inv_sigma, params_arr, log_residual)


def _eval_model_grid_xp(xp: Any, model_name: str, q: Any, target: Any, inv_sigma: Any, params: Any, log_residual: bool) -> Any:
    if model_name in {"teubner_strey", "teubner_strey_log"}:
        if model_name == "teubner_strey":
            d_val = xp.maximum(params[:, 0:1], 1e-12)
            xi_val = xp.maximum(params[:, 1:2], 1e-12)
            sc = params[:, 2:3]
            bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
        else:
            sc = xp.exp(xp.clip(params[:, 0:1], -700.0, 700.0))
            d_val = xp.maximum(params[:, 1:2], 1e-12)
            xi_val = xp.maximum(params[:, 2:3], 1e-12)
            bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
        k2 = (2.0 * xp.pi / d_val) ** 2
        inv_xi2 = 1.0 / (xi_val ** 2)
        a2 = (k2 + inv_xi2) ** 2
        q2 = (q ** 2)[None, :]
        denom = xp.maximum((q2 - k2 + inv_xi2) ** 2 + 4.0 * k2 * inv_xi2, 1e-30)
        pred = sc * (a2 / denom) + bkg
    elif model_name == "sphere":
        qr = xp.maximum(params[:, 0:1], 1e-12) * q[None, :]
        safe_qr = xp.where(xp.abs(qr) > 1e-8, qr, 1.0)
        amp = xp.where(xp.abs(qr) > 1e-8, 3.0 * (xp.sin(safe_qr) - safe_qr * xp.cos(safe_qr)) / (safe_qr ** 3), 1.0)
        pred = params[:, 1:2] * (amp ** 2) + params[:, 2:3]
    elif model_name == "gaussian_chain":
        x = (xp.maximum(params[:, 0:1], 1e-12) * q[None, :]) ** 2
        safe_x = xp.where(x > 1e-8, x, 1.0)
        form = xp.where(x > 1e-8, 2.0 * (xp.exp(-safe_x) + safe_x - 1.0) / (safe_x ** 2), 1.0)
        pred = params[:, 1:2] * form + params[:, 2:3]
    elif model_name == "dab":
        x = xp.maximum(params[:, 0:1], 1e-12) * q[None, :]
        pred = params[:, 1:2] / ((1.0 + x ** 2) ** 2) + params[:, 2:3]
    elif model_name == "mass_fractal":
        dim = xp.clip(params[:, 0:1], 1.0, 3.0)
        cutoff = xp.maximum(params[:, 1:2], 1e-12)
        qv = xp.maximum(q, 1e-12)[None, :]
        pred = params[:, 2:3] * ((qv ** 2 + (1.0 / cutoff) ** 2) ** (-0.5 * dim)) + params[:, 3:4]
    elif model_name == "surface_fractal":
        sdim = xp.clip(params[:, 0:1], 2.0, 3.0)
        qv = xp.maximum(q, 1e-12)[None, :]
        pred = params[:, 1:2] * (qv ** (-(6.0 - sdim))) + params[:, 2:3]
    else:
        return None
    val = xp.log(xp.maximum(pred, 1e-30)) if log_residual else pred
    resid = (val - target[None, :]) * inv_sigma[None, :]
    return xp.sum(resid * resid, axis=1)


def _eval_model_grid_torch(torch: Any, model_name: str, q: Any, target: Any, inv_sigma: Any, params: Any, log_residual: bool) -> Any:
    if model_name in {"teubner_strey", "teubner_strey_log"}:
        if model_name == "teubner_strey":
            d_val = torch.clamp(params[:, 0:1], min=1e-12)
            xi_val = torch.clamp(params[:, 1:2], min=1e-12)
            sc = params[:, 2:3]
            bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
        else:
            sc = torch.exp(torch.clamp(params[:, 0:1], min=-700.0, max=700.0))
            d_val = torch.clamp(params[:, 1:2], min=1e-12)
            xi_val = torch.clamp(params[:, 2:3], min=1e-12)
            bkg = params[:, 3:4] if params.shape[1] > 3 else 0.0
        k2 = (2.0 * math.pi / d_val) ** 2
        inv_xi2 = 1.0 / (xi_val ** 2)
        a2 = (k2 + inv_xi2) ** 2
        q2 = (q ** 2).unsqueeze(0)
        denom = torch.clamp((q2 - k2 + inv_xi2) ** 2 + 4.0 * k2 * inv_xi2, min=1e-30)
        pred = sc * (a2 / denom) + bkg
    elif model_name == "sphere":
        qr = torch.clamp(params[:, 0:1], min=1e-12) * q.unsqueeze(0)
        mask = torch.abs(qr) > 1e-8
        safe_qr = torch.where(mask, qr, torch.ones_like(qr))
        amp = torch.where(mask, 3.0 * (torch.sin(safe_qr) - safe_qr * torch.cos(safe_qr)) / (safe_qr ** 3), torch.ones_like(qr))
        pred = params[:, 1:2] * (amp ** 2) + params[:, 2:3]
    elif model_name == "gaussian_chain":
        x = (torch.clamp(params[:, 0:1], min=1e-12) * q.unsqueeze(0)) ** 2
        mask = x > 1e-8
        safe_x = torch.where(mask, x, torch.ones_like(x))
        form = torch.where(mask, 2.0 * (torch.exp(-safe_x) + safe_x - 1.0) / (safe_x ** 2), torch.ones_like(x))
        pred = params[:, 1:2] * form + params[:, 2:3]
    elif model_name == "dab":
        x = torch.clamp(params[:, 0:1], min=1e-12) * q.unsqueeze(0)
        pred = params[:, 1:2] / ((1.0 + x ** 2) ** 2) + params[:, 2:3]
    elif model_name == "mass_fractal":
        dim = torch.clamp(params[:, 0:1], min=1.0, max=3.0)
        cutoff = torch.clamp(params[:, 1:2], min=1e-12)
        qv = torch.clamp(q, min=1e-12).unsqueeze(0)
        pred = params[:, 2:3] * ((qv ** 2 + (1.0 / cutoff) ** 2) ** (-0.5 * dim)) + params[:, 3:4]
    elif model_name == "surface_fractal":
        sdim = torch.clamp(params[:, 0:1], min=2.0, max=3.0)
        qv = torch.clamp(q, min=1e-12).unsqueeze(0)
        pred = params[:, 1:2] * (qv ** (-(6.0 - sdim))) + params[:, 2:3]
    else:
        return None
    val = torch.log(torch.clamp(pred, min=1e-30)) if log_residual else pred
    resid = (val - target.unsqueeze(0)) * inv_sigma.unsqueeze(0)
    return torch.sum(resid * resid, dim=1)


# ---------------------------------------------------------------------------
# Hardware diagnostics & live GPU/CPU benchmark helpers (CLI & UI friendly)
# ---------------------------------------------------------------------------


def hardware_summary(
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    workers: int | str | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe hardware and active compute policy summary."""
    caps = detect_compute_capabilities()
    policy = resolve_compute_policy(backend=backend, gpu_device=gpu_device, workers=workers, capabilities=caps)
    return {
        "schema_version": 1,
        "env": {
            ENV_COMPUTE_BACKEND: os.environ.get(ENV_COMPUTE_BACKEND, "auto"),
            ENV_GPU_DEVICE: os.environ.get(ENV_GPU_DEVICE, "auto"),
            ENV_WORKERS: os.environ.get(ENV_WORKERS, "auto"),
        },
        "capabilities": caps.to_dict(),
        "policy": policy.to_dict(),
    }


def format_hardware_banner(
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    workers: int | str | None = None,
) -> str:
    """Short, UI-friendly one-line hardware summary without importing Qt."""
    info = hardware_summary(backend=backend, gpu_device=gpu_device, workers=workers)
    caps = info["capabilities"]
    pol = info["policy"]
    gpu_text = pol["gpu_device_label"] or "CPU only"
    return (
        f"Compute: {pol['resolved_backend'].upper()} ({gpu_text}) | "
        f"CPU: {caps['cpu_physical_cores']}C/{caps['cpu_logical_threads']}T | "
        f"Batch workers: {pol['workers']}"
    )


def run_compute_benchmark(
    *,
    backend: str | None = None,
    gpu_device: str | None = None,
    scale: str = "standard",
) -> dict[str, Any]:
    """Run live GPU vs CPU benchmarks across all core SAXS numerical kernels."""
    caps = detect_compute_capabilities()
    policy = resolve_compute_policy(backend=backend, gpu_device=gpu_device, capabilities=caps)
    gpu_active = policy.resolved_backend in {"cupy", "torch", "opencl"}

    if scale == "quick":
        n_q_pr, n_r_pr = 1024, 160
        n_q_corr, n_r_corr = 2048, 256
        n_boot, n_pts_boot = 1000, 256
        n_cand_ts, n_q_ts = 1024, 512
        n_dist, dim_dist = 256, 64
    else:
        n_q_pr, n_r_pr = 2048, 256
        n_q_corr, n_r_corr = 4096, 512
        n_boot, n_pts_boot = 2500, 512
        n_cand_ts, n_q_ts = 2048, 1024
        n_dist, dim_dist = 512, 128

    rng = np.random.default_rng(20261201)
    benchmarks: list[dict[str, Any]] = []

    def _bench(name: str, cpu_fn, gpu_fn) -> dict[str, Any]:
        # Warmup once on GPU so JIT compilation doesn't distort kernel runtime
        cpu_ref = cpu_fn()
        if gpu_active:
            _ = gpu_fn()
        t0 = time.perf_counter()
        cpu_out = cpu_fn()
        cpu_ms = (time.perf_counter() - t0) * 1000.0
        actual_backend = "cpu"
        gpu_ops = 0
        if gpu_active:
            with track_compute_execution() as bench_stats:
                t1 = time.perf_counter()
                gpu_out = gpu_fn()
                gpu_ms = (time.perf_counter() - t1) * 1000.0
            gpu_ops = bench_stats.gpu_ops_executed
            actual_backend = (bench_stats.actual_gpu_backend or policy.resolved_backend) if gpu_ops > 0 else "cpu"
            if isinstance(cpu_out, tuple):
                diffs = [float(np.nanmax(np.abs(np.asarray(a) - np.asarray(b)))) for a, b in zip(cpu_out, gpu_out)]
                max_diff = max(diffs) if diffs else 0.0
            else:
                max_diff = float(np.nanmax(np.abs(np.asarray(cpu_out) - np.asarray(gpu_out))))
            speedup = cpu_ms / max(gpu_ms, 1e-6)
        else:
            gpu_ms = None
            max_diff = 0.0
            speedup = None
        del cpu_ref
        return {
            "kernel": name,
            "cpu_ms": round(cpu_ms, 3),
            "gpu_ms": None if gpu_ms is None else round(gpu_ms, 3),
            "speedup": None if speedup is None else round(speedup, 2),
            "max_abs_diff": max_diff,
            "gpu_backend": actual_backend,
            "gpu_ops_executed": gpu_ops,
        }

    # 1. P(r) sinc kernel
    q_pr = np.linspace(0.005, 0.5, n_q_pr, dtype=np.float64)
    r_pr = np.linspace(0.0, 200.0, n_r_pr, dtype=np.float64)
    dr = float(r_pr[1] - r_pr[0])
    benchmarks.append(
        _bench(
            f"pr_sinc_kernel_{n_q_pr}x{n_r_pr}",
            lambda: gpu_sinc_kernel(q_pr, r_pr, dr=dr, backend="cpu"),
            lambda: gpu_sinc_kernel(q_pr, r_pr, dr=dr, backend=policy.resolved_backend, gpu_device=gpu_device, force_gpu=True),
        )
    )

    # 2. K(r) cosine correlation transform
    q_c = np.linspace(0.005, 1.0, n_q_corr, dtype=np.float64)
    i_c = 10.0 * np.exp(-((q_c - 0.15) / 0.03) ** 2) + 0.1 * (q_c ** -2.0)
    r_c = np.linspace(0.0, 250.0, n_r_corr, dtype=np.float64)
    benchmarks.append(
        _bench(
            f"correlation_cosine_{n_q_corr}x{n_r_corr}",
            lambda: gpu_cosine_transform(q_c, i_c, r_c, backend="cpu")[0],
            lambda: gpu_cosine_transform(q_c, i_c, r_c, backend=policy.resolved_backend, gpu_device=gpu_device, force_gpu=True)[0],
        )
    )

    # 3. Batched bootstrap linear regression
    xb = np.linspace(0.0001, 0.04, n_pts_boot, dtype=np.float64)
    yb = 4.2 - 120.0 * xb + rng.normal(0.0, 0.02, size=n_pts_boot)
    idx_b = rng.integers(0, n_pts_boot, size=(n_boot, n_pts_boot), dtype=np.int32)
    benchmarks.append(
        _bench(
            f"bootstrap_linear_{n_boot}x{n_pts_boot}",
            lambda: gpu_bootstrap_linear_batch(xb, yb, idx_b, backend="cpu"),
            lambda: gpu_bootstrap_linear_batch(xb, yb, idx_b, backend=policy.resolved_backend, gpu_device=gpu_device, force_gpu=True),
        )
    )

    # 4. Batched Teubner-Strey seed grid screening
    q_ts = np.linspace(0.05, 1.8, n_q_ts, dtype=np.float64)
    k2 = (2.0 * np.pi / 30.0) ** 2
    ix2 = 1.0 / (14.0 ** 2)
    obs_ts = 25.0 * ((k2 + ix2) ** 2) / (((q_ts ** 2) - k2 + ix2) ** 2 + 4.0 * k2 * ix2) + 0.05
    cand_ts = np.column_stack(
        [
            rng.uniform(10.0, 80.0, size=n_cand_ts),
            rng.uniform(4.0, 40.0, size=n_cand_ts),
            rng.uniform(5.0, 60.0, size=n_cand_ts),
            rng.uniform(0.0, 0.5, size=n_cand_ts),
        ]
    )
    benchmarks.append(
        _bench(
            f"teubner_strey_grid_{n_cand_ts}x{n_q_ts}",
            lambda: gpu_screen_model_grid("teubner_strey", q_ts, obs_ts, cand_ts, log_residual=True, backend="cpu"),
            lambda: gpu_screen_model_grid(
                "teubner_strey",
                q_ts,
                obs_ts,
                cand_ts,
                log_residual=True,
                backend=policy.resolved_backend,
                gpu_device=gpu_device,
                force_gpu=True,
            ),
        )
    )

    # 5. Pairwise Euclidean distance matrix
    xm = rng.normal(size=(n_dist, dim_dist))
    benchmarks.append(
        _bench(
            f"pairwise_euclidean_{n_dist}x{n_dist}x{dim_dist}",
            lambda: gpu_pairwise_distances(xm, xm, backend="cpu"),
            lambda: gpu_pairwise_distances(xm, xm, backend=policy.resolved_backend, gpu_device=gpu_device, force_gpu=True),
        )
    )

    return {
        "schema_version": 1,
        "hardware": hardware_summary(backend=backend, gpu_device=gpu_device),
        "benchmarks": benchmarks,
    }


__all__ = [
    "ComputeCapabilities",
    "ComputeExecutionStats",
    "ComputePolicy",
    "ENV_COMPUTE_BACKEND",
    "ENV_GPU_DEVICE",
    "ENV_WORKERS",
    "GPU_BOOTSTRAP_MIN_ELEMENTS",
    "GPU_COSINE_MIN_ELEMENTS",
    "GPU_GRID_MIN_ELEMENTS",
    "GPU_MATVEC_MIN_ELEMENTS",
    "GPU_NORMAL_EQ_MIN_OPS",
    "GPU_PAIRWISE_MIN_OPS",
    "GPU_SINC_MIN_ELEMENTS",
    "GPU_SVD_MIN_ELEMENTS",
    "GpuDeviceInfo",
    "VALID_COMPUTE_BACKENDS",
    "classify_gpu_device",
    "clear_compute_cache",
    "current_compute_tracker",
    "detect_compute_capabilities",
    "format_hardware_banner",
    "gpu_bootstrap_linear_batch",
    "gpu_correlation_kernel",
    "gpu_cosine_transform",
    "gpu_device_rank_key",
    "gpu_matvec",
    "gpu_normal_equations",
    "gpu_pairwise_distances",
    "gpu_screen_model_grid",
    "gpu_sinc_kernel",
    "gpu_svd_or_pca",
    "hardware_summary",
    "normalize_compute_backend",
    "normalize_gpu_device_selector",
    "pin_single_thread_blas",
    "rank_gpu_devices",
    "resolve_compute_policy",
    "resolve_gpu_vram_budget_bytes",
    "resolve_gpu_worker_limit",
    "resolve_process_pool_workers",
    "resolve_workers",
    "run_compute_benchmark",
    "track_compute_execution",
]
