"""WO-R3.2: downloading a file with a non-ASCII name (a Korean file name) used to be a 500.

Found by the portable qualification (tests/portable): Starlette encodes headers as latin-1, so a raw
``filename="한글 메모.md"`` made every such download fail. The header is now RFC 6266/5987.
"""
from __future__ import annotations

from urllib.parse import unquote

from tests.test_r2_workspace_api import _create, _upload, api  # noqa: F401  (fixture)


def test_non_ascii_file_name_downloads_byte_exact(api):  # noqa: F811
    client, _ = api
    workspace = _create(client)
    body = "분기 메모\n\n처리량 1,250건/분"
    uploaded = _upload(client, workspace["workspace_id"], name="한글 메모 초안.txt", content=body)
    file_id = uploaded.get("file_id") or uploaded["file"]["file_id"]
    response = client.get(f"/api/v1/workspaces/{workspace['workspace_id']}/files/{file_id}/content")
    assert response.status_code == 200
    assert response.content == body.encode("utf-8")
    disposition = response.headers["content-disposition"]
    disposition.encode("latin-1")  # a valid header value
    assert disposition.startswith('attachment; filename="')
    encoded = disposition.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded) == "한글 메모 초안.txt"
