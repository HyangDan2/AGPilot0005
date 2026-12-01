"""WO-INT-03 FIX-04 (found by the browser E2E): run errors never carry raw exception text."""

import httpx

from app.runtime.public_errors import public_error


def _status_error(status, body):
    request = httpx.Request("POST", "http://127.0.0.1:61856/internal/agcore-test/chat/completions")
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError(f"Client error '{status}' for url '{request.url}'", request=request, response=response)


def test_gateway_code_and_korean_detail_pass_through_without_the_internal_url():
    error = public_error(_status_error(422, {"code": "model_incompatible", "detail": "요청 기능을 지원하는 모델을 확인하세요."}))
    assert error == {"code": "gateway_model_incompatible", "message": "요청 기능을 지원하는 모델을 확인하세요."}


def test_untyped_gateway_failure_is_generic():
    error = public_error(_status_error(502, {"detail": "upstream at http://10.0.0.5:9000 failed"}))
    assert error["code"] == "gateway_http_502" and "http://" not in error["message"]


def test_connection_and_unknown_errors_hide_details():
    assert public_error(httpx.ConnectError("refused 127.0.0.1:8080"))["code"] == "gateway_unreachable"
    unknown = public_error(RuntimeError("secret path /var/lib/hd2lab-agcore/x"))
    assert unknown["code"] == "internal_error" and "/var/lib" not in unknown["message"]


def test_unread_stream_body_degrades_to_the_status_not_a_crash():
    request = httpx.Request("POST", "http://127.0.0.1:1/internal/x/chat/completions")
    response = httpx.Response(422, stream=httpx.ByteStream(b'{"code":"model_incompatible"}'), request=request)
    error = public_error(httpx.HTTPStatusError("x", request=request, response=response))
    assert error["code"] in ("gateway_http_422", "gateway_model_incompatible")
