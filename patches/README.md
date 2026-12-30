# 宿主 WorkSwarm（jiuwenswarm）补丁说明

`modeling_studio` 后端与 8 人专家团（`modeling_team`）完全运行在 WorkSwarm 既有的扩展与 Agent Group 机制上，**对 `jiuwenswarm` Python 后端、Gateway 与 `agent-core` 的源码修改为 0 行**。

仅前端桌面宿主需要一组通用应用插件扩展点（共 21 个文件：19 处修改 + 2 个新增文件），用于在对话流内渲染插件交互卡、在输入框挂载资料附件钩子，以及复用右侧任务抽屉的 3 个标准 Tab（模型视图 / 改动审查 / 效果验证）。

## 基线

- 仓库：`jiuwenswarm`（`develop` 分支）
- 基线提交：`b98ec8c7d192a9d1e8a18e25e381e8d6eda743ba`

## 补丁清单

| 补丁 | 作用 |
|---|---|
| `0001-modeling-studio-web-host-hooks.patch` | 补齐应用插件前端扩展点：`taskHooks.ts`（`beforeTurn` / `beforeChatSend` 钩子注册）、`taskPanelRegistry.ts`（右侧面板插件 Tab 注册）、`ApplicationPluginOutlet.tsx`（消息卡片/输入栏/附件菜单出口）、`ChatPanel` / `ToolPanel` / `teamArea` 挂点与中英文文案 |

## 应用方式

```bash
git clone <jiuwenswarm-repo-url> jiuwenswarm && cd jiuwenswarm
git switch -c feat-modeling-studio b98ec8c7d192a9d1e8a18e25e381e8d6eda743ba

# 1. 应用前端通用扩展点补丁
git apply /path/to/modeling-swarm/patches/jiuwenswarm/0001-modeling-studio-web-host-hooks.patch

# 2. 复制扩展、专家团与测试文件
cp -R /path/to/modeling-swarm/extensions/modeling_studio jiuwenswarm/extensions/modeling_studio
cp -R /path/to/modeling-swarm/agents/agent_groups/modeling_team \
      jiuwenswarm/resources/agent/workspace/plugins/agent_groups/modeling_team
cp -R /path/to/modeling-swarm/agents/agent_templates/* \
      jiuwenswarm/resources/agent/workspace/plugins/agent_templates/
cp -R /path/to/modeling-swarm/skills/modeling-approach \
      jiuwenswarm/resources/agent/workspace/skills/modeling-approach
cp /path/to/modeling-swarm/tests/test_modeling_studio.py tests/unit_tests/extensions/
cp /path/to/modeling-swarm/tests/verify_modeling_studio_bundle.py scripts/

# 3. 验证后端测试、Bundle 领域无关性与前端构建
PYTHONPATH=. .venv/bin/python -m pytest --no-cov \
  tests/unit_tests/extensions/test_modeling_studio.py \
  tests/unit_tests/server/extensions/test_agent_group_scan.py
.venv/bin/python scripts/verify_modeling_studio_bundle.py --allow-unfrozen
(cd jiuwenswarm/channels/web/frontend && npm run build)
```
