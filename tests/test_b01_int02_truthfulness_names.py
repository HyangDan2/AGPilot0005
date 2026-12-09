"""WO-B01-INT02 / HF02-B1: a verified workspace save reported under the qualified tool name is
recognised (no false "unverified save" notice); unverified claims are still corrected."""
import json

import pytest

from app.runtime.truthfulness import check_save_claim
from app.schemas.gateway import GatewayMessage

CLAIM = "워크스페이스에 저장했습니다."


def _msg(name, payload):
    return GatewayMessage(role="tool", content=json.dumps(payload), tool_call_id="c1", name=name)


@pytest.mark.parametrize("name", [
    "workspace.create_document", "builtin.workspace_create_document", "workspace_create_document",
])
def test_verified_document_save_is_recognised_under_any_name_form(name):
    assert check_save_claim(CLAIM, [_msg(name, {"status": "ok", "result": {"saved": True}})]) is None


@pytest.mark.parametrize("name", ["workspace.create_file", "workspace.patch_file", "workspace.move_file"])
def test_verified_file_write_is_recognised(name):
    assert check_save_claim(CLAIM, [_msg(name, {"status": "ok", "result": {"file_id": "wf_1"}})]) is None


def test_unverified_claims_are_still_flagged():
    assert check_save_claim(CLAIM, [_msg("workspace.create_document", {"status": "ok", "result": {"saved": False}})])
    assert check_save_claim(CLAIM, [_msg("workspace.create_file", {"error": "denied"})])
    assert check_save_claim(CLAIM, [_msg("workspace.read_file", {"status": "ok", "result": {"file_id": "wf_1"}})])
    assert check_save_claim(CLAIM, [])
