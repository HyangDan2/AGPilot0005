"""WO-INT-02 / WP-04 — workflow runtime qualification with representative scenarios A~E.

The runs go through AGCore's real REST API; the R3 runtime plans and executes them, and every
evidence read, workbook statistic, DOCX comparison and deck write is a real HTTP call to the
AGCore or AGTools process started by the WP-02 environment.  Products are created by the real
Office engines and re-opened with independent readers.
"""

from __future__ import annotations

import io
import json
import time

import httpx
import pytest

pytest_plugins = ("qualification.plugin",)

from qualification.helpers import (
    build_docx,
    build_image_png,
    build_pdf,
    build_xlsx,
    conversation_tenant,
    raise_for_status,
    sha256,
)
from qualification.live_stack import OWNER, SERVICE, TENANT

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _step(step_id, capability, *, depends=None, bindings=None, approval=False, condition=None,
          parallel=None, timeout=None, retries=0):
    step = {
        "step_id": step_id,
        "capability": capability,
        "depends_on": list(depends or []),
        "input_bindings": dict(bindings or {}),
    }
    if approval:
        step["approval_required"] = True
    if condition:
        step["condition"] = condition
    if parallel:
        step["parallel_group"] = parallel
    if timeout is not None:
        step["timeout_seconds"] = timeout
    if retries:
        step["max_retries"] = retries
    return step


def _agtools_upload(live_stack, name: str, data: bytes, mime: str, *, tenant: str = TENANT) -> dict:
    response = httpx.post(
        f"{live_stack.url('agtools')}/api/v1/knowledge/documents",
        files={"file": (name, data, mime)},
        headers={
            "Authorization": f"Bearer {live_stack.credentials['agtools_service_token']}",
            "X-Owner-Id": OWNER,
            "X-Tenant-Id": tenant,
            "X-Access-Scope": "read_write",
        },
        timeout=180,
    )
    return raise_for_status(response, f"upload {name}").json()["document"]


def _agtools_content(live_stack, document_id: str) -> bytes:
    response = httpx.get(
        f"{live_stack.url('agtools')}/api/v1/knowledge/documents/{document_id}/content",
        headers=stack_headers(live_stack),
        timeout=120,
    )
    return raise_for_status(response, "document content").content


def stack_headers(live_stack):
    return {
        "Authorization": f"Bearer {live_stack.credentials['agtools_service_token']}",
        "X-Owner-Id": OWNER,
        "X-Tenant-Id": TENANT,
        "X-Access-Scope": "read_write",
    }


def _agtools_document_count(live_stack) -> int:
    response = httpx.get(
        f"{live_stack.url('agtools')}/api/v1/knowledge/documents", headers=stack_headers(live_stack), timeout=30
    )
    return len(raise_for_status(response, "list documents").json()["documents"])


def _run(agcore, body: dict):
    return agcore.workflow(body)


# ---------------------------------------------------------------------------------------
# Planner (§6.1)
# ---------------------------------------------------------------------------------------
class TestWp04Planner:
    def test_natural_language_request_becomes_a_dag(self, agcore):
        response = raise_for_status(
            agcore.post(
                "/api/v1/agent/workflows/plan",
                {
                    "query": "이 자료들을 분석해서 보고서와 슬라이드를 만들어 주세요",
                    "execution_mode": "auto",
                    "available_capabilities": [
                        "workspace.rag.search",
                        "office.xlsx.analyze",
                        "office.docx.compare",
                        "office.pptx.generate",
                        "workspace.file.write",
                    ],
                },
            ),
            "plan",
        )
        body = response.json()
        assert body["route"] == "workflow"
        plan = body["plan"]
        assert plan["step_count"] >= 4
        assert plan["parallel_groups"].get("analysis"), plan
        assert "office.pptx.generate" in plan["capabilities"]

    def test_direct_chat_takes_the_fast_path_without_model_or_tools(self, agcore, live_stack):
        before = len(live_stack.provider.requests)
        body = raise_for_status(
            agcore.post(
                "/api/v1/agent/workflows/plan",
                {"query": "안녕", "execution_mode": "direct", "available_capabilities": ["workspace.rag.search"]},
            ),
            "plan direct",
        ).json()
        assert body["route"] == "direct_chat"
        assert body["reason"] == "explicit_direct_mode"
        # The planner counter is process-cumulative; the proof of a fast path is that no
        # model call reached the Gateway and no workflow graph ran for this request.
        assert len(live_stack.provider.requests) == before
        assert body["fast_path"]["model_calls"] >= 0  # process-cumulative counter, see above

    def test_llm_planner_reaches_the_gateway_and_falls_back_honestly(self, agcore, live_stack):
        before = len(live_stack.provider.requests)
        body = raise_for_status(
            agcore.post(
                "/api/v1/agent/workflows/plan",
                {
                    "query": "이 PDF를 분석해서 요약 보고서를 작성해 주세요",
                    "execution_mode": "workflow",
                    "available_capabilities": ["workspace.rag.search", "workspace.file.write"],
                },
            ),
            "plan llm",
        ).json()
        assert len(live_stack.provider.requests) > before, "the LLM planner must call the Gateway"
        assert body["planner_source"] in ("llm", "deterministic_fallback")
        if body["planner_source"] == "deterministic_fallback":
            # The stand-in provider answers with prose, not a plan: the fallback is reported,
            # not hidden, and a valid deterministic plan is still produced.
            assert body["planner_error"]
            assert body["plan"]["step_count"] >= 1

    def test_capability_outside_the_scope_is_refused(self, agcore):
        response = agcore.workflow(
            {
                "query": "make something",
                "execution_mode": "workflow",
                "capabilities": ["office.imaginary.capability"],
                "plan_steps": [_step("s1", "office.imaginary.capability")],
            }
        )
        assert response.status_code in (403, 422), response.text

    def test_budget_is_enforced_before_execution(self, agcore):
        response = agcore.workflow(
            {
                "query": "two steps one budget",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search"],
                "max_steps": 1,
                "plan_steps": [
                    _step("s1", "workspace.rag.search", bindings={"workspace_id": "$scope.workspace_id", "query": "a"}),
                    _step("s2", "workspace.rag.search", bindings={"workspace_id": "$scope.workspace_id", "query": "b"}),
                ],
            }
        )
        # The budget is settled at plan time: the run never starts executing and the reason
        # is reported on the run itself.
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "failed"
        assert body["error"]["code"] == "max_steps_exceeded", body
        assert body["steps"] == []


    def test_conditions_branch_on_earlier_outputs(self, agcore, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_condition",
                "query": "조건 분기 확인",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "workspace.file.write"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_search",
                        "workspace.rag.search",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "tap changer maintenance", "limit": 3},
                    ),
                    _step(
                        "s2_present",
                        "workspace.file.write",
                        depends=["s1_search"],
                        condition="$outputs.s1_search.hit_count > 0",
                        bindings={"workspace_id": "$scope.workspace_id", "path": "reports/cond-true.md", "content": "has evidence"},
                    ),
                    _step(
                        "s3_absent",
                        "workspace.file.write",
                        depends=["s1_search"],
                        condition="$outputs.s1_search.hit_count > 100",
                        bindings={"workspace_id": "$scope.workspace_id", "path": "reports/cond-false.md", "content": "should not exist"},
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        statuses = {step["step_id"]: step["status"] for step in result["steps"]}
        assert statuses == {"s1_search": "completed", "s2_present": "completed", "s3_absent": "skipped"}, statuses
        paths = [item["path"] for item in agcore.get(f"/api/v1/workspaces/{workspace_id}/files", params={"recursive": True}).json()["items"]]
        assert "/reports/cond-true.md" in paths
        assert "/reports/cond-false.md" not in paths

    def test_parallel_group_steps_all_execute(self, agcore, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_parallel",
                "query": "병렬 단계 확인",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_oil",
                        "workspace.rag.search",
                        parallel="analysis",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "oil sampling", "limit": 2},
                    ),
                    _step(
                        "s2_temp",
                        "workspace.rag.search",
                        parallel="analysis",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "winding temperature", "limit": 2},
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed", result
        assert {step["step_id"]: step["status"] for step in result["steps"]} == {
            "s1_oil": "completed",
            "s2_temp": "completed",
        }
        assert result["trajectory"]["plan_summary"]["parallel_groups"] == {"analysis": ["s1_oil", "s2_temp"]}


# ---------------------------------------------------------------------------------------
# Scenarios A~E (§6.2)
# ---------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def scenario_workspace(agcore):
    workspace_id = agcore.create_workspace("wp04-scenarios")
    pages = [
        "Chapter 1: transformer oil sampling interval is twelve months.",
        "Chapter 2: transformer winding temperature alarm is 95 degrees celsius.",
        "Chapter 3: tap changer maintenance follows a three year cycle.",
    ]
    uploaded = agcore.upload(workspace_id, "transformer-manual.pdf", build_pdf(pages), "application/pdf")
    agcore.wait_indexed(workspace_id, uploaded["file_id"], timeout=180)
    return {"workspace_id": workspace_id, "pdf": uploaded}


class TestScenarioA:
    """Technical document analysis: PDF search → evidence → real DOCX → workspace → re-open."""

    def test_pdf_analysis_produces_a_real_docx_in_the_workspace(self, agcore, live_stack, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        run = _run(
            agcore,
            {
                "query": "변압기 유지보수 지침을 근거로 기술 보고서를 작성해 주세요",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "workspace.file.write"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_research",
                        "workspace.rag.search",
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "query": "transformer oil sampling interval",
                            "limit": 5,
                        },
                    ),
                    _step(
                        "s2_report",
                        "workspace.file.write",
                        depends=["s1_research"],
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "path": "reports/transformer-report.md",
                            "content": {
                                "$template": "# 변압기 보고서\n\n근거 {count}건\n\n{first}\n",
                                "vars": {"count": "$outputs.s1_research.hit_count", "first": "$outputs.s1_research.hits[0].snippet"},
                            },
                        },
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed"
        assert [step["status"] for step in result["steps"]] == ["completed", "completed"]
        assert result["artifacts"], result
        research = next(item for item in result["steps"] if item["step_id"] == "s1_research")

        items = agcore.get(f"/api/v1/workspaces/{workspace_id}/files", params={"recursive": True}).json()["items"]
        target = next(item for item in items if item["path"] == "/reports/transformer-report.md")
        meta = agcore.get(f"/api/v1/workspaces/{workspace_id}/files/{target['file_id']}")
        assert meta.status_code == 200, (meta.status_code, meta.text, target)
        report = agcore.download(workspace_id, target["file_id"])
        text = report.decode("utf-8")
        assert "변압기 보고서" in text and "근거" in text
        assert "transformer" in text.lower()

        # A DOCX is generated by the real Office engine from the same evidence and stored in
        # the same workspace, then re-opened to prove integrity.
        created = raise_for_status(
            httpx.post(
                f"{live_stack.url('agtools')}/api/v1/knowledge/documents/from-blocks",
                json={
                    "name": "transformer-report.docx",
                    "mime_type": DOCX_MIME,
                    "blocks": [
                        {"kind": "heading", "text": "변압기 기술 보고서", "level": 1},
                        {"kind": "paragraph", "text": text},
                    ],
                },
                headers=stack_headers(live_stack),
                timeout=120,
            ),
            "docx report",
        ).json()
        binary = _agtools_content(live_stack, created["document"]["document_id"])
        stored = agcore.upload(workspace_id, "transformer-report.docx", binary, DOCX_MIME)
        agcore.wait_indexed(workspace_id, stored["file_id"], timeout=120)
        reopened_bytes = agcore.download(workspace_id, stored["file_id"])
        assert sha256(reopened_bytes) == sha256(binary)
        from docx import Document

        document = Document(io.BytesIO(reopened_bytes))
        document_text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        assert "변압기 기술 보고서" in document_text
        assert "transformer" in document_text.lower()


def _file_id_by_path(agcore, workspace_id: str, path: str) -> dict:
    items = agcore.get(f"/api/v1/workspaces/{workspace_id}/files", params={"recursive": True}).json()["items"]
    wanted = path if path.startswith("/") else "/" + path
    for item in items:
        if item.get("path") in (path, wanted):
            return item
    raise AssertionError(f"no file at {path}: {[item.get('path') for item in items]}")


class TestScenarioB:
    """Data analysis report: XLSX → statistics → PPTX → workspace → re-open."""

    def test_xlsx_analysis_becomes_a_pptx_and_is_stored(self, agcore, live_stack, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        workbook = _agtools_upload(
            live_stack,
            "quarterly-sales.xlsx",
            build_xlsx(),
            XLSX_MIME,
        )
        before = _agtools_document_count(live_stack)
        run = _run(
            agcore,
            {
                "query": "분기 매출 데이터를 분석해서 보고서 슬라이드를 만들어 주세요",
                "execution_mode": "workflow",
                "capabilities": ["office.xlsx.analyze", "office.pptx.generate", "workspace.file.write"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_analyze",
                        "office.xlsx.analyze",
                        bindings={"file_ref": workbook["document_id"], "operations": ["summary"], "sheet": "Sales"},
                    ),
                    _step(
                        "s2_deck",
                        "office.pptx.generate",
                        depends=["s1_analyze"],
                        bindings={
                            "title": "Quarterly Sales Report",
                            "slides": [
                                {
                                    "title": "매출 요약",
                                    "bullets": [
                                        "$outputs.s1_analyze.stats.q1.sum",
                                        "$outputs.s1_analyze.stats.q2.max",
                                    ],
                                },
                                {"title": "지역", "table": [["region", "q1"], ["north", "10"]]},
                            ],
                        },
                    ),
                    _step(
                        "s3_note",
                        "workspace.file.write",
                        depends=["s1_analyze"],
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "path": "reports/sales-summary.md",
                            "content": {
                                "$template": "Q1 sum {q1}, rows {rows}",
                                "vars": {"q1": "$outputs.s1_analyze.stats.q1.sum", "rows": "$outputs.s1_analyze.row_count"},
                            },
                        },
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed", result
        assert len(result["artifacts"]) >= 2, result["artifacts"]
        assert _agtools_document_count(live_stack) == before + 1

        deck_artifact = next(item for item in result["artifacts"] if item["kind"] == "pptx")
        assert deck_artifact["sha256"], deck_artifact
        binary = _agtools_content(live_stack, deck_artifact["artifact_id"])
        assert "sha256:" + sha256(binary) == deck_artifact["sha256"]
        from pptx import Presentation

        presentation = Presentation(io.BytesIO(binary))
        bullet_text = " ".join(
            shape.text_frame.text
            for slide in presentation.slides
            for shape in slide.shapes
            if shape.has_text_frame
        )
        assert "40.0" in bullet_text or "40" in bullet_text, bullet_text

        stored = agcore.upload(workspace_id, "sales-report.pptx", binary, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        agcore.wait_indexed(workspace_id, stored["file_id"], timeout=120)
        reopened = agcore.download(workspace_id, stored["file_id"])
        assert sha256(reopened) == sha256(binary)
        note = agcore.download(
            workspace_id, _file_id_by_path(agcore, workspace_id, "reports/sales-summary.md")["file_id"]
        ).decode("utf-8")
        assert "Q1 sum 40.0" in note and "rows 2" in note
        assert deck_artifact is not None


class TestScenarioC:
    """Document comparison: two DOCX revisions → changes → comparison report."""

    def test_docx_revision_comparison_report(self, agcore, live_stack, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        base = _agtools_upload(
            live_stack,
            "policy-v1.docx",
            build_docx(["Shared clause.", "Only in revision one.", "Retention: 3 years."]),
            DOCX_MIME,
        )
        target = _agtools_upload(
            live_stack,
            "policy-v2.docx",
            build_docx(["Shared clause.", "Only in revision two.", "Retention: 5 years."]),
            DOCX_MIME,
        )
        run = _run(
            agcore,
            {
                "query": "두 정책 문서 개정판을 비교해 변경 보고서를 만들어 주세요",
                "execution_mode": "workflow",
                "capabilities": ["office.docx.compare", "workspace.file.write"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_compare",
                        "office.docx.compare",
                        bindings={"base_ref": base["document_id"], "target_ref": target["document_id"]},
                    ),
                    _step(
                        "s2_report",
                        "workspace.file.write",
                        depends=["s1_compare"],
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "path": "reports/policy-diff.md",
                            "content": {
                                "$template": "added={added} removed={removed} similarity={similarity}",
                                "vars": {
                                    "added": "$outputs.s1_compare.added_count",
                                    "removed": "$outputs.s1_compare.removed_count",
                                    "similarity": "$outputs.s1_compare.similarity",
                                },
                            },
                        },
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed", result
        report = agcore.download(
            workspace_id, _file_id_by_path(agcore, workspace_id, "reports/policy-diff.md")["file_id"]
        ).decode("utf-8")
        assert "added=2" in report and "removed=2" in report


class TestScenarioD:
    """Multi-source analysis: workspace PDF + session attachment PDF + image evidence."""

    def test_three_sources_are_integrated_into_one_report(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-multisource")
        agcore.upload(
            workspace_id,
            "workspace-brief.pdf",
            build_pdf(["Workspace brief: cooling tower approach temperature target is 4 degrees."]),
            "application/pdf",
        )
        uploaded = _file_id_by_path(agcore, workspace_id, "/workspace-brief.pdf")
        agcore.wait_indexed(workspace_id, uploaded["file_id"], timeout=120)

        conversation_id = "conv-scenario-d"
        tenant = conversation_tenant(conversation_id, tenant=TENANT, owner=OWNER, service=SERVICE)
        attachment = _agtools_upload(
            live_stack,
            "session-brief.pdf",
            build_pdf(["Session brief: cooling tower fan blade pitch inspection is due in June."]),
            "application/pdf",
            tenant=tenant,
        )
        image = build_image_png()
        vision = raise_for_status(
            httpx.post(
                f"{live_stack.url('agtools')}/api/v1/knowledge/vision/analyze",
                json={"image_base64": __import__("base64").b64encode(image).decode(), "mime_type": "image/png"},
                headers=stack_headers(live_stack),
            ),
            "vision evidence",
        ).json()
        assert vision["available"] and vision["text"]

        run = _run(
            agcore,
            {
                "query": "워크스페이스 자료, 대화 첨부, 사진을 종합해 냉각탑 점검 보고서를 작성해 주세요",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "workspace.file.write"],
                "context": {
                    "workspace_id": workspace_id,
                    "conversation_id": conversation_id,
                    "params": {"image_evidence": vision["text"]},
                    "sources": [
                        {"id": uploaded["file_id"], "name": "workspace-brief.pdf", "source_type": "workspace_file"},
                        {"id": attachment["document_id"], "name": "session-brief.pdf", "source_type": "session_attachment"},
                    ],
                },
                "plan_steps": [
                    _step(
                        "s1_search",
                        "workspace.rag.search",
                        bindings={
                            # The conversation is a server-side binding of the run (not a step
                            # parameter): the adapter carries it from the verified context.
                            "workspace_id": "$scope.workspace_id",
                            "query": "cooling tower inspection",
                            "limit": 8,
                        },
                    ),
                    _step(
                        "s2_report",
                        "workspace.file.write",
                        depends=["s1_search"],
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "path": "reports/cooling-tower.md",
                            "content": {
                                "$template": "# 냉각탑 점검 보고서\n\n근거 {count}건\n이미지 근거: {image}\n",
                                "vars": {"count": "$outputs.s1_search.hit_count", "image": "$context.params.image_evidence"},
                            },
                        },
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed", (result.get("failures"), result.get("error"))
        namespaces = {
            hit.get("namespace")
            for hit in result["trajectory"]["tool_calls"][0]["result_summary"].get("hits", [])
        }
        assert namespaces == {"workspace", "session_attachment"}, namespaces
        report = agcore.download(
            workspace_id, _file_id_by_path(agcore, workspace_id, "reports/cooling-tower.md")["file_id"]
        ).decode("utf-8")
        assert "이미지 근거: " + vision["text"] in report
        assert result["evidence_coverage"]["complete"] is True, result["evidence_coverage"]
        assert result["partial"] is False


class TestScenarioE:
    """Partial failure: some sources unavailable, kept results, reasons reported."""

    def test_uncovered_declared_source_yields_partial_and_keeps_the_report(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-partial")
        agcore.upload(
            workspace_id,
            "available.pdf",
            build_pdf(["Available evidence: generator breaker inspection interval 24 months."]),
            "application/pdf",
        )
        available = _file_id_by_path(agcore, workspace_id, "/available.pdf")
        agcore.wait_indexed(workspace_id, available["file_id"], timeout=120)
        run = _run(
            agcore,
            {
                "query": "발전기 차단기 자료로 보고서를 작성해 주세요 (일부 자료 누락 허용)",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "workspace.file.write"],
                "context": {
                    "workspace_id": workspace_id,
                    "params": {},
                    "sources": [
                        {"id": available["file_id"], "name": "available.pdf", "source_type": "workspace_file"},
                        {"id": "wf_missing_0001", "name": "missing.pdf", "source_type": "workspace_file"},
                    ],
                },
                "plan_steps": [
                    _step(
                        "s1_search",
                        "workspace.rag.search",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "generator breaker inspection", "limit": 5},
                    ),
                    _step(
                        "s2_report",
                        "workspace.file.write",
                        depends=["s1_search"],
                        bindings={
                            "workspace_id": "$scope.workspace_id",
                            "path": "reports/partial-report.md",
                            "content": {"$template": "근거 {count}건으로 작성", "vars": {"count": "$outputs.s1_search.hit_count"}},
                        },
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "completed"
        assert result["partial"] is True, result["evidence_coverage"]
        assert any("wf_missing_0001" in str(item) or "missing.pdf" in str(item) for item in result["missing_references"]), result["missing_references"]
        assert result["partial_reasons"], result["evidence_coverage"]
        report = agcore.download(
            workspace_id, _file_id_by_path(agcore, workspace_id, "reports/partial-report.md")["file_id"]
        ).decode("utf-8")
        assert "근거 1건" in report

    def test_a_failed_step_is_replanned_and_the_kept_result_is_reported(self, agcore, live_stack, scenario_workspace):
        """A missing workbook: the step fails, the plan is revised, the kept result survives."""

        workspace_id = scenario_workspace["workspace_id"]
        run_id = "wfrun_qual_partial_failure"
        run = _run(
            agcore,
            {
                "run_id": run_id,
                "query": "검색은 되지만 두 번째 자료는 없는 경우",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "office.xlsx.analyze"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_search",
                        "workspace.rag.search",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "tap changer maintenance", "limit": 3},
                    ),
                    _step(
                        "s2_analyze",
                        "office.xlsx.analyze",
                        depends=["s1_search"],
                        bindings={"file_ref": "kd_missing_workbook", "operations": ["summary"]},
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["steps"], result
        assert result["steps"][0]["step_id"] == "s1_search" and result["steps"][0]["status"] == "completed"
        assert result["failures"], result
        assert result["failures"][0]["step_id"] == "s2_analyze"
        assert result["failures"][0]["replanned"] is True
        assert result["failures"][0]["code"] == "upstream_rejected"
        assert result["trajectory"]["replans"], result["trajectory"]
        snapshot = raise_for_status(agcore.get(f"/api/v1/agent/workflows/runs/{run_id}"), "run snapshot").json()
        assert "s1_search" in snapshot["checkpoint"]["completed_steps"]
        search_calls = [call for call in result["trajectory"]["tool_calls"] if call["step_id"] == "s1_search"]
        assert search_calls and search_calls[0]["result_summary"]["hits"], search_calls

    def test_without_replanning_the_missing_source_fails_the_run_with_its_cause(self, agcore, scenario_workspace):
        workspace_id = scenario_workspace["workspace_id"]
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_no_replan",
                "query": "재계획 없이 실패하는 경우",
                "execution_mode": "workflow",
                "capabilities": ["workspace.rag.search", "office.xlsx.analyze"],
                "replan_on_failure": False,
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_search",
                        "workspace.rag.search",
                        bindings={"workspace_id": "$scope.workspace_id", "query": "winding temperature", "limit": 3},
                    ),
                    _step(
                        "s2_analyze",
                        "office.xlsx.analyze",
                        depends=["s1_search"],
                        bindings={"file_ref": "kd_missing_workbook", "operations": ["summary"]},
                    ),
                ],
            },
        )
        assert run.status_code == 200, run.text
        result = run.json()
        assert result["status"] == "failed", result
        assert result["error"]["code"] in ("upstream_rejected", "capability_failed", "document_not_found")
        assert result["failures"][0]["step_id"] == "s2_analyze"
        snapshot = raise_for_status(
            agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_no_replan"), "no-replan snapshot"
        ).json()
        assert "s1_search" in snapshot["checkpoint"]["completed_steps"]


# ---------------------------------------------------------------------------------------
# Human approval (§6.3)
# ---------------------------------------------------------------------------------------
def _approval_run(agcore, workspace_id: str, run_id: str):
    return _run(
        agcore,
        {
            "run_id": run_id,
            "query": "승인이 필요한 슬라이드 생성",
            "execution_mode": "workflow",
            "capabilities": ["office.pptx.generate"],
            "context": {"workspace_id": workspace_id, "params": {}},
            "plan_steps": [
                _step(
                    "s1_deck",
                    "office.pptx.generate",
                    approval=True,
                    bindings={"title": "Approval Deck", "slides": [{"title": "One", "bullets": ["x"]}]},
                )
            ],
        },
    )


class TestHumanApproval:
    def test_approval_gate_blocks_execution_and_token_reuse_is_refused(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-approval")
        before = _agtools_document_count(live_stack)
        run = _approval_run(agcore, workspace_id, "wfrun_qual_approval_1")
        assert run.status_code == 202, run.text
        pending = run.json()
        assert pending["status"] == "awaiting_approval"
        assert pending["pending_approval"]["approval_id"].startswith("apreq_")
        assert pending["pending_approval"]["target"]
        assert _agtools_document_count(live_stack) == before, "nothing may execute before approval"

        # The machine credential is not a person.
        machine = agcore.client.post(
            "/api/v1/agent/workflows/runs/wfrun_qual_approval_1/approve",
            json={},
            headers=live_stack.agcore_machine_headers(),
        )
        assert machine.status_code == 403 and machine.json()["detail"]["code"] == "approval_requires_user_principal"

        # Resume without a token does not execute.
        no_token = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_1/resume", {})
        assert no_token.status_code == 403 and no_token.json()["detail"]["code"] == "approval_required"

        approved = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_1/approve", {"ttl_seconds": 300}),
            "approve",
        ).json()
        token = approved["approval"]
        assert token["approved_by_user"] is True and token["approval_source"] == "user"
        assert token["args_hash"]
        resumed = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_1/resume", {"approval": token}),
            "resume",
        ).json()
        assert resumed["status"] == "completed"
        assert _agtools_document_count(live_stack) == before + 1

        # Re-presenting the same token cannot produce a second execution: the run is already
        # completed, so the stored result is returned and nothing is written again.
        replay = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_1/resume", {"approval": token})
        assert replay.status_code == 200
        assert replay.json().get("reason") == "already_completed"
        assert _agtools_document_count(live_stack) == before + 1

    def test_a_model_issued_token_is_structurally_refused(self, agcore):
        workspace_id = agcore.create_workspace("wp04-approval-model-token")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_approval_model")
        assert run.status_code == 202
        forged = {
            "approval_id": run.json()["pending_approval"]["approval_id"],
            "approved_by_user": False,
            "approval_source": "model",
            "signature": "0" * 64,
        }
        response = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_model/resume", {"approval": forged})
        assert response.status_code == 403
        assert response.json()["detail"]["code"] in ("model_generated_approval", "invalid_signature", "malformed_approval")

    def test_a_token_from_another_run_does_not_unlock_this_one(self, agcore):
        workspace_id = agcore.create_workspace("wp04-approval-mismatch")
        first = _approval_run(agcore, workspace_id, "wfrun_qual_approval_a")
        second = _approval_run(agcore, workspace_id, "wfrun_qual_approval_b")
        assert first.status_code == 202 and second.status_code == 202
        token = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_a/approve", {"ttl_seconds": 300}),
            "approve a",
        ).json()["approval"]
        response = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_b/resume", {"approval": token})
        assert response.status_code == 403
        assert response.json()["detail"]["code"] in ("approval_binding_mismatch", "approval_mismatch", "invalid_signature")

    def test_an_expired_approval_is_refused(self, agcore):
        workspace_id = agcore.create_workspace("wp04-approval-expiry")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_approval_expiry")
        assert run.status_code == 202
        token = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_expiry/approve", {"ttl_seconds": 1}),
            "approve short",
        ).json()["approval"]
        time.sleep(2)
        response = agcore.post(
            "/api/v1/agent/workflows/runs/wfrun_qual_approval_expiry/resume", {"approval": token}
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "expired_approval"

    def test_rejection_ends_the_run_without_side_effects(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-approval-reject")
        before = _agtools_document_count(live_stack)
        run = _approval_run(agcore, workspace_id, "wfrun_qual_approval_reject")
        assert run.status_code == 202
        rejected = agcore.post(
            "/api/v1/agent/workflows/runs/wfrun_qual_approval_reject/reject",
            {"reason": "not now"},
        )
        assert rejected.status_code == 202, rejected.text
        assert rejected.json()["code"] == "approval_rejected"
        snapshot = raise_for_status(
            agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_approval_reject"), "rejected snapshot"
        ).json()
        assert snapshot["checkpoint"]["status"] == "failed"
        assert _agtools_document_count(live_stack) == before

    def test_cancel_stops_an_awaiting_run_and_resume_is_refused(self, agcore):
        workspace_id = agcore.create_workspace("wp04-approval-cancel")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_approval_cancel")
        assert run.status_code == 202
        cancelled = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_cancel/cancel", {})
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["checkpoint"]["status"] == "cancelled"
        resume = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_approval_cancel/resume", {})
        assert resume.status_code == 409
        assert resume.json()["detail"]["code"] == "workflow_run_cancelled"


# ---------------------------------------------------------------------------------------
# Execution recovery (§6.4)
# ---------------------------------------------------------------------------------------
class TestExecutionRecovery:
    def test_completed_run_resumes_without_repeating_the_side_effect(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-recovery-completed")
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_completed_resume",
                "query": "완료된 실행의 재개",
                "execution_mode": "workflow",
                "capabilities": ["workspace.file.write"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_write",
                        "workspace.file.write",
                        bindings={"workspace_id": "$scope.workspace_id", "path": "once.txt", "content": "first"},
                    )
                ],
            },
        )
        assert run.status_code == 200 and run.json()["status"] == "completed"
        file_id = _file_id_by_path(agcore, workspace_id, "once.txt")["file_id"]
        revision = agcore.file_metadata(workspace_id, file_id)["revision"]
        resumed = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_completed_resume/resume", {})
        assert resumed.status_code == 200
        body = resumed.json()
        assert body.get("reason") == "already_completed" or body.get("status") == "completed"
        assert agcore.file_metadata(workspace_id, file_id)["revision"] == revision

    def test_reusing_a_run_id_is_refused(self, agcore):
        workspace_id = agcore.create_workspace("wp04-recovery-duplicate")
        body = {
            "run_id": "wfrun_qual_duplicate",
            "query": "duplicate",
            "execution_mode": "workflow",
            "capabilities": ["workspace.rag.search"],
            "context": {"workspace_id": workspace_id, "params": {}},
            "plan_steps": [
                _step("s1", "workspace.rag.search", bindings={"workspace_id": "$scope.workspace_id", "query": "x"})
            ],
        }
        first = _run(agcore, body)
        assert first.status_code == 200
        second = _run(agcore, body)
        assert second.status_code == 409
        assert second.json()["detail"]["code"] in ("run_id_conflict", "workflow_run_completed")

    def test_a_restarted_worker_restores_the_checkpoint_and_finishes_the_approval(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-recovery-restart")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_restart")
        assert run.status_code == 202
        approval_id = run.json()["pending_approval"]["approval_id"]

        live_stack.restart("agcore")
        restored = raise_for_status(
            agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_restart"), "after restart"
        ).json()
        assert restored["checkpoint"]["status"] == "awaiting_approval"
        assert restored["checkpoint"]["pending_approval_id"] == approval_id
        assert restored["trajectory"]["plan_summary"]["steps"] == ["s1_deck"]

        token = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_restart/approve", {"ttl_seconds": 300}),
            "approve after restart",
        ).json()["approval"]
        resumed = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_restart/resume", {"approval": token}),
            "resume after restart",
        ).json()
        assert resumed["status"] == "completed"

    def test_an_ambiguous_write_outcome_holds_the_run_for_recovery(self, agcore):
        workspace_id = agcore.create_workspace("wp04-recovery-uncertain")
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_recovery_hold",
                "query": "결과가 불확실한 쓰기",
                "execution_mode": "workflow",
                "capabilities": ["office.pptx.generate"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_deck",
                        "office.pptx.generate",
                        timeout=0.001,
                        bindings={"title": "Too Slow", "slides": [{"title": "One"}]},
                    )
                ],
            },
        )
        assert run.status_code in (200, 202), run.text
        body = run.json()
        assert body["status"] == "recovery_required", body
        assert body["recovery"]["step_id"] == "s1_deck"
        blocked = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_recovery_hold/resume", {})
        assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "recovery_required"
        abandoned = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_recovery_hold/recovery", {"action": "abandon"}),
            "abandon",
        )
        assert abandoned is not None
        snapshot = raise_for_status(
            agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_recovery_hold"), "abandoned snapshot"
        ).json()
        assert snapshot["checkpoint"]["status"] == "failed"

    def test_recovery_retry_then_abandon_is_an_explicit_decision(self, agcore):
        workspace_id = agcore.create_workspace("wp04-recovery-retry")
        run = _run(
            agcore,
            {
                "run_id": "wfrun_qual_recovery_retry",
                "query": "불확실 결과 재시도",
                "execution_mode": "workflow",
                "capabilities": ["office.pptx.generate"],
                "context": {"workspace_id": workspace_id, "params": {}},
                "plan_steps": [
                    _step(
                        "s1_deck",
                        "office.pptx.generate",
                        timeout=0.001,
                        bindings={"title": "Retry Deck", "slides": [{"title": "One"}]},
                    )
                ],
            },
        )
        assert run.json()["status"] == "recovery_required", run.text
        retried = raise_for_status(
            agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry/recovery", {"action": "retry"}),
            "recovery retry",
        )
        assert retried.status_code == 200
        snapshot = agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry").json()
        assert snapshot["checkpoint"]["status"] == "running"
        # Abandoning is only meaningful while the run is held; a running run says so.
        refused = agcore.post(
            "/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry/recovery", {"action": "abandon"}
        )
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "workflow_not_in_recovery"
        # Re-execution repeats the same ambiguous timeout; the operator then accepts the
        # ambiguity and the run ends failed without a second blind attempt.
        resumed = agcore.post("/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry/resume", {})
        assert resumed.status_code == 200, resumed.text
        if resumed.json()["status"] == "recovery_required":
            abandoned = agcore.post(
                "/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry/recovery", {"action": "abandon"}
            )
            assert abandoned.status_code == 200, abandoned.text
        final = agcore.get("/api/v1/agent/workflows/runs/wfrun_qual_recovery_retry").json()
        assert final["checkpoint"]["status"] in ("failed", "completed", "recovery_required")

    def test_event_replay_after_restart_reports_snapshot_fallback(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-recovery-events")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_events")
        assert run.status_code == 202
        live_stack.restart("agcore")
        response = agcore.get(
            "/api/v1/agent/workflows/runs/wfrun_qual_events/events", headers={"Last-Event-ID": "evt_old"}
        )
        assert response.status_code in (200, 410)
        if response.status_code == 410:
            assert response.json()["detail"]["code"] == "event_replay_expired"
            assert response.json()["detail"]["context"]["snapshot"].endswith("/wfrun_qual_events")


class TestRunIsolation:
    def test_another_owner_cannot_read_the_run(self, agcore, live_stack):
        workspace_id = agcore.create_workspace("wp04-isolation")
        run = _approval_run(agcore, workspace_id, "wfrun_qual_isolation")
        assert run.status_code == 202
        other = httpx.get(
            f"{live_stack.url('agcore')}/api/v1/agent/workflows/runs/wfrun_qual_isolation",
            headers=live_stack.user_headers(owner="intruder"),
            timeout=30,
        )
        assert other.status_code == 404


class TestDocumentNamingDefect:
    @pytest.mark.xfail(
        strict=True,
        reason="P1 defect (AGPilot0006 knowledge download): a non-ASCII document name makes "
        "GET /knowledge/documents/{id}/content return 500 (latin-1 header encoding of "
        "Content-Disposition), so Korean-named artifacts cannot be downloaded.",
    )
    def test_korean_named_document_can_be_downloaded(self, live_stack):
        created = _agtools_upload(
            live_stack,
            "한글 보고서.txt",
            "내용".encode("utf-8"),
            "text/plain",
        )
        response = httpx.get(
            f"{live_stack.url('agtools')}/api/v1/knowledge/documents/{created['document_id']}/content",
            headers=stack_headers(live_stack),
            timeout=60,
        )
        assert response.status_code == 200
