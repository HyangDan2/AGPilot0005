"""WO-R33 WP-03: Hermes-style skill learning (verify -> extract -> dedupe -> propose -> approve -> reuse)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.library.learning import LEARN_INTENT, LearningError, SkillLearning
from app.library.project import ProductMemory, ProjectCustomizations
from app.library.scoped import ScopedSkillCatalog
from app.workflow.skills import SkillsEngine

from tests.test_r2_workspace_am01_folder import env  # noqa: F401 (fixture)

RUN = {
    "run_id": "run_1", "status": "completed",
    "request": "회의록 docx를 표 형식 실행 항목과 함께 reports/회의록.docx로 만들어 줘",
    "answer": "회의록을 만들었습니다.",
    "traces": [
        {"tool_name": "workspace_list_files", "status": "completed", "arguments": {"path": "/"}},
        {"tool_name": "workspace_create_document", "status": "completed",
         "arguments": {"path": "reports/회의록.docx", "content": "내부 회의 내용 password=hunter2hunter2"}},
    ],
}


class FakeGateway:
    def __init__(self, content):
        self.content = content
        self.calls = []

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self.content)


@pytest.fixture()
def setup(env, tmp_path):  # noqa: F811
    project = ProjectCustomizations(lambda: env["manager"], product_memory=ProductMemory(str(tmp_path / "p.json")))
    outline = json.dumps({"name": "Meeting Minutes Docx", "description": "회의록 DOCX를 실행 항목 표와 함께 만든다.",
                          "when_to_use": "회의록 작성 요청", "steps": ["파일 목록을 확인한다.", "workspace_create_document로 DOCX를 만든다."],
                          "checks": ["실행 항목 표가 있는지 확인한다."]}, ensure_ascii=False)
    gateway = FakeGateway(outline)
    learning = SkillLearning(project, state_path=str(tmp_path / "learning.json"), gateway_factory=lambda scope: gateway)
    ws = env["manager"].create_workspace(env["scope"], "proj").workspace_id
    return SimpleNamespace(project=project, learning=learning, gateway=gateway, ws=ws, scope=env["scope"], env=env)


def test_learn_end_to_end_and_reuse_only_in_that_workspace(setup):
    s = setup
    base = SkillsEngine()
    catalog = ScopedSkillCatalog(s.project)
    existing = [{"name": item.name, "description": item.description} for item in base.discover_skills()]
    proposal = asyncio.run(s.learning.propose(workspace_id=s.ws, scope=s.scope, run=RUN, existing_skills=existing))
    assert proposal["name"] == "meeting-minutes-docx" and proposal["extractor"] == "model"
    assert proposal["validation"]["errors"] == [] and proposal["diff"].startswith("--- /dev/null")
    # argument values never reach the model or the skill
    sent = s.gateway.calls[0]["messages"][0].content
    assert "hunter2" not in sent and "내부 회의 내용" not in sent and "hunter2" not in proposal["text"]
    assert s.gateway.calls[0]["reasoning_effort"] == "off" and s.gateway.calls[0]["task_instructions"]
    # nothing written before approval
    assert s.project.items(s.ws, s.scope, "skills") == []
    refreshed = {}

    def refresh(workspace_id, scope):
        engine = catalog.engine_for(base, workspace_id, scope)
        refreshed["skills"] = list(engine.project_skills)
        return refreshed

    record = s.learning.approve(proposal["proposal_id"], s.scope, refresh=refresh)
    assert record["status"] == "approved" and refreshed["skills"] == ["meeting-minutes-docx"]
    loaded = catalog.engine_for(base, s.ws, s.scope).load_skill("meeting-minutes-docx")
    assert loaded.manifest.scope == "workspace" and "workspace_create_document" in loaded.manifest.required_capabilities
    other = s.env["manager"].create_workspace(s.scope, "other").workspace_id
    assert catalog.engine_for(base, other, s.scope) is base
    with pytest.raises(LearningError):
        s.learning.approve(proposal["proposal_id"], s.scope)  # not twice


def test_completion_suggestion_is_offered_once_and_failures_are_not_learned(setup):
    s = setup
    owner = s.scope.owner_id
    first = s.learning.suggestion(workspace_id=s.ws, owner=owner, request=RUN["request"], status="completed", traces=RUN["traces"])
    assert first["eligible"]
    s.learning.mark_seen(s.ws, owner, first["fingerprint"])
    again = s.learning.suggestion(workspace_id=s.ws, owner=owner, request=RUN["request"], status="completed", traces=RUN["traces"])
    assert not again["eligible"] and again["reason"] == "already_offered"
    failed = dict(RUN, status="failed")
    with pytest.raises(LearningError) as exc:
        asyncio.run(s.learning.propose(workspace_id=s.ws, scope=s.scope, run=failed, existing_skills=[]))
    assert exc.value.code == "nothing_verified_to_learn"
    assert not s.learning.suggestion(workspace_id=s.ws, owner=owner, request="x", status="failed", traces=[])["eligible"]


def test_name_collisions_never_overwrite_and_similar_skills_are_listed(setup):
    s = setup
    existing = [{"name": "meeting-minutes-docx", "description": "회의록 DOCX를 실행 항목 표와 함께 만든다."}]
    proposal = asyncio.run(s.learning.propose(workspace_id=s.ws, scope=s.scope, run=RUN, existing_skills=existing))
    assert proposal["name"] == "meeting-minutes-docx-2" and proposal["renamed_from"] == "meeting-minutes-docx"
    assert proposal["similar"] and proposal["similar"][0]["name"] == "meeting-minutes-docx"
    s.project.write(s.ws, s.scope, f".agcore/skills/{proposal['name']}/SKILL.md", proposal["text"])
    with pytest.raises(LearningError) as exc:
        s.learning.approve(proposal["proposal_id"], s.scope)
    assert exc.value.code == "already_exists"


def test_model_failure_falls_back_to_a_deterministic_outline(setup):
    s = setup
    s.gateway.content = "not json"
    proposal = asyncio.run(s.learning.propose(workspace_id=s.ws, scope=s.scope, run=RUN, hint="meeting minutes",
                                              existing_skills=[]))
    assert proposal["extractor"] == "deterministic" and proposal["validation"]["errors"] == []
    assert "workspace_create_document" in proposal["text"]


def test_natural_language_learn_intent():
    assert LEARN_INTENT.search("이 작업을 스킬로 저장해 줘")
    assert LEARN_INTENT.search("please learn this")
    assert not LEARN_INTENT.search("회의록 만들어 줘")
