# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify Modeling Studio native extension layout (5 resource dirs) & core pipeline."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
from pathlib import Path

LOGGER = logging.getLogger(__name__)


def _resolve_layout(root: Path) -> dict[str, Path]:
    """Support both standalone 5-resource repo layout and packaged jiuwenswarm layout."""
    if (root / "agents" / "agent_groups" / "modeling_team" / "manifest.json").is_file():
        return {
            "ext_dir": root / "extensions" / "modeling_studio",
            "templates_dir": root / "agents" / "agent_templates",
            "group_dir": root / "agents" / "agent_groups" / "modeling_team",
            "skill_dir": root / "skills" / "modeling-approach",
            "mcp_dir": root / "mcp",
            "rail_dir": root / "rails" / "modeling_studio_guard",
        }
    return {
        "ext_dir": root / "jiuwenswarm" / "extensions" / "modeling_studio",
        "templates_dir": root / "jiuwenswarm" / "resources" / "agent" / "workspace" / "plugins" / "agent_templates",
        "group_dir": root / "jiuwenswarm" / "resources" / "agent" / "workspace" / "plugins" / "agent_groups" / "modeling_team",
        "skill_dir": root / "jiuwenswarm" / "resources" / "agent" / "workspace" / "skills" / "modeling-approach",
        "mcp_dir": root / "jiuwenswarm" / "resources" / "modeling_studio" / "mcp",
        "rail_dir": root / "jiuwenswarm" / "resources" / "modeling_studio" / "rails" / "modeling_studio_guard",
    }


def verify_modeling_studio_bundle(*, allow_unfrozen: bool = False) -> None:
    """Verify all 5 native resource trees, 4 MCP groups, Guard Rail, and core modeling pipeline."""
    if getattr(sys, "frozen", False):
        bundle_root = getattr(sys, "_MEIPASS", None)
        if not bundle_root:
            raise RuntimeError("Frozen modeling_studio bundle root is unavailable")
        root = Path(bundle_root)
    elif allow_unfrozen:
        root = Path(__file__).resolve().parent.parent
    else:
        raise RuntimeError("modeling_studio bundle verification must run inside the frozen executable")

    layout = _resolve_layout(root)
    required_files = (
        layout["ext_dir"] / "extension.yaml",
        layout["ext_dir"] / "extension.py",
        layout["group_dir"] / "manifest.json",
        layout["group_dir"] / "agents" / "leader" / "AGENT.md",
        layout["skill_dir"] / "SKILL.md",
        layout["mcp_dir"] / "servers.json",
        layout["mcp_dir"] / "server.py",
        layout["rail_dir"] / "rail.py",
    )
    for target in required_files:
        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(f"Bundled modeling_studio file is missing or empty: {target}")

    preset_data_dir = layout["ext_dir"] / "data"
    if preset_data_dir.exists():
        raise RuntimeError(f"Obsolete preset sample data directory should not be bundled: {preset_data_dir}")

    # Verify RailManager accepts rails/modeling_studio_guard/rail.py
    from jiuwenswarm.agents.harness.common.plugins.rail_manager import RailManager

    rail_src = (layout["rail_dir"] / "rail.py").read_text(encoding="utf-8")
    RailManager._validate_rail_file(rail_src, "modeling_studio_guard")

    # Verify all 8 experts load in modeling_team with zero legacy Python tool/rail shells
    from openjiuwen.agent_teams.experts import load_agent_group_package

    templates = load_agent_group_package(layout["group_dir"])
    expected_agents = {
        "leader",
        "data_explorer",
        "spec_reader",
        "model_architect",
        "review_auditor",
        "compute_engineer",
        "model_consumer",
        "result_verifier",
    }
    if not expected_agents.issubset(set(templates.keys())):
        raise RuntimeError(f"modeling_team missing agents: {expected_agents - set(templates.keys())}")
    for name, tpl in templates.items():
        if getattr(tpl, "tools", None) or getattr(tpl, "rails", None):
            raise RuntimeError(f"Template {name} must be pure declarative (0 Python tools/rails)")

    # Verify leader is least-privilege (modeling-admin only) and 4 MCP servers expose 27 distinct tools
    from openjiuwen.harness.resources.template_card import load_agent_template_card

    for name in expected_agents:
        card = load_agent_template_card(layout["group_dir"] / "agents" / name / "manifest.json")
        conns = tuple(card.connectors or ())
        if name == "leader" and conns != ("modeling-admin",):
            raise RuntimeError(f"Expected leader connectors == ('modeling-admin',), got: {conns}")
        if {"modeling-admin", "modeling-consume"}.issubset(set(conns)):
            raise RuntimeError(f"Template {name} must not mount both modeling-admin and modeling-consume")

    spec = importlib.util.spec_from_file_location("modeling_studio_mcp_verify", layout["mcp_dir"] / "server.py")
    assert spec and spec.loader
    mcp_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp_mod)
    by_group = mcp_mod.list_all_group_tools()
    all_tools = [t for lst in by_group.values() for t in lst]
    shared_admin_consume = set(by_group.get("modeling-admin", [])) & set(by_group.get("modeling-consume", []))
    if (
        len(by_group) != 4
        or len(set(all_tools)) != 27
        or shared_admin_consume != {"modeling_get_status"}
        or len(all_tools) != 28
    ):
        raise RuntimeError(
            f"Expected 4 MCP groups with 27 distinct tools (only modeling_get_status shared by admin/consume), got: {by_group}"
        )

    with tempfile.TemporaryDirectory(prefix="workswarm-modeling-verify-") as tmpdir:
        prev_data_dir = os.environ.get("JIUWENSWARM_DATA_DIR")
        os.environ["JIUWENSWARM_DATA_DIR"] = tmpdir
        try:
            from jiuwenswarm.extensions.modeling_studio.backend import engine

            tmp_root = Path(tmpdir)
            doc_path = tmp_root / "warehouse_policy.md"
            doc_path.write_text(
                "# 仓储调度规范\n\n## 补货规则\n当 SKU 库存低于安全库存阈值时，触发自动补货单。\n",
                encoding="utf-8",
            )
            csv_path = tmp_root / "sku_inventory.csv"
            csv_path.write_text(
                "sku_id,warehouse_code,on_hand_qty\nSKU001,WH_A,120\nSKU002,WH_B,45\n",
                encoding="utf-8",
            )

            ing = engine.prepare_session_sources(
                "verify-generic",
                file_paths=[str(doc_path), str(csv_path)],
                task_goal="构建仓储库存模型",
                classify=False,
            )
            if not ing.get("ok") or not ing.get("workspace_facts", {}).get("has_sources"):
                raise RuntimeError(f"Source prepare failed: {ing}")

            # Hash-based idempotency: second call hits cache
            ing2 = engine.prepare_session_sources(
                "verify-generic",
                file_paths=[str(doc_path), str(csv_path)],
                classify=False,
            )
            if not ing2.get("ok") or not ing2.get("cached"):
                raise RuntimeError(f"Expected idempotent cache hit on prepare_session_sources: {ing2}")

            sql_res = engine.query_readonly_snapshot("verify-generic", "SELECT COUNT(*) AS cnt FROM sku_inventory")
            if not sql_res.get("ok") or sql_res["rows"][0]["cnt"] != 2:
                raise RuntimeError(f"Read-only snapshot query failed: {sql_res}")

            # Workspace path boundary guard blocks writes to protected resource/ or releases/
            blocked = engine.write_modeling_artifact("verify-generic", "resource/text/tamper.md", "# tamper")
            if not blocked.get("blocked"):
                raise RuntimeError("Workspace guard failed to block write into protected resource/ directory")

            bp = engine.submit_blueprint_proposal(
                "verify-generic",
                {
                    "model_name": "仓储库存模型",
                    "boundary_text": "仅纳入在库 SKU 与标准补货规则",
                    "objects": [{"name": "库存台账", "data_source": "sku_inventory"}],
                    "rules": [{"name": "安全库存补货规则"}],
                },
            )
            if not bp.get("ok"):
                raise RuntimeError(f"Blueprint proposal failed: {bp}")

            conf = engine.confirm_and_freeze_blueprint("verify-generic")
            if not conf.get("ok"):
                raise RuntimeError(f"Blueprint confirm failed: {conf}")

            obj_res = engine.write_modeling_artifact(
                "verify-generic",
                "ontology/object/库存台账.md",
                (
                    "# 对象描述\n仓库 SKU 实时库存对象。\n\n"
                    "# 数据来源\nsku_inventory\n\n"
                    "# 对象属性清单\n"
                    "| 中文名 | 英文名称 | 类型 | 必填 | 唯一 | 示例 | 规则 |\n"
                    "| --- | --- | --- | --- | --- | --- | --- |\n"
                    "| SKU编号 | sku_id | 字符串 | 是 | 是 | SKU001 | 主键 |\n"
                ),
            )
            if not obj_res.get("ok") or obj_res.get("instant_issues"):
                raise RuntimeError(f"Artifact write/check failed: {obj_res}")

            ver = engine.run_stage_verify("verify-generic")
            if not ver.get("ok") or ver.get("error_count") != 0:
                raise RuntimeError(f"Verify failed: {ver}")
        finally:
            if prev_data_dir is None:
                os.environ.pop("JIUWENSWARM_DATA_DIR", None)
            else:
                os.environ["JIUWENSWARM_DATA_DIR"] = prev_data_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    verify_modeling_studio_bundle(allow_unfrozen="--allow-unfrozen" in sys.argv)
    LOGGER.info("modeling_studio bundle verification passed (5 native resources + 4 MCPs + guard rail)")
