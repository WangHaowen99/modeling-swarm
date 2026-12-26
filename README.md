# modeling-swarm

面向 WorkSwarm（JiuwenSwarm）的**领域无关多智能体知识与计算建模工作室**（`modeling_studio` 扩展 + `modeling_team` 8 专家团）。

从用户上传的任意企业非结构化文档与结构化数据出发，在物理护栏与只读沙箱约束下，自动化完成「资料剖析 → 专家会诊与人工蓝图拍板 → 符号表冻结与并行建模（TBox / ABox 实例库 / Tarjan SCC 模块化计算单元）→ 独立隔离消费验收 → 双轨自动演化飞轮 + 暗知识 HITL 签批」全流程。

---

## 解决什么问题

大模型直接对海量企业资料一次性“写本体”或“写计算脚本”，在真实企业场景中会系统性撞上 5 类硬瓶颈：

1. **知识大桶与推荐发散**：把数百个产品/规则塞进少数长 Markdown 文件，消费端上下文膨胀且动辄推荐 6+ 个泛化产品，无法精准命中核心主推项与排除边界。
2. **单体计算脚本无法收敛**：复杂流程含多级串联与物料回流环，单体 `solve.py` 在多轮调优中“改下游坏上游”，3 轮盲改 0 轮可晋级。
3. **评测污染与作弊**：如果消费端能读原始文档或测试集特征词，或允许 LLM 在无出处情况下“脑补”规则入库，评测分数会失真且模型无法泛化到盲测集。
4. **越权写入与上下文膨胀**：长程多阶段建模若只靠 Prompt 约束，Agent 极易跳过人工确认、提前改冻结符号表或在自愈阶段越界修改健康文件。
5. **批量评测与飞轮耗时过长**：靠多智能体消息逐题派单，跑 8–32 题会因编排空转与重复 Prefill 耗时数分钟以上。

---

## 总体架构

```text
用户上传原始资料（文档 / 表格 / SQLite 快照）
  │
  ▼
Stage 0: 确定性解析与语料路由（ingest.py / schema_profiler.py / corpus_classifier.py）
  ├─ 表格/CSV 自动物化只读 resource/snapshot.sqlite + 字段/跨表关联画像
  └─ 文档四分类：全文精读骨架 / 实体档案卡（59.6× 压缩）/ 同构产品清单 / 噪声跳过
  │
  ▼
Stage 1: 专家并行研读 + 人工蓝图确认（spec_reader / data_explorer / model_architect / review_auditor）
  └─ 输出拟建对象、关系、规则与计算拓扑蓝图 → 物理阻断写产物，等待用户点击确认冻结符号表
  │
  ▼
Stage 2: 符号表冻结 + 并发生成（concurrent_ops.py / abox_engine.py / compute_graph.py / compute_ops.py）
  ├─ TBox：对象 / 操作 / 规则 / 指标 Markdown（强制逐行原文引用与零悬空链接）
  ├─ ABox：并发分块抽取 + 2-Pass 分桶消歧 + SQLite FTS5 二元分词 / Dense RRF 混合检索索引
  └─ Compute：Tarjan SCC 强连通分量缩点 → 拓扑分层 stages/m1..mk.py + 全表只读 data_views 白名单
  │
  ▼
Stage 3: 独立只读验收与受控自愈（model_consumer + result_verifier + ConsumerIsolationRail）
  ├─ 结构验真 + ABox 外键/基数验真 + 沙箱双跑确定性验真（含 LIMIT 1 轻量视图探针）
  └─ 隔离只读消费专家答题（单轮并行工具调用 + KV Prefix Cache）→ 独立裁判批卷
  │
  ▼
Stage 5: 双轨演化飞轮 + 暗知识 HITL 签批（evolution_flywheel.py / surgical_diff.py / tacit_validation.py）
  ├─ Track A（计算类）：按 Tarjan 拓扑序逐模块单文件写锁 + 4 道硬门禁（AST 反作弊 / +5% 参数微扰 / 双跑确定性 / Dev 上游单调锁）
  ├─ Track B（问答/ABox 类）：Fail-First 错题归因 → 影子工作区小步补丁 → 失分题提升 + 已通过题 0 回退
  └─ 暗知识 HITL：脱敏签批卡 → 强制 human_approved 来源 + 时间戳 + 零题干特征词泄漏 → 原子落盘
```

---

## 核心架构取舍摘要

详细的第一性原理推导、最强反对理由与代价分析见 [`docs/architecture-and-tradeoffs.md`](docs/architecture-and-tradeoffs.md)。

| 决策维度 | 最终选择 | 放弃方案 | 接受的代价 |
|---|---|---|---|
| **宿主集成方式** | 后端零侵入（0 行修改 WorkSwarm Python 核心），仅前端补 21 文件通用插件挂点 | 直接把建模逻辑写死在 WorkSwarm 主仓 | 前端需维护一份小型宿主补丁，随宿主重构需同步 rebase |
| **阶段与权限约束** | `ModelingFlowGuardRail` + `ConsumerIsolationRail` 在 `before_tool_call` 物理拦截 | 仅靠 System Prompt 嘱咐 Agent 守规矩 | 合法但未预登记的新工具需显式加入白名单 |
| **大规模同类条目建模** | TBox（概念骨架）与 ABox（JSONL 实例库 + SQLite FTS5/Dense 索引）双层分离 | 把全部产品/场景扁平塞入 Markdown 文件 | 增加抽取、2-Pass 消歧与索引维护链路 |
| **复杂定量计算拆解** | 确定性 Tarjan SCC 缩点分阶段 `m1..mk` + `solve.py` 编排 | 单体 `solve.py` 一次性生成与整文件重写 | 模块间接口字典需严格对齐；初期生成需一次额外拓扑规划 |
| **只读数据视图白名单** | Stage 2 默认注册 `snapshot.sqlite` 全业务表 + 验真探针改为 `LIMIT 1` | 由 LLM 在 Stage 2 按需挑表声明 | `compute.yaml` 体积略增几十行；仍保留只读与单条 `SELECT` 硬边界 |
| **批量评测执行架构** | 专家团台前 1 次派单，台下并发无记忆执行 + 固定前缀吃满 Prefix Cache | 通过团队消息一题一题在专家间转发 | 单题内部推理过程不逐条铺满群聊时间线，需在右侧面板查看明细 |
| **演化防退化机制** | 4 道硬门禁（AST 反作弊 / 参数微扰 / 确定性 / 单调锁）+ 影子试跑自动回滚 | 允许无门禁多轮自由修改 | 局部搜索步长受限（单次补丁限行数），前期探索回滚率偏高 |

---

## 核心 PoC 与真模型实测结果（`glm-5.2`）

完整分阶段实验数据、方差分析、负控/迁移验证及残余局限见 [`docs/poc-benchmarks.md`](docs/poc-benchmarks.md)。

| 场景与实验 | 关键指标变化（真实 `glm-5.2`） | 说明 |
|---|---|---|
| **银行营销 · PoC 架构演进**（8 题） | 加权分 `0.3125 → 0.4375 → 0.5000`（3-run 均值）；核心产品命中率 `50.0% → 79.2%`；发散过载 `6/8 → 0/8`；Prefix Cache 命中 **79.4%** | 对比「大桶 Markdown」→「TBox+ABox」→「2-Pass 消歧」→「FTS5+Dense RRF 混合检索」 |
| **银行营销 · 暗知识 HITL 签批（Exp 5）** | 原 8 题 `0.500 → 0.750`（核心命中 `100%`）；**未见过的迁移 6 题 `0.375 → 0.750`（Strict Pass `8.3% → 58.3%`）**；反例 2 题保持 `1.000`；4 项治理负控测试 **100% 拦下** | 验证脱敏通用业务暗知识具备真实跨场景泛化能力，而非过拟合原题 |
| **银行营销 · WorkSwarm 端到端 Track B 飞轮** | 3 轮自动飞轮 **`43.75% → 68.75% (+25.0pp)`**（R1 PROMOTE `43.8→56.3`，R2 因回退 1 题被自动 ROLLBACK，R3 PROMOTE `56.3→68.8`），0 反作弊违规 | 完整跑通 WorkSwarm `modeling_studio` 隔离消费专家 + 裁判专家闭环 |
| **石化炼化 · PoC 模块化 + 小步 Diff 接力（Exp 2A/2B）** | 语料压缩 `59.6×`；Tarjan SCC 识别 14 节点 / 38 边 / 2 回流环 → 5 阶段；Dev-16 `0.1298 → 0.5173`，**盲考 Holdout-16 `0.2192 → 0.5510`**（PX/苯 100% 命中，0 崩溃，单次求解 `1.5ms`） | 对比单体 `solve.py` 3 轮盲改 0 晋级（停滞在 Dev `0.2519` / Holdout `0.3038`） |
| **石化炼化 · WorkSwarm 端到端 Track A 飞轮** | 14 次自动尝试（2 采纳 / 12 回滚，144.9s）：Dev-16 MAE **`51.85 → 42.90 (-17.3%)`**，盲考 Holdout-16 MAE **`51.67 → 41.50 (-19.7%)`**；退化探针被 Auto-Bound Gate 4 自动拦截回滚 | 验证自然语言题集自动编译、自动阶段归因、四道门禁与在线消费端 1 轮直调计算模块 |
| **工程治理与零侵入验真** | 4 槽位热插拔 0 行核心代码改动；Rail 状态跨重启持久化；AST 反作弊 0 误报 + 3 类作弊全拦截；`jiuwenswarm` 原生 Rail 集成 0 行上游改动 | 全部通过自动化单元测试（15 passed）与 Bundle 领域无关性静态验真 |

---

## 仓库目录

| 路径 | 说明 |
|---|---|
| `extensions/modeling_studio/` | WorkSwarm `modeling_studio` 应用扩展完整源码（`backend/core/` 16 个领域无关核心引擎、`engine.py`、`rail.py`、`tools.py`、`extension.py` 与 `frontend/` 7 个 React/TS 文件） |
| `agent_groups/modeling_team/` | 8 专家建模团完整定义（`leader`、`spec_reader`、`data_explorer`、`model_architect`、`compute_engineer`、`review_auditor`、`model_consumer`、`result_verifier`） |
| `tests/` | `test_modeling_studio.py`（12 项单元与契约测试）与 `verify_modeling_studio_bundle.py`（领域无关性与专家团静态验真） |
| `patches/jiuwenswarm/` | 面向 `jiuwenswarm` 基线 `b98ec8c7d` 的前端通用应用插件扩展点补丁及应用说明 |
| `docs/architecture-and-tradeoffs.md` | 完整架构设计、演进路径与 10 项第一性原理架构取舍 |
| `docs/poc-benchmarks.md` | 银行金融与石化炼化双领域 PoC 及 WorkSwarm 端到端实测完整数据与局限评估 |
| `docs/contracts.md` | 工作区产物协议、Stage 0–5 状态机、Rail 隔离白名单、29 个原生工具与 8 个 Gateway RPC 契约 |

---

## 快速接入与验证

1. 按 [`patches/README.md`](patches/README.md) 将本仓补丁、扩展与专家团装入 `jiuwenswarm`（Python 3.11–3.14 + Node 20+）。
2. 模型配置复用 WorkSwarm 当前会话所选模型（OpenAI 兼容接口，`session_llm.py` 自动从运行态或环境变量解析，拒绝占位模型名与未配置凭据，不在本仓存放任何密钥）。
3. 跑完定向回归验证：
   - 单元测试：`pytest --no-cov tests/unit_tests/extensions/test_modeling_studio.py tests/unit_tests/server/extensions/test_agent_group_scan.py`（15 passed）
   - 领域无关性验真：`python scripts/verify_modeling_studio_bundle.py --allow-unfrozen`
   - 前端构建：`cd jiuwenswarm/channels/web/frontend && npm run build`
