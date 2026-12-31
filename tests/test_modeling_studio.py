"""Unit & contract tests for domain-agnostic Modeling Studio and modeling_team AgentGroup."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jiuwenswarm.extensions.modeling_studio.backend import engine
from jiuwenswarm.extensions.modeling_studio.extension import (
    ModelingStudioApplicationPlugin,
    load_mcp_server_module,
)


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    cand = here.parent.parent
    if (cand / "mcp" / "server.py").is_file():
        return cand
    for parent in here.parents:
        res = parent / "jiuwenswarm" / "resources" / "modeling_studio"
        if (res / "mcp" / "server.py").is_file():
            return res
    return cand


def _load_guard_rail_class() -> type:
    rail_path = _repo_root() / "rails" / "modeling_studio_guard" / "rail.py"
    spec = importlib.util.spec_from_file_location("modeling_studio_guard_test", rail_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ModelingStudioGuardRail


@pytest.fixture()
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "jiuwenswarm_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(data_dir))
    return data_dir


def test_stage0_requires_real_uploaded_files(isolated_data_dir: Path) -> None:
    """Never falls back to bundled presets when no files have been uploaded."""
    del isolated_data_dir
    res = engine.prepare_session_sources("sess-empty", classify=False)
    assert res["ok"] is False
    assert res["error"] == "NO_UPLOADED_FILES"

    st = engine.get_session_state("sess-empty")
    assert st["active"] is False
    assert st["workspace_facts"]["has_sources"] is False


def test_full_domain_agnostic_pipeline_and_workspace_guard(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify arbitrary domain files go through prepare -> blueprint -> build -> verify -> heal -> experience -> publish."""
    del isolated_data_dir
    spec_doc = tmp_path / "clinic_rules.md"
    spec_doc.write_text(
        "# 门诊预约与排班规程\n\n"
        "## 号源分配\n每位专家每日最多开放 30 个预约号源。\n\n"
        "## 取消政策\n就诊前 2 小时内不可线上取消预约。\n",
        encoding="utf-8",
    )
    doctors_csv = tmp_path / "doctors.csv"
    doctors_csv.write_text(
        "doctor_id,dept_name,daily_quota\nDOC_01,心内科,30\nDOC_02,神经内科,25\n",
        encoding="utf-8",
    )
    appts_csv = tmp_path / "appointments.csv"
    appts_csv.write_text(
        "appt_id,doctor_id,status\nA001,DOC_01,confirmed\nA002,DOC_02,confirmed\nA003,DOC_01,cancelled\n",
        encoding="utf-8",
    )

    sid = "sess-clinic"

    # Prepare sources (idempotent by file hash)
    ing = engine.prepare_session_sources(
        sid,
        file_paths=[str(spec_doc), str(doctors_csv), str(appts_csv)],
        task_goal="门诊排班领域建模",
        classify=False,
    )
    assert ing["ok"] is True
    assert ing["cached"] is False
    assert ing["ingest"]["schema_profile_summary"]["table_count"] == 2
    assert len(ing["ingest"]["schema_profile_summary"]["value_joins"]) >= 1
    assert len(ing["ingest"]["chunks"]) >= 1
    assert ing["workspace_facts"]["has_sources"] is True

    # Second call with unchanged files hits hash cache
    ing_cached = engine.prepare_session_sources(
        sid,
        file_paths=[str(spec_doc), str(doctors_csv), str(appts_csv)],
        classify=False,
    )
    assert ing_cached["ok"] is True
    assert ing_cached["cached"] is True

    # Read chunk with 1-based line numbers
    chunk_id = ing["ingest"]["chunks"][0]["chunk_id"]
    chunk = engine.read_chunk(sid, chunk_id)
    assert chunk["ok"] is True
    assert "L1:" in chunk["content"]

    # Read-only snapshot allows SELECT and blocks writes
    q_ok = engine.query_readonly_snapshot(sid, "SELECT COUNT(*) AS c FROM appointments")
    assert q_ok["ok"] is True and q_ok["rows"][0]["c"] == 3
    q_bad = engine.query_readonly_snapshot(sid, "DELETE FROM appointments")
    assert q_bad["ok"] is False

    # Workspace boundary guard blocks tampering with protected trees (resource/, releases/, traversal)
    for bad_path in ("resource/text/tamper.md", "releases/v1/x.md", "../escape.md"):
        blocked = engine.write_modeling_artifact(sid, bad_path, "# tamper")
        assert blocked.get("blocked") is True

    # Submit & confirm blueprint
    bp = engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "门诊预约排班模型",
            "boundary_text": "纳入门诊医生与预约记录，排除住院部排班",
            "objects": [
                {"name": "医生", "data_source": "doctors"},
                {"name": "预约单", "data_source": "appointments"},
            ],
            "rules": [{"name": "号源上限规则"}],
        },
    )
    assert bp["ok"] is True
    assert "workswarm-card" in bp["card_markdown"]

    conf = engine.confirm_and_freeze_blueprint(sid, boundary_text="纳入全部门诊医生与预约记录")
    assert conf["ok"] is True
    assert set(conf["frozen_symbols"]["object"]) == {"医生", "预约单"}

    # Write one valid object and one rule with deliberate broken anchors
    obj_ok = engine.write_modeling_artifact(
        sid,
        "ontology/object/医生.md",
        (
            "# 对象描述\n门诊坐诊医生。\n\n"
            "# 数据来源\ndoctors\n\n"
            "# 对象属性清单\n"
            "| 中文名 | 英文名称 | 类型 | 必填 | 唯一 | 示例 | 规则 |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 医生编号 | doctor_id | 字符串 | 是 | 是 | DOC_01 | 主键 |\n"
            "| 科室 | dept_name | 字符串 | 是 | 否 | 心内科 | 科室 |\n\n"
            "# 关联对象\n- 医生 → 接诊 → 预约单\n"
        ),
    )
    assert obj_ok["ok"] is True
    assert obj_ok["instant_issues"] == []

    rule_bad = engine.write_modeling_artifact(
        sid,
        "ontology/rule/号源上限规则.md",
        (
            "# 规则描述\n单日号源上限。\n\n"
            "# 规则类型\n硬约束\n\n"
            "# 适用对象\n[[不存在的对象]]\n\n"
            "# 约束表达\ndaily_quota <= 30\n\n"
            "# 原始资料来源\nresource/text/business/clinic_rules.md#L1-L999\n"
        ),
    )
    assert rule_bad["ok"] is True
    assert len(rule_bad["instant_issues"]) >= 2

    # Verify detects errors
    ver1 = engine.run_stage_verify(sid)
    assert ver1["ok"] is False
    assert ver1["failing_files"] == ["ontology/rule/号源上限规则.md"]

    # Direct fix without needing enter_self_heal state switch
    fix = engine.write_modeling_artifact(
        sid,
        "ontology/rule/号源上限规则.md",
        (
            "# 规则描述\n单日号源上限。\n\n"
            "# 规则类型\n硬约束\n\n"
            "# 适用对象\n[[医生]]\n\n"
            "# 约束表达\ndaily_quota <= 30\n\n"
            "# 原始资料来源\nresource/text/business/clinic_rules.md#L3-L4\n"
        ),
    )
    assert fix["ok"] is True
    assert fix["instant_issues"] == []

    st_after_heal = engine.get_session_state(sid)
    assert len((st_after_heal.get("diff_review") or {}).get("commits") or []) == 1

    # Re-verify passes cleanly
    ver2 = engine.run_stage_verify(sid)
    assert ver2["ok"] is True
    assert ver2["error_count"] == 0

    # Tacit experience validation: blocks case leaks, commits approved generic card with 0 TBox edits
    exp_sub = engine.submit_experience_cards(
        sid,
        cards=[
            {
                "card_id": "exp-leak",
                "title": "个案泄露草案",
                "scope": "门诊",
                "body": "患者张三专属免排队规则",
            },
            {
                "card_id": "exp-clean",
                "title": "复诊加号通用原则",
                "scope": "门诊复诊",
                "body": "当复诊患者携带当日检查结果时，可在主诊医生同意后增加复诊号源。",
            },
        ],
        forbidden_case_tokens=["张三"],
    )
    assert exp_sub["ok"] is True
    assert exp_sub["blocked_cards"] == 1

    committed = engine.commit_experience_decisions(sid, {"exp-clean": "approve"}, approver="王主任")
    receipt = committed["experience_review"]["commit_receipt"]
    assert receipt["approved_cards"] == 1
    assert receipt["tbox_files_modified"] == 0

    # Publish version
    pub = engine.publish_or_discard_model(sid, "publish")
    assert pub["workspace_facts"]["published"] is True
    assert Path(pub["published"]["release_dir"]).is_dir()


def test_native_five_resource_architecture_and_gateway_contract() -> None:
    """Verify 5 native resource trees: agents/, skills/, mcp/ (4 groups / 27 tools), rails/, and Gateway RPCs."""
    from jiuwenswarm.agents.harness.common.plugins.rail_manager import RailManager
    from openjiuwen.agent_teams.experts import load_agent_group_package
    from openjiuwen.harness.resources.template_card import load_agent_template_card

    root = _repo_root()

    # 1. Editable advisory skill
    skill_md = root / "skills" / "modeling-approach" / "SKILL.md"
    assert skill_md.is_file() and skill_md.stat().st_size > 200

    # 2. Standalone 8 agent templates with exact least-privilege MCP connectors & 0 Python tools/rails
    expected_connectors = {
        "leader": ("modeling-admin",),
        "data_explorer": ("modeling-evidence", "modeling-consume"),
        "spec_reader": ("modeling-evidence", "modeling-consume"),
        "model_architect": ("modeling-author", "modeling-evidence", "modeling-consume"),
        "compute_engineer": ("modeling-author", "modeling-evidence", "modeling-consume"),
        "review_auditor": ("modeling-evidence", "modeling-consume"),
        "result_verifier": ("modeling-evidence", "modeling-consume"),
        "model_consumer": ("modeling-consume",),
    }
    tpl_root = root / "agents" / "agent_templates"
    for agent_id, want_conns in expected_connectors.items():
        manifest = tpl_root / agent_id / "manifest.json"
        assert manifest.is_file(), f"Missing standalone template {agent_id}"
        card = load_agent_template_card(manifest)
        assert tuple(card.connectors) == want_conns, f"{agent_id} connectors mismatch: {card.connectors}"

    # Default modeling_team AgentGroup loads all 8 purely declarative members
    group_dir = root / "agents" / "agent_groups" / "modeling_team"
    templates = load_agent_group_package(group_dir)
    assert set(templates.keys()) == set(expected_connectors.keys())
    for name, tpl in templates.items():
        assert len(getattr(tpl, "tools", []) or []) == 0, f"{name} must not bundle Python tools"
        assert len(getattr(tpl, "rails", []) or []) == 0, f"{name} must not bundle Python rails"
    assert len(templates["leader"].skills) == 1

    # 3. 4 role-scoped FastMCP servers exposing 27 distinct tools (modeling_get_status shared by admin/consume)
    mcp_mod = load_mcp_server_module()
    assert mcp_mod is not None
    by_group = mcp_mod.list_all_group_tools()
    assert {k: len(v) for k, v in by_group.items()} == {
        "modeling-admin": 8,
        "modeling-author": 8,
        "modeling-evidence": 4,
        "modeling-consume": 8,
    }
    flat_tools = [t for lst in by_group.values() for t in lst]
    assert len(set(flat_tools)) == 27
    assert set(by_group["modeling-admin"]) & set(by_group["modeling-consume"]) == {"modeling_get_status"}
    assert set(by_group["modeling-author"]) & set(by_group["modeling-evidence"]) == set()
    assert set(by_group["modeling-author"]) & set(by_group["modeling-admin"]) == set()
    assert set(by_group["modeling-author"]) & set(by_group["modeling-consume"]) == set()
    assert set(by_group["modeling-evidence"]) & set(by_group["modeling-admin"]) == set()
    assert set(by_group["modeling-evidence"]) & set(by_group["modeling-consume"]) == set()
    # No group member manifest mounts both modeling-admin and modeling-consume simultaneously
    for name in expected_connectors:
        g_card = load_agent_template_card(group_dir / "agents" / name / "manifest.json")
        assert tuple(g_card.connectors) == expected_connectors[name], f"group/{name} connectors mismatch: {g_card.connectors}"
        assert not {"modeling-admin", "modeling-consume"}.issubset(set(g_card.connectors)), f"{name} overlaps admin & consume"

    # 4. Global safety rail validates cleanly under WorkSwarm RailManager
    rail_src = (root / "rails" / "modeling_studio_guard" / "rail.py").read_text(encoding="utf-8")
    RailManager._validate_rail_file(rail_src, "modeling_studio_guard")
    assert RailManager._extract_class_name(rail_src, "modeling_studio_guard") == "ModelingStudioGuardRail"

    # 5. Gateway RPC contract includes per-expert model config & source prep RPCs
    registered: set[str] = set()

    class _DummyChannel:
        def register_method(self, name: str, handler: Any, **kwargs: Any) -> None:
            del handler, kwargs
            registered.add(name)

    plugin = ModelingStudioApplicationPlugin()
    plugin.bind_web_channel(_DummyChannel(), services=None)  # type: ignore[arg-type]
    assert registered == {
        "modeling.studio.state.get",
        "modeling.studio.sources.prepare",
        "modeling.studio.blueprint.draft",
        "modeling.studio.experience.commit",
        "modeling.studio.publish",
        "modeling.studio.source.read",
        "modeling.studio.artifact.read",
        "modeling.studio.eval.ask",
        "modeling.studio.eval.run",
        "modeling.studio.flywheel.run",
        "modeling.studio.models.get",
        "modeling.studio.models.set",
    }


class _FakeConcurrentLLM:
    """Deterministic fake SessionLLMClient covering Stage 0.5, 1, 2, and 3."""

    def __init__(self, *, fail_rule_first: bool = False) -> None:
        self._fail_rule_first = fail_rule_first
        self._rule_calls = 0

    def __enter__(self) -> _FakeConcurrentLLM:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.05,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        del system, temperature, max_tokens, json_mode
        if stage == "stage05_corpus_route":
            return (
                '{"decisions": ['
                '{"file_name": "overview.md", "role": "global_backbone", "confidence": "high", "reason": "全局规范"},'
                '{"file_name": "unit_a.md", "role": "entity_dossier_cluster", "confidence": "high", "reason": "同构装置档案"},'
                '{"file_name": "unit_b.md", "role": "entity_dossier_cluster", "confidence": "high", "reason": "同构装置档案"}'
                "]}"
            )
        if stage == "stage05_param_card":
            name = "A装置" if "unit_a" in user else "B装置"
            return (
                f'{{"entity_name": "{name}", "scale_or_capacity": "100万吨/年", '
                '"operating_range": {"min": 60, "max": 100, "note": "60%-100%负荷"}, '
                '"inputs": ["原料油"], "outputs": ["精制产品"], "key_parameters": ["压力≤2.5MPa"], '
                '"line_refs": [1, 3]}'
            )
        if stage == "stage1_map":
            return (
                '{"scope": "in_scope", "domain_group": "设备运行", '
                '"items": [{"name": "A装置", "aliases": [], "sub_items_and_combos": [], '
                '"applicable_scenarios": ["装置运行"], "mechanisms_and_details": ["上限100%"], "start_line": 1, "end_line": 2}], '
                '"rules": [{"title": "负荷上限规则", "condition_and_constraint": "负荷<=100%", '
                '"related_items": ["A装置"], "start_line": 1, "end_line": 2}], '
                '"metrics": [{"name": "装置负荷率", "definition": "实际负荷/设计产能", "unit": "%", "start_line": 1, "end_line": 2}]}'
            )
        if stage == "stage2_object_phys":
            return (
                '{"description": "装置台账真实物理数据表。", '
                '"columns": {'
                '"unit_id": {"cn": "装置编号", "desc": "装置唯一编码", "rule": "主键"},'
                '"cap_kt": {"cn": "设计产能", "desc": "年度设计处理能力（万吨）", "rule": ">0"}'
                "}}"
            )
        if stage == "stage2_operation":
            return (
                "# 业务描述\n按工艺规范执行装置负荷调度。\n\n"
                "# 与object的关联\n关联 [[装置台账]]。\n\n"
                "# 输入\n装置编号与目标负荷。\n\n"
                "# 输出\n调度指令与确认记录。\n\n"
                "# 逻辑描述\n校验装置产能上限后下发调度计划。\n"
            )
        if stage == "stage2_rule":
            self._rule_calls += 1
            if self._fail_rule_first and self._rule_calls == 1:
                return (
                    "# 规则描述\n负荷不得超过设计上限。\n\n"
                    "# 规则类型\n硬约束\n\n"
                    "# 适用对象\n[[不存在的对象]]\n\n"
                    "# 约束表达\ncap_kt <= 100\n\n"
                    "# 原始资料来源\nresource/text/business/overview.md#L1-L999\n"
                )
            return (
                "# 规则描述\n负荷不得超过设计上限。\n\n"
                "# 规则类型\n硬约束\n\n"
                "# 适用对象\n[[装置台账]]\n\n"
                "# 约束表达\ncap_kt <= 100\n\n"
                "# 原始资料来源\nresource/text/business/overview.md#L1-L2\n"
            )
        if stage == "stage2_metric":
            return (
                "# 指标描述\n衡量装置实际负荷占设计产能的比例。\n\n"
                "# 计算公式\n实际负荷 / cap_kt\n\n"
                "# 数据来源\n[[装置台账]]\n"
            )
        if stage in ("stage3_self_heal", "stage2_repair"):
            return (
                "# 规则描述\n负荷不得超过设计上限（已修复引用与行号）。\n\n"
                "# 规则类型\n硬约束\n\n"
                "# 适用对象\n[[装置台账]]\n\n"
                "# 约束表达\ncap_kt <= 100\n\n"
                "# 原始资料来源\nresource/text/business/overview.md#L1-L2\n"
            )
        return "{}"

    def summary(self) -> dict[str, Any]:
        return {
            "model_name": "fake-test-model",
            "provider": "OpenAI",
            "llm_calls": 6,
            "input_tokens": 1200,
            "output_tokens": 600,
            "elapsed_s": 0.12,
            "by_stage": {},
        }


def test_concurrent_route_map_batch_generate_verify_and_heal(
    isolated_data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Stage 0.5 -> 1 Map -> 2 Concurrent Build (7-col physical table) -> 3 Verify/Reconcile -> 3 Batch Heal."""
    del isolated_data_dir
    overview = tmp_path / "overview.md"
    overview.write_text("# 全厂调度总纲\n装置运行负荷不得超过设计上限 100%。\n", encoding="utf-8")
    unit_a = tmp_path / "unit_a.md"
    unit_a.write_text("# A装置规程\n## 设计规模\n100万吨/年\n## 操作参数\n压力≤2.5MPa\n", encoding="utf-8")
    unit_b = tmp_path / "unit_b.md"
    unit_b.write_text("# B装置规程\n## 设计规模\n120万吨/年\n## 操作参数\n压力≤2.8MPa\n", encoding="utf-8")
    units_csv = tmp_path / "units.csv"
    units_csv.write_text("unit_id,cap_kt\nU_A,100\nU_B,120\n", encoding="utf-8")

    fake_llm = _FakeConcurrentLLM(fail_rule_first=True)
    monkeypatch.setattr(engine, "SessionLLMClient", lambda *_a, **_kw: fake_llm)

    sid = "sess-concurrent"
    ing = engine.ingest_session_sources(
        sid,
        file_paths=[str(overview), str(unit_a), str(unit_b), str(units_csv)],
        task_goal="装置排产建模",
    )
    assert ing["ok"] is True

    # Stage 0.5: 4-class routing + Parameter Cards + dynamic expert recommendation
    routed = engine.route_session_corpus(sid, max_workers=4)
    assert routed["ok"] is True
    assert len(routed["parameter_cards"]) == 2
    assert len(routed["global_backbone_files"]) >= 1 and len(routed["entity_dossier_files"]) == 2

    # Stage 1: Concurrent Map extraction
    mapped = engine.run_stage1_map_extract(sid, max_workers=4)
    assert mapped["ok"] is True
    assert mapped["items_total"] >= 1
    assert mapped["rules_total"] >= 1

    # Stage 1 HITL submit -> confirm & freeze
    bp = engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "装置排产模型",
            "objects": [{"name": "装置台账", "data_source": "units"}],
            "operations": [{"name": "负荷调度"}],
            "rules": [{"name": "负荷上限规则"}],
            "metrics": [{"name": "装置负荷率"}],
        },
    )
    assert bp["ok"] is True

    conf = engine.confirm_and_freeze_blueprint(sid)
    assert conf["ok"] is True

    # Stage 2: Concurrent batch generation (deterministic 7-col physical table!)
    gen = engine.run_stage2_batch_generate(sid, max_workers=4)
    assert gen["ok"] is True
    assert gen["generated_count"] == 4
    ws = engine.get_session_workspace(sid)
    phys_md = (ws / "ontology" / "object" / "装置台账.md").read_text(encoding="utf-8")
    assert "| 中文名称 | 英文名称 | 描述 | 主键 | 类型 | 属性别名 | 属性规则 |" in phys_md
    assert "unit_id" in phys_md and "cap_kt" in phys_md
    assert "装置编号" in phys_md and "设计产能" in phys_md

    # Deliberately break the rule file to test Stage 3 verify + concurrent batch heal
    (ws / "ontology" / "rule" / "负荷上限规则.md").write_text(
        "# 规则描述\n坏规则\n\n# 规则类型\n硬约束\n\n# 适用对象\n[[不存在]]\n\n"
        "# 约束表达\nx<=1\n\n# 原始资料来源\nresource/text/business/overview.md#L1-L999\n",
        encoding="utf-8",
    )

    ver1 = engine.run_stage_verify(sid)
    assert ver1["ok"] is False
    assert ver1["failing_files"] == ["ontology/rule/负荷上限规则.md"]
    assert ver1["reconcile"]["expected_items"] >= 1

    # Direct batch heal fixes failing files & records unified diff without needing enter_self_heal
    healed = engine.run_stage3_batch_heal(sid, max_workers=4)
    assert healed["ok"] is True
    assert len(healed["healed_files"]) == 1

    ver2 = engine.run_stage_verify(sid)
    assert ver2["ok"] is True
    assert ver2["error_count"] == 0

    st = engine.get_session_state(sid)
    assert st["run_summary"]["model_name"] == "fake-test-model"
    assert len(st["model_view"]["parameter_cards"]) == 2
    assert len(st["diff_review"]["commits"]) >= 1


def test_guard_rail_workspace_boundary_and_custom_expert_coverage(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Global ModelingStudioGuardRail protects resource/releases/escape for any expert, auto-injects session_id, and no-ops elsewhere."""
    del isolated_data_dir
    GuardRail = _load_guard_rail_class()
    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n条目一。\n", encoding="utf-8")
    sid = "sess-guard-boundary"
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)

    rail = GuardRail(session_id=sid)

    # Auto-injects session_id on modeling MCP tools and allows normal writes (no stage lock!)
    ctx_ok = SimpleNamespace(
        inputs={"tool_name": "modeling-author__modeling_write_artifact", "tool_args": {"rel_path": "ontology/object/Demo.md", "content": "# Demo"}},
        extra={},
        session=SimpleNamespace(session_id=sid),
        agent=SimpleNamespace(name="brand_new_custom_expert"),
    )
    asyncio.run(rail.before_tool_call(ctx_ok))
    assert ctx_ok.extra.get("_skip_tool") is not True
    assert ctx_ok.inputs["tool_args"]["session_id"] == sid

    # Blocks protected trees even for brand-new custom experts via generic write_file
    for bad_target in ("resource/text/hack.md", "releases/v0.1.0/x.md", "../outside.md"):
        ctx_bad = SimpleNamespace(
            inputs={"tool_name": "write_file", "tool_args": {"file_path": bad_target}},
            extra={},
            session=SimpleNamespace(session_id=sid),
            agent=SimpleNamespace(name="brand_new_custom_expert"),
        )
        asyncio.run(rail.before_tool_call(ctx_bad))
        assert ctx_bad.extra.get("_skip_tool") is True

    # Non-modeling session: generic write_file is an immediate no-op
    other_rail = GuardRail(session_id="sess-ordinary-chat")
    ctx_other = SimpleNamespace(
        inputs={"tool_name": "write_file", "tool_args": {"file_path": "resource/notes.md"}},
        extra={},
        session=SimpleNamespace(session_id="sess-ordinary-chat"),
        agent=SimpleNamespace(name="general_writer"),
    )
    asyncio.run(other_rail.before_tool_call(ctx_other))
    assert ctx_other.extra.get("_skip_tool") is not True


def test_session_llm_rejects_placeholder_and_resolves_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """SessionLLMClient ignores template placeholders and honors explicit env override."""
    from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
        _extract_client_cfg,
        resolve_session_model_config,
    )

    assert (
        _extract_client_cfg(
            {
                "model_client_config": {
                    "api_base": "https://example.com/compatible-mode/v1",
                    "api_key": "your-key",
                    "model_name": "your-model-name",
                }
            }
        )
        is None
    )
    monkeypatch.setenv("MODELING_LLM_API_BASE", "https://api.internal.test/v1")
    monkeypatch.setenv("MODELING_LLM_API_KEY", "sk-unit-test")
    monkeypatch.setenv("MODELING_LLM_MODEL", "glm-5.2")
    cfg = resolve_session_model_config("sess-env")
    assert cfg.api_base == "https://api.internal.test/v1"
    assert cfg.model_name == "glm-5.2"


def test_guard_rail_isolates_model_consumer_strictly(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """ModelingStudioGuardRail allows ONLY read-only model consumption tools for model_consumer."""
    del isolated_data_dir
    GuardRail = _load_guard_rail_class()

    doc = tmp_path / "manual.md"
    doc.write_text("# 手册\n条款。\n", encoding="utf-8")
    sid = "sess-consumer-rail"
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)

    rail = GuardRail(session_id=sid)

    for allowed_tool in (
        "modeling-consume__modeling_query_abox",
        "modeling-consume__modeling_get_instances",
        "modeling-consume__modeling_search_ontology",
        "modeling-consume__modeling_query_snapshot",
        "modeling-consume__modeling_run_compute_unit",
        "modeling-consume__modeling_batch_answer_cases",
        "send_message",
    ):
        ctx = SimpleNamespace(
            inputs={"tool_name": allowed_tool, "tool_args": {"cases": [{"id": "q1", "question": "测试问题"}]} if "batch_answer_cases" in allowed_tool else {}},
            extra={},
            session=SimpleNamespace(session_id=sid),
            agent=SimpleNamespace(name="model_consumer"),
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is not True, f"Should allow {allowed_tool}"

    for blocked_tool in (
        "read_file",
        "write_file",
        "bash",
        "free_search",
        "modeling-evidence__modeling_read_chunk",
        "modeling-author__modeling_write_artifact",
        "modeling-evidence__modeling_grade_answers",
        "modeling-author__modeling_apply_surgical_diff",
        "modeling-author__modeling_run_evolution_flywheel",
        "modeling-admin__modeling_publish_version",
    ):
        ctx = SimpleNamespace(
            inputs={"tool_name": blocked_tool, "tool_args": {}},
            extra={},
            session=SimpleNamespace(session_id=sid),
            agent=SimpleNamespace(name="model_consumer"),
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is True, f"Should block {blocked_tool}"

class _FakePhase2ALLM:
    """Deterministic fake LLM for Step 2A: ABox extraction, 2-pass disambiguation, isolated consumer & blind judge."""

    def __init__(self) -> None:
        self.consumer_calls = 0

    def __enter__(self) -> _FakePhase2ALLM:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.05,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        del system, temperature, max_tokens, json_mode
        if stage == "stage2_abox_extract":
            return (
                '{"items": ['
                '{"name": "绿色快贷", "aliases": ["绿贷通"], "category": "普惠信贷", '
                '"summary": "面向新能源及节能环保中小企业的纯信用线上流动资金贷款，T+1放款。", '
                '"target_audience": ["环保中小企业"], "applicable_contexts": ["绿色技改资金周转"], '
                '"core_features": ["纯信用", "T+1放款", "优惠利率"], "entry_requirements": ["纳税信用B级以上"], '
                '"implementation_notes": ["线上提交环保认定证明"], "exclusions": ["高耗能淘汰类企业不适用"]},'
                '{"name": "绿色快贷产品", "aliases": [], "category": "普惠信贷", '
                '"summary": "面向节能环保小微企业的线上信贷服务。", '
                '"target_audience": ["环保小微"], "applicable_contexts": ["绿色技改资金周转"], '
                '"core_features": ["线上审批"], "entry_requirements": [], "implementation_notes": [], "exclusions": []},'
                '{"name": "碳排放权质押贷", "aliases": ["碳质押"], "category": "绿色金融", '
                '"summary": "以碳配额质押获取大额中长期项目贷款。", '
                '"target_audience": ["控排企业"], "applicable_contexts": ["绿色技改资金周转"], '
                '"core_features": ["额度高", "期限长"], "entry_requirements": ["持有碳配额"], '
                '"implementation_notes": ["需办理质押登记"], "exclusions": []}'
                '], '
                '"contexts": ['
                '{"name": "绿色技改资金周转", "aliases": ["环保设备升级融资"], "domain_segment": "绿色信贷", '
                '"pain_points": ["缺抵押物", "急需资金"], "keywords": ["绿色", "技改", "纯信用"]}'
                '], '
                '"context_item_relations": ['
                '{"context": "绿色技改资金周转", "item": "绿色快贷", "tier": "primary", "rationale": "纯信用且T+1放款，最贴合缺抵押物的环保技改周转"},'
                '{"context": "绿色技改资金周转", "item": "绿色快贷产品", "tier": "primary", "rationale": "同义条目"},'
                '{"context": "绿色技改资金周转", "item": "碳排放权质押贷", "tier": "bundle", "rationale": "若企业有碳配额可做大额配套"}'
                '], '
                '"item_bundle_relations": ['
                '{"from_item": "绿色快贷", "to_item": "碳排放权质押贷", "condition": "中长期大额配套"}'
                ']}'
            )
        if stage == "stage2_abox_disambiguate_item":
            import re as _re

            ids = _re.findall(r'"id":\s*"([^"]+)"', user)
            if len(ids) >= 2:
                return f'{{"merge_groups": [{{"canonical_id": "{ids[0]}", "merge_ids": ["{ids[1]}"]}}], "umbrella_dissolves": [], "keep_distinct": []}}'
            return '{"merge_groups": [], "umbrella_dissolves": [], "keep_distinct": []}'
        if stage == "stage2_abox_disambiguate_context":
            return '{"merge_groups": [], "umbrella_dissolves": [], "keep_distinct": []}'
        if stage == "eval_consumer":
            self.consumer_calls += 1
            if "工具返回结果" not in user and "Observation" not in user and "resolve_context" not in user:
                return '{"action": "call", "tool": "resolve_context", "args": {"query": "绿色技改 环保 纯信用", "top_k": 5}}'
            return (
                '{"action": "final", "recommended_items": ["绿色快贷", "碳排放权质押贷"], '
                '"answer": "首选推荐【绿色快贷】（纯信用、T+1放款、适合缺抵押物的环保技改资金周转），'
                '若持有碳配额可配套【碳排放权质押贷】。"}'
            )
        if stage == "eval_blind_judge":
            return '{"verdict": "pass", "reason": "准确命中主推产品绿色快贷及配套碳排放权质押贷。", "missing_points": [], "wrong_points": []}'
        return "{}"

    def summary(self) -> dict[str, Any]:
        return {
            "model_name": "fake-phase2a-model",
            "provider": "OpenAI",
            "llm_calls": 4,
            "input_tokens": 800,
            "output_tokens": 400,
            "elapsed_s": 0.1,
            "by_stage": {},
        }


def test_phase2a_abox_extraction_disambiguation_fts5_and_isolated_eval(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify Step 2A: ABox extraction, 2-pass disambiguation, FTS5 query, isolated consumer & cached batch eval."""
    del isolated_data_dir
    catalog = tmp_path / "green_catalog.md"
    catalog.write_text(
        "# 绿色金融业务手册\n\n"
        "## 一、绿色快贷\n面向环保中小企业的纯信用线上流动资金贷款，T+1放款，要求纳税信用B级以上。\n\n"
        "## 二、碳排放权质押贷\n面向控排企业的碳配额质押中长期贷款，额度高，需办理质押登记。\n",
        encoding="utf-8",
    )
    sid = "sess-phase2a"
    engine.ingest_session_sources(sid, file_paths=[str(catalog)], task_goal="绿色金融产品建模")
    engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "绿色金融产品模型",
            "objects": [{"name": "金融产品"}, {"name": "业务场景"}],
            "rules": [{"name": "绿色准入规则"}],
        },
    )



    engine.confirm_and_freeze_blueprint(sid)

    fake_llm = _FakePhase2ALLM()
    abox_res = engine.run_stage2_extract_abox(sid, concurrency=2, disambiguate_passes=2, llm=fake_llm)  # type: ignore[arg-type]
    assert abox_res["ok"] is True
    assert abox_res["items_count"] == 2  # "绿色快贷" and "绿色快贷产品" merged cleanly
    assert abox_res["contexts_count"] == 1
    assert abox_res["verification"]["ok"] is True

    # Read-only compound FTS5 recall & batch instance fetch
    q = engine.query_abox_readonly(sid, "环保 绿色技改 纯信用", top_k=5)
    assert q["ok"] is True
    direct_items = q.get("direct_item_candidates") or []
    assert any("绿色快贷" in str(x.get("name") or "") for x in direct_items)
    first_id = direct_items[0]["instance_id"]
    fetched = engine.get_abox_instances_readonly(sid, [first_id])
    assert fetched["ok"] is True and fetched["count"] == 1

    # Interactive isolated consumer ask
    ask_res = engine.run_consumer_ask(sid, "环保中小企业缺抵押物做绿色技改推荐什么产品？", llm=fake_llm)  # type: ignore[arg-type]
    assert ask_res["ok"] is True
    assert "绿色快贷" in ask_res["answer"]

    # Batch eval end-to-end (isolated consumer -> blind judge) + cache hit on repeat run
    cases = [
        {
            "id": "G-01",
            "question": "环保中小企业缺抵押物急需技改资金，推荐什么产品？",
            "reference_answer": "主推绿色快贷，可配套碳排放权质押贷。",
        }
    ]
    eval1 = engine.run_eval_suite_end_to_end(sid, cases=cases, suite_name="绿色金融自测", llm=fake_llm)  # type: ignore[arg-type]
    assert eval1["ok"] is True
    assert eval1["report"]["pass"] == 1
    assert eval1["report"]["weighted_score"] == 1.0

    calls_before_cache = fake_llm.consumer_calls
    eval2 = engine.run_eval_suite_end_to_end(sid, cases=cases, suite_name="绿色金融自测", use_cache=True, llm=fake_llm)  # type: ignore[arg-type]
    assert eval2["ok"] is True
    assert fake_llm.consumer_calls == calls_before_cache  # Served from (model_digest, case_hash) cache!

    # Model view & evaluation projections expose instances_ledger and eval_suite
    st = engine.get_session_state(sid)
    assert len(st["model_view"].get("instances_ledger") or []) >= 2
    assert st["evaluation"]["eval_suite"]["pass"] == 1


class _FakePhase2BComputeLLM:
    """Deterministic fake LLM for Step 2B modular compute unit generation."""

    def __enter__(self) -> _FakePhase2BComputeLLM:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.0,
        max_tokens: int = 8192,
        json_mode: bool = False,
    ) -> str:
        del stage, system, user, temperature, max_tokens, json_mode
        import json as _json

        files = {
            "compute.yaml": (
                "name: flow_solver\n"
                "mode: script\n"
                "entry: solve.py\n"
                "input_schema:\n"
                "  type: object\n"
                "  required: []\n"
                "  properties:\n"
                "    feed_kt:\n"
                "      type: number\n"
                "data_views:\n"
                "  all_units: SELECT unit_id, unit_name, cap_kt FROM units\n"
                "modules:\n"
                "  - stages/m1_stage.py\n"
                "  - stages/m2_loop.py\n"
                "  - stages/m3_constraints.py\n"
            ),
            "stages/__init__.py": "",
            "stages/m1_stage.py": (
                "def run_stage(params, ctx, state):\n"
                "    feed = float(params.get('feed_kt', 100.0))\n"
                "    state['u_a_out'] = round(feed * 0.9, 4)\n"
                "    return state\n"
            ),
            "stages/m2_loop.py": (
                "def run_stage(params, ctx, state):\n"
                "    # Closed-loop recycle between U_B and U_C with convergence factor\n"
                "    recycle_ratio = 0.2\n"
                "    fresh = state['u_a_out']\n"
                "    val = fresh\n"
                "    for _ in range(12):\n"
                "        val = fresh + val * recycle_ratio\n"
                "    state['loop_load'] = round(val, 4)\n"
                "    return state\n"
            ),
            "stages/m3_constraints.py": (
                "def run_stage(params, ctx, state):\n"
                "    units = {r['unit_id']: float(r['cap_kt']) for r in ctx.query('all_units')}\n"
                "    cap = units.get('U_B', 200.0)\n"
                "    state['feasible'] = state['loop_load'] <= cap\n"
                "    state['utilization'] = round(state['loop_load'] / cap, 4)\n"
                "    return state\n"
            ),
            "solve.py": (
                "from stages import m1_stage, m2_loop, m3_constraints\n\n"
                "def run(params, ctx):\n"
                "    state = {}\n"
                "    state = m1_stage.run_stage(params, ctx, state)\n"
                "    state = m2_loop.run_stage(params, ctx, state)\n"
                "    state = m3_constraints.run_stage(params, ctx, state)\n"
                "    return {\n"
                "        'u_a_out': state['u_a_out'],\n"
                "        'loop_load': state['loop_load'],\n"
                "        'feasible': state['feasible'],\n"
                "        'utilization': state['utilization'],\n"
                "    }\n"
            ),
        }
        return _json.dumps({"files": files, "smoke_params": {"feed_kt": 100.0}}, ensure_ascii=False)

    def summary(self) -> dict[str, Any]:
        return {
            "model_name": "fake-phase2b-model",
            "provider": "OpenAI",
            "llm_calls": 1,
            "input_tokens": 500,
            "output_tokens": 600,
            "elapsed_s": 0.05,
            "by_stage": {},
        }


def test_phase2b_tarjan_scc_modular_compute_and_surgical_diff_gates(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify Step 2B: Tarjan SCC planning, runtime.py verified compute unit, and Stage 5 surgical diff 4 gates."""
    del isolated_data_dir
    from jiuwenswarm.extensions.modeling_studio.backend.core.evolution_guard import (
        evaluate_monotonic_stage_gate,
    )

    spec = tmp_path / "plant_spec.md"
    spec.write_text("# 流程平衡规程\nU_A 进料至 U_B，U_B 与 U_C 形成回流闭环。\n", encoding="utf-8")
    units_csv = tmp_path / "units.csv"
    units_csv.write_text("unit_id,unit_name,cap_kt\nU_A,前处理,180\nU_B,主反应,200\nU_C,精馏塔,160\n", encoding="utf-8")
    flows_csv = tmp_path / "flows.csv"
    flows_csv.write_text("from_unit_id,to_unit_id\nU_A,U_B\nU_B,U_C\nU_C,U_B\n", encoding="utf-8")

    sid = "sess-phase2b"
    engine.ingest_session_sources(sid, file_paths=[str(spec), str(units_csv), str(flows_csv)], task_goal="流程排产计算建模")

    # 1. Tarjan SCC detects open-loop U_A -> closed-loop {U_B, U_C} -> constraint sink
    plan = engine.plan_session_compute_modules(sid)
    assert plan["ok"] is True
    kinds = [m["kind"] for m in plan["modules"]]
    assert kinds == ["open_loop_dag_layer", "closed_loop_scc", "constraint_sink_layer"]
    assert set(plan["modules"][1]["node_ids"]) == {"U_B", "U_C"}

    # Confirm blueprint -> generate modular compute unit verified via runtime.py
    engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "流程排产模型",
            "objects": [{"name": "装置台账", "data_source": "units"}],
            "rules": [{"name": "回流平衡规则"}],
        },
    )
    engine.confirm_and_freeze_blueprint(sid)

    gen = engine.run_stage2_generate_compute_unit(
        sid,
        unit_name="flow_solver",
        smoke_params={"feed_kt": 100.0},
        llm=_FakePhase2BComputeLLM(),  # type: ignore[arg-type]
    )
    assert gen["ok"] is True
    assert gen["verify"]["ok"] is True
    assert gen["anticheat"]["passed"] is True

    # Deterministic 0-LLM compute_direct batch eval
    cases = [
        {
            "id": "P-01",
            "question": "进料 100kt 时是否可行？",
            "params": {"feed_kt": 100.0},
            "expected": {"feasible": True, "u_a_out": 90.0},
        }
    ]
    ev = engine.run_eval_suite_end_to_end(
        sid, cases=cases, mode="compute_direct", grader_mode="numeric", unit_name="flow_solver"
    )
    assert ev["ok"] is True
    assert ev["report"]["pass"] == 1

    # 2. Stage 5 Surgical Diff: clean patch on stages/m2_loop.py -> PROMOTE
    good_patch = (
        "<<<SEARCH\n"
        "    recycle_ratio = 0.2\n"
        "===\n"
        "    recycle_ratio = 0.25\n"
        ">>>REPLACE"
    )
    promo = engine.apply_stage5_surgical_diff(
        sid,
        "compute/flow_solver/stages/m2_loop.py",
        good_patch,
        smoke_params={"feed_kt": 100.0},
    )
    assert promo["ok"] is True
    assert promo["decision"] == "PROMOTE"
    assert all(g["ok"] for g in promo["gates"])

    ws = engine.get_session_workspace(sid)
    assert "recycle_ratio = 0.25" in (ws / "compute/flow_solver/stages/m2_loop.py").read_text(encoding="utf-8")

    # 3. Anti-cheat gate: hardcoded case lookup dict -> automatic ROLLBACK (workspace unchanged!)
    cheat_patch = (
        "<<<SEARCH\n"
        "    recycle_ratio = 0.25\n"
        "===\n"
        "    _CHEAT = {'P-01': {'load': 120.0, 'ok': True}, 'P-02': {'load': 130.0, 'ok': False}}\n"
        "    recycle_ratio = 0.25\n"
        ">>>REPLACE"
    )
    rb_cheat = engine.apply_stage5_surgical_diff(
        sid,
        "compute/flow_solver/stages/m2_loop.py",
        cheat_patch,
        smoke_params={"feed_kt": 100.0},
    )
    assert rb_cheat["ok"] is False
    assert rb_cheat["decision"] == "ROLLBACK"
    assert "_CHEAT" not in (ws / "compute/flow_solver/stages/m2_loop.py").read_text(encoding="utf-8")

    # 4. Monotonic Upstream Lock rejects regression in upstream stage m1
    lock_fail = evaluate_monotonic_stage_gate(
        stage_id="m2",
        upstream_stage_ids=["m1"],
        before_stage_scores={"m1": {"acc": 0.95, "mae": 0.01}, "m2": {"acc": 0.70, "mae": 0.15}},
        after_stage_scores={"m1": {"acc": 0.80, "mae": 0.05}, "m2": {"acc": 0.90, "mae": 0.02}},
    )
    assert lock_fail["passed"] is False
    assert lock_fail["decision"] == "ROLLBACK"
    assert len(lock_fail["upstream_regressions"]) == 1

    lock_ok = evaluate_monotonic_stage_gate(
        stage_id="m2",
        upstream_stage_ids=["m1"],
        before_stage_scores={"m1": {"acc": 0.95, "mae": 0.01}, "m2": {"acc": 0.70, "mae": 0.15}},
        after_stage_scores={"m1": {"acc": 0.95, "mae": 0.01}, "m2": {"acc": 0.90, "mae": 0.03}},
    )
    assert lock_ok["passed"] is True
    assert lock_ok["decision"] == "PROMOTE"

    # 5. Model view shows Tarjan SCC flow_stages (closed_loop -> kind_key='loop') & diff commits
    st = engine.get_session_state(sid)
    assert any(s["kind_key"] == "loop" for s in st["model_view"]["flow_stages"])
    assert len(st["diff_review"]["commits"]) >= 2


class _FakeComputeFlywheelLLM:
    """Deterministic fake LLM for Track A Compute Flywheel: triggers anti-cheat rollback then clean fixes."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def close(self) -> None:
        return None

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.08,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        del system, user, temperature, max_tokens, json_mode
        self.calls.append(stage)
        # m1 attempt 1: deliberate cheat lookup dict -> Gate 2 AST must ROLLBACK!
        if "_m1_a1" in stage:
            return (
                "<<<SEARCH\n"
                "    state['u_a_out'] = round(feed * 0.9, 4)\n"
                "===\n"
                "    _LOOKUP = {'DEV-01': {'u_a_out': 80.0, 'ok': True}, 'DEV-02': {'u_a_out': 160.0, 'ok': False}}\n"
                "    state['u_a_out'] = round(feed * 0.8, 4)\n"
                ">>>REPLACE"
            )
        # m1 attempt 2: genuine physics yield fix 0.9 -> 0.8 -> PROMOTE!
        if "_m1_a2" in stage:
            return (
                "<<<SEARCH\n"
                "    state['u_a_out'] = round(feed * 0.9, 4)\n"
                "===\n"
                "    state['u_a_out'] = round(feed * 0.8, 4)\n"
                ">>>REPLACE"
            )
        # m2 attempt 1: genuine recycle_ratio fix 0.2 -> 0.25 -> PROMOTE!
        if "_m2_a1" in stage:
            return (
                "<<<SEARCH\n"
                "    recycle_ratio = 0.2\n"
                "===\n"
                "    recycle_ratio = 0.25\n"
                ">>>REPLACE"
            )
        return ""

    def summary(self) -> dict[str, Any]:
        return {
            "model_name": "fake-compute-flywheel",
            "provider": "OpenAI",
            "llm_calls": len(self.calls),
            "input_tokens": 300,
            "output_tokens": 300,
            "elapsed_s": 0.05,
            "by_stage": {},
        }


def test_stage5_compute_flywheel_auto_gate4_and_monotonic_relay(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify Gate 4 auto-binding in apply_stage5_surgical_diff + autonomous Track A Compute Flywheel."""
    del isolated_data_dir

    spec = tmp_path / "plant_spec.md"
    spec.write_text("# 流程平衡规程\nU_A 收率 0.8，U_B/U_C 回流比 0.25。\n", encoding="utf-8")
    units_csv = tmp_path / "units.csv"
    units_csv.write_text("unit_id,unit_name,cap_kt\nU_A,前处理,180\nU_B,主反应,200\nU_C,精馏塔,160\n", encoding="utf-8")
    flows_csv = tmp_path / "flows.csv"
    flows_csv.write_text("from_unit_id,to_unit_id\nU_A,U_B\nU_B,U_C\nU_C,U_B\n", encoding="utf-8")

    sid = "sess-flywheel-compute"
    engine.ingest_session_sources(sid, file_paths=[str(spec), str(units_csv), str(flows_csv)], task_goal="流程飞轮")
    engine.plan_session_compute_modules(sid)
    engine.submit_blueprint_proposal(
        sid,
        {"model_name": "飞轮排产模型", "objects": [{"name": "装置台账", "data_source": "units"}], "rules": [{"name": "平衡规则"}]},
    )
    engine.confirm_and_freeze_blueprint(sid)
    gen = engine.run_stage2_generate_compute_unit(
        sid,
        unit_name="flow_solver",
        smoke_params={"feed_kt": 100.0},
        llm=_FakePhase2BComputeLLM(),  # type: ignore[arg-type]
    )
    assert gen["ok"] is True

    # True physics: u_a_out = 0.8 * feed_kt, loop_load = u_a_out / (1 - 0.25) = u_a_out * 4/3
    # Initial seed has u_a_out = 0.9 * feed_kt and recycle_ratio = 0.2!
    dev_cases = [
        {
            "id": "DEV-01",
            "question": "进料 100kt",
            "params": {"feed_kt": 100.0},
            "expected": {
                "u_a_out": {"value": 80.0, "tol_abs": 0.5, "tol_rel": 0.01},
                "loop_load": {"value": 106.6667, "tol_abs": 1.0, "tol_rel": 0.01},
                "feasible": True,
            },
        },
        {
            "id": "DEV-02",
            "question": "进料 200kt",
            "params": {"feed_kt": 200.0},
            "expected": {
                "u_a_out": {"value": 160.0, "tol_abs": 0.5, "tol_rel": 0.01},
                "loop_load": {"value": 213.3333, "tol_abs": 1.0, "tol_rel": 0.01},
                "feasible": False,
            },
        },
    ]

    # 1. Bind Dev suite -> calling apply_stage5_surgical_diff WITHOUT explicit eval_gate_fn auto-binds Gate 4!
    bind_res = engine.bind_dev_eval_suite(sid, cases=dev_cases, mode="compute_direct", unit_name="flow_solver")
    assert bind_res["ok"] is True

    regressive_patch = (
        "<<<SEARCH\n"
        "    state['u_a_out'] = round(feed * 0.9, 4)\n"
        "===\n"
        "    state['u_a_out'] = round(feed * 0.5, 4)\n"
        ">>>REPLACE"
    )
    rb = engine.apply_stage5_surgical_diff(sid, "compute/flow_solver/stages/m1_stage.py", regressive_patch)
    assert rb["decision"] == "ROLLBACK"
    assert any("上游单调锁" in g["title"] and not g["ok"] for g in rb["gates"])

    # 2. Run autonomous Track A Compute Flywheel: cheat rolled back, m1 + m2 cleanly promoted -> 100% score!
    fw_llm = _FakeComputeFlywheelLLM()
    fw = engine.run_stage5_flywheel(
        sid,
        track="compute",
        unit_name="flow_solver",
        max_passes=1,
        attempts_per_stage=2,
        llm=fw_llm,  # type: ignore[arg-type]
    )
    assert fw["ok"] is True
    assert fw["track"] == "compute"
    assert fw["baseline_score"] < 0.5
    assert fw["final_score"] == 1.0
    assert fw["score_delta"] > 0.5
    assert fw["promoted"] >= 2
    assert fw["rolled_back"] >= 1

    # Verify UI state projection includes flywheel trajectory & has_dev_suite
    st = engine.get_session_state(sid)
    assert st["evaluation"]["has_dev_suite"] is True
    assert st["evaluation"]["flywheel"]["final_score"] == 1.0
    assert len(st["diff_review"]["commits"]) >= 3


class _FakeQAFlywheelLLM:
    """Deterministic fake LLM for Track B QA/ABox Fail-First Flywheel."""

    def __init__(self) -> None:
        self.calls = 0

    def close(self) -> None:
        return None

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.05,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        del system, temperature, max_tokens, json_mode
        self.calls += 1
        if stage == "eval_consumer":
            # Round 1: always query ABox
            if "查证结果" not in user:
                if "校服" in user or "缴费" in user:
                    return '{"action": "tools", "calls": [{"tool": "resolve_context", "args": {"query": "扫码缴费 校服", "top_k": 5}}]}'
                return '{"action": "tools", "calls": [{"tool": "resolve_context", "args": {"query": "绿色技改", "top_k": 5}}]}'
            # Round 2: answer strictly from what resolve_context actually returned!
            if "校账宝" in user:
                return '{"action": "final", "recommended_items": ["校账宝"], "answer": "推荐校账宝，支持扫码缴费与分校对账。"}'
            if "绿色快贷" in user:
                return '{"action": "final", "recommended_items": ["绿色快贷"], "answer": "推荐绿色快贷，满足环保技改纯信用周转。"}'
            return '{"action": "final", "recommended_items": [], "answer": "未在当前实例库查到匹配产品。"}'
        if stage == "eval_blind_judge":
            ans_part = user.split("【被测消费端答卷】", 1)[-1]
            ref_part = user.split("【标准参考答案】", 1)[-1].split("【被测消费端答卷】", 1)[0]
            if "校账宝" in ref_part:
                if "校账宝" in ans_part:
                    return '{"verdict": "pass", "reason": "准确命中校账宝", "missing_points": [], "wrong_points": []}'
                return '{"verdict": "fail", "reason": "漏推「校账宝」", "missing_points": ["校账宝"], "wrong_points": []}'
            if "绿色快贷" in ref_part and "绿色快贷" in ans_part:
                return '{"verdict": "pass", "reason": "准确命中绿色快贷", "missing_points": [], "wrong_points": []}'
            return '{"verdict": "fail", "reason": "未命中目标产品", "missing_points": [], "wrong_points": []}'
        if stage.startswith("flywheel_qa_"):
            return (
                '{"kind": "abox_enrichment", "diagnosis": "实例库缺少校账宝的扫码缴费功能别名与场景关系", '
                '"alias_updates": [{"item_name": "校账宝", "add_aliases": ["扫码缴费", "校服缴费"]}], '
                '"add_items": [], "add_contexts": [], '
                '"add_relations": [{"context_name": "校园扫码收费对账", "item_name": "校账宝", "relation_type": "primary", '
                '"rationale": "支持下拉项目与扫码对账", "source_file": "resource/text/catalog.txt", "line_start": 1, "line_end": 5}]}'
            )
        return "{}"

    def summary(self) -> dict[str, Any]:
        return {
            "model_name": "fake-qa-flywheel",
            "provider": "OpenAI",
            "llm_calls": self.calls,
            "input_tokens": 200,
            "output_tokens": 200,
            "elapsed_s": 0.05,
            "by_stage": {},
        }


def test_stage5_qa_abox_fail_first_flywheel_promote_and_anticheat(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify Track B Fail-First QA/ABox flywheel: grounded alias/relation enrichment -> index rebuild -> 0.5 to 1.0."""
    del isolated_data_dir
    from jiuwenswarm.extensions.modeling_studio.backend.core.abox_engine import (
        ABoxQueryEngine,
        materialize_abox_index,
        save_jsonl,
    )

    catalog = tmp_path / "catalog.txt"
    catalog.write_text(
        "1. 绿色快贷：面向环保技改企业的纯信用线上周转贷。\n"
        "2. 校账宝：面向教育机构的下拉项目扫码缴费与账单导出对账工具。\n",
        encoding="utf-8",
    )
    sid = "sess-flywheel-qa"
    engine.ingest_session_sources(sid, file_paths=[str(catalog)], task_goal="问答飞轮测试")
    engine.submit_blueprint_proposal(
        sid,
        {"model_name": "问答飞轮模型", "objects": [{"name": "金融产品"}], "rules": [{"name": "选型规则"}]},
    )
    engine.confirm_and_freeze_blueprint(sid)

    ws = engine.get_session_workspace(sid)
    (ws / "ontology" / "rule").mkdir(parents=True, exist_ok=True)
    (ws / "ontology" / "rule" / "选型规则.md").write_text("# 选型规则\n按业务功能精准匹配。\n", encoding="utf-8")

    # Seed ABox where 校账宝 intentionally lacks '扫码缴费' / '校服' keywords & scenario relation
    (ws / "instances" / "objects").mkdir(parents=True, exist_ok=True)
    (ws / "instances" / "relations").mkdir(parents=True, exist_ok=True)
    abox = ABoxQueryEngine(ws)
    sch = abox.schema
    save_jsonl(
        ws / "instances" / "objects" / f"{sch['item_type']}.jsonl",
        [
            {"instance_id": "item_001", "name": "绿色快贷", "aliases": ["绿色技改"], "summary": "环保技改纯信用周转", "source_file": "resource/text/catalog.txt", "line_start": 1, "line_end": 1},
            {"instance_id": "item_002", "name": "校账宝", "aliases": ["机构代收"], "summary": "机构账单导出工具", "source_file": "resource/text/catalog.txt", "line_start": 2, "line_end": 2},
        ],
    )
    save_jsonl(
        ws / "instances" / "objects" / f"{sch['context_type']}.jsonl",
        [{"instance_id": "ctx_001", "name": "绿色技改", "keywords": ["绿色技改"], "pain_points": ["环保周转"], "source_file": "resource/text/catalog.txt", "line_start": 1, "line_end": 1}],
    )
    save_jsonl(
        ws / "instances" / "relations" / f"{sch['context_item_rel']}.jsonl",
        [{"relation_id": "rel_001", "from_id": "ctx_001", "from_name": "绿色技改", "to_id": "item_001", "to_name": "绿色快贷", "tier": "primary", "rationale": "环保适配"}],
    )
    materialize_abox_index(ws)

    qa_cases = [
        {"id": "Q-01", "question": "环保企业绿色技改缺抵押物周转推荐什么？", "groundTruth": "推荐绿色快贷"},
        {"id": "Q-02", "question": "多所学校校服扫码缴费难对账推荐什么？", "groundTruth": "推荐校账宝"},
    ]

    fw = engine.run_stage5_flywheel(
        sid,
        cases=qa_cases,
        track="qa",
        max_rounds=2,
        concurrency=2,
        llm=_FakeQAFlywheelLLM(),  # type: ignore[arg-type]
    )
    assert fw["ok"] is True
    assert fw["track"] == "qa"
    assert fw["baseline_score"] == 0.5
    assert fw["final_score"] == 1.0
    assert fw["promoted"] == 1

    # Verify live index was rebuilt and now immediately resolves '扫码缴费'
    live_hits = ABoxQueryEngine(ws).resolve_context_recommendations("扫码缴费", top_k=3)
    rel_recs = live_hits.get("relation_recommendations") or {}
    all_names = [it.get("name") for it in live_hits.get("direct_item_candidates") or []] + [
        r.get("name") for tier_list in rel_recs.values() for r in (tier_list or [])
    ]
    assert "校账宝" in all_names


def test_default_all_snapshot_table_views_and_lightweight_probe(tmp_path: Path):
    """All non-system snapshot tables must be merged into data_views by exact name, and verify_compute_unit must probe with LIMIT 1."""
    import sqlite3
    import yaml
    from jiuwenswarm.extensions.modeling_studio.backend.core.compute_ops import ensure_all_snapshot_table_views
    from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import verify_compute_unit

    snap = tmp_path / "snapshot.sqlite"
    conn = sqlite3.connect(str(snap))
    conn.execute("CREATE TABLE units (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, cap REAL)")
    conn.execute("CREATE TABLE external_feed (id INTEGER PRIMARY KEY, material TEXT, rate REAL)")
    conn.execute("CREATE TABLE empty_aux (id INTEGER PRIMARY KEY, note TEXT)")
    conn.executemany("INSERT INTO units(name, cap) VALUES (?, ?)", [(f"U{i}", float(i + 1)) for i in range(250)])
    conn.execute("INSERT INTO external_feed(id, material, rate) VALUES (1, 'naphtha', 12.5)")
    conn.commit()
    conn.close()

    # Merge LLM custom alias with all snapshot business tables (excluding sqlite_sequence)
    merged = ensure_all_snapshot_table_views(snap, {"all_units": 'SELECT id, name, cap FROM "units"'})
    assert merged["all_units"] == 'SELECT id, name, cap FROM "units"'
    assert merged["units"] == 'SELECT * FROM "units"'
    assert merged["external_feed"] == 'SELECT * FROM "external_feed"'
    assert merged["empty_aux"] == 'SELECT * FROM "empty_aux"'
    assert all(not k.startswith("sqlite_") for k in merged)

    unit_dir = tmp_path / "compute" / "demo_unit"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "compute.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo_unit",
                "mode": "script",
                "entry": "solve.py",
                "input_schema": {"type": "object", "required": [], "properties": {}},
                "data_views": merged,
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (unit_dir / "solve.py").write_text(
        "def run(params, ctx):\n"
        "    units = ctx.query('units')\n"
        "    ext = ctx.query('external_feed')\n"
        "    return {'unit_count': len(units), 'ext_rate': ext[0]['rate']}\n",
        encoding="utf-8",
    )

    vr = verify_compute_unit(unit_dir, snap, {})
    assert vr["ok"] is True
    assert vr["deterministic"] is True
    by_view = {item["view"]: item for item in vr["view_checks"]}
    assert set(by_view.keys()) == {"all_units", "units", "external_feed", "empty_aux"}
    # Lightweight LIMIT 1 probe must never materialize all 250 rows during probing
    assert by_view["units"]["rows"] == 1
    assert by_view["units"]["has_rows"] is True
    assert by_view["empty_aux"]["rows"] == 0
    assert by_view["empty_aux"]["has_rows"] is False





# ---------------------------------------------------------------------------
# Stage state-machine continuity tests: every stage must have a forward path
# ---------------------------------------------------------------------------

_VALID_OBJECT_MD = (
    "# 对象描述\n门诊坐诊医生。\n\n"
    "# 数据来源\ndoctors\n\n"
    "# 对象属性清单\n"
    "| 中文名 | 英文名称 | 类型 | 必填 | 唯一 | 示例 | 规则 |\n"
    "| --- | --- | --- | --- | --- | --- | --- |\n"
    "| 医生编号 | doctor_id | 字符串 | 是 | 是 | DOC_01 | 主键 |\n"
    "| 科室 | dept_name | 字符串 | 是 | 否 | 心内科 | 科室 |\n\n"
    "# 关联对象\n- 医生 → 接诊 → 预约单\n"
)


def _prepare_generated_session(sid: str, tmp_path: Path) -> None:
    """Ingest -> blueprint -> confirm -> one valid object artifact (ends in stage2_generate)."""
    spec_doc = tmp_path / "clinic_rules.md"
    spec_doc.write_text(
        "# 门诊预约与排班规程\n\n## 号源分配\n每位专家每日最多开放 30 个预约号源。\n\n"
        "## 取消政策\n就诊前 2 小时内不可线上取消预约。\n",
        encoding="utf-8",
    )
    doctors_csv = tmp_path / "doctors.csv"
    doctors_csv.write_text(
        "doctor_id,dept_name,daily_quota\nDOC_01,心内科,30\nDOC_02,神经内科,25\n", encoding="utf-8"
    )
    appts_csv = tmp_path / "appointments.csv"
    appts_csv.write_text(
        "appt_id,doctor_id,status\nA001,DOC_01,confirmed\nA002,DOC_02,confirmed\n", encoding="utf-8"
    )
    engine.ingest_session_sources(
        sid,
        file_paths=[str(spec_doc), str(doctors_csv), str(appts_csv)],
        task_goal="门诊排班领域建模",
    )
    engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "门诊预约排班模型",
            "boundary_text": "纳入门诊医生与预约记录，排除住院部排班",
            "objects": [
                {"name": "医生", "data_source": "doctors"},
                {"name": "预约单", "data_source": "appointments"},
            ],
            "rules": [{"name": "号源上限规则"}],
        },
    )
    engine.confirm_and_freeze_blueprint(sid)
    ok = engine.write_modeling_artifact(sid, "ontology/object/医生.md", _VALID_OBJECT_MD)
    assert ok["ok"] is True and ok["instant_issues"] == []


def test_workspace_facts_and_expert_models_persistence(
    isolated_data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify objective workspace_facts, expert_models.json sanitization, and SessionLLMClient.for_expert override."""
    del isolated_data_dir
    from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
        resolve_session_model_config,
    )

    sid = "sess-facts-models"
    _prepare_generated_session(sid, tmp_path)

    st = engine.get_session_state(sid)
    wf = st["workspace_facts"]
    assert wf["has_sources"] is True
    assert wf["has_artifacts"] is True
    assert wf["artifact_count"] >= 1
    assert wf["verified"] is False
    assert "建模内容" in wf["summary_text"]

    ver = engine.run_stage_verify(sid)
    assert ver["ok"] is True
    st2 = engine.get_session_state(sid)
    assert st2["workspace_facts"]["verified"] is True
    assert st2["workspace_facts"]["verify_ok"] is True

    # Expert model persistence + sanitization of invalid keys
    saved = engine.update_expert_models(
        {
            "model_architect": "claude-sonnet-4",
            "custom_solver": "deepseek-reasoner",
            "../bad_key": "ignored",
            "leader": "",
        },
        session_id=sid,
    )
    assert saved["ok"] is True
    assert saved["expert_models"]["model_architect"]["model_name"] == "claude-sonnet-4"
    assert saved["expert_models"]["custom_solver"]["model_name"] == "deepseek-reasoner"
    assert any(s["id"] == "model_architect" and s["model"] == "claude-sonnet-4" for s in saved["experts"])
    assert "../bad_key" not in saved["expert_models"]
    assert "leader" not in saved["expert_models"]

    # SessionLLMClient config honors per-expert override cleanly
    monkeypatch.setenv("MODELING_LLM_API_BASE", "https://api.internal.test/v1")
    monkeypatch.setenv("MODELING_LLM_API_KEY", "sk-unit-test")
    monkeypatch.setenv("MODELING_LLM_MODEL", "default-global-model")
    cfg_default = resolve_session_model_config(sid)
    cfg_arch = resolve_session_model_config(sid, expert_id="model_architect")
    assert cfg_default.model_name == "default-global-model"
    assert cfg_arch.model_name == "claude-sonnet-4"


def test_prepare_sources_hash_invalidation_on_file_edit(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """prepare_session_sources caches by file content hash and re-ingests when a source changes."""
    del isolated_data_dir
    doc = tmp_path / "policy.md"
    doc.write_text("# 规程\n版本一。\n", encoding="utf-8")
    sid = "sess-hash-cache"

    r1 = engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)
    assert r1["ok"] is True and r1["cached"] is False

    r2 = engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)
    assert r2["ok"] is True and r2["cached"] is True

    doc.write_text("# 规程\n版本二新增规则。\n", encoding="utf-8")
    r3 = engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)
    assert r3["ok"] is True and r3["cached"] is False


def test_publish_default_guard_force_override_and_discard(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Failing verify blocks default publish (force=False); force=True overrides; discard cleanly resets."""
    del isolated_data_dir
    sid = "sess-publish-flex"
    _prepare_generated_session(sid, tmp_path)

    # Introduce a failing rule and run verify
    engine.write_modeling_artifact(
        sid,
        "ontology/rule/坏规则.md",
        "# 规则描述\n坏规则\n\n# 规则类型\n硬约束\n\n# 适用对象\n[[不存在的对象]]\n\n# 约束表达\nx<=1\n",
    )
    ver = engine.run_stage_verify(sid)
    assert ver["ok"] is False

    # Default (force=False) rejects publish when verify reported errors
    with pytest.raises(ValueError):
        engine.publish_or_discard_model(sid, "publish")

    # Explicit force=True publishes draft immediately without forcing stage transitions
    forced = engine.publish_or_discard_model(sid, "publish", version="v0.1.0-draft", force=True)
    assert forced["workspace_facts"]["published"] is True
    assert forced["published"]["version"] == "v0.1.0-draft"

    # Discard resets blueprint, evaluation, and publish status cleanly
    disc = engine.publish_or_discard_model(sid, "discard")
    assert disc["blueprint"]["confirmed"] is False
    assert disc["evaluation"] is None
    assert disc["workspace_facts"]["published"] is False
    assert disc["published"]["action"] == "discard"


def test_confirm_requires_submitted_blueprint(isolated_data_dir: Path, tmp_path: Path) -> None:
    del isolated_data_dir
    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n条目一。\n", encoding="utf-8")
    sid = "sess-confirm-guard"
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)

    res = engine.confirm_and_freeze_blueprint(sid)
    assert res["ok"] is False


def test_surgical_diff_promote_marks_needs_reverify_until_verified(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    del isolated_data_dir
    sid = "sess-reverify"
    _prepare_generated_session(sid, tmp_path)
    assert engine.run_stage_verify(sid)["ok"] is True

    patch = (
        "<<<SEARCH\n"
        "门诊坐诊医生。\n"
        "===\n"
        "门诊坐诊医生（复核修订）。\n"
        ">>>REPLACE"
    )
    res = engine.apply_stage5_surgical_diff(sid, "ontology/object/医生.md", patch)
    assert res["ok"] is True and res["decision"] == "PROMOTE"
    assert engine.get_session_state(sid)["evaluation"].get("needs_reverify") is True
    with pytest.raises(ValueError):
        engine.publish_or_discard_model(sid, "publish")

    assert engine.run_stage_verify(sid)["ok"] is True
    assert not engine.get_session_state(sid)["evaluation"].get("needs_reverify")
    assert engine.publish_or_discard_model(sid, "publish")["workspace_facts"]["published"] is True


def test_mcp_server_live_streamable_http_and_publish_error_handling(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify 4-group FastMCP HTTP server handles live calls & returns structured error on unverified publish."""
    del isolated_data_dir
    from fastmcp import Client

    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n条目一。\n", encoding="utf-8")
    sid = "sess-mcp-live"
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)

    mcp_mod = load_mcp_server_module()
    assert mcp_mod is not None

    async def _run() -> None:
        mgr = mcp_mod.ModelingMCPServerManager(host="127.0.0.1", port=0)
        urls = await mgr.start()
        try:
            async with Client(urls["modeling-consume"]) as c_consume:
                res = await c_consume.call_tool("modeling_get_status", {"session_id": sid})
                assert sid in str(res)
                assert "workspace_facts" in str(res)

            async with Client(urls["modeling-admin"]) as c_admin:
                st_admin = await c_admin.call_tool("modeling_get_status", {"session_id": sid})
                assert sid in str(st_admin) and "workspace_facts" in str(st_admin)
                res = await c_admin.call_tool(
                    "modeling_publish_version",
                    {"session_id": sid, "action": "publish", "force": False},
                )
                assert '"ok":false' in str(res).lower() or "质量检查" in str(res) or "产物" in str(res)
        finally:
            await mgr.stop()

    asyncio.run(_run())


def test_read_modeling_artifact_readonly_guards(isolated_data_dir: Path, tmp_path: Path) -> None:
    del isolated_data_dir
    sid = "sess-artifact-read"
    _prepare_generated_session(sid, tmp_path)
    ok = engine.read_modeling_artifact(sid, "ontology/object/医生.md")
    assert ok["ok"] is True and "# 对象描述" in ok["content"]
    assert engine.read_modeling_artifact(sid, "../etc/passwd")["ok"] is False
    assert engine.read_modeling_artifact(sid, "resource/schema_profile.json")["ok"] is False
    assert engine.read_modeling_artifact(sid, "ontology/object/不存在.md")["ok"] is False


def test_blueprint_cleans_names_filters_meta_items_and_resolves_tables(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    del isolated_data_dir
    from jiuwenswarm.extensions.modeling_studio.backend.core.metamodel import sanitize_artifact_name

    assert sanitize_artifact_name("BIZ_CD_CERT=SOCI_UNIFIED_CRDT_CD[-10:]派生字段标记") == "BIZ_CD_CERT=SOCI_UNIFIED_CRDT_CD[-10-]派生字段标记"
    assert "/" not in sanitize_artifact_name("A/B 规则") and "\\" not in sanitize_artifact_name("A\\B")
    assert ":" not in sanitize_artifact_name("a:b")

    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n条目一。\n", encoding="utf-8")
    csv = tmp_path / "orders.csv"
    csv.write_text("order_id,customer_id,amount\nO1,C1,10\n", encoding="utf-8")
    sid = "sess-bp-clean"
    engine.ingest_session_sources(sid, file_paths=[str(doc), str(csv)])

    bp = engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "清洗测试模型",
            "boundary_text": "全部",
            # data_source omitted -> must resolve to the real table by name
            "objects": [{"name": "orders"}],
            "rules": [
                {"name": "订单金额校验规则"},
                {"name": "GRO_LIST↔ERM 三列互验"},
                {"name": "红队复核0硬伤/4中/4低"},
                {"name": "订单金额校验规则"},
            ],
            "metrics": [
                {"name": "订单总数"},
                {"name": "12处value_joins全部真实外键确认率100%"},
                {"name": "4个空切片补抽38对象/97规则/29指标"},
            ],
        },
    )
    assert bp["ok"] is True
    state = engine.get_session_state(sid)
    objs = state["blueprint"]["objects"]
    assert objs[0]["name"] == "orders" and objs[0]["data_source"] == "orders"
    rule_names = [r["name"] for r in state["blueprint"]["rules"]]
    assert rule_names == ["订单金额校验规则", "GRO_LIST-ERM 三列互验"]
    metric_names = [m["name"] for m in state["blueprint"]["metrics"]]
    assert metric_names == ["订单总数"]

    # write path guard rejects colon (NTFS ADS) and other invalid characters
    engine.confirm_and_freeze_blueprint(sid)
    bad = engine.write_modeling_artifact(sid, "ontology/rule/坏:名字.md", "# x")
    assert bad["ok"] is False and "非法字符" in bad["error"]


def test_rule_type_section_is_normalized() -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import _fix_rule_type_section

    linked = "# 规则描述\nx\n\n# 规则类型\n[[FT前缀3位字母]]\n\n# 适用对象\n[[FT账户]]\n"
    out = _fix_rule_type_section(linked)
    assert "# 规则类型\n硬约束\n" in out and "[[FT前缀3位字母]]" not in out
    soft = "# 规则类型\n软约束\n\n# 适用对象\n"
    assert _fix_rule_type_section(soft) == soft
    hint = "# 规则类型\n建议性提示\n\n# 适用对象\n"
    assert "# 规则类型\n提示\n" in _fix_rule_type_section(hint)


def test_batch_generate_uses_physical_renderer_when_data_source_missing(
    isolated_data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_data_dir
    csv = tmp_path / "orders.csv"
    csv.write_text("order_id,customer_id,amount\nO1,C1,10\nO2,C2,20\n", encoding="utf-8")
    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n订单金额不得为空。\n", encoding="utf-8")

    called: list[str] = []

    class FakeLLM:
        def chat(self, **kwargs: Any) -> str:
            called.append(str(kwargs.get("stage")))
            if kwargs.get("stage") == "stage2_object_phys":
                return (
                    '{"description":"订单表","aliases":["订单"],"query_boundary":"按订单号",'
                    '"columns":{"order_id":{"cn":"订单编号","desc":"唯一编号","rule":"主键"},'
                    '"customer_id":{"cn":"客户编号","desc":"下单客户","rule":"无"},'
                    '"amount":{"cn":"金额","desc":"订单金额","rule":"元"}}}'
                )
            return "# 规则描述\n订单金额不得为空。\n\n# 规则类型\n硬约束\n\n# 适用对象\n[[orders]]\n\n# 约束表达\namount 非空\n\n# 原始资料来源\nresource/text/business/doc.md#L1-L2\n"

        def summary(self) -> dict[str, Any]:
            return {}

    sid = "sess-phys-fallback"
    engine.ingest_session_sources(sid, file_paths=[str(doc), str(csv)])
    # Blueprint with table object lacking data_source
    engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "订单模型",
            "boundary_text": "全部",
            "objects": [{"name": "orders"}],
            "rules": [{"name": "订单金额非空"}],
        },
    )
    engine.confirm_and_freeze_blueprint(sid)
    gen = engine.run_stage2_batch_generate(sid, max_workers=2, llm=FakeLLM())  # type: ignore[arg-type]
    assert gen["ok"] is True
    assert "stage2_object_phys" in called
    ws = engine.get_session_workspace(sid)
    md = (ws / "ontology" / "object" / "orders.md").read_text(encoding="utf-8")
    assert "| 中文名称 | 英文名称 | 描述 | 主键 | 类型 | 属性别名 | 属性规则 |" in md


def test_safe_line_int_handles_L_prefixed_and_range_strings() -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core import abox_engine, concurrent_ops

    for fn in (concurrent_ops._safe_line_int, abox_engine._safe_line_int):
        assert fn("L12", 1) == 12
        assert fn("L3-L18", 1) == 3
        assert fn(25, 1) == 25
        assert fn("invalid", 7) == 7
        assert fn(None, 4) == 4


def test_resolve_table_data_source_supports_tables_list_and_semantic_chunk_ranking() -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import _rank_relevant_chunks
    from jiuwenswarm.extensions.modeling_studio.backend.core.metamodel import resolve_table_data_source

    tables = {"NCDS_CUST_ERM_PATING_SUM": {}, "NCDS_CUST_DEPOSIT_GRO_LIST": {}}
    assert (
        resolve_table_data_source({"name": "客户评级档案", "tables": ["NCDS_CUST_ERM_PATING_SUM"]}, tables)
        == "NCDS_CUST_ERM_PATING_SUM"
    )
    assert (
        resolve_table_data_source({"name": "对公客户", "source_table": "ncds_cust_deposit_gro_list"}, tables)
        == "NCDS_CUST_DEPOSIT_GRO_LIST"
    )

    chunks = [
        {
            "chunk_id": "schema::L1-L20",
            "file": "resource/text/schema/bank_tables.md",
            "domain_group": "数据表结构",
            "items": [{"name": "NCDS_CUST_IPO_INF"}],
            "rules": [],
        },
        {
            "chunk_id": "biz_export::L1-L90",
            "file": "resource/text/business/国际产品手册-出口订单融资.md",
            "domain_group": "出口贸易融资",
            "items": [{"name": "出口订单融资"}],
            "rules": [{"title": "出口订单融资融通比例限制", "condition_and_constraint": "AA-级以上最高90%，其他70%，最长6个月"}],
        },
    ]
    ranked = _rank_relevant_chunks(
        {"name": "出口贸易融资比例与期限规则", "description": "出口订单融资比例与最长期限"},
        chunks,
        top_k=2,
        prefer_business=True,
    )
    assert ranked[0]["chunk_id"] == "biz_export::L1-L90"


def test_abox_select_catalog_chunks_reads_new_route_keys_and_skips_schema(tmp_path: Path) -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core.abox_engine import _select_catalog_chunks

    ws = tmp_path / "ws"
    (ws / "resource").mkdir(parents=True)
    (ws / ".modeling-state").mkdir(parents=True)
    (ws / "resource" / "corpus_manifest.json").write_text(
        json.dumps(
            {
                "chunks": [
                    {"chunk_id": "c_schema", "file": "resource/text/schema/tables.md", "source_file": "tables.xlsx"},
                    {"chunk_id": "c_cat", "file": "resource/text/business/export_catalog.md", "source_file": "export_catalog.md"},
                    {"chunk_id": "c_bb", "file": "resource/text/business/order_financing.md", "source_file": "order_financing.md"},
                    {"chunk_id": "c_noise", "file": "resource/text/business/changelog.md", "source_file": "changelog.md"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (ws / ".modeling-state" / "corpus_route.json").write_text(
        json.dumps(
            {
                "inline_catalog_docs": [{"file": "resource/text/business/export_catalog.md"}],
                "global_backbone_docs": [{"file": "resource/text/business/order_financing.md"}],
                "noise_docs": [{"file": "resource/text/business/changelog.md"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    selected = _select_catalog_chunks(ws, include_all_if_none=True)
    ids = [c["chunk_id"] for c in selected]
    assert "c_cat" in ids
    assert "c_bb" in ids
    assert "c_schema" not in ids
    assert "c_noise" not in ids


def test_normalize_eval_cases_accepts_string_expected_and_ground_truth() -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core.eval_runner import normalize_eval_cases

    cases = normalize_eval_cases(
        [
            {"case_id": "c1", "question": "Q1", "expected": "AA-级最高90%，最长6个月"},
            {"case_id": "c2", "question": "Q2", "ground_truth": "推荐国际福费廷"},
            {"case_id": "c3", "question": "Q3", "params": {"x": 1}, "expected": {"y": 2}},
        ]
    )
    assert cases[0]["reference"] == "AA-级最高90%，最长6个月"
    assert cases[1]["reference"] == "推荐国际福费廷"
    assert cases[2]["reference"] == ""
    assert cases[2]["expected"] == {"y": 2}


def test_stage1_map_cache_invalidates_when_include_dossiers_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    doc = tmp_path / "handbook.md"
    doc.write_text("# 产品手册\n出口订单融资最高比例90%，最长6个月。\n", encoding="utf-8")

    sid = "sess-map-cache-flag"
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)
    calls: list[bool] = []

    def fake_map(ws: Path, *, llm: Any, include_dossiers: bool = False, **kwargs: Any) -> dict[str, Any]:
        calls.append(include_dossiers)
        payload = {
            "ok": True,
            "chunks": [{"chunk_id": "c1", "file": "resource/text/business/handbook.md", "scope": "in_scope", "items": [], "rules": [], "metrics": []}],
            "include_dossiers": include_dossiers,
        }
        (ws / ".modeling-state").mkdir(parents=True, exist_ok=True)
        (ws / ".modeling-state" / "stage1_map.json").write_text(json.dumps(payload), encoding="utf-8")
        return payload

    monkeypatch.setattr(engine, "map_extract_chunks_concurrent", fake_map)
    r1 = engine.run_stage1_map_extract(sid, include_dossiers=False, llm=object())  # type: ignore[arg-type]
    r2 = engine.run_stage1_map_extract(sid, include_dossiers=False, llm=object())  # type: ignore[arg-type]
    r3 = engine.run_stage1_map_extract(sid, include_dossiers=True, llm=object())  # type: ignore[arg-type]
    assert r1["ok"] and r2.get("cached") is True
    assert r3.get("cached") is not True
    assert calls == [False, True]


def test_grade_eval_answers_marks_missing_reference_ungraded_and_supports_verifier_references(
    tmp_path: Path,
) -> None:
    from jiuwenswarm.extensions.modeling_studio.backend.core.eval_runner import grade_eval_answers

    ws = tmp_path / "ws_grade"
    (ws / ".modeling-state").mkdir(parents=True, exist_ok=True)
    (ws / ".modeling-state" / "eval_answers.json").write_text(
        json.dumps(
            {
                "ok": True,
                "mode": "qa_agent",
                "model_digest": "abc123",
                "elapsed_s": 1.2,
                "answers": [
                    {
                        "id": "case-1",
                        "question": "B级客户申请出口保理是否准入？",
                        "answer": "不准入，低于A-级门槛。",
                        "reference": "",
                    },
                    {
                        "id": "case-2",
                        "question": "AA-级客户出口订单融资最高比例？",
                        "answer": "最高90%，最长6个月。",
                        "reference": "",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _FakeJudgeLLM:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, *, stage: str, system: str, user: str, **kwargs: Any) -> str:
            self.calls += 1
            assert stage == "eval_blind_judge"
            if "不准入" in user:
                return '{"verdict": "pass", "reason": "准入判断正确", "missing_points": [], "wrong_points": []}'
            return '{"verdict": "partial", "reason": "缺少封闭管理说明", "missing_points": ["封闭管理"], "wrong_points": []}'

        def summary(self) -> dict[str, Any]:
            return {"model_name": "fake-judge", "provider": "OpenAI", "llm_calls": self.calls}

        def close(self) -> None:
            pass

    # 1) Without references -> NEVER auto-pass with 1.0!
    llm0 = _FakeJudgeLLM()
    rep0 = grade_eval_answers(ws, llm=llm0, suite_name="盲测无参考答案")  # type: ignore[arg-type]
    assert rep0["ok"] is True
    assert rep0["ungraded"] == 2
    assert rep0["graded"] == 0
    assert rep0["pass"] == 0
    assert rep0["weighted_score"] == 0.0
    assert rep0["strict_pass_rate"] == 0.0
    assert rep0.get("warning")
    assert all(c["verdict"] == "ungraded" for c in rep0["cases"])
    assert llm0.calls == 0

    # 2) With verifier-supplied references dict -> real LLM judge runs!
    llm1 = _FakeJudgeLLM()
    rep1 = grade_eval_answers(
        ws,
        llm=llm1,  # type: ignore[arg-type]
        suite_name="盲测带参考答案",
        references={
            "case-1": "B级低于A-级门槛，不准入。",
            "case-2": "AA-级最高90%，最长6个月，需封闭管理。",
        },
    )
    assert rep1["ok"] is True
    assert rep1["ungraded"] == 0
    assert rep1["graded"] == 2
    assert rep1["pass"] == 1
    assert rep1["partial"] == 1
    assert rep1["weighted_score"] == 0.75
    assert llm1.calls == 2

    # 3) With references_file -> also works!
    ref_file = tmp_path / "refs.json"
    ref_file.write_text(
        json.dumps(
            [
                {"id": "case-1", "reference": "B级不准入"},
                {"id": "case-2", "reference": "最高90%，最长6个月"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    llm2 = _FakeJudgeLLM()
    rep2 = grade_eval_answers(ws, llm=llm2, suite_name="盲测文件参考答案", references_file=str(ref_file))  # type: ignore[arg-type]
    assert rep2["graded"] == 2
    assert llm2.calls == 2


def test_mcp_server_parameter_coercion_and_blueprint_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import importlib.util

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    mcp_path = _repo_root() / "mcp" / "server.py"
    spec = importlib.util.spec_from_file_location("modeling_mcp_server_test_mod", mcp_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sid = "sess-mcp-coerce"
    bp_file = tmp_path / "bp.json"
    bp_file.write_text(
        json.dumps(
            {
                "model_name": "测试贸易融资模型",
                "objects": [{"name": "出口保理", "summary": "应收账款保理"}],
                "operations": [{"name": "申请保理", "summary": "提交保理申请"}],
                "rules": [{"name": "评级准入", "summary": "A-级以上"}],
                "metrics": [{"name": "融资比例上限", "summary": "不超过80%"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Empty blueprint rejected
    submit_fn = getattr(mod.modeling_submit_blueprint, "fn", mod.modeling_submit_blueprint)
    confirm_fn = getattr(mod.modeling_confirm_blueprint, "fn", mod.modeling_confirm_blueprint)
    res_empty = asyncio.run(submit_fn(session_id=sid))
    assert res_empty["ok"] is False

    # blueprint_file loads cleanly
    res_bp = asyncio.run(submit_fn(session_id=sid, blueprint_file=str(bp_file)))
    assert res_bp["ok"] is True

    # modeling_confirm_blueprint accepts extra model_name without error
    res_cf = asyncio.run(confirm_fn(session_id=sid, model_name="国际贸易融资模型"))
    assert res_cf["ok"] is True

    # Coercion helpers handle JSON strings cleanly
    assert mod._coerce_dict('{"credit_grade": "AA-", "amount": 100}', "params") == {
        "credit_grade": "AA-",
        "amount": 100,
    }
    assert mod._coerce_dict_or_list('{"case-1": "不准入"}', "references") == {"case-1": "不准入"}
    assert mod._coerce_list('["出口保理"]', "ids") == ["出口保理"]


def test_guard_rail_isolates_consumer_without_leaking_identity_across_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import importlib.util
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rail_path = _repo_root() / "rails" / "modeling_studio_guard" / "rail.py"
    spec = importlib.util.spec_from_file_location("modeling_guard_rail_test_mod", rail_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sid = "web_1a2c98b3ca5_deadbeef0001"
    # Activate modeling session
    doc = tmp_path / "doc.md"
    doc.write_text("# 规则\nA-级以上准入。\n", encoding="utf-8")
    engine.prepare_session_sources(sid, file_paths=[str(doc)], classify=False)

    rail = mod.ModelingStudioGuardRail()
    consumer_agent = SimpleNamespace(card=SimpleNamespace(id=f"jiuwen_team_{sid}_model_consumer", name="知识消费专家"))
    architect_agent = SimpleNamespace(card=SimpleNamespace(id=f"jiuwen_team_{sid}_model_architect", name="模型架构师"))

    # Even if init was called with consumer_agent, ctx.agent must govern per-call identity!
    rail.init(consumer_agent)

    def _make_ctx(agent: Any, tool_name: str, args: dict[str, Any] | None = None) -> Any:
        return SimpleNamespace(
            agent=agent,
            session=SimpleNamespace(session_id=f"jiuwen_team_{sid}"),
            inputs=SimpleNamespace(tool_name=tool_name, tool_args=dict(args or {}), tool_result=None),
            extra={},
        )

    # 1) Consumer blocked on read_file, allowed on tool_search
    ctx_c_read = _make_ctx(consumer_agent, "read_file", {"file_path": str(doc)})
    asyncio.run(rail.before_tool_call(ctx_c_read))
    assert ctx_c_read.extra.get("_skip_tool") is True
    assert "CONSUMER_ISOLATION_BLOCKED" in str(getattr(ctx_c_read.inputs, "tool_result", None) or ctx_c_read.extra.get("_tool_result"))

    ctx_c_search = _make_ctx(consumer_agent, "tool_search", {"query": "modeling"})
    asyncio.run(rail.before_tool_call(ctx_c_search))
    assert not ctx_c_search.extra.get("_skip_tool")

    # 2) Architect on the same rail instance MUST NOT inherit consumer block!
    ctx_a_read = _make_ctx(architect_agent, "read_file", {"file_path": str(doc)})
    asyncio.run(rail.before_tool_call(ctx_a_read))
    assert not ctx_a_read.extra.get("_skip_tool")


def test_discover_session_uploaded_files_supports_desktop_assets_dict_media_and_at_refs(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """WorkSwarm Desktop registers uploads in session_assets.json, dict media_items, and @path content."""
    del isolated_data_dir
    f1 = tmp_path / "bank_tables.xlsx"
    f2 = tmp_path / "product_card.docx"
    f3 = tmp_path / "extra_note.md"
    f1.write_bytes(b"PK\x03\x04fake-xlsx")
    f2.write_bytes(b"PK\x03\x04fake-docx")
    f3.write_text("# Note\ncontent\n", encoding="utf-8")

    sid = "web_desktop_upload_case"
    sess_dir = engine.get_agent_sessions_dir() / engine.safe_session_dirname(sid)
    sess_dir.mkdir(parents=True, exist_ok=True)

    # 1. session_assets.json (actual Desktop upload format)
    (sess_dir / "session_assets.json").write_text(
        json.dumps(
            {
                "assets": [
                    {"asset_id": "a1", "kind": "document", "source": "upload", "path": str(f1)},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 2. history.jsonl with dict-shaped media_items + @path content + broken binary continuation line
    user_ev = {
        "role": "user",
        "content": f"【上传文档】\n\n@{f3}",
        "media_items": {
            "items": [
                {"type": "document", "filename": f2.name, "path": str(f2)},
            ]
        },
    }
    (sess_dir / "history.jsonl").write_text(
        json.dumps(user_ev, ensure_ascii=False) + "\nNOT-VALID-JSON-BINARY-LINE\n",
        encoding="utf-8",
    )

    found = engine.discover_session_uploaded_files(sid)
    found_resolved = {p.resolve() for p in found}
    assert f1.resolve() in found_resolved
    assert f2.resolve() in found_resolved
    assert f3.resolve() in found_resolved


def test_guard_rail_turn1_detects_modeling_team_metadata_and_skips_plain_coding_team(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Turn-1 modeling_team leader receives build_team + uploaded file banner; non-modeling leader stays untouched."""
    del isolated_data_dir
    import importlib.util

    rail_path = _repo_root() / "rails" / "modeling_studio_guard" / "rail.py"
    spec = importlib.util.spec_from_file_location("modeling_studio_guard_turn1_test", rail_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Case A: Brand-new modeling_team session BEFORE .modeling-state exists, with Desktop uploaded file
    sid_m = "web_1a2ca1fb1ca_turn1model01"
    sess_m = engine.get_agent_sessions_dir() / engine.safe_session_dirname(sid_m)
    sess_m.mkdir(parents=True, exist_ok=True)
    (sess_m / "metadata.json").write_text(
        json.dumps({"session_id": sid_m, "agent_group_name": "modeling_team"}, ensure_ascii=False),
        encoding="utf-8",
    )
    doc = tmp_path / "xx银行数据表.xlsx"
    doc.write_bytes(b"PK\x03\x04dummy")
    (sess_m / "session_assets.json").write_text(
        json.dumps({"assets": [{"kind": "document", "source": "upload", "path": str(doc)}]}, ensure_ascii=False),
        encoding="utf-8",
    )

    assert engine.is_modeling_session(sid_m) is True

    sections: dict[str, Any] = {}

    class _Builder:
        def remove_section(self, name: str) -> None:
            sections.pop(name, None)

        def add_section(self, section: Any) -> None:
            sections[section.name] = section

    leader_m = SimpleNamespace(
        card=SimpleNamespace(id=f"jiuwen_team_{sid_m}_team-leader", name="建模负责人"),
        system_prompt_builder=_Builder(),
    )
    rail_m = mod.ModelingStudioGuardRail()
    rail_m.init(leader_m)
    ctx_m = SimpleNamespace(agent=leader_m, session=SimpleNamespace(session_id=sid_m), inputs={}, extra={})
    asyncio.run(rail_m.before_model_call(ctx_m))

    assert "modeling_workspace_facts" in sections
    banner = sections["modeling_workspace_facts"].content["cn"]
    assert "build_team" in banner
    assert "modeling_prepare_sources" in banner
    assert "xx银行数据表.xlsx" in banner

    # Case B: Plain coding team session (no agent_group_name, no .modeling-state)
    sid_c = "web_1a2ca1fb1ca_plaincode01"
    sess_c = engine.get_agent_sessions_dir() / engine.safe_session_dirname(sid_c)
    sess_c.mkdir(parents=True, exist_ok=True)
    (sess_c / "metadata.json").write_text(
        json.dumps({"session_id": sid_c, "agent_group_name": ""}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert engine.is_modeling_session(sid_c) is False

    sections_c: dict[str, Any] = {}

    class _BuilderC:
        def remove_section(self, name: str) -> None:
            sections_c.pop(name, None)

        def add_section(self, section: Any) -> None:
            sections_c[section.name] = section

    leader_c = SimpleNamespace(
        card=SimpleNamespace(id=f"jiuwen_team_{sid_c}_team-leader", name="TeamLeader"),
        system_prompt_builder=_BuilderC(),
    )
    assert mod._resolve_declared_modeling_connectors(leader_c, sid=sid_c) == []
    rail_c = mod.ModelingStudioGuardRail()
    rail_c.init(leader_c)
    ctx_c = SimpleNamespace(agent=leader_c, session=SimpleNamespace(session_id=sid_c), inputs={}, extra={})
    asyncio.run(rail_c.before_model_call(ctx_c))
    assert "modeling_workspace_facts" not in sections_c


def test_guard_rail_enforces_leader_delegation_and_phase_orchestration(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """With active specialists on roster, leader must orchestrate via create_task instead of doing specialist work."""
    del isolated_data_dir
    import importlib.util

    rail_path = _repo_root() / "rails" / "modeling_studio_guard" / "rail.py"
    spec = importlib.util.spec_from_file_location("modeling_studio_guard_orch_test", rail_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sid = "web_1a2ca999999_orch01"
    team_name = f"jiuwen_team_{sid}"
    sess_dir = engine.get_agent_sessions_dir() / engine.safe_session_dirname(sid)
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / "metadata.json").write_text(
        json.dumps({"session_id": sid, "agent_group_name": "modeling_team"}, ensure_ascii=False),
        encoding="utf-8",
    )

    doc = tmp_path / "policy.md"
    doc.write_text("# 贸易融资规则\n\n出口订单融资最高比例90%。\n", encoding="utf-8")
    csv = tmp_path / "customers.csv"
    csv.write_text("cust_id,rating\nC1,AA-\n", encoding="utf-8")
    prep = engine.prepare_session_sources(sid, file_paths=[str(doc), str(csv)], classify=False)
    assert prep["ok"] is True
    ws = engine.get_session_workspace(sid)

    # Mock live TeamBackend attached via a rail (mirrors openjiuwen TeamToolRail._team_backend)
    task_counts = {"term": 0, "non_term": 0}
    roster = [
        SimpleNamespace(member_name="team-leader", status="busy"),
        SimpleNamespace(member_name="data_explorer", status="unstarted"),
        SimpleNamespace(member_name="spec_reader", status="unstarted"),
        SimpleNamespace(member_name="model_architect", status="unstarted"),
        SimpleNamespace(member_name="compute_engineer", status="unstarted"),
        SimpleNamespace(member_name="review_auditor", status="unstarted"),
        SimpleNamespace(member_name="model_consumer", status="unstarted"),
        SimpleNamespace(member_name="result_verifier", status="unstarted"),
    ]

    class _MockMemberDB:
        async def get_team_members(self, tname: str) -> list[Any]:
            assert tname == team_name
            return roster

    class _MockTaskDB:
        async def count_tasks_terminality(self, tname: str) -> tuple[int, int]:
            assert tname == team_name
            return (task_counts["term"], task_counts["non_term"])

    mock_backend = SimpleNamespace(
        team_name=team_name,
        member_name="team-leader",
        db=SimpleNamespace(member=_MockMemberDB(), task=_MockTaskDB()),
    )

    sections: dict[str, Any] = {}

    class _Builder:
        def remove_section(self, name: str) -> None:
            sections.pop(name, None)

        def add_section(self, section: Any) -> None:
            sections[section.name] = section

    leader = SimpleNamespace(
        card=SimpleNamespace(id=f"{team_name}_team-leader", name="建模负责人"),
        system_prompt_builder=_Builder(),
        _registered_rails=[SimpleNamespace(_team_backend=mock_backend)],
    )
    architect = SimpleNamespace(
        card=SimpleNamespace(id=f"{team_name}_model_architect", name="模型架构师"),
        system_prompt_builder=_Builder(),
        _registered_rails=[SimpleNamespace(_team_backend=mock_backend)],
    )
    rail = mod.ModelingStudioGuardRail()
    rail.init(leader)

    # 1. Phase-1 banner when sources prepared and 0 tasks created
    ctx_mc = SimpleNamespace(agent=leader, session=SimpleNamespace(session_id=sid), inputs={}, extra={})
    asyncio.run(rail.before_model_call(ctx_mc))
    banner1 = sections["modeling_workspace_facts"].content["cn"]
    assert "create_task" in banner1 and "data_explorer" in banner1 and "model_architect" in banner1

    # 2. Leader blocked from calling specialist modeling_* tools directly
    for tool_name, expected_role in (
        ("modeling-author__modeling_batch_generate_artifacts", "model_architect"),
        ("modeling-evidence__modeling_run_verify", "review_auditor"),
        ("modeling-consume__modeling_query_snapshot", "data_explorer"),
        ("modeling-consume__modeling_ask_consumer", "model_consumer"),
    ):
        ctx = SimpleNamespace(
            agent=leader,
            session=SimpleNamespace(session_id=sid),
            inputs={"tool_name": tool_name, "tool_args": {}},
            extra={},
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is True
        assert "LEADER_DELEGATION_REQUIRED" in ctx.inputs["tool_result"]["error"]
        assert expected_role in ctx.inputs["tool_result"]["error"]

    # 3. Leader allowed to call admin tools like modeling_get_status
    ctx_status = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_get_status", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_status))
    assert not ctx_status.extra.get("_skip_tool")

    # 4. Leader blocked from writing directly into modeling workspace, allowed in team-workspace handoff dir
    ctx_w_ws = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "write_file", "tool_args": {"file_path": str(ws / "ontology" / "object" / "x.md")}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_w_ws))
    assert ctx_w_ws.extra.get("_skip_tool") is True
    assert "LEADER_DELEGATION_REQUIRED" in ctx_w_ws.inputs["tool_result"]["error"]

    team_handoff = ws.parents[3] / ".agent_teams" / team_name / "team-workspace" / "artifacts" / "note.md"
    ctx_w_team = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "write_file", "tool_args": {"file_path": str(team_handoff)}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_w_team))
    assert not ctx_w_team.extra.get("_skip_tool")

    # 5. Architect is NOT blocked from calling specialist authoring tools
    ctx_arch = SimpleNamespace(
        agent=architect,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-author__modeling_batch_generate_artifacts", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_arch))
    assert not ctx_arch.extra.get("_skip_tool")

    # 6. Phase-1 submit_blueprint gate: blocked when 0 tasks or 0 completed tasks, allowed once a task completes
    ctx_bp0 = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_submit_blueprint", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_bp0))
    assert ctx_bp0.extra.get("_skip_tool") is True
    assert "TEAM_ORCHESTRATION_REQUIRED" in ctx_bp0.inputs["tool_result"]["error"]

    task_counts["non_term"] = 2
    ctx_bp1 = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_submit_blueprint", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_bp1))
    assert ctx_bp1.extra.get("_skip_tool") is True
    assert "TEAM_ORCHESTRATION_REQUIRED" in ctx_bp1.inputs["tool_result"]["error"]

    task_counts["term"] = 3
    task_counts["non_term"] = 0
    ctx_bp2 = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_submit_blueprint", "tool_args": {"model_name": "贸易融资模型", "boundary_text": "测试", "objects": [{"name": "客户表", "summary": "客户信息", "data_source": "customers"}], "operations": [{"name": "授信审批", "summary": "审批动作"}], "rules": [{"name": "准入规则", "summary": "评级准入要求"}], "metrics": [{"name": "授信额度", "summary": "额度统计"}]}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_bp2))
    assert not ctx_bp2.extra.get("_skip_tool")

    # 7. After blueprint confirmed, before_model_call injects Phase-2 full DAG prompt
    bp = engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "贸易融资模型",
            "boundary_text": "测试",
            "objects": [{"name": "客户表", "data_source": "customers"}],
        },
    )
    assert bp["ok"] is True
    conf = engine.confirm_and_freeze_blueprint(sid)
    assert conf["ok"] is True
    asyncio.run(rail.before_model_call(ctx_mc))
    banner2 = sections["modeling_workspace_facts"].content["cn"]
    assert "compute_engineer" in banner2 and "review_auditor" in banner2 and "result_verifier" in banner2

    # 8. Publish gate: blocked before verify passes, blocked before blind eval_report.json, allowed once both done
    w_res = engine.write_modeling_artifact(
        sid,
        "ontology/object/客户表.md",
        "# 对象描述\n客户信息。\n\n# 数据来源\ncustomers\n\n# 对象属性清单\n"
        "| 中文名 | 英文名称 | 类型 | 必填 | 唯一 | 示例 | 规则 |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| 客户编号 | cust_id | 字符串 | 是 | 是 | C1 | 主键 |\n"
        "| 评级 | rating | 字符串 | 是 | 否 | AA- | 等级 |\n",
    )
    assert w_res["ok"] is True

    ctx_pub_unverified = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_publish_version", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_pub_unverified))
    assert ctx_pub_unverified.extra.get("_skip_tool") is True
    assert "review_auditor" in ctx_pub_unverified.inputs["tool_result"]["error"]

    ver = engine.run_stage_verify(sid)
    assert ver["ok"] is True and ver["error_count"] == 0

    ctx_pub_no_eval = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_publish_version", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_pub_no_eval))
    assert ctx_pub_no_eval.extra.get("_skip_tool") is True
    assert "eval_report.json" in ctx_pub_no_eval.inputs["tool_result"]["error"]

    (ws / ".modeling-state" / "eval_report.json").write_text(
        json.dumps({"ok": True, "total": 1, "ungraded": 0, "cases": [{"id": "q1", "verdict": "pass"}], "summary": {"strict_pass_rate": 1.0}}),
        encoding="utf-8",
    )
    ctx_pub_ok = SimpleNamespace(
        agent=leader,
        session=SimpleNamespace(session_id=sid),
        inputs={"tool_name": "modeling-admin__modeling_publish_version", "tool_args": {}},
        extra={},
    )
    asyncio.run(rail.before_tool_call(ctx_pub_ok))
    assert not ctx_pub_ok.extra.get("_skip_tool")

    # 9. After publish, Phase-3 banner instructs delegating queries to model_consumer
    pub = engine.publish_or_discard_model(sid, "publish")
    assert pub["workspace_facts"]["published"] is True
    asyncio.run(rail.before_model_call(ctx_mc))
    banner3 = sections["modeling_workspace_facts"].content["cn"]
    assert "model_consumer" in banner3 and "create_task" in banner3


def test_blueprint_normalization_accepts_llm_field_aliases(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """submit_blueprint_proposal preserves objects/rules when LLM emits object_name, source_table, or rule_id+description."""
    del isolated_data_dir
    sid = "sess-bp-aliases"
    csv_p = tmp_path / "NCDS_CUST_DEPOSIT_GRO_LIST.csv"
    csv_p.write_text("cust_id,bal\nC1,100\n", encoding="utf-8")
    doc_p = tmp_path / "manual.md"
    doc_p.write_text("# 财智账户卡\n财智账户卡卡号不能重复，单位客户可申领多张卡。\n", encoding="utf-8")
    assert engine.prepare_session_sources(sid, file_paths=[str(csv_p), str(doc_p)], classify=False)["ok"] is True

    res = engine.submit_blueprint_proposal(
        sid,
        {
            "model_name": "财智账户卡模型",
            "boundary_text": "测试字段别名容错",
            "objects": [
                {
                    "object_id": "DT01",
                    "object_name": "客户存款业务汇总宽表",
                    "source_table": "NCDS_CUST_DEPOSIT_GRO_LIST",
                    "description": "核心宽表",
                }
            ],
            "rules": [
                {
                    "rule_id": "R01",
                    "description": "财智账户卡卡号不能重复，单位客户可申领多张卡",
                    "category": "账户管理",
                }
            ],
            "operations": [{"operation_name": "开卡申请", "description": "单位客户申领财智账户卡"}],
            "metrics": [{"metric_name": "自选账号数量", "description": "单次最多15个"}],
        },
    )
    assert res["ok"] is True
    bp = engine.get_session_state(sid)["blueprint"]
    assert len(bp["objects"]) == 1
    assert bp["objects"][0]["name"] == "客户存款业务汇总宽表"
    assert bp["objects"][0]["data_source"] == "NCDS_CUST_DEPOSIT_GRO_LIST"
    assert bp["objects"][0]["summary"] == "核心宽表"
    assert len(bp["rules"]) == 1
    assert bp["rules"][0]["name"] == "财智账户卡卡号不能重复"
    assert len(bp["operations"]) == 1 and bp["operations"][0]["name"] == "开卡申请"
    assert len(bp["metrics"]) == 1 and bp["metrics"][0]["name"] == "自选账号数量"


def test_guard_rail_enforces_all_seven_expert_io_contracts_and_regeneration(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Guard Rail validates every specialist I/O contract at write-time, MCP-time, and task-completion, blocking non-conforming outputs until regenerated."""
    del isolated_data_dir
    import asyncio
    from types import SimpleNamespace
    from jiuwenswarm.extensions.modeling_studio.backend import contracts

    GuardRail = _load_guard_rail_class()
    sid = "sess-contracts-7experts"
    csv_p = tmp_path / "CUST_ORDERS.csv"
    csv_p.write_text("order_id,amount\nO1,500\n", encoding="utf-8")
    doc_p = tmp_path / "policy.md"
    doc_p.write_text("# 规则手册\n单笔订单限额1000元。\n", encoding="utf-8")
    assert engine.prepare_session_sources(sid, file_paths=[str(csv_p), str(doc_p)], classify=False)["ok"] is True
    ws = engine.get_session_workspace(sid)
    tw_dir = tmp_path / ".agent_teams" / f"jiuwen_team_{sid}" / "team-workspace"
    out_dir = tw_dir / "artifacts" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)

    def _mk_agent(member_id: str) -> Any:
        return SimpleNamespace(
            card=SimpleNamespace(id=f"jiuwen_team_{sid}_{member_id}", name=member_id),
            _agent_config=SimpleNamespace(
                agent_group_name="modeling_team",
                workspace=SimpleNamespace(root_path=str(tw_dir)),
            ),
            ability_manager=None,
            _rails=[],
        )

    def _run_tool(agent: Any, tool_name: str, tool_args: dict[str, Any]) -> Any:
        rail = GuardRail()
        rail.init(agent)
        ctx = SimpleNamespace(
            agent=agent,
            session=SimpleNamespace(session_id=sid),
            inputs={"tool_name": tool_name, "tool_args": dict(tool_args)},
            extra={},
        )
        asyncio.run(rail.before_tool_call(ctx))
        return ctx

    # 1. data_explorer: malformed write rejected; missing file on complete rejected; valid write & complete passes
    de = _mk_agent("data_explorer")
    de_file = str(out_dir / "data_exploration_report.json")
    ctx = _run_tool(de, "write_file", {"file_path": de_file, "content": json.dumps({"summary": "ok", "tables": [{"name": "CUST_ORDERS"}]})})
    assert ctx.extra.get("_skip_tool") is True and "CONTRACT_VALIDATION_FAILED" in ctx.inputs["tool_result"]["error"]
    assert "table_name" in ctx.inputs["tool_result"]["error"]
    ctx_comp_bad = _run_tool(de, "claim_task", {"task_id": "t1", "status": "completed", "summary": "done"})
    assert ctx_comp_bad.extra.get("_skip_tool") is True and "data_exploration_report.json" in ctx_comp_bad.inputs["tool_result"]["error"]
    # Verify _deny also populates ToolMessage (so openjiuwen AbilityManager feeds rejection text back to LLM)
    assert ctx_comp_bad.inputs.get("tool_msg") is not None
    assert "CONTRACT_VALIDATION_FAILED" in str(getattr(ctx_comp_bad.inputs["tool_msg"], "content", ""))
    good_de = {
        "summary": "探查完成1张表",
        "tables": [{"table_name": "CUST_ORDERS", "row_count": 1, "columns": ["order_id", "amount"]}],
        "relationships": [],
        "issues": [],
    }
    assert _run_tool(de, "write_file", {"file_path": de_file, "content": json.dumps(good_de, ensure_ascii=False)}).extra.get("_skip_tool") is not True
    Path(de_file).write_text(json.dumps(good_de, ensure_ascii=False), encoding="utf-8")
    assert _run_tool(de, "claim_task", {"task_id": "t1", "status": "completed", "summary": de_file}).extra.get("_skip_tool") is not True

    # 2. spec_reader: non-standard rule keys rejected; regenerated standard format passes
    sr = _mk_agent("spec_reader")
    sr_file = str(out_dir / "spec_reading_report.json")
    bad_sr = {"summary": "ok", "documents": ["policy.md"], "rules": [{"rule_id": "R1", "rule_desc": "限额1000"}], "ambiguities": []}
    ctx = _run_tool(sr, "write_file", {"file_path": sr_file, "content": json.dumps(bad_sr, ensure_ascii=False)})
    assert ctx.extra.get("_skip_tool") is True and "CONTRACT_VALIDATION_FAILED" in ctx.inputs["tool_result"]["error"]
    good_sr = {"summary": "研读完成", "documents": ["policy.md"], "rules": [{"name": "订单限额规则", "summary": "单笔限额1000元", "source_lines": ["L2"]}], "ambiguities": []}
    assert _run_tool(sr, "write_file", {"file_path": sr_file, "content": json.dumps(good_sr, ensure_ascii=False)}).extra.get("_skip_tool") is not True
    Path(sr_file).write_text(json.dumps(good_sr, ensure_ascii=False), encoding="utf-8")
    assert _run_tool(sr, "claim_task", {"task_id": "t2", "status": "completed", "summary": sr_file}).extra.get("_skip_tool") is not True

    # 3. model_architect (Stage 1): object_name/source_table rejected at write AND at complete AND on leader submit; canonical blueprint passes
    ma = _mk_agent("model_architect")
    bp_file = str(out_dir / "blueprint.json")
    bad_bp = {
        "model_name": "订单模型",
        "boundary_text": "订单范围",
        "objects": [{"object_name": "订单表", "source_table": "CUST_ORDERS", "description": "核心表"}],
        "operations": [],
        "rules": [{"rule_id": "R1", "description": "限额1000元"}],
        "metrics": [],
    }
    ctx = _run_tool(ma, "write_file", {"file_path": bp_file, "content": json.dumps(bad_bp, ensure_ascii=False)})
    assert ctx.extra.get("_skip_tool") is True and "object_name" in ctx.inputs["tool_result"]["error"]
    # Even if written via bash, task completion rejects it and forces regeneration!
    Path(bp_file).write_text(json.dumps(bad_bp, ensure_ascii=False), encoding="utf-8")
    ctx_ma_bad = _run_tool(ma, "claim_task", {"task_id": "t3", "status": "completed", "summary": bp_file})
    assert ctx_ma_bad.extra.get("_skip_tool") is True and "CONTRACT_VALIDATION_FAILED" in ctx_ma_bad.inputs["tool_result"]["error"]
    # Leader also blocked from submitting malformed blueprint_file
    leader = _mk_agent("team-leader")
    ctx_sub_bad = _run_tool(leader, "mcp_modeling-admin_modeling_submit_blueprint", {"blueprint_file": bp_file})
    assert ctx_sub_bad.extra.get("_skip_tool") is True and "CONTRACT_VALIDATION_FAILED" in ctx_sub_bad.inputs["tool_result"]["error"]
    # Regenerate valid blueprint
    good_bp = {
        "model_name": "订单模型",
        "boundary_text": "订单业务范围",
        "objects": [{"name": "订单表", "summary": "核心订单物理表", "data_source": "CUST_ORDERS"}],
        "operations": [{"name": "订单审批", "summary": "校验限额"}],
        "rules": [{"name": "单笔订单限额规则", "summary": "单笔订单限额1000元"}],
        "metrics": [{"name": "订单总额", "summary": "订单金额汇总"}],
    }
    assert _run_tool(ma, "write_file", {"file_path": bp_file, "content": json.dumps(good_bp, ensure_ascii=False)}).extra.get("_skip_tool") is not True
    Path(bp_file).write_text(json.dumps(good_bp, ensure_ascii=False), encoding="utf-8")
    assert _run_tool(ma, "claim_task", {"task_id": "t3", "status": "completed", "summary": bp_file}).extra.get("_skip_tool") is not True
    assert _run_tool(leader, "mcp_modeling-admin_modeling_submit_blueprint", {"blueprint_file": bp_file}).extra.get("_skip_tool") is not True

    # Submit + confirm blueprint -> enter Stage 2
    assert engine.submit_blueprint_proposal(sid, good_bp)["ok"] is True
    assert engine.confirm_and_freeze_blueprint(sid)["ok"] is True

    # Stage 2 model_architect blocked from completing when artifact_count == 0
    ctx_ma2 = _run_tool(ma, "claim_task", {"task_id": "t4", "status": "completed", "summary": "done"})
    assert ctx_ma2.extra.get("_skip_tool") is True and "artifact_count == 0" in ctx_ma2.inputs["tool_result"]["error"]

    # 4. compute_engineer: blocked if neither compute unit nor valid compute_report.json; passes with not_applicable report
    ce = _mk_agent("compute_engineer")
    assert _run_tool(ce, "claim_task", {"task_id": "t5", "status": "completed", "summary": "done"}).extra.get("_skip_tool") is True
    cr_file = str(out_dir / "compute_report.json")
    good_cr = {"status": "not_applicable", "summary": "无复杂定量公式", "reason": "仅简单阈值规则"}
    assert _run_tool(ce, "write_file", {"file_path": cr_file, "content": json.dumps(good_cr, ensure_ascii=False)}).extra.get("_skip_tool") is not True
    Path(cr_file).write_text(json.dumps(good_cr, ensure_ascii=False), encoding="utf-8")
    assert _run_tool(ce, "claim_task", {"task_id": "t5", "status": "completed", "summary": cr_file}).extra.get("_skip_tool") is not True

    # 5. review_auditor: blocked without verify_report; blocked if claiming pass when verify_report failed; passes when consistent
    ra = _mk_agent("review_auditor")
    assert _run_tool(ra, "claim_task", {"task_id": "t6", "status": "completed", "summary": "done"}).extra.get("_skip_tool") is True
    (ws / ".modeling-state" / "verify_report.json").write_text(json.dumps({"ok": False, "error_count": 2, "warning_count": 0}), encoding="utf-8")
    rr_file = str(out_dir / "review_report.json")
    fake_pass = {"verdict": "pass", "verify_ok": True, "error_count": 0, "warning_count": 0, "summary": "假装通过", "issues": []}
    ctx_fake = _run_tool(ra, "write_file", {"file_path": rr_file, "content": json.dumps(fake_pass, ensure_ascii=False)})
    assert ctx_fake.extra.get("_skip_tool") is True and "严禁" in ctx_fake.inputs["tool_result"]["error"]
    honest_fail = {"verdict": "fail", "verify_ok": False, "error_count": 2, "warning_count": 0, "summary": "发现2处错误", "issues": [{"severity": "error", "detail": "缺行号"}]}
    assert _run_tool(ra, "write_file", {"file_path": rr_file, "content": json.dumps(honest_fail, ensure_ascii=False)}).extra.get("_skip_tool") is not True
    Path(rr_file).write_text(json.dumps(honest_fail, ensure_ascii=False), encoding="utf-8")
    assert _run_tool(ra, "claim_task", {"task_id": "t6", "status": "completed", "summary": rr_file}).extra.get("_skip_tool") is not True

    # 6. model_consumer: malformed batch cases rejected; Stage 2 completion blocked without eval_answers.json; valid eval_answers passes
    mc = _mk_agent("model_consumer")
    assert _run_tool(mc, "mcp_modeling-consume_modeling_batch_answer_cases", {"cases": []}).extra.get("_skip_tool") is True
    assert _run_tool(mc, "claim_task", {"task_id": "t7", "status": "completed", "summary": "done"}).extra.get("_skip_tool") is True
    (ws / ".modeling-state" / "eval_answers.json").write_text(
        json.dumps({"answers": [{"id": "q1", "question": "单笔订单限额是多少？", "answer": "1000元"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert _run_tool(mc, "claim_task", {"task_id": "t7", "status": "completed", "summary": "已完成1题盲测"}).extra.get("_skip_tool") is not True

    # 7. result_verifier: grading without references rejected; completion blocked if ungraded > 0; valid grading passes
    rv = _mk_agent("result_verifier")
    ctx_noref = _run_tool(rv, "mcp_modeling-evidence_modeling_grade_answers", {"suite_name": "盲测"})
    assert ctx_noref.extra.get("_skip_tool") is True and "CONTRACT_VALIDATION_FAILED" in ctx_noref.inputs["tool_result"]["error"]
    ctx_withref = _run_tool(
        rv,
        "mcp_modeling-evidence_modeling_grade_answers",
        {"references": [{"id": "q1", "reference": "单笔订单限额1000元"}]},
    )
    assert ctx_withref.extra.get("_skip_tool") is not True
    (ws / ".modeling-state" / "eval_report.json").write_text(
        json.dumps({"total": 1, "ungraded": 1, "cases": [{"id": "q1", "verdict": "ungraded"}]}),
        encoding="utf-8",
    )
    assert _run_tool(rv, "claim_task", {"task_id": "t8", "status": "completed", "summary": "done"}).extra.get("_skip_tool") is True
    (ws / ".modeling-state" / "eval_report.json").write_text(
        json.dumps({"total": 1, "ungraded": 0, "cases": [{"id": "q1", "verdict": "pass", "score": 1.0}]}),
        encoding="utf-8",
    )
    assert _run_tool(rv, "claim_task", {"task_id": "t8", "status": "completed", "summary": "已独立评卷完成"}).extra.get("_skip_tool") is not True
