"""Character coverage must follow the returned, revision-bound ranges."""

import json

from app.runtime.document_coverage import DocumentCoverage


def page(start, end, *, revision=1, total=90):
    return json.dumps({"file_id": "doc", "revision": revision,
                       "range": {"unit": "chars", "start": start, "end": end},
                       "total": {"chars": total}, "text": "x" * (end - start)})


def test_jump_to_end_and_overlapping_ranges_do_not_cover_the_middle():
    coverage = DocumentCoverage()
    for start, end in [(0, 20), (10, 30), (60, 90)]:
        coverage.record("workspace.read_file", page(start, end))
    entry, = coverage.report()
    assert entry["covered_chars"] == 60
    assert entry["unread_ranges"] == [(30, 60)]
    assert entry["ratio"] == 2 / 3
    assert DocumentCoverage.model_validate_json(coverage.model_dump_json()).report() == coverage.report()


def test_a_new_revision_never_inherits_older_ranges():
    coverage = DocumentCoverage()
    coverage.record("workspace_read_file", page(0, 90))
    coverage.record("workspace_read_file", page(0, 10, revision=2))
    entry, = coverage.report()
    assert entry["revision"] == "2"
    assert entry["unread_ranges"] == [(10, 90)]


def test_search_and_page_view_do_not_claim_a_full_document():
    coverage = DocumentCoverage()
    coverage.record("workspace.search_text", json.dumps({"matches": [{
        "file_id": "doc", "revision": 1, "total_chars": 90,
        "hits": [{"text": "hi", "returned_char_range": [24, 26]}],
    }]}))
    coverage.record("workspace.view_page", json.dumps({"file_id": "image", "revision": 1,
                                                       "source": {"page": 1}, "text": "description"}))
    first, second = coverage.report()
    assert first["covered_chars"] == 2
    assert second["ratio"] is None
    assert second["unread_ranges"] is None


def test_search_excerpts_do_not_downgrade_an_unscoped_partial_raw_read():
    coverage = DocumentCoverage()
    coverage.record("workspace.read_file", page(0, 15))
    coverage.record("workspace.search_text", json.dumps({"matches": [{
        "file_id": "doc", "revision": 1, "total_chars": 90,
        "hits": [{"text": "match", "returned_char_range": [55, 60]}],
    }]}))
    assert list(coverage.unverified_full_reads()) == ["doc"]
    assert coverage.report()[0]["unread_ranges"] == [(15, 55), (60, 90)]


def test_terminal_coverage_reason_is_derived_from_the_current_ranges():
    from app.runtime.state import AgentState

    state = AgentState(run_id="partial-read")
    state.runtime_partial_reasons["tool_timeout"] = "A source segment could not be summarized in full."
    state.document_coverage.record("workspace.read_file", page(0, 15))
    state.document_coverage.record("workspace.search_text", json.dumps({"matches": [{
        "file_id": "doc", "revision": 1, "total_chars": 90,
        "hits": [{"text": "match", "returned_char_range": [55, 60]}],
    }]}))
    state.record_document_completeness()
    assert state.partial_reason_report()["incomplete_read"] == "doc"
    assert state.document_coverage.report()[0]["unread_ranges"] == [(15, 55), (60, 90)]

    state.document_coverage.record("workspace.read_file", page(15, 90))
    state.record_document_completeness()
    assert "incomplete_read" not in state.partial_reason_report()
    assert "tool_timeout" in state.partial_reason_report()
