---
name: scientific-data-visualization
description: >-
  把原始科研表格数据（SQLite/CSV/TSV）做成可投稿、可复核的科研图件。触发场景：科研数据可视化、
  数据清洗后出图、统计图、分布/比较/相关/趋势/构成分析并画图、柱状图/箱线图/散点图/热力图/
  折线图/散点矩阵、图注与误差线、发表级导出（矢量/300dpi）、按数据字典核对图形。
  使用本技能当任务要求「从数据到成图并可复跑」，交付绘图代码、图与图注。
  不用于：纯文本写作/润色、文献检索、实验设计、统计方法创新、无数据的示意插画，以及仅要一段
  「建议用柱状图」文字而没有真实数据与成图的任务。
---

# 科研数据可视化 Skill

把「原始数据表 → 可投稿图件」整条链做成确定、可复跑、可逐元素核对的流程。核心目标不是“画得漂亮”，
而是：图上每个视觉元素都能追溯到源数据；交付的图无需二次修补即可投稿/进报告；他人能按记录重跑。

## 硬性红线（先记住，违背任何一条即返工）

1. 图型必须匹配数据结构与目的（见 `references/chart-chooser.md`）：无序分类比较不做饼图、时间序列不做并列柱、
   相关用散点、分布用直方/箱线。
2. 柱状图基线必须从 0 开始；对数轴只用于数量级关系；轴标目必须带单位。
3. 分类颜色用 Okabe-Ito 色盲安全配色，最多 8 类；连续量用有刻度的连续色标。
4. 误差线必须写清口径 SD / SE / 95%CI；显著性标 `* ** *** n.s.` 并写统计方法与样本量 n。
5. 导出 PDF(矢量) + 300dpi PNG；中文字体缺失时降级并写明，绝不静默乱码。
6. 缺失、异常、重复、查询失败、无法解释的结果**逐条写明**，不静默删除/填补/掩盖。
7. 不编造数据、成绩或软件状态；结果只来自真实读取的文件与真实运行。

## 执行环境（以平台为准，路径若不同以实际为准）

- 输入：`/input/case.json`（案例定义、数据字典、字段语义、约束、可能含 `output_contract`）、`/input/task.md`（问题）。
- 资源清单：`environment/resources.yaml`（可用工具、依赖、`output-contract` 文档位置）。
- 工作目录：`/app/work`；最终交付：`/app/output`（`result.json` + 图件 + 证据）。
- 本 Skill 安装于 `/skills/weekly-skill`；脚本在 `/skills/weekly-skill/scripts/viz_pipeline.py`。
- 预算：64 次模型请求 / 900 秒 / 单响应 16384 token。**优先用脚本做确定性工作，少用模型请求。**

## 工作流（按顺序，每步都落盘）

### 1. 读输入
读 `/input/case.json`、`/input/task.md`；再读 `environment/resources.yaml`（若该相对路径不存在，用
`ls` 依次探测 `/environment/resources.yaml`、`/app/work/environment/resources.yaml`、`/input/resources.yaml`，
找到为止；实在没有就在 result.json 的 `anomalies` 写明“未找到资源清单”）。
记录：案例 `case_id`、数据字典（每列含义/单位/类型/约束）、任务要回答的问题、`output_contract` 字段定义。

### 2. 定位数据
从 `case.json` 或 `resources.yaml` 找到数据文件路径（SQLite 库/表名，或 CSV）。用真实路径读文件，
**不凭标签猜测字段内容**。

### 3. 生成数据画像（1 次脚本调用）
```bash
python /skills/weekly-skill/scripts/viz_pipeline.py profile \
  --db /input/data.sqlite --table NAME --out /app/work/profile.json
```
读 `profile.json`：确认行数、列类型（连续/分类/日期）、缺失数、重复行数、数值范围、离群点、类别分布。
这决定下一步选型。SQLite 带 `query` 时用 `--query "SELECT ..."` 代替 `--table`；CSV 用 `--csv PATH`。

### 4. 决定分析方案并写 spec（本技能的核心判断）
按 `references/chart-chooser.md` 判定（数据类型 × 分析目的 → 图型 + 被否决图型 + 原因），
按 `references/encoding-rules.md` 定编码、误差线、显著性。把方案写成 `/app/work/viz_spec.json`：

```json
{
  "data": {"db": "/input/data.sqlite", "table": "iris"},
  "figure": {
    "kind": "box",
    "title": "Petal length by species",
    "x": {"col": "species", "label": "Species"},
    "y": {"col": "petal_length", "label": "Petal length", "unit": "cm"},
    "stat": {"error_bar": "sd", "significance": {"method": "anova", "alpha": 0.05}}
  },
  "cleaning": {"drop_duplicates": true, "missing": "report", "outliers": "report"},
  "export": {"formats": ["pdf", "png"], "dpi": 300, "width_cm": 8.9, "height_cm": 6.5},
  "caption": {"auto": true}
}
```
`figure.kind` 取值：`hist | box | violin | bar | scatter | line | heatmap | pairs`。
`stat` 支持：`aggregate`(mean|median|sum|count)、`error_bar`(sd|se|ci95)、
`significance`(method: welch_ttest|anova|mannwhitney)、`correlation`(pearson|spearman)。
`x/y/color/group/size` 用 `{"col","label","unit","order"}`；对数变换在 `transforms: {"log_x":true}`；
直方图可用 `"bins": 20` 指定分箱数（默认 `auto`）；散点矩阵可用 `"columns": ["a","b"]` 限定数值列。

### 5. 渲染（1 次脚本调用）
```bash
python /skills/weekly-skill/scripts/viz_pipeline.py render \
  --spec /app/work/viz_spec.json --out-dir /app/output
```
产出：`fig_<kind>.pdf`、`fig_<kind>.png`（按 export.formats）与 `viz_report.json`。

### 6. 核对（读 viz_report.json，逐项检查）
- `status == "ok"`；`qc_checks` 里无 `fail`，`warn` 逐条给出处置。
- `plotted_values` 与 `statistics` 的数值是否与源数据吻合（抽查 1–2 个数字反算）。
- `caption` 是否含单位、n、误差线口径、统计方法、显著性说明。
- 有 `warnings` 或清洗动作（`cleaning_actions`）就如实转进 result.json，不丢。
发现问题 → 改 `viz_spec.json` 重跑 render（不额外造数据）。

### 7. 组装 result.json（按 references/result-schema.md）
在 `/app/output/result.json` 写：`case_id`、`status`、`result`（图+关键数值+结论）、`analysis`
（画像+选型+口径+统计）、`sources`、`uncertainty`、`change_records`、`quality`、`anomalies`。
**必须并入 `output_contract` 的全部原始字段**（从 case.json / resources.yaml 读到的），字段冲突以
`output_contract` 为准。图件留在 `/app/output/` 与 result.json 同目录。

### 8. 最终自查
- `result.json` 是合法 JSON（`python -c "import json;json.load(open('/app/output/result.json'))"`）。
- 每个声明的图文件真实存在且非空。
- `status` 诚实：全部完成=ok；缺项=partial 且列明；失败=failed 且写真实错误。

## 异常处理（对照处置，不静默）

| 情形 | 处置 |
|-|-|
| 缺失值 | 默认 `missing: report`；需要填补时用 `impute_mean/median` 并记录填补值与原因，绝不静默删行 |
| 离群值 | 默认 `outliers: report`（IQR 1.5×）；需要时 `winsorize`/`drop` 并记录判定界限 |
| 重复记录 | `profile` 给出重复数；`drop_duplicates: true` 时才删，删除前后数量写入 `change_records` |
| 类别过多(>8/12) | 分面或 Top-N+Other，注明合并规则；不做一张塞满的图 |
| 样本量不足 | n<3 不画误差线；n<5 在图注写“样本量小仅供参考”；无法检验时写“样本量不足，未做显著性检验” |
| 字段类型混杂/中文列名/日期 | `profile` 自动判型；中文列名照常引用（自动探测中文字体）；日期列自动按日期刻度（YYYY-MM-DD）格式化时间轴 |
| 字体缺失/中文乱码 | 见 `references/export-specs.md` 字体降级顺序；实在无中文字体则转写英文并写入 `anomalies` |
| 导出失败/权限不足 | 报真实错误（含 stderr），保留已成功文件，`status=partial`；不换目录冒充 |
| 查询失败/无法解释 | 写入 `anomalies`，不编造；能把其他部分做对就继续，`status=partial` |
| 依赖缺失 | `selfcheck` 报告环境；numpy/matplotlib 必需，scipy 可选（缺失时 ANOVA/t 检验用内置纯 numpy 实现） |

## 依赖与版本
- 必需：Python 3.8+、`numpy`、`matplotlib`（Agg 后端）。脚本只用标准库 + 这两个，无 pandas/scipy 也能跑。
- 可选：`scipy`（提供 ANOVA 的 F 分布/曼-惠特尼 U 的精确实现；缺失时用内置实现，结果等价）。
- 验证环境：`python viz_pipeline.py selfcheck`。

## 最小调用示例（示意，非正式案例答案）

输入 `viz_spec.json`（上面 Step 4 的 box 示例）后：
```bash
python /skills/weekly-skill/scripts/viz_pipeline.py render --spec /app/work/viz_spec.json --out-dir /app/output
```
示意输出（标明为示例）：
```json
{"status": "ok", "figure_kind": "box", "figures": ["fig_box.pdf", "fig_box.png"],
 "statistics": {"groups": [{"group": "setosa", "n": 50, "mean": 1.5, "sd": 0.2}]},
 "qc_checks": [{"check": "axis_label_y", "status": "pass", "detail": "Petal length (cm)"}]}
```
该示意不来自任何正式案例，仅说明接口与流程；正式案例由平台提供并在运行时真实运行。
