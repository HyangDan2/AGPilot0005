"""Turn an exception into an error a user may see (WO-INT-03 FIX-04).

A run that failed used to surface ``str(exc)``: for a Gateway 4xx that was httpx's English text
with the internal URL (e.g. ``Client error '422 ...' for url 'http://127.0.0.1:.../internal/...'``).
The Gateway already answers with a typed ``code`` and a Korean ``detail``; those are passed on,
everything else becomes a generic message. The original exception is logged, never returned.
"""

from __future__ import annotations

import logging
import re
from typing import Dict

import httpx

logger = logging.getLogger(__name__)
_CODE = re.compile(r"^[a-z0-9_]{1,64}$")


def public_error(exc: BaseException) -> Dict[str, str]:
    from app.gateway.client import GatewayRouteNotConfigured

    if isinstance(exc, GatewayRouteNotConfigured):
        return {"code": "gateway_route_not_configured",
                "message": "모델 게이트웨이 Route가 설정되지 않았습니다. 관리자에게 문의해 주세요."}
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        code, detail = "", ""
        try:
            body = exc.response.json()  # httpx.ResponseNotRead if a stream body was never read
            if isinstance(body, dict):
                code = str(body.get("code") or "")
                raw = body.get("detail") if isinstance(body.get("detail"), str) else body.get("error")
                detail = raw if isinstance(raw, str) else ""
        except Exception:  # unreadable or non-JSON body: fall back to the status
            pass
        code = code if _CODE.match(code or "") else f"http_{status}"
        message = detail.strip()[:300] if detail and "http://" not in detail and "https://" not in detail else ""
        logger.warning("gateway request failed: %s %s", status, code)
        return {"code": f"gateway_{code}",
                "message": message or f"모델 게이트웨이가 요청을 처리하지 못했습니다 ({status})."}
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return {"code": "gateway_unreachable", "message": "모델 게이트웨이에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요."}
    if isinstance(exc, httpx.TimeoutException):
        return {"code": "gateway_timeout", "message": "모델 응답 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요."}
    provider = re.match(r"Model Provider Error \((\d{3})\)", str(exc))
    if provider:  # the direct-connection (console) contract: status only, no URL or body
        return {"code": f"provider_http_{provider.group(1)}", "message": f"Model Provider Error ({provider.group(1)})"}
    logger.exception("agent run failed", exc_info=exc)
    return {"code": "internal_error", "message": "에이전트 실행 중 내부 오류가 발생했습니다."}
