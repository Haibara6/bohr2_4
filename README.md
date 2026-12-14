# 科研数据可视化 Skill

一款可被 Agent 调用的科研数据可视化 Skill：把原始科研表格数据（SQLite / CSV / TSV）做成可投稿、
可复核、可逐元素核对的图件。对应 Bohrium The Playground 挑战 `challenge-9562cc8d`
（科研数据可视化：给出结果，也保留计算依据）。

## 内容

| 文件 | 说明 |
|-|-|
| [`SKILL.md`](SKILL.md) | 主文档：硬性红线、8 步工作流、异常处理、最小示例 |
| [`references/chart-chooser.md`](references/chart-chooser.md) | 确定性选图规则（数据类型 × 分析目的 → 图型 + 被否决图型） |
| [`references/encoding-rules.md`](references/encoding-rules.md) | 编码通道优先级、Okabe-Ito 色盲配色、0 基线、误差线/显著性 |
| [`references/export-specs.md`](references/export-specs.md) | 矢量/300dpi、期刊栏宽、字体嵌入、中文降级 |
| [`references/result-schema.md`](references/result-schema.md) | result.json 契约与 output_contract 合并规则 |
| [`scripts/viz_pipeline.py`](scripts/viz_pipeline.py) | 确定性流水线（`profile` / `render`），仅依赖 numpy + matplotlib |
| [`SUBMISSION.md`](SUBMISSION.md) | 好任务 / 好作品 / 好效果 |

## 快速开始

```bash
python scripts/viz_pipeline.py selfcheck
python scripts/viz_pipeline.py profile --db data.sqlite --table iris --out profile.json
python scripts/viz_pipeline.py render --spec viz_spec.json --out-dir out/
```

`render` 产出 `fig_<kind>.pdf`、`fig_<kind>.png`（300 dpi）与 `viz_report.json`
（含清洗动作、统计量、精确绘图值、一致性自检与图注），保证图上每个视觉元素都能追溯到源数据。
