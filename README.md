# sas_curve_analyzer

[English](#english) | [简体中文](#简体中文)

![status](https://img.shields.io/badge/status-active-brightgreen)
![python](https://img.shields.io/badge/python-3.x-blue)
![platform](https://img.shields.io/badge/platform-Windows-lightgrey)
![license](https://img.shields.io/badge/license-MIT-green)

## English

## Overview

`sas_curve_analyzer` is a local desktop application for importing, checking, visualizing, comparing, and reporting calibrated one-dimensional small-angle scattering curves.

Agent-driven unattended studies are available through `python -m app.cli` without Qt or a UI. Recursively discover sample folders, run each sample independently, and export source/plot data, numeric analyses, evolution tables, and PNG/SVG/PDF packages. See [the headless workflow](docs/agent_workflow_zh.md) and [example config](examples/agent_study.json).

```powershell
python -m pip install -r requirements-headless.txt
python -m pip install -r requirements-gpu.txt   # optional: PyOpenCL FP64 GPU + multi-core sizing
python -m app.cli hardware
python -m app.cli benchmark
python -m app.cli discover --input "D:\SAS\input" --config examples/agent_study.json
python -m app.cli run --input "D:\SAS\input" --output "D:\SAS\derived\run_001" --config examples/agent_study.json --compute auto --workers auto
```

See [GPU & Multi-Core Acceleration](docs/gpu_acceleration.md) for environment variables (`SAXS_COMPUTE_BACKEND`, `SAXS_GPU_DEVICE`, `SAXS_WORKERS`), discrete-NVIDIA priority over integrated GPUs, and RTX 5060 Ti (`sm_120`) CUDA/OpenCL readiness.

The software is intended for materials researchers working with reduced 1D SAXS/SANS/WAXS-SAXS curve files. It focuses on practical curve inspection, non-destructive data handling, model-free feature extraction, batch comparison, and traceable reporting.

The desktop UI provides searchable curves, adaptive plot/analysis panes, grouped import/export controls and Chinese hover/F1 help. See the [user manual](docs/user_manual_zh.md) and [UI help](docs/ui_help_zh.md). To reproduce offscreen UI checks with synthetic data, run `python scripts/check_ui_quality.py`; it saves screenshots and a verification receipt without using the desktop.

## Scope

Supported input data:

- One-dimensional curves that have already been reduced and calibrated.
- Files containing at least q and I(q) columns.
- Optional error, sigma, err, std, or uncertainty columns.
- Text-based `.csv`, `.txt`, and `.dat` files with comma, tab, or whitespace separation.

This software does not perform:

- Intensity correction.
- Background subtraction.
- Transmission correction.
- Thickness correction.
- Exposure-time normalization.
- Absolute intensity calibration.
- Two-dimensional detector image integration.
- Automatic material structure identification or unique morphological assignment from a fit alone.

Optional analysis capabilities (assumption-dependent; review reliability labels and method warnings before formal use):

- Limited shape/form-factor and empirical model fitting with fit diagnostics and model ranking.
- Automated batch analysis of calibrated curve folders into an audit-friendly result package (read-only inputs, cancellable runs).
- Experimental or reserved interfaces for P(r), correlation functions, and low/high-q extrapolation; these are not validated production methods for formal quantitative conclusions.

## Features

### Data Import And Validation

- Import `.csv`, `.txt`, and `.dat` curve files.
- Skip comment lines beginning with `#`, `;`, or `//`.
- Detect common separators automatically.
- Treat error/sigma columns as optional.
- Automatically recognize common columns such as `q_A_inv` and `intensity_cm_inv`.
- Preview selected files before import, including first rows, inferred columns, q/I ranges, NaN counts, duplicate q, non-positive q/intensity, and error-column issues.
- Check q ordering, duplicate q values, NaN values, slight/significant negative intensity values, zero intensity values, and invalid error values.

### Batch Import For In Situ Series

The application supports importing a numbered sequence of 1D curve files, for example:

```text
ti15_00001_abs2d_cm-1.csv
ti15_00002_abs2d_cm-1.csv
ti15_00003_abs2d_cm-1.csv
```

Batch import uses natural sorting, so frame 10 is imported after frame 9 rather than after frame 1. File names such as `ti15_00001_abs2d_cm-1.csv` are parsed into frame metadata:

- `series_id`: `ti15`
- `frame_label`: `00001`
- `frame_index`: `1`
- `sequence_order`: import order after sorting

For files with `q_A_inv,intensity_cm_inv`, the q unit is inferred as `A^-1`, the intensity unit is inferred as `cm^-1`, and missing error/sigma columns are accepted. Imported frame metadata can be used by downstream comparison and reporting workflows.

### Non-Destructive Data Handling

- q unit conversion between `A^-1` and `nm^-1` creates a new curve.
- Batch averaging creates a new curve.
- Original imported data are not modified.
- Curve-level processing history and project-level operation history are recorded separately.

### Visualization

- Eight main plotting views: linear, semi-log, log-log/power-law, Guinier, Kratky, Porod, invariant-integrand, and local-slope plots.
- Peak q/d-spacing and log-q contribution diagnostics remain auxiliary derived-data or analysis outputs; they are not main plot-type entries.
- Error bars when an error column is available.
- Manual X/Y axis limits and quick full/low/mid/high q range buttons.
- Cursor readout for the current plot coordinate, including derived q/I values for transformed views.
- The coordinate readout is shown as its own row, so longer transformed-coordinate text does not compress range controls.
- Linked navigation from supported plot views to the corresponding model-free analysis.
- Optional approximate real-space scale axis using `d = 2π/q` on raw-q plots.
- Safe filtering for logarithmic plots, including `I(q) <= 0` and `q <= 0` where required.
- Figure export presets for screen preview, presentation, and draft-publication outputs.

### Model-Free Analysis

- Guinier analysis.
- Power-law slope analysis.
- Local slope calculation.
- Peak and shoulder detection.
- Finite q-range invariant.
- Kratky representation metrics.
- Porod representation metrics.
- Linked navigation back to the matching plot view for the selected analysis.
- Conversion of the current plotting x-axis range back to a positive raw q analysis range.
- Preflight q-range checks before analysis, including point counts, finite/log-usable points, non-positive q/intensity filtering, and next-action guidance.

Each analysis returns an `AnalysisResult` with the q range, parameters, numerical results, text warnings, structured method warnings, timestamp, and input curve version.

### Batch Comparison

- Create curve groups from selected curves.
- Average selected replicate curves.
- Compare selected curve A and curve B with difference, ratio, or relative difference.
- Sequence management table for reviewing import order, frame metadata, q ranges, point counts, and warnings.
- Export `sequence_index.csv` for in situ/time-series audit.
- Use interpolation on a common q grid when curves do not share the same q grid.
- Display normalization is for shape comparison only and does not alter original intensity data.

### Records And Reporting

- Project menu actions for creating, opening, saving, and saving-as project folders.
- Dirty-state tracking with a title-bar marker and close-time unsaved-change confirmation.
- Project-level history records for import, q unit conversion, analysis, group creation, averaging, comparison, export, project save, and formal-record actions.
- Formal records for selected curves, analysis results, and comparison results.
- Common import, analysis, export, figure-export, and project lifecycle failures use fact-only layered messages with status, observed facts, original-data safety, and technical details.
- Export curve CSV files, analysis JSON/CSV files, feature tables, figures, Markdown reports, and project folders.
- Project-internal curve data are saved as JSON files.

### Advanced And Experimental Interfaces

- Experimental P(r) interface reserved for future validated indirect Fourier transform support.
- Reserved correlation-function interface.
- Reserved low-q and high-q extrapolation interfaces, disabled by default.
- Plugin base classes for adding analysis extensions.
- Settings-accessible model/formula catalog covering plotting views, model-free methods, shape/form-factor models, empirical models, P(r), correlation, and extrapolation interfaces.

Experimental and reserved interfaces should not be used as sources of formal quantitative physical conclusions.

## Installation

From the project root:

```powershell
python -m pip install -r requirements.txt
```

Required packages are listed in `requirements.txt`.

## Quick Start

Launch the desktop application:

```powershell
python main.py
```

Minimal workflow:

1. Open the `Data Import` tab.
2. Select a `.csv`, `.txt`, or `.dat` curve file.
3. Confirm the q, intensity, and optional error/sigma columns.
4. Import the curve.
5. Inspect validation warnings in `数据导入`, then use `曲线工作台` to plot the curve and run the matching curve analysis.
6. Use the `Settings` menu to view the active settings, settings file path, load status, and method/formula assumptions.

## User Manual

For a beginner-friendly Chinese walkthrough, see [`docs/user_manual_zh.md`](docs/user_manual_zh.md). It covers data preparation, the four workspaces, q-range selection, plotting, curve analysis, batch comparison, exports, troubleshooting, terminology, and method limitations.

## Input Data Format

Example with an error column:

```csv
q,I,error
0.010,980.1987,19.6039
0.012,971.6108,19.4322
```

Example without an error column:

```csv
q_A_inv,intensity_cm_inv
0.010,980.1987
0.012,971.6108
```

Column names are matched case-insensitively for common q, intensity, and error/sigma aliases. If automatic recognition fails, the GUI allows manual column names.

## Analysis Methods

### Guinier Analysis

Fits `ln I(q)` against `q²` in a selected low-q interval and reports Rg, I(0), fit statistics, and residuals. It does not prove particle shape or monodispersity, and it warns when the fitted interval violates common Guinier assumptions such as high `qRg`.

### Power-Law Slope

Fits `lg I(q)` against `lg q` and reports the exponent `α`. The exponent can suggest Porod-like, fractal-like, or rough-interface behavior, but it is not a unique structural diagnosis.

### Local Slope

Computes `α(q) = -d ln I / d ln q` to help inspect whether a selected q interval behaves like a stable power law.

### Peak And Shoulder Detection

Reports peak position, intensity, width, area, and `d = 2π/q*`. This `d` value is a characteristic length or correlation distance, not an automatic particle diameter.

### Finite q-Range Invariant

Computes the measured-range integral `∫q²I(q)dq`. It does not extrapolate to q = 0 or q = infinity and does not automatically convert to volume fraction.

### Kratky Representation

Reports descriptive metrics from `q²I(q)`, including the maximum position when present. Interpretation depends on material class and scattering assumptions.

### Porod Representation

Reports descriptive `q⁴I(q)` plateau statistics. Without contrast, phase assumptions, and a stable high-q range, it does not calculate absolute specific surface area.

## Project Files And Outputs

A saved project folder contains:

- `project.json` with project metadata, groups, analyses, comparisons, history, and formal records.
- `curves/*.json` files with internal curve q, intensity, and optional error arrays.

Use the `项目` menu to create a new project, open an existing project folder, save the current project, or save it to another folder. Unsaved changes are marked with `*` in the window title and trigger a confirmation prompt before closing the visible main window.

User-facing exports include:

- Curve CSV files.
- Origin-ready batch curve exports:
  - `curves_long.csv`: one row per q-I point with in situ frame metadata.
  - `curves_long_guide.md`: beginner guide explaining long-table columns, plotting choices, interpretation checks, and analysis caveats.
  - `curves_matrix.csv`: q plus one intensity column per frame when q grids match.
- Analysis JSON/CSV files.
- Comparison CSV files.
- Feature tables.
- Figures.
- Current-curve transformed-data CSV with first-hand q/I-derived columns such as `q²`, `ln q`, `ln I(q)`, `q²I(q)`, `q⁴I(q)`, and `d = 2π/q`.

## Method Limitations

- Logarithmic plots and fits exclude invalid q or intensity points and report warnings.
- Slightly negative calibrated intensities are preserved and can be shown in linear or non-log transformed plots. They are classified separately from significant negative values; non-positive points are still excluded from logarithmic plots and log-based analyses.
- Slight-negative classification can be configured in Settings with an enable switch, a relative abs-ratio threshold, and a negative-point fraction threshold. Wider thresholds can hide data-quality problems, so they should be reported with the analysis.
- Plot axis limits are display-only controls and do not change imported curve data.
- Curve analysis area `q_min/q_max` values are raw physical q ranges. Negative display coordinates such as `lg q < 0` can be converted back to positive raw q before analysis, but negative raw q is not accepted.
- Missing error columns are allowed; unweighted fitting is used where relevant.
- Finite invariant values are measured-range descriptors unless explicit extrapolation and contrast assumptions are supplied externally.
- Porod metrics are descriptive unless the user supplies the physical assumptions needed for absolute surface calculations.
- Normalization is for display and shape comparison by default; it is not an intensity correction.
- Experimental P(r), correlation-function, and extrapolation interfaces are not validated production analysis methods.

## Development And Testing

Run tests from the project root:

```powershell
python -m pytest
```

Optional compile check:

```powershell
python -m py_compile main.py app\core\*.py app\ui\*.py
```

The GUI code should call `app/core` modules for numerical work. New analysis behavior should be covered by focused tests.

## 简体中文

`sas_curve_analyzer` 是一个本地 Windows 桌面工具，用于导入、检查、绘制、比较和导出已经完成一维归约与校准的小角散射曲线。

无人值守场景使用 `python -m app.cli`：递归读取不同样品的原位一维数据，隔离每个样品的分析和演化，导出完整作图数据、分析结果和图片包；不需要启动 UI。完整操作、元数据配置、质量边界和断点恢复见 [Agent 工作流](docs/agent_workflow_zh.md)。

### 主要功能

- 导入 `.csv`、`.txt`、`.dat` 中的 q-I(q) 曲线，可选误差列。
- 导入前可预览前几行并诊断列名、q/I 范围、NaN、重复 q、非正 q/强度和 error 异常。
- 检查 q 顺序、重复 q、NaN、零强度、轻微/显著负强度和误差列异常。
- 提供 linear、semi-log、log-log、Guinier、Kratky、Porod、invariant、local-slope 等八种主图；peak/d-spacing 作为辅助诊断保留。
- 支持手动坐标范围、低/中/高 q 快捷视图、独立成行的鼠标坐标读数和 `d = 2π/q` 辅助轴。
- 曲线绘图区域支持屏幕预览、组会汇报、论文初稿三种图像导出预设。
- 支持 Guinier、power-law、local slope、peak、finite invariant、Kratky、Porod 等无模型分析，并可在曲线绘图区域和曲线分析区域之间一键联动；曲线绘图区域 display x 范围会先裁剪到当前曲线有效数据范围，再换算为 raw q；分析前会进行 q 范围预检。
- 支持批量曲线比较、Origin 友好导出和项目记录。
- 导出报告页已简化为高频稳定入口，并支持导出当前曲线第一手转换数据 CSV：`q`、`I(q)`、`q²`、`ln q`、`log10 q`、`ln I(q)`、`log10 I(q)`、`q²I(q)`、`q⁴I(q)` 等列可直接在 Origin、Excel 或 Python 中复核。
- 批量页提供序列管理表和 `sequence_index.csv` 导出，便于复核原位/时间序列导入顺序、frame、q 范围和 warning。
- 支持通过 `项目` 菜单新建、打开、保存和另存为项目；未保存更改会在窗口标题中显示 `*`，关闭/新建/打开前可选择保存、不保存或取消。
- 可选有限形状/经验模型拟合、拟合诊断与模型排序；结果依赖假设，须结合可靠性标签与方法警告再用于正式报告。
- 支持对已校准曲线目录做自动批处理，导出可审计结果包（原始输入只读，运行可取消）。
- 批处理确认的有效 q 范围是所有方法的数据边界，不是全局拟合区间：Guinier、power-law、Porod 各自建立候选/共识窗口，局部特征方法在有效边界内独立检测。

### 快速开始

```powershell
python -m pip install -r requirements.txt
python main.py
```

基本流程：在 `Data Import` 中导入曲线，检查数据质量，在 `曲线工作台` 中查看曲线并运行对应曲线分析，最后按需要导出报告。

### 使用手册

完整中文新手手册见 [`docs/user_manual_zh.md`](docs/user_manual_zh.md)，内容包括数据准备、界面功能、q 范围选择、绘图、无模型分析、批量比较、导出、排错、术语表和方法边界。

### Ti15 自动批处理结果包与 Excel 表格

Ti15 前十帧无模型分析的结果包默认使用有效 `q=0.01–0.05 Å⁻¹`。打开 `summary_tables.xlsx` 时，优先查看 `Overview`、`reliable_parameters` 和 `data_quality`：

- `accepted_parameters` 和 `reliable_parameters` 均按“每条曲线一行、每个参数一列”横向排布；参数列名采用 `analysis_type__parameter [unit]` 格式；
- `reliable_parameters` 是通过可靠性筛选、用于结果总结的参数表；
- `all_parameters_audit` 保留逐参数竖向审计格式，用于查看 q 区间、状态、invalid reason 和 warning；
- `final_results.csv` 保留长表格式，适合程序读取和完整追溯；
- `review/`、`audit_full.zip` 和 `details_full.zip` 用于数据质量、图件、序列和明细复查，不影响主结果的首次查看。

横向排布只改变 Excel 的展示结构，不改变 q 范围、计算数值、分析规则或原始实验数据。

### 注意事项

- 软件不做原始二维图像积分、背景扣除、透过率校正、厚度校正或绝对强度校准，也不根据单次拟合自动判定材料结构或唯一形貌。
- 提供有限的形状/经验模型拟合与自动批处理结果包时，参数均为假设依赖；数值收敛或模型排序不证明结构唯一。
- 原始导入数据不会被直接修改，派生处理会生成新的曲线或输出文件。
- 轻微负强度可保留并单独标注，但 log 图和 log 分析仍会排除 `I(q) <= 0`。
- 曲线分析区域的 `q_min/q_max` 始终表示原始物理 q 范围；`ln q` 等图上负横坐标需要先换算回正的 raw q。
- `d = 2π/q` 或 `d = 2π/q*` 表示特征尺度/相关距离，不自动等于颗粒直径。
- `ln` 是自然对数，`log10`/`lg` 是 10 为底对数；Guinier 图使用 `q2` 与 `ln_I`。
- 当前曲线转换数据 CSV 中的 NaN 表示该行数学定义域无效，例如 `q <= 0` 或 `I(q) <= 0` 导致 log 列无定义；软件不会自动加常数，也不会删除原始 q/I 行。
- P(r)、correlation 和 extrapolation 当前属于实验或预留接口，不应直接作为正式物理结论。

## License / Citation / Contact

License: MIT License. See LICENSE.

Citation guidance: to be added.

Contact: to be added.

## 2026-07-08 Navigation And Eight-Plot Analysis Update

The main window now uses four top-level workspaces:

- `数据导入`: contains `导入数据` and `数据检查`.
- `曲线工作台`: shows `曲线绘图` and `曲线分析` side by side.
- `高级功能`: contains `高级方法`, `深度分析`, and `批量比较`.
- `项目与输出`: contains records, report export, and templates.

The main plotting combo box is restricted to eight views: `linear`, `semilog`, `loglog`, `guinier`, `kratky`, `porod`, `invariant`, and `local_slope`. The former `invariant_contribution` and `peak_spacing` entries are no longer main plot types; peak q and `d = 2π/q*` remain auxiliary information for linear plots or advanced peak analysis.

All plot analysis outputs use the shared derived-data table. The main `loglog`/power-law view uses base-10 logarithms (`lg`/`log10`); semi-log and Guinier views retain natural logarithms (`ln`). Local slope is reported as `α(q) = -d ln I / d ln q`; the raw derivative column is still exported as `local_slope_dlnI_dlnq`.

The report export page is now intentionally compact: it keeps current-curve CSV, feature table, Origin long table, Origin matrix table, and current-curve transformed-data CSV. The transformed-data CSV is a first-hand wide table generated from the original q/I rows only; it does not fit parameters, smooth data, add constants, delete rows, or restore removed plot types.

### P0 analysis-state contract

Batch analysis now reports execution, candidate, consensus, detection, reliability, and formal-reporting states independently. Method-specific Guinier/power-law/Porod windows are never intersected across methods. Actual executed fit points and log-q span are audited separately from candidate-window evidence; a power-law fit with an executed span below the configured reporting gate is audit-only. Local peak/shoulder/oscillation/crossover findings require method-specific confirmation and are not treated as morphology or mechanism proof.
