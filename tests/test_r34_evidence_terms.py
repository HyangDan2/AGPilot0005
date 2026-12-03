"""WO-R34: evidence gate term matching and the embedding query template."""

from app.workspace.textutil import evidence_coverage, evidence_terms


def test_latin_inflections_match_like_korean_particles():
    terms = evidence_terms("quarterly inverter inspection")
    assert terms == ["quarter", "inverter", "inspect"]
    text = "Solar inverter efficiency degrades. The crew inspects string voltages every quarter."
    assert evidence_coverage(text, terms) == 1.0
    # short words keep their form (no over-stripping into noise)
    assert evidence_terms("gas cost") == ["gas", "cost"]
    assert evidence_coverage("unrelated text", evidence_terms("quarterly inspection")) == 0.0


def test_query_template_applies_to_queries_only(monkeypatch):
    from app.workspace.config import WorkspaceSettings
    from app.workspace.embedding import GatewayEmbeddingProvider

    sent = []
    settings = WorkspaceSettings.for_testing(__import__("pathlib").Path("/tmp"))
    settings.embedding_query_template = "Instruct: retrieve\nQuery: {query}"
    provider = GatewayEmbeddingProvider.__new__(GatewayEmbeddingProvider)
    provider.query_template = "Instruct: retrieve\nQuery: {query}"
    monkeypatch.setattr(provider, "embed_documents", lambda texts: sent.append(list(texts)) or [[0.0] * 4 for _ in texts],
                        raising=False)
    provider.embed_query("배포 지연")
    provider.embed_documents(["문서 본문"])
    assert sent == [["Instruct: retrieve\nQuery: 배포 지연"], ["문서 본문"]]
