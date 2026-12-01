# 一维 SAXS 导入与误差列

批量与单曲线导入支持 `.csv`、`.tsv`、`.txt`、`.dat` 文件，兼容 `AbsSAXS` / `AI-SASfit` / `WingSAXS` 单曲线表头（如 `Q_A^-1`、`q_nm-1`、`q_center`、`I_abs_cm^-1`、`I_abs_mean_cm^-1`、`mean_intensity`、`raw_mean` 等）以及 `# key: value` 注释头元数据（`q_unit`、`intensity_unit`、`intensity_state`、`corrections_applied`、`do_not_repeat`、`uncertainty_kind`）。q 与强度单位按“列名 -> 注释头元数据 -> 单值单位列 -> 默认假设（带警告）”顺序解析；强度列名标注 `cm^-1` 仍不构成独立的绝对标定证据。多帧长表（`frame_index` 多值）、多扇区表（`sector_index` 多值）、非 Q 角度表（`angle_deg`/`chi`/`two_theta`）及非物理单位（`pixel`）会显式拒绝导入（fail-closed）。

`std_intensity`、`I_abs_std_cm^-1` 及与均值/帧数列并存的 `std` 表示帧间标准差（`series_std`），单独的 `std` 归类为 `unknown`；它们保留在 `curve.metadata.non_measurement_error`，不填入用于拟合的 `curve.error`。`Error_CombinedStandard`、`u_I_*`、`error`、`sigma`、`sigma_I`、`dI` 等归类为 `measurement`；`Error_Statistical`、`dI_stat_partial_cm^-1`、`u_I_stat` 及带计数上下文的 `sem` 归类为 `partial_known_component`（保留于 `curve.error` 并记录 `uncertainty_is_partial=True` 与警告，表明不含系统误差）。若合并误差列全为 `NaN`，会优先回退至有限统计误差列；若全部候选误差列均为 `NaN`，则设 `curve.error=None`、`uncertainty_kind="missing"`、`uncertainty_all_nan=True`，绝不保留全 `NaN` 误差数组或伪造 sigma。

单曲线 CSV 导出（`export_curve_csv`）默认在 `q,I[,error]` 表头上方写入 `# q_unit:`、`# intensity_unit:`、`# uncertainty_kind:` 及已有溯源头（不凭空伪造 `# intensity_state:`），并以显式 `NaN` 序列化缺失值，便于跨软件往返与下游读取；可通过 `include_metadata_header=False` 输出无注释头裸表。

导入预览显示 `uncertainty_kind` 和相应警告。若数据提供者明确确认 std 是点对点测量误差，可在 `load_curve(..., error_column='std', metadata={'uncertainty_kind': 'measurement'})` 中声明；不能为了得到统计量而更改声明。

结果包的 `summary/run_summary.json` 保存样品、序列、采集时间、处理分支、来源哈希及单位转换等已提供的元数据。没有提供的信息不会推测补齐。完整非实测误差列在 `details/input_uncertainties/`，索引为 `audit/input_uncertainties_index.csv`，每行包含转换后的 q、q 单位、数值、列名和含义。

参数、拟合质量及方法表索引同时携带曲线 q 单位、强度单位、误差含义和处理分支；索引中的方法窗口因此可以直接解释，不必从文件名猜单位。没有曲线上下文的历史记录不会补造单位。

这些表可以从现有检查点重新导出，无需重新拟合。只有新导入的曲线才自动分类；旧检查点不会被追溯重分类。导入 q 窗过滤后，保留列与曲线点逐行对应。负强度仍保存，由具体方法判断能否使用。

本次修复未增加模型、改变算法选窗或声称通过一维曲线确定唯一结构。
