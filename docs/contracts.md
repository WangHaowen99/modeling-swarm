# 契约与接口规范

本文档定义 `modeling_studio` 扩展与 `modeling_team` 专家团的工作区目录协议、阶段状态机、Rail 物理隔离边界、8 专家分工、29 个原生工具、8 个 Gateway RPC 以及前端插件契约。

---

## 1. 会话工作区目录协议

每个建模会话拥有独立隔离工作区 `<session_workspace>/`：

```text
<session_workspace>/
├── resource/
│   ├── raw/                          # 用户上传的原始资料副本（只读参考）
│   ├── text/                         # Stage 0 解析后的逐行可读 Markdown 文本
│   └── snapshot.sqlite               # Stage 0 自动物化的只读业务数据表快照
├── ontology/                         # TBox：概念模型与业务规则（带逐行原文出处）
│   ├── object/*.md                   # 业务对象定义（字段 100% 对齐数据表）
│   ├── action/*.md                   # 业务操作定义
│   ├── rule/*.md                     # 业务规则定义（禁止悬空链接）
│   ├── metric/*.md                   # 衡量指标定义
│   └── domain_summary.md             # 领域建模蓝图总览
├── instances/                        # ABox：大规模同构业务条目与关系实例库
│   ├── objects/*.jsonl               # 业务条目 / 业务场景实例（含唯一 ID 与出处行号）
│   └── relations/*.jsonl             # 场景→条目推荐/排除边、条目配套组合边
├── compute/                          # 只读沙箱定量计算单元
│   └── <unit_name>/
│       ├── compute.yaml              # input_schema / output_schema / 全表只读 data_views 白名单
│       ├── solve.py                  # Tarjan 拓扑编排入口（仅负责调用 stages/m1..mk）
│       └── stages/m1..mk.py          # 按 Tarjan SCC 拆分的分阶段计算模块
└── .modeling-state/                  # 系统托管状态与审计产物（禁止专家手工篡改）
    ├── rail_state.json               # 持久化阶段状态机、允许写路径白名单、拦截事件日志
    ├── stage1_map.json               # Stage 0/1 资料分类、数据画像与要点参数卡
    ├── blueprint.json                # 人工确认冻结后的符号表与建模蓝图
    ├── abox_index.sqlite             # ABox FTS5 二元分词 + 可选 Dense 向量索引（带哈希缓存）
    ├── compute_module_plan.json      # Tarjan SCC 缩点与拓扑分层计划
    ├── dev_eval_suite.json           # 持久化 Dev 集（供 Stage 5 Gate 4 自动绑定）
    ├── eval_answers.json             # 隔离消费端最新答卷
    ├── eval_report.json              # 独立裁判最新评分报告
    ├── flywheel_history.json         # Stage 5 双轨演化飞轮每轮 PROMOTE/ROLLBACK 轨迹
    └── diff_commits.json             # Stage 5 单模块小步 Diff 逐行审查记录
```

---

## 2. Stage 0 → 5 状态机与物理写锁边界

由 `backend/core/rail_state.py` 与 `backend/rail.py:ModelingFlowGuardRail`（`priority=85`）在 `before_tool_call` 强制执行：

| 阶段 | 状态名 | 允许动作与物理写边界 | 阻断项 |
|---|---|---|---|
| **Stage 0** | `stage0_pending` → `stage0_ready` | 确定性解析真实上传资料、构建 `snapshot.sqlite`、四分类语料路由 | 未上传真实资料直接建模；写任何 `ontology/`/`compute/` 文件 |
| **Stage 1** | `stage1_blueprint` | 并行精读与数据探查、提交建模方案确认卡 | 未经用户确认即批量生成或写入产物文件 |
| **Stage 2** | `stage2_generate` | 冻结符号表后并发生成 TBox、ABox 实例库与 Tarjan SCC 计算模块 | 修改 `resource/` 原始文件；越出工作区绝对路径写入 |
| **Stage 3** | `stage3_verify` / `stage3_heal` | `stage3_verify` 全工作区**只读**验真 + 隔离消费评测；`stage3_heal` 仅解锁本次检查报错的 `failing_files` 列表 | 只读阶段一切写操作；自愈阶段触碰健康文件 |
| **Stage 5** | `stage5_evolve` | 计算类每次物理**仅解锁 1 个 `stages/m_k.py`**（`compute.yaml` 与其余模块全锁）；问答类在影子工作区验证通过后原子落盘；暗知识经脱敏签批卡审核后提交 | 整文件重写（超变更行数上限）、跨模块越权写、未签批 `llm_inferred` 补丁、含测试题特征词补丁 |

---

## 3. 8 人建模专家团（`modeling_team`）与隔离边界

位于 `agent_groups/modeling_team/manifest.json`：

| 专家角色 | 职责定位 | 挂载 Rail |
|---|---|---|
| `leader` | 团长：按 Stage 0→5 调度阶段推进、向用户呈现确认卡与签批卡、统一向消费/评测专家派单 | `ModelingFlowGuardRail` |
| `spec_reader` | 规程深读员：精读全局规程、提取参数卡与核心业务规则出处 | `ModelingFlowGuardRail` |
| `data_explorer` | 数据探查员：核实 `snapshot.sqlite` 表结构、跨表关联与字段口径 | `ModelingFlowGuardRail` |
| `model_architect` | 模型架构师：设计对象/规则蓝图、执行 TBox 与 ABox 并发建模及问答轨道修补 | `ModelingFlowGuardRail` |
| `compute_engineer` | 计算工程师：规划 Tarjan SCC 拓扑分层、生成分阶段计算单元及执行 Stage 5 小步 Diff 调优 | `ModelingFlowGuardRail` |
| `review_auditor` | 复核评审员：独立检查边界一致性、要点保留率、出处完整性与脱敏合规 | `ModelingFlowGuardRail` |
| `model_consumer` | **模型消费专家（按需唤醒，0 建模记忆）**：仅查已建模型回答业务试问与批量评测题 | **`ConsumerIsolationRail`（priority=95）** |
| `result_verifier` | 结果验真/评测专家：运行结构/沙箱验真与独立裁判批卷，输出失分归因单 | `ModelingFlowGuardRail` |

### `ConsumerIsolationRail` 物理白名单（`backend/rail.py`）
- **仅放行 8 个只读模型消费工具**：
  `modeling_query_abox`、`modeling_get_instances`、`modeling_search_ontology`、`modeling_query_snapshot`、`modeling_run_compute_unit`、`modeling_batch_answer_cases`、`modeling_ask_consumer`、`modeling_get_status`（外加团队通信原语如 `send_message` / `complete_task`）。
- **物理拦截**：`read_file`、`write_file`、`edit_file`、`bash`、`execute_shell`、联网搜索及任何读取 `resource/text/` 或 `.modeling-state/stage1_map.json` 的工具调用。

---

## 4. `compute.yaml` 只读视图与轻量验真契约

- **全表默认白名单（`backend/core/compute_ops.py`）**：Stage 2 生成 `compute.yaml` 时调用 `ensure_all_snapshot_table_views()`，自动将 `resource/snapshot.sqlite` 中所有非 `sqlite_%` 业务表以**原表名**注册为 `SELECT * FROM "<table_name>"`，并合并保留 LLM 自定义的别名视图。
- **只读沙箱执行（`backend/core/runtime.py`）**：
  - 仅以 `sqlite3` 只读 URI（`mode=ro`）连接快照；
  - 视图 SQL 强校验为单条无分号 `SELECT` 语句；禁止调用方拼接动态 SQL；
  - `verify_compute_unit()` 对无参视图调用 `ComputeContext.probe_view()`，执行 `SELECT * FROM (<sql>) LIMIT 1` 校验语法与可达性，避免大表全量扫入内存；
  - 强制双跑同一组 `smoke_params`，校验两次输出 JSON 规范化哈希完全一致，并拦截脚本内的文件写操作与高危模块导入。

---

## 5. 原生工具清单（29 个，`backend/tools.py`）

| 阶段 / 类别 | 工具名 |
|---|---|
| **Stage 0 资料解析与路由** | `modeling_ingest_sources`、`modeling_route_corpus`、`modeling_query_snapshot`、`modeling_read_chunk`、`modeling_read_source_line`、`modeling_get_status` |
| **Stage 1 蓝图与确认** | `modeling_map_extract_chunks`、`modeling_submit_blueprint`、`modeling_confirm_blueprint` |
| **Stage 2 并发建模** | `modeling_write_artifact`、`modeling_batch_generate_artifacts`、`modeling_extract_abox_instances`、`modeling_plan_compute_modules`、`modeling_generate_compute_unit` |
| **Stage 3 验真、自愈与隔离评测** | `modeling_run_verify`、`modeling_enter_self_heal`、`modeling_batch_heal_artifacts`、`modeling_query_abox`、`modeling_get_instances`、`modeling_search_ontology`、`modeling_run_compute_unit`、`modeling_ask_consumer`、`modeling_batch_answer_cases`、`modeling_grade_answers` |
| **Stage 5 演化飞轮、经验签批与发布** | `modeling_apply_surgical_diff`、`modeling_run_evolution_flywheel`、`modeling_submit_experience`、`modeling_commit_experience`、`modeling_publish_version` |

---

## 6. Gateway RPC 清单（8 个，`extension.py`）

| RPC 方法 | 用途 | 前端超时配置（`frontend/store.ts`） |
|---|---|---|
| `modeling.studio.state.get` | 拉取当前会话完整建模投影状态（TBox/ABox/计算流/Diff/评测/飞轮） | 默认 |
| `modeling.studio.blueprint.draft` | 更新或确认 Stage 1 蓝图草稿 | 默认 |
| `modeling.studio.source.read` | 按文件名与行号读取原文摘录（供前端出处胶囊弹窗） | 默认 |
| `modeling.studio.experience.commit` | 提交暗知识 HITL 签批决策（批准/修订/驳回） | 默认 |
| `modeling.studio.publish` | 正式发布版本或放弃草稿 | 默认 |
| `modeling.studio.eval.run` | 触发指定题库隔离评测 | 默认 / 后端异步 |
| `modeling.studio.eval.ask` | 右侧面板实时向隔离只读消费端试问单个业务问题 | **`120_000 ms`** |
| `modeling.studio.flywheel.run` | 一键启动 Stage 5 自动演化飞轮 | **`600_000 ms`** |

---

## 7. 前端扩展契约（`frontend/`）

`extensions/modeling_studio/frontend/index.tsx` 通过 WorkSwarm 应用插件宿主挂点导出：
- **对话内交互卡**（`MessageCards.tsx`）：资料分析路由卡、建模方案确认卡、模型构建与质量检查卡、一线经验脱敏签批卡；
- **右侧 3-Tab 复用视图**（`RightPanelViews.tsx`）：
  1. **模型视图**：对象关系 + Tarjan SCC 拓扑阶段卡 + 业务对象/规则清单 + ABox 实例清单 + 原始资料与逐行出处摘录栏；
  2. **改动审查**：Stage 5 演进提交时间线（含 `(已回滚)` 标记）+ 单模块写锁徽章 + 锁定文件树 + 逐行/左右对照 Diff；
  3. **效果验证**：质检 KPI + 隔离只读消费端实时试问（含耗时、命中结论胶囊、可点出处）+ 自动演化飞轮轨迹与逐题裁判明细表。
