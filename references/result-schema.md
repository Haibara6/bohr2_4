# 结果结构与 result.json 契约（result schema）

每个案例的最终交付物写在 `/app/output/result.json`。它必须**同时**包含：
(1) 本题 `output_contract` 规定的全部原始字段；(2) 下述统一结构。二者字段名冲突时以
`output_contract` 为准，并把统一结构放进 `evidence` 字段，绝不漏掉合同字段。

## 必读来源（按顺序）

1. `/input/case.json` —— 案例定义、数据字典、字段语义、输入约束、评分证据范围，以及
   `output_contract` 字段定义（若在其中）。
2. `/input/task.md` —— 本案例要回答的问题与要求。
3. `environment/resources.yaml` —— 可用资源/工具/依赖清单与 `output-contract` 文档位置。
4. 数据文件本身（SQLite / CSV）——字段真实含义以文件与数据字典为准，不凭标签猜测。

## 统一 result.json 结构（示例，示意非正式答案）

```json
{
  "case_id": "<来自 /input/case.json>",
  "status": "ok | partial | failed",
  "result": {
    "summary": "一段结论性摘要，直接回答问题",
    "figures": ["fig_scatter.pdf", "fig_scatter.png"],
    "key_numbers": {"字段": "值", "...": "..."}
  },
  "analysis": {
    "data_profile": "从 profile.json 汇总：行数、列数、各列类型/缺失/范围",
    "chart_choice": {"purpose": "分布|比较|相关|趋势|构成", "chosen": "scatter",
                     "rejected": [{"kind": "heatmap", "reason": "丢个体点"}],
                     "reason": "两数值变量看相关"},
    "cleaning_rules": "去重/缺失/异常的处理口径",
    "statistics": "从 viz_report.json 复制的 statistics"
  },
  "sources": ["/input/case.json", "data.sqlite@table", "scripts/viz_pipeline.py"],
  "uncertainty": ["sepal_length 有 1 个缺失值，仅报告未填补", "样本量小误差线仅供参考"],
  "change_records": [{"step": "清洗", "before": 150, "after": 150, "note": "无重复，未删行"}],
  "quality": {"qc_checks": "...", "reproducible": "python viz_pipeline.py render --spec ..."},
  "anomalies": ["查询 X 失败：<真实错误>", "字段 Y 无法解释：<原因>"],
  "evidence": {"viz_report": "viz_report.json", "spec": "viz_spec.json", "code": "scripts/viz_pipeline.py"}
}
```

## 字段语义（务必逐项填写）

- `status`：`ok`（全部完成）/ `partial`（部分完成，写清缺失项）/ `failed`（失败，写清原因）。
- `result`：主结果——图、关键数值、结论；图必须真实生成，代码与图注一起交付。
- `analysis`：数据口径与选型依据，保证“每个视觉元素 ↔ 源数据”可核对。
- `sources`：证据/来源定位——数据文件、字典、脚本的准确路径。
- `uncertainty`：缺失、异常、样本量、检验前提不满足等一切不确定，逐条写明；不静默。
- `change_records`：清洗/统计口径变更的前后值与原因。
- `quality`：QC 结果 + 一行可复跑命令（他人按此重跑得到同一张图）。
- `anomalies`：查询失败、无法解释、需人工确认的项；不得掩盖。

## 组装方法

1. 用 `scripts/viz_pipeline.py profile` 得到数据画像，用 `render` 得到图 + `viz_report.json`。
2. 读 `viz_report.json` 的 `statistics` / `plotted_values` / `qc_checks` / `cleaning_actions` /
   `caption`，逐项填入上面结构。
3. 读 `output_contract` 字段并合并；`case_id` 必须来自 `/input/case.json`。
4. 二进制图件（PDF/PNG）放 `/app/output/`，与 result.json 同目录，供平台取走检查。
