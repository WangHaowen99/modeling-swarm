# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify a frozen Desktop build bundles domain-agnostic modeling_studio & modeling_team."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

LOGGER = logging.getLogger(__name__)
_REQUIRED_RELATIVE_PATHS = (
    Path("jiuwenswarm") / "extensions" / "modeling_studio" / "extension.yaml",
    Path("jiuwenswarm") / "extensions" / "modeling_studio" / "extension.py",
    Path("jiuwenswarm")
    / "resources"
    / "agent"
    / "workspace"
    / "plugins"
    / "agent_groups"
    / "modeling_team"
    / "manifest.json",
    Path("jiuwenswarm")
    / "resources"
    / "agent"
    / "workspace"
    / "plugins"
    / "agent_groups"
    / "modeling_team"
    / "agents"
    / "leader"
    / "AGENT.md",
)


def verify_modeling_studio_bundle(*, allow_unfrozen: bool = False) -> None:
    """Verify modeling_studio files, modeling_team AgentGroup, and Stage 0-3/5 pipeline."""
    if getattr(sys, "frozen", False):
        bundle_root = getattr(sys, "_MEIPASS", None)
        if not bundle_root:
            raise RuntimeError("Frozen modeling_studio bundle root is unavailable")
        root = Path(bundle_root)
    elif allow_unfrozen:
        root = Path(__file__).resolve().parent.parent
    else:
        raise RuntimeError("modeling_studio bundle verification must run inside the frozen executable")

    for rel in _REQUIRED_RELATIVE_PATHS:
        target = root / rel
        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(f"Bundled modeling_studio file is missing or empty: {target}")

    preset_data_dir = root / "jiuwenswarm" / "extensions" / "modeling_studio" / "data"
    if preset_data_dir.exists():
        raise RuntimeError(f"Obsolete preset sample data directory should not be bundled: {preset_data_dir}")

    from openjiuwen.agent_teams.experts import load_agent_group_package

    team_dir = (
        root
        / "jiuwenswarm"
        / "resources"
        / "agent"
        / "workspace"
        / "plugins"
        / "agent_groups"
        / "modeling_team"
    )
    templates = load_agent_group_package(team_dir)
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

            ing = engine.ingest_session_sources(
                "verify-generic",
                file_paths=[str(doc_path), str(csv_path)],
                task_goal="构建仓储库存模型",
            )
            if not ing.get("ok") or ing.get("stage") != "stage1_map_reduce":
                raise RuntimeError(f"Stage 0 ingest failed: {ing}")

            sql_res = engine.query_readonly_snapshot("verify-generic", "SELECT COUNT(*) AS cnt FROM sku_inventory")
            if not sql_res.get("ok") or sql_res["rows"][0]["cnt"] != 2:
                raise RuntimeError(f"Read-only snapshot query failed: {sql_res}")

            bp = engine.submit_blueprint_proposal(
                "verify-generic",
                {
                    "model_name": "仓储库存模型",
                    "boundary_text": "仅纳入在库 SKU 与标准补货规则",
                    "objects": [{"name": "库存台账", "data_source": "sku_inventory"}],
                    "rules": [{"name": "安全库存补货规则"}],
                },
            )
            if not bp.get("ok") or bp.get("stage") != "stage1_awaiting_blueprint":
                raise RuntimeError(f"Stage 1 blueprint failed: {bp}")

            # Verify hard HITL write gate blocks writes before confirmation
            blocked = engine.write_modeling_artifact("verify-generic", "ontology/object/库存台账.md", "# 提前写入")
            if not blocked.get("blocked"):
                raise RuntimeError("Write gate failed to block write during stage1_awaiting_blueprint")

            conf = engine.confirm_and_freeze_blueprint("verify-generic")
            if not conf.get("ok") or conf.get("stage") != "stage2_generate":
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
                raise RuntimeError(f"Stage 3 verify failed: {ver}")
        finally:
            if prev_data_dir is None:
                os.environ.pop("JIUWENSWARM_DATA_DIR", None)
            else:
                os.environ["JIUWENSWARM_DATA_DIR"] = prev_data_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    verify_modeling_studio_bundle(allow_unfrozen="--allow-unfrozen" in sys.argv)
    LOGGER.info("modeling_studio bundle verification passed (domain-agnostic + modeling_team)")
