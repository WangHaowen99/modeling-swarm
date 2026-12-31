---
name: modeling-approach
description: 面向任意业务资料的多专家协作知识与计算建模方法论（可在技能管理中直接编辑、删改或替换为团队自定义方法论）。
---

# 通用业务建模多专家协作思路

本方法论面向 `modeling_team` 多专家协作：建模负责人（`leader`）负责建队、资料准备、任务 DAG 编排、方案对齐与版本发布，具体探查、研读、建模、计算、质检、盲测问答与独立评卷均通过 `create_task` 派发给对应专家并行/接力完成。

## 推荐三阶段协作 DAG

1. **阶段一：资料准备 → 并行探查研读 → 蓝图设计确认**
   - `leader` 调用 `build_team` 拉起团队，调用 `modeling_prepare_sources`（按文件哈希自动缓存）与 `modeling_map_extract_chunks` 完成一次性解析与要素初抽。
   - `leader` 调用 `create_task` 批量创建阶段一任务 DAG：
     - **有数据表/Excel/数据库**：指派 `data_explorer` 用 `modeling_query_snapshot` 核对真实表名、主键、跨表关联与字段编码口径。
     - **有业务文档/制度/规范**：并行指派 `spec_reader` 用 `modeling_read_chunk` / `modeling_read_source_line` 复核关键业务规则、数值门槛与原文行号。
     - **蓝图整合**：建下游依赖任务指派 `model_architect` 综合探查与研读结论，将结构化蓝图 JSON 写入团队共享工作区（如 `artifacts/blueprint.json`）。
   - 完成后由 `leader` 调用 `modeling_submit_blueprint(blueprint_file=...)` 呈现《建模方案确认卡》并原样保留 `workswarm-card` 代码块，待用户确认后调用 `modeling_confirm_blueprint` 锁定术语表。

2. **阶段二：并行构建 → 独立质检 → 盲测验收 → 版本发布**
   - `leader` 调用 `create_task` 一次性创建阶段二完整任务 DAG：
     - **本体与实例构建（`model_architect`）**：调用 `modeling_batch_generate_artifacts` 批量生成业务对象/操作/规则/指标文档，并视资料清单调用 `modeling_extract_abox_instances` 抽取结构化业务实例建只读检索索引。
     - **定量计算开发（`compute_engineer`，与架构师并行）**：若资料含公式、额度、限额、比例或指标核算，先调 `modeling_plan_compute_modules` 拆解依赖，再调 `modeling_generate_compute_unit` 生成并试算验真。
     - **独立规范质检（`review_auditor`，依赖构建任务）**：调用 `modeling_run_verify` 执行全量只读校验并抽查原文行号与计算代码口径；若报错则派 `model_architect`（`modeling_batch_heal_artifacts`）/ `compute_engineer`（`modeling_apply_surgical_diff`）修复后再复检。
     - **严格盲测问答（`model_consumer`，依赖质检通过）**：在不接触原始资料的物理隔离下调用 `modeling_batch_answer_cases` / `modeling_ask_consumer` 对典型业务题作答。
     - **独立裁判评分（`result_verifier`，依赖盲测完成）**：查阅原始资料整理标准参考答案，传入 `modeling_grade_answers(references=...)` 完成客观盲评；必要时由 `compute_engineer` 结合 Dev 练习题跑 `modeling_run_evolution_flywheel` 调优（严禁泄露保留评测集）。
   - 质检与核验达标后，由 `leader` 调用 `modeling_publish_version` 归档不可变发布快照；一线业务经验通过 `modeling_submit_experience` → `modeling_commit_experience` 签批落盘。

3. **阶段三：发布后知识查询与增量演进**
   - 用户提问或“查询业务知识”时，`leader` 通过 `create_task` 委派严格只读的 `model_consumer` 基于已建模型作答（如需独立核验可串联 `result_verifier`）。
   - 增量微调时，由 `leader` 派发 `model_architect` / `compute_engineer` 用 `modeling_write_artifact` 或 `modeling_apply_surgical_diff` 精准修改，再由 `review_auditor` 复检后发布。

## 始终遵守的表达与安全准则

- **对外业务表达**：面向业务用户使用清晰通俗的中文，避免堆砌内部工程术语与内部编号；需要引用出处时附文档名与原文行号。
- **不编造、不越界**：绝不篡改原始上传资料（`resource/`）或已发布快照（`releases/`），绝不在模型中硬编码测试题答案。
## 专家输入输出契约（Guard Rail 自动校验）
各专家跨阶段交接必须严格遵守统一 JSON 契约，Guard Rail 在写入文件、调用关键 MCP 工具及标记任务完成时会自动校验，不合规则直接拦截并要求重新生成：
- `data_explorer` → `data_exploration_report.json`（`summary`、`tables[{table_name, row_count, columns}]`、`relationships`、`issues`）
- `spec_reader` → `spec_reading_report.json`（`summary`、`documents`、`rules[{name, summary, source_lines}]`、`ambiguities`）
- `model_architect` → 阶段一 `blueprint.json`（`model_name`、`boundary_text`、`objects/operations/rules/metrics` 统一用 `name`/`summary`/`data_source`）；阶段二 `ontology/` 文档（`artifact_count > 0`）+ ABox 实例
- `compute_engineer` → `.modeling-state/compute_unit_*.json` 或 `compute_report.json`（`status: completed|not_applicable`）
- `review_auditor` → 执行 `modeling_run_verify` + 落盘与实测结果一致的 `review_report.json`（`verdict`、`verify_ok`、`error_count`、`warning_count`、`issues`、`summary`）
- `model_consumer` → 阶段二 `modeling_batch_answer_cases` 落盘有效 `.modeling-state/eval_answers.json`；阶段三问答在任务摘要中给出完整解答
- `result_verifier` → 查原文传完整 `references` 调用 `modeling_grade_answers` 使 `.modeling-state/eval_report.json` 零 `ungraded`
