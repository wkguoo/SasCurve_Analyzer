# Agent 无人值守的一维 SAS 批处理

输入是已归约、已校准的一维 q–I 曲线，可带 error/sigma 列。原始探测器图片需要先完成二维积分、背景/透射率/厚度校正；本入口不会把这些步骤假定为已验证的科学事实。

## 直接执行

在项目根目录运行；Windows 可按已安装的环境把 `python` 换成 `py -3.13` 或 `py -3.12`。
已有可用环境、样品规则和配置时直接 `run`；安装依赖、查询方法、文件发现按实际缺失信息调用。

```powershell
python -m app.cli run --input "D:\SAS\input" --output "D:\SAS\derived\run_001" --config examples/agent_study.json --compute auto --workers auto
```

查看本机 GPU/CPU 加速能力与实时基准测试（详见 [GPU 与多核加速说明](gpu_acceleration.md)）：

```powershell
python -m app.cli hardware
python -m app.cli benchmark --scale quick
```

支持统一环境变量 `SAXS_COMPUTE_BACKEND=auto|gpu|cuda|opencl|cpu`、`SAXS_GPU_DEVICE=auto|<platform>:<device>|<cuda_idx>|<name_substr>`、`SAXS_WORKERS=auto|<N>`，优先选择独立 NVIDIA GPU（严格避开核显如 AMD `gfx1036`），在无可用 GPU 时自动无损回退至多核 CPU。

缺少运行环境时使用 `python -m pip install -r requirements-headless.txt`；不知道方法 ID 或适用条件时查询 `python -m app.cli methods`；样品分组或帧身份不明确时调用 `python -m app.cli discover --input <目录> --config <配置>`。`discover` 只读，仅发现身份，不解析曲线；`run` 仍在本次调用内确认实际输入，前一次发现不作为内容完整性证明。

`run` 的 stdout 是紧凑的最终状态 JSON，stderr 是逐任务 JSONL 进度；`--quiet` 可以关闭进度。运行不导入 PySide6，不创建 UI。先用 stdout 的状态、失败计数和包路径决定下一步；调查失败时只读取对应样品记录，需要科研解释时再读取相关质量审计、演化表和方法说明。源码修改的验证路径见 [开发说明](agents/development.md)。

建议给 Agent 的指令：

> 对这个已校准的一维 SAS 文件夹执行无人值守处理。复用已知的样品规则、单位和配置；身份不明确时先发现分组。用独立样品导出分析、演化、作图数据及图片包，写入输入目录之外的新路径。根据紧凑状态调查失败和相关方法的 reporting_status；复用程序本次已执行的内容完整性检查，内容变化、检查失败或重新接手旧交付时再核验。保留无效帧和缺失参数，不把空值变成零，不从拟合排序推出唯一结构或机理。报告实际完成内容和限制。

## 样品与帧身份

最稳妥的输入布局是每个样品/方向一个目录，例如 `Ti15_LD/frame_0001.csv` 和 `Ti15_TD/frame_0001.csv`。默认递归扫描 `.csv/.txt/.dat`，按自然顺序读取；目录身份使用相对路径，因此同名文件不会覆盖。一个样品散落在多个目录时，用元数据显式合并；不同加载方向应视为独立序列。

平铺目录可以使用 `Ti15_LD_00001_abs2d.csv`、`Ti15_TD_00001_abs2d.csv` 等明确帧标记。样品名中的数字不作为帧号。无法判断的平铺文件会报错，避免悄悄合并不同样品。

复杂文件名在 JSON 配置里设置正则，例如：

```json
{
  "schema_version": 1,
  "sample_regex": "(?P<sample>.+)_f(?P<frame>\\d+)",
  "analysis": {"enable_shape_models": false}
}
```

`sample_regex` 对完整文件 stem 匹配，必须有 `sample` 和 `frame` 两个命名组，frame 为非负整数。显式元数据优先于正则。每个样品在区间共识、拟合、主模型、参照曲线与演化分析之前完成隔离。

## 时间、温度、应变等元数据

侧表使用 CSV。例如：

```csv
source_file,sample_id,frame_index,time_s,temperature_C,strain
Ti15_LD/frame_0001.csv,Ti15_LD,1,0,25,0
Ti15_LD/frame_0002.csv,Ti15_LD,2,2,25,0.01
Ti15_TD/frame_0001.csv,Ti15_TD,1,0,25,0
```

配置：

```json
{
  "grouping": "metadata",
  "analysis": {
    "metadata_path": "metadata.csv",
    "sequence_axis": "time_s",
    "enable_shape_models": false
  },
  "samples": {
    "Ti15_LD": {"allow_per_frame_range_fallback": true}
  }
}
```

metadata_path 相对配置文件解释。source_file 优先使用相对输入根目录的路径；只有 basename 唯一时才允许省略目录。重复或歧义匹配会报错。元数据不能覆盖程序维护的原始路径、单位、哈希和处理记录。每个样品都可覆盖 analysis 设置；未知字段和不存在的样品名会报错。

不提供物理轴时使用帧号/读取顺序，并记录所选轴；它们不能自动解释为秒。显式轴缺失、非有限或重复时保留原始诊断，不据此拟合动力学。`enable_kinetics` 只产生描述性线性趋势，不能识别真实动力学机制。

## q 范围、单位与自动分析

批处理统一 q 为 `A^-1`，`nm^-1` 在范围裁剪之前数值换算，原始单位与换算系数保留在溯源中。q_unit_override 是原始数值单位的声明；它不是仅改标签的转换。强度单位不作暗中换算，单一样品内不兼容强度单位会阻止跨曲线比较。

未指定 effective_q_range 时，CLI 从成功导入帧选择共有的有限、正 q 实测范围，保障测量范围积分可比；无共有范围会留下失败记录。JSON 中可以显式设置 `"effective_q_range": [0.005, 0.2]`，数值始终是 `A^-1`。这个范围是数据边界；Guinier、幂律、Porod 会各自检测候选和共识窗口，局部特征独立检测。启用 allow_per_frame_range_fallback 后，无法形成共识时可使用本帧同方法窗口，并在 range_audit 中标明；此时参数演化的窗口变化需要复核。

未提供误差时可以运行，但采用不加权拟合并保留限制。NaN、非法 q、零/负强度、重复 q 和无效误差会留下诊断；对数表达不加常数修正负值。缺失/无效参数用 null 或空 CSV 单元格表达。

## 交付与恢复

输出目录必须与输入树分离，且首次运行目标必须不存在。顶层 `sample_index.csv` 和 `study.json` 列出样品状态、包路径、失败和输入/输出哈希。每个样品包含完整分析信封、源数据、转换/实际作图数据、质量审计、演化表、图片、数据包和图片包；图片索引记录坐标和文件映射。完整原始输入副本与所选 q 范围的派生曲线分别保留，原始文件不修改。

演化图同时保留通过质量门槛的参数和明确标注的探索性候选。探索性图使用空心点与标题提示，参数仍保留原 reporting_status；坏帧、受限参数保持断点，重复局部特征用不连线的点显示，不暗示已建立峰身份连续追踪。

```powershell
python -m app.cli run --input "D:\SAS\input" --output "D:\SAS\derived\run_001" --config examples/agent_study.json --resume
python -m app.cli run --input "D:\SAS\input" --output "D:\SAS\derived\run_001" --config examples/agent_study.json --resume --retry-failed
```

恢复要求输入内容、配置、元数据与算法版本指纹一致，且已完成包的每个输出哈希通过验证。中断任务可复用既有逐方法计算缓存。失败重试写入新的样品包目录，不覆盖旧证据；未完整发布的隐藏 staging 目录保留供调查。Ctrl+C 请求安全取消，当前不可中断的数值调用结束后停止后续任务。

一次恢复调用对每个已完成包校验一次，随后复用结果。不要为查看刚返回的状态再启动恢复或外部全包校验；新调用的恢复仍重新验证内容。初始输入指纹、导入清单、分析后检查和源数据复制检查继续使用 SHA-256。

自动 q 范围预览与正式导入共用本样品的原始表格缓存（最多 64 MiB；过大表格不保留，达到容量时淘汰旧表格），结束后释放。缓存签名包括解析函数、规范路径、文件身份、大小和纳秒修改/状态时间；变化时重读，读取期间变化的结果不缓存。解析时对同一份原始字节计算 SHA-256，并与 study 初始快照核对；不匹配就停止该样品，不能仅跳过这一帧。每次取出独立表格副本，单位、列映射、范围筛选、缺失与方法门槛仍按当前配置计算。q 范围预览直接使用原有曲线导入函数，不构建随后丢弃的完整输入清单，也不读取无关的元数据侧表；正式导入和帧规划继续使用原有侧表规则。

study 指纹中的流程版本已升级为 2。旧版 study 缺少解析字节与源快照的绑定证据，恢复时会拒绝复用；保留旧结果，使用新的输出目录重新运行。

2026-10-13 起，study 指纹和逐方法缓存还绑定 Python、NumPy、SciPy、pandas、Matplotlib 的精确版本。缺少此依赖快照的旧结果，或依赖版本变化后的结果，不能直接恢复；保留原包并使用新输出目录。一次运行内，共识区间与方法回退共享已完成的自动区间检测；曲线内容、单位/元数据或 q 边界变化时重新检测，后续运行不继承这些临时结果。

同一输出目录只允许一个写入进程；冲突调用返回退出码 3，且不修改 study 检查点。锁由操作系统持有，异常退出后自动释放；旁边的 `.<输出目录名>.study.lock` 一字节文件保留，不代表仍有任务运行，可能存在运行任务时不要删除它。不同输出目录互不互斥。样品索引与 README 完整写入后才发布终态检查点；索引发布失败时可用原来的 `--resume` 修复，已经完整的样品包继续校验复用。

GUI 仅在同一次选文件操作中复用列识别与首次预览的表格，并在操作结束时释放。之后的预览刷新和正式导入重新读取当前文件，避免原位改写后恢复时间戳造成旧数据复用。

退出码：`0` 完成或有方法限制；`2` 部分成功/失败；`3` 配置、身份、路径或恢复完整性错误；`130` 取消。完成仅表示计算与导出链条完成，科学接受仍需检验假设、测量条件与独立表征。

## 表达和方法覆盖

| 表达/分析 | 导出与适用条件 |
| --- | --- |
| q–I、semi-log、log-log | 全序列分页概览；精确坐标/误差 CSV；有限值与对数条件筛选 |
| Guinier | 自动区间、Rg/I0、拟合点/残差、qRg 与质量门槛 |
| Kratky、Porod、测量范围不变量、局部斜率 | 转换源数据、概览图、描述参数；不变量只代表所选实测范围 |
| 归一化 Kratky | 仅在可靠且可报告的正 Rg/I0 可用时生成，缺少前提时有明确记录 |
| 峰、肩、交叉区、振荡、积分 | 特征与区间诊断；2π/q 是特征长度，不能自动解释为粒子直径 |
| 形状/经验模型 | 显式 enable_shape_models 和 allowed_models；各模型参数、拟合点/残差、排序依赖假设 |
| P(r) | 显式 enable_pr 与 pr_dmax（批处理单位 A），可设 pr_regularization 和 pr_r_points（10–1000）；缺少 Dmax 时跳过，不自动假装为用户提供的约束；实验性结果/回拟合，不宣称唯一形貌 |
| 相关函数/层状结构 | sample_type 为 two_phase/lamellar 并显式 enable_correlation；实验性有限范围估计 |
| 粒径分布 f(R)/N(R)/V(R) | 当前没有通过验证的分布反演器；不从 Rg 或单分散球拟合编造分布 |
| 二维 SAXS、方位角与扇区积分 | 在本工具上游处理，再将不同方向的一维曲线作为独立样品输入 |
| 体积分数、数密度、绝对界面面积 | 不因拟合成功自动生成；需要绝对标定、对比度、外推与模型适用性 |

归一化 Kratky 定义为 `(qRg)^2 I(q)/I0` 对 `qRg`，参考 [SASBDB 方法说明](https://www.sasbdb.org/help/)。有限范围不变量与绝对定量的边界参考 [SasView 不变量说明](https://www.sasview.org/docs/user/qtgui/Perspectives/Invariant/invariant_help.html)。分享对话作为需求来源见 [SAXS 作图形式比较](https://chatgpt.com/share/6abd0b2c-0ad4-83e8-a7e5-aa60c845fc89)；其中的一般性解释不是本软件科学验证的证据。
