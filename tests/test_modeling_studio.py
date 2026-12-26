"""Unit & contract tests for domain-agnostic Modeling Studio and modeling_team AgentGroup."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jiuwenswarm.extensions.modeling_studio.backend import engine
from jiuwenswarm.extensions.modeling_studio.backend.rail import ModelingFlowGuardRail
from jiuwenswarm.extensions.modeling_studio.extension import ModelingStudioApplicationPlugin


@pytest.fixture()
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "jiuwenswarm_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(data_dir))
    return data_dir


def test_stage0_requires_real_uploaded_files(isolated_data_dir: Path) -> None:
    """Never falls back to bundled presets when no files have been uploaded."""
    res = engine.ingest_session_sources("sess-empty")
    assert res["ok"] is False
    assert res["error"] == "NO_UPLOADED_FILES"

    st = engine.get_session_state("sess-empty")
    assert st["active"] is False
    assert st["stage"] == "idle"


def test_full_domain_agnostic_stage0_to_stage5_and_rail_guard(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """Verify arbitrary domain files go through Stage 0 -> 1 -> HITL -> 2 -> 3 (Verify + Rail + Heal) -> 5 -> Publish."""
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

    # Stage 0: Ingest, chunk, profile & read-only snapshot
    ing = engine.ingest_session_sources(
        sid,
        file_paths=[str(spec_doc), str(doctors_csv), str(appts_csv)],
        task_goal="门诊排班领域建模",
    )
    assert ing["ok"] is True
    assert ing["stage"] == "stage1_map_reduce"
    assert ing["schema_profile_summary"]["table_count"] == 2
    assert len(ing["schema_profile_summary"]["value_joins"]) >= 1
    assert len(ing["chunks"]) >= 1

    # Read chunk with 1-based line numbers
    chunk_id = ing["chunks"][0]["chunk_id"]
    chunk = engine.read_chunk(sid, chunk_id)
    assert chunk["ok"] is True
    assert "L1:" in chunk["content"]

    # Read-only snapshot allows SELECT and blocks writes
    q_ok = engine.query_readonly_snapshot(sid, "SELECT COUNT(*) AS c FROM appointments")
    assert q_ok["ok"] is True and q_ok["rows"][0]["c"] == 3
    q_bad = engine.query_readonly_snapshot(sid, "DELETE FROM appointments")
    assert q_bad["ok"] is False

    # Stage 1: Writes are blocked before blueprint confirmation
    blocked_s1 = engine.write_modeling_artifact(sid, "ontology/object/医生.md", "# test")
    assert blocked_s1["blocked"] is True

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
    assert bp["stage"] == "stage1_awaiting_blueprint"
    assert "workswarm-card" in bp["card_markdown"]

    # Stage 1 -> 2: Confirm & freeze global symbol table
    conf = engine.confirm_and_freeze_blueprint(sid, boundary_text="纳入全部门诊医生与预约记录")
    assert conf["ok"] is True
    assert conf["stage"] == "stage2_generate"
    assert set(conf["frozen_symbols"]["object"]) == {"医生", "预约单"}

    # Stage 2: Write one valid object and one rule with a deliberate broken anchor to trigger Stage 3 self-heal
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

    # Stage 3 Verify: detects errors and locks write whitelist to []
    ver1 = engine.run_stage_verify(sid)
    assert ver1["ok"] is False
    assert ver1["failing_files"] == ["ontology/rule/号源上限规则.md"]

    # ModelingFlowGuardRail physically intercepts write calls during read-only stage3_verify
    rail = ModelingFlowGuardRail(session_id=sid)
    ctx = SimpleNamespace(
        inputs=SimpleNamespace(
            tool_name="modeling_write_artifact",
            tool_args={"rel_path": "ontology/object/医生.md", "content": "hack"},
            tool_result=None,
        ),
        extra={},
        session=None,
        agent=None,
    )
    asyncio.run(rail.before_tool_call(ctx))
    assert ctx.extra.get("_skip_tool") is True
    assert ctx.inputs.tool_result["blocked"] is True

    # Stage 3 Bounded Self-Heal: ONLY failing file is writable; healthy file stays locked
    heal = engine.enter_self_heal(sid)
    assert heal["ok"] is True
    assert heal["heal_round"] == 1
    assert heal["allowed_write_paths"] == ["ontology/rule/号源上限规则.md"]

    blocked_healthy = engine.write_modeling_artifact(sid, "ontology/object/医生.md", "# unauthorized edit")
    assert blocked_healthy["blocked"] is True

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

    # Diff commit recorded for real self-heal edit
    st_after_heal = engine.get_session_state(sid)
    assert len((st_after_heal.get("diff_review") or {}).get("commits") or []) == 1

    # Re-verify passes cleanly
    ver2 = engine.run_stage_verify(sid)
    assert ver2["ok"] is True
    assert ver2["error_count"] == 0

    # Stage 5 Tacit Experience Validation: blocks case leaks, commits approved generic card with 0 TBox edits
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
    assert pub["stage"] == "published"
    assert Path(pub["published"]["release_dir"]).is_dir()


def test_modeling_team_agent_group_and_gateway_contract() -> None:
    """Verify modeling_team loads all 8 agents cleanly (including isolated model_consumer) and Gateway RPC contract."""
    from openjiuwen.agent_teams.experts import load_agent_group_package

    repo_root = Path(__file__).resolve().parents[3]
    team_dir = (
        repo_root
        / "jiuwenswarm"
        / "resources"
        / "agent"
        / "workspace"
        / "plugins"
        / "agent_groups"
        / "modeling_team"
    )
    templates = load_agent_group_package(team_dir)
    assert set(templates.keys()) == {
        "leader",
        "data_explorer",
        "spec_reader",
        "model_architect",
        "review_auditor",
        "compute_engineer",
        "model_consumer",
        "result_verifier",
    }
    assert len(templates["leader"].tools) == 23
    assert len(templates["spec_reader"].tools) == 6
    assert len(templates["model_architect"].tools) >= 8
    assert len(templates["compute_engineer"].tools) >= 7
    assert len(templates["model_consumer"].tools) == 8
    assert len(templates["model_consumer"].rails) == 1
    assert len(templates["leader"].rails) == 1
    assert len(templates["leader"].skills) == 1

    # Independent read-only auditors & model_consumer never receive write or raw-doc tools
    def _tool_id(spec: Any) -> str:
        card = getattr(spec, "card", None)
        if card is not None and getattr(card, "name", None):
            return str(card.name)
        for attr in ("class_name", "cls_name", "name"):
            val = getattr(spec, attr, None)
            if val:
                return str(val)
        return str(spec)

    auditor_tool_ids = {_tool_id(t) for t in templates["review_auditor"].tools}
    verifier_tool_ids = {_tool_id(t) for t in templates["result_verifier"].tools}
    consumer_tool_ids = {_tool_id(t) for t in templates["model_consumer"].tools}
    for forbidden in (
        "WriteModelingArtifactTool",
        "BatchGenerateModelingArtifactsTool",
        "BatchHealModelingArtifactsTool",
        "ExtractAboxInstancesTool",
        "GenerateComputeUnitTool",
        "ApplySurgicalDiffTool",
        "modeling_write_artifact",
        "modeling_batch_generate_artifacts",
        "modeling_batch_heal_artifacts",
        "modeling_extract_abox_instances",
        "modeling_generate_compute_unit",
        "modeling_apply_surgical_diff",
    ):
        assert forbidden not in auditor_tool_ids
        assert forbidden not in verifier_tool_ids
        assert forbidden not in consumer_tool_ids

    # Consumer must NEVER have raw-chunk read or grading tools
    for raw_or_grade in (
        "ReadModelingChunkTool",
        "GradeEvalAnswersTool",
        "modeling_read_chunk",
        "modeling_grade_answers",
    ):
        assert raw_or_grade not in consumer_tool_ids

    spec_tool_ids = {_tool_id(t) for t in templates["spec_reader"].tools}
    arch_tool_ids = {_tool_id(t) for t in templates["model_architect"].tools}
    assert any("RouteModelingCorpusTool" in x or "modeling_route_corpus" in x for x in spec_tool_ids)
    assert any("MapExtractModelingChunksTool" in x or "modeling_map_extract_chunks" in x for x in spec_tool_ids)
    assert any("BatchGenerateModelingArtifactsTool" in x or "modeling_batch_generate_artifacts" in x for x in arch_tool_ids)
    assert any("BatchHealModelingArtifactsTool" in x or "modeling_batch_heal_artifacts" in x for x in arch_tool_ids)

    # Verify Gateway RPC contract has no preset catalog or fake LLM-less analyze/confirm endpoints
    registered: set[str] = set()

    class _DummyChannel:
        def register_method(self, name: str, handler: Any, **kwargs: Any) -> None:
            del handler, kwargs
            registered.add(name)

    plugin = ModelingStudioApplicationPlugin()
    plugin.bind_web_channel(_DummyChannel(), services=None)  # type: ignore[arg-type]
    assert registered == {
        "modeling.studio.state.get",
        "modeling.studio.blueprint.draft",
        "modeling.studio.experience.commit",
        "modeling.studio.publish",
        "modeling.studio.source.read",
        "modeling.studio.eval.ask",
        "modeling.studio.eval.run",
        "modeling.studio.flywheel.run",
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
    assert len(routed["recommended_experts"]) >= 4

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

    # Batch generate is blocked BEFORE confirmation
    blocked_gen = engine.run_stage2_batch_generate(sid, max_workers=4)
    assert blocked_gen["blocked"] is True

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

    # Batch heal is blocked before enter_self_heal
    blocked_heal = engine.run_stage3_batch_heal(sid, max_workers=4)
    assert blocked_heal["blocked"] is True

    # Enter self-heal -> batch heal fixes failing file & records unified diff
    heal_enter = engine.enter_self_heal(sid)
    assert heal_enter["ok"] is True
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


def test_rail_blocks_batch_tools_outside_allowed_stages(isolated_data_dir: Path, tmp_path: Path) -> None:
    """ModelingFlowGuardRail strictly blocks batch generate outside stage2 and batch heal outside stage3_heal."""
    del isolated_data_dir
    doc = tmp_path / "doc.md"
    doc.write_text("# 规程\n条目一。\n", encoding="utf-8")
    sid = "sess-rail-batch"
    engine.ingest_session_sources(sid, file_paths=[str(doc)])

    rail = ModelingFlowGuardRail(session_id=sid)
    for tool_name in ("modeling_batch_generate_artifacts", "modeling_batch_heal_artifacts"):
        ctx = SimpleNamespace(
            inputs=SimpleNamespace(tool_name=tool_name, tool_args={}, tool_result=None),
            extra={},
            session=None,
            agent=None,
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is True
        assert ctx.inputs.tool_result["blocked"] is True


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


def test_consumer_isolation_rail_blocks_raw_file_and_shell_tools(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    """ConsumerIsolationRail allows ONLY read-only model consumption tools and blocks raw/write/shell tools."""
    del isolated_data_dir
    from jiuwenswarm.extensions.modeling_studio.backend.rail import ConsumerIsolationRail

    doc = tmp_path / "manual.md"
    doc.write_text("# 手册\n条款。\n", encoding="utf-8")
    sid = "sess-consumer-rail"
    engine.ingest_session_sources(sid, file_paths=[str(doc)])

    rail = ConsumerIsolationRail(session_id=sid)

    for allowed_tool in (
        "modeling_query_abox",
        "modeling_get_instances",
        "modeling_search_ontology",
        "modeling_query_snapshot",
        "modeling_run_compute_unit",
        "modeling_batch_answer_cases",
        "send_message",
    ):
        ctx = SimpleNamespace(
            inputs=SimpleNamespace(tool_name=allowed_tool, tool_args={}, tool_result=None),
            extra={},
            session=None,
            agent=None,
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is not True

    for blocked_tool in (
        "read_file",
        "write_file",
        "bash",
        "free_search",
        "modeling_read_chunk",
        "modeling_write_artifact",
        "modeling_grade_answers",
        "modeling_apply_surgical_diff",
        "modeling_run_evolution_flywheel",
    ):
        ctx = SimpleNamespace(
            inputs=SimpleNamespace(tool_name=blocked_tool, tool_args={}, tool_result=None),
            extra={},
            session=None,
            agent=None,
        )
        asyncio.run(rail.before_tool_call(ctx))
        assert ctx.extra.get("_skip_tool") is True
        assert ctx.inputs.tool_result["blocked"] is True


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

    # Blocked before blueprint confirmation
    blocked = engine.run_stage2_extract_abox(sid, llm=_FakePhase2ALLM())  # type: ignore[arg-type]
    assert blocked["blocked"] is True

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



