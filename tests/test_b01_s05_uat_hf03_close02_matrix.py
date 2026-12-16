"""CLOSE-02 U02-e: every document method x failure answers with a canonical error (no raw exception/body)."""
from __future__ import annotations

import asyncio

import httpx
import pytest

METHODS = [("get_outline", ("att-1",)), ("read_section", ("att-1", "s1")), ("search", ("att-1", "q")),
           ("read_chunk", ("att-1", "c1")), ("list_chunks", ("att-1",)), ("get_figure_info", ("att-1", "f1"))]
CASES = {404: ("not_found", "file_not_found"), 409: "index_not_ready", 429: "rate_limited", 500: "transient_backend",
         503: "transient_backend", "timeout": "transient_backend", "connect": "transient_backend",
         "disabled": "service_unavailable", "token": "service_unavailable"}


@pytest.mark.parametrize("method,args", METHODS)
@pytest.mark.parametrize("case,code", list(CASES.items()))
def test_u02e_document_method_failures_are_canonical(monkeypatch, method, args, case, code):
    from app.adapters import document as mod

    adapter = mod.AGToolsHttpAdapter(base_url="http://agtools.test", token="x" * 40)
    if case == "disabled":
        monkeypatch.setattr(mod.AGToolsHttpAdapter, "_document_target", lambda self, d, s: (_ for _ in ()).throw(RuntimeError("agtools_disabled")))
    elif case == "token":
        monkeypatch.setattr(mod.AGToolsHttpAdapter, "_document_target", lambda self, d, s: (_ for _ in ()).throw(RuntimeError("agtools_token_missing_or_invalid")))
    else:
        monkeypatch.setattr(mod.AGToolsHttpAdapter, "_document_target", lambda self, d, s: (f"http://agtools.test/{s}", {}))

        def handler(request):
            if case == "timeout":
                raise httpx.ReadTimeout("t", request=request)
            if case == "connect":
                raise httpx.ConnectError("c", request=request)
            return httpx.Response(case, text="Traceback: /secret/path internal detail")

        real = httpx.AsyncClient

        def client(*a, **kw):
            kw.pop("transport", None)
            return real(*a, transport=httpx.MockTransport(handler), **kw)

        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
    out = asyncio.run(getattr(adapter, method)(*args))
    assert out["error"] is True and out["code"] in (code if isinstance(code, tuple) else (code,)), out
    assert "/secret/path" not in str(out) and "Traceback" not in str(out)
