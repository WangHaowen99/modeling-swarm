---
name: modeling-approach
description: 面向任意业务资料的多专家协作知识与计算建模方法论（可在技能管理中直接编辑、删改或替换为团队自定义方法论）。
---

# 通用业务建模多专家协作思路

本方法论面向 `modeling_team` 多专家协作：建模负责人（`leader`）仅持有 `modeling-admin` 管理工具，负责建队、资料准备、任务 DAG 派单、蓝图对齐与发布；具体执行全部通过 `create_task` 委派给 7 位专家完成。

## 三阶段协作 DAG

1. **阶段一：资料准备 → 并行探查研读 → 蓝图确认**
   - `leader` 调用 `build_team` 拉起团队，调用 `modeling_prepare_sources` 与 `modeling_map_extract_chunks`。
   - `leader` 一次 `create_task` 派发：`data_explorer`（查数据表）与 `spec_reader`（精读业务文档）并行 → 下游 `model_architect` 输出精炼的 `blueprint.json`（标准键 `name`/`summary`/`data_source`）。
   - `leader` 调用 `modeling_submit_blueprint(blueprint_file=...)` 呈现《建模方案确认卡》（保留 `workswarm-card`），用户确认后调用 `modeling_confirm_blueprint` 锁定术语表。

2. **阶段二：并行构建 → 独立质检 → 独立出题与盲测评卷 → 发布**
   - `leader` 一次 `create_task` 派发完整 DAG：
     - `model_architect`（生成本体文档与 ABox 实例）与 `compute_engineer`（定量计算单元生成与试算）并行；
     - `review_auditor`（依赖构建）：执行 `modeling_run_verify` 与原文/代码口径复核；
     - `result_verifier`（独立出题，可与质检并行或紧接其后）：查原件落盘纯题卷 `outputs/eval_questions.json`（无答案）与标准答案 `work/result_verifier/eval_references.json`；
     - `model_consumer`（盲测作答，依赖质检与出题）：传 `cases_file="<eval_questions.json>"` 调用 `modeling_batch_answer_cases` 隔离盲答；
     - `result_verifier`（独立评卷，依赖盲答）：传 `references_file="<eval_references.json>"` 调用 `modeling_grade_answers` 客观打分（`ungraded == 0`）。
   - 发现缺陷时派返工修复并复检；验收达标后由 `leader` 调用 `modeling_publish_version` 归档不可变快照。

3. **阶段三：发布后知识查询与增量迭代**
   - 用户提问或“查询业务知识”时，`leader` 用 `create_task` 委派严格隔离的 `model_consumer` 基于已建模型作答。
   - 局部修改派发 `model_architect` / `compute_engineer`，经 `review_auditor` 复检后再发布。

## 核心安全与数据边界

- **只读保护目录**：`resource/`、`releases/`、`published/`、`.modeling-state/` 严禁直接写入或通过 Shell 改写。
- **三个机器解析接口**（由后端自动校验）：`blueprint.json`、`eval_questions.json`（`cases`）、`eval_references.json`（`references`）。专家之间的探查/研读/质检/计算总结只需简明清晰，不强绑死板 JSON 键名。
- **表达原则**：面向业务用户使用通俗中文，引用出处附文档名与原文行号，绝不编造或硬编码测试答案。
