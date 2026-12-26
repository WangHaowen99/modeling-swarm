---
name: modeling_workflow
description: Domain-agnostic multi-stage modeling workflow for the Modeling Expert Team.
---

# 建模专家团阶段操作规程（Stage 0 → 0.5 → 1 → 2 → 3 → 5）

1. **Stage 0 — 确定性资料入库与剖析（0 LLM）**
   - 首先调用 `modeling_ingest_sources(file_paths=[...], task_goal="...")`（不传 `file_paths` 自动发现当前会话上传文件）。
   - 若返回 `NO_UPLOADED_FILES`，立即请用户上传资料；否则读取返回的 `recommended_experts`、`documents`、`chunks` 与 `schema_profile_summary`。

2. **Stage 0.5 — 4 类保守语料路由与同构要点提炼**
   - 委派 `spec_reader`（或团长直接）调用 `modeling_route_corpus()`，完成 4 类保守路由（全文精读 / 同构单点档案要点卡 / 批量清单 / 忽略无关页）并并发提炼要点参数卡。

3. **Stage 1 — 12 路并发 Map 研读 → 多专家 Reduce 会诊 → 人工方案确认（HITL）**
   - 委派 `spec_reader` 调用 `modeling_map_extract_chunks(scope_brief="...")` 一次性 12 路并发无损抽取全部有效段落的业务条目、规则、指标与精确 `#Lstart-Lend` 行号（无需逐块手工 `modeling_read_chunk`，仅在局部歧义时按行号回查）。
   - 有数据表时，同步委派 `data_explorer` 对 `snapshot.sqlite` 与 `schema_profile` 做主外键、跨表关联与命名空间冲突核查。
   - 委派 `model_architect` 综合 Map 主题摘要、要点参数卡与表画像设计蓝图（物理表 1 表 1 对象保留真实表名；概念对象覆盖全部核心业务主题并配置 `assigned_chunk_ids`；给出清晰纳入/排除边界与拆分策略选项）。
   - 委派 `review_auditor`（只读）复核边界漏洞、歧义与外部对照干扰；如有打回意见先修订。
   - 最后由 Leader 调用 `modeling_submit_blueprint(...)` 保存会诊记录与蓝图草案，将返回的 `analysis` / `consultation` / `blueprint` `workswarm-card` 原样呈现给用户并**停止等待确认**。

4. **Stage 2 — 命名表冻结、12 路并发构建、实例库抽取与模块化计算**
   - 收到用户明确确认后，先调用 `modeling_confirm_blueprint(...)` 确定性冻结 `.modeling-state/symbol_table.json`。
   - 委派 `model_architect` 调用 `modeling_batch_generate_artifacts()` 一次性 12 路并发生成全部业务对象、操作、规则与指标。
   - 若 Stage 0.5 存在 `inline_catalog` 大清单文档，继续调用 `modeling_extract_abox_instances()` 并发抽取结构化业务条目/场景实例、执行 2 轮消歧并物化只读检索索引。
   - 若资料含上下游流向/定量排产计算，委派 `compute_engineer` 先调 `modeling_plan_compute_modules()` 做 Tarjan SCC 模块拆解，再调 `modeling_generate_compute_unit()` 生成 `compute/<unit>/` 并通过只读 `snapshot.sqlite` 冒烟校验。

5. **Stage 3 — 独立只读质量检查、有界修复与隔离评测**
   - 调用 `modeling_run_verify()`（自动锁定只读，同步校验结构规范、实例库外键、计算单元冒烟与原文条目保留率对账）。
   - 若存在报错文件，调用 `modeling_enter_self_heal()`（仅放行报错文件，最多 3 轮），由 `model_architect` 调用 `modeling_batch_heal_artifacts()` 并发修复，随后重新调用 `modeling_run_verify()` 复验。
   - 若用户要求跑测试题或试问验货：**仅在此阶段唤醒隔离只读的 `model_consumer`**（整套题库一次性派单调用 `modeling_batch_answer_cases`，切忌按题拆任务），随后委派 `result_verifier` 调用 `modeling_grade_answers` 独立批卷。
   - 验收通过后把 `build_complete` `workswarm-card` 原样返回给用户，引导在右侧「模型视图」「效果验证」核对内容与试问模型。

6. **Stage 5 — 自动演化飞轮、单模块小步 Diff 调优、一线经验沉淀与正式发布**
   - 若 Dev 测试集暴露定量计算误差或问答漏召回：调用 `modeling_run_evolution_flywheel(...)` 自动执行多轮闭环演化（计算类按 Tarjan 拓扑序 `m1→mk` 逐模块调优，问答/实例类走 Fail-First 局部补丁 + 索引重建；每轮强制 4 道硬门禁，不通过自动回滚；Holdout 盲测题全程封存，飞轮停止后再单次盲考）。
   - 如需手工针对单文件精准微调，派 `compute_engineer` 调用 `modeling_apply_surgical_diff(rel_path, patch_text)`（单模块写锁 + 自动绑定已保存的 Dev 防退化门禁）。
   - 若用户提出补充文档外的一线业务经验，调用 `modeling_submit_experience(...)` 经脱敏检查后展示签批卡等待用户签批；用户确认后调用 `modeling_commit_experience(...)` 写入实例台账（不修改模型主结构）。
   - 用户确认发布时调用 `modeling_publish_version(action="publish")`。
