---
name: modeling-approach
description: 面向任意业务资料的通用知识与计算建模参考思路（可在技能管理中直接编辑、删改或替换为团队自定义方法论）。
---

# 通用业务建模参考思路

这是一份**建议思路**，而非强制流水线。你可以根据当前资料形态、用户目标和团队成员自由调整、跳过或反复迭代任意环节。

## 推荐协作节奏（按需取舍）

1. **先看清工作区现状**
   - 调用 `modeling_get_status` 了解已上传资料、已有模型条目、计算步骤、校验状态与发布状态。
   - 若有新上传资料且尚未整理，调用一次 `modeling_prepare_sources`（按文件哈希自动缓存，资料未变会直接秒返，不必重复执行）。

2. **按资料形态决定投入哪些专家**
   - **有数据表/Excel/数据库**：安排数据探查员用 `modeling_query_snapshot` 核对真实表名、主键、跨表关联和字段编码口径。
   - **有长文档/制度/规范**：按需调用 `modeling_map_extract_chunks` 提取核心业务对象、规则、指标与原文行号，局部歧义再用 `modeling_read_chunk` / `modeling_read_source_line` 复核。
   - **复杂任务或用户希望先对齐范围**：由架构师整合方案（推荐写入结构化 JSON 文件），再由**建模负责人（`leader`）**调用 `modeling_submit_blueprint`（传 `blueprint_file` 路径或精简的 `objects/operations/rules/metrics` 列表，切勿传空列表）呈现《建模方案确认卡》并保留 `workswarm-card` 代码块，待用户确认后由 `leader` 调用 `modeling_confirm_blueprint` 锁定术语表。
   - **增量微调或简单改动**：不必重新走全套方案会诊，直接用 `modeling_write_artifact` 或 `modeling_apply_surgical_diff` 精准修改即可。

3. **构建模型产物（按需组合）**
   - **业务对象 / 操作 / 规则 / 指标**：可由架构师调用 `modeling_batch_generate_artifacts` 批量生成，或用 `modeling_write_artifact` 逐份精修。
   - **大批量同类清单（产品/条款/目录）**：调用 `modeling_extract_abox_instances` 抽取结构化业务实例并建只读检索索引。
   - **定量计算 / 上下游排产 / 公式核算**：由计算工程师先调 `modeling_plan_compute_modules` 拆解依赖步骤，再调 `modeling_generate_compute_unit` 生成并试算验真。

4. **独立质检、修复与盲测验收**
   - **规范质检**：由复核员或负责人调用 `modeling_run_verify` 做只读全量校验；若有报错，可直接用 `modeling_batch_heal_artifacts` 修复报错文件，或定向重写对应实例/计算步骤后再复查。
   - **独立盲测（建 / 答 / 判分离）**：需要试问或批测时，把题目交给严格只读且不接触原始资料的 `model_consumer`（`modeling_ask_consumer` / `modeling_batch_answer_cases`），再由 `result_verifier` 调用 `modeling_grade_answers` 独立打分。
   - **持续调优与经验沉淀**：
     - 拥有练习题（Dev）时，可用 `modeling_run_evolution_flywheel` 或 `modeling_apply_surgical_diff` 小步优化（严禁将保留评测集传入优化闭环）。
     - 一线业务经验用 `modeling_submit_experience` 过脱敏防作弊校验，签批后 `modeling_commit_experience` 落盘。

5. **版本发布**
   - 确认工作区产物与校验结果满意后，调用 `modeling_publish_version` 归档不可变发布快照；发布后仍可随时在草稿上继续下一轮迭代。

## 始终遵守的表达与安全准则

- **对外业务表达**：面向业务用户使用清晰通俗的中文，避免堆砌内部工程术语与内部编号；需要引用出处时附文档名与原文行号。
- **不编造、不越界**：绝不篡改原始上传资料（`resource/`）或已发布快照（`releases/`），绝不在模型中硬编码测试题答案。
