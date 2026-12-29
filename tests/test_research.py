import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from autofreeagent.approvals import ApprovalLedger, ApprovalRequired
from autofreeagent.data_policy import ProviderPolicy
from autofreeagent.research import (
    CompositeResearchSearch,
    FileCorpusAdapter,
    HttpJsonSearchAdapter,
    ResearchSearchError,
    ResearchService,
    SkillHistoryAdapter,
)
from autofreeagent.skills import SkillLibrary


@pytest.mark.asyncio
async def test_composite_search_uses_multiple_local_sources_and_preserves_citations(tmp_path):
    corpus = tmp_path / "source-a"
    corpus.mkdir()
    (corpus / "guide.md").write_text(
        "Local source: bounded research result.", encoding="utf-8"
    )
    approvals = ApprovalLedger(":memory:")
    library = SkillLibrary(":memory:", approvals)
    library.create(
        "saved_notes",
        "Reusable research note about bounded research.",
        sources=(("https://docs.example.test/guide", "Reference guide", "reviewed"),),
    )
    search = CompositeResearchSearch(
        [
            FileCorpusAdapter("docs", corpus),
            SkillHistoryAdapter(library),
        ]
    )

    batch = await search.search("bounded research", limit=4)

    assert {hit.source_id for hit in batch.hits} == {"docs", "skill-history"}
    assert batch.hits[0].locator.startswith("local://docs/")
    assert batch.hits[1].locator == "skill://saved_notes/v1"
    assert not batch.failures
    library.close()
    approvals.close()


@pytest.mark.asyncio
async def test_research_cycle_persists_dedup_and_refreshes_to_a_reversible_skill_version(tmp_path):
    database = str(tmp_path / "research.sqlite3")
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "terms.txt").write_text(
        "Provider policy requires no training by default.", encoding="utf-8"
    )
    approvals = ApprovalLedger(database)
    library = SkillLibrary(database, approvals)
    search = CompositeResearchSearch([FileCorpusAdapter("policy-files", corpus)])
    service = ResearchService(search, library)

    first = await service.research("provider policy", skill_name="provider_review")
    cached = await service.research(" provider   policy ", skill_name="provider_review")
    refreshed = await service.research(
        "provider policy", skill_name="provider_review", refresh=True
    )

    assert first.skill_version == 1
    assert cached.reused and cached.skill_version == 1 and cached.batch is None
    assert refreshed.skill_version == 2 and not refreshed.reused
    assert library.source_history("provider_review", 2)[0]["url"].startswith(
        "local://policy-files/"
    )
    assert library.undo("provider_review", 2).content == library.get(
        "provider_review", 1
    ).content
    assert library.reuse_summary() == {"research_runs": 2, "unique_queries": 1}
    library.close()
    approvals.close()


@pytest.mark.asyncio
async def test_search_reports_failed_sources_and_rejects_empty_results(tmp_path):
    class BrokenSource:
        source_id = "broken"

        async def search(
            self, _query, *, limit, requester="local-admin", approval_ids=None
        ):
            raise OSError("private local path")

    batch = await CompositeResearchSearch([BrokenSource()]).search("anything")
    assert batch.hits == ()
    assert batch.failures[0].source_id == "broken"
    assert batch.failures[0].error_type == "OSError"

    approvals = ApprovalLedger(":memory:")
    library = SkillLibrary(":memory:", approvals)
    service = ResearchService(
        CompositeResearchSearch([BrokenSource()]),
        library,
    )
    with pytest.raises(ResearchSearchError, match="Sources failed: broken"):
        await service.research("anything", skill_name="empty")
    library.close()
    approvals.close()


@pytest.mark.asyncio
async def test_reviewed_http_search_requires_public_query_and_one_use_approval():
    class Response:
        def __init__(self, content, status_code=200):
            self.content = content
            self.status_code = status_code

        async def aiter_bytes(self):
            yield self.content

    class Client:
        def __init__(self, response=None):
            self.calls = []
            self.response = response or Response(
                json.dumps(
                    {
                        "results": [
                            {
                                "title": "Weather",
                                "url": "https://docs.example.test/weather",
                                "snippet": "Public forecast reference",
                            }
                        ]
                    }
                ).encode()
            )

        @asynccontextmanager
        async def stream(self, method, url, *, json, follow_redirects):
            self.calls.append((method, url, json, follow_redirects))
            yield self.response

    reviewed = datetime.now(UTC).isoformat()
    policy = ProviderPolicy(
        provider_id="search-source",
        domain="search.example.test",
        training_policy="no_training",
        verified=True,
        terms_url="https://search.example.test/terms",
        privacy_url="https://search.example.test/privacy",
        pricing_status="verified_free",
        pricing_verified=True,
        policy_reviewer="local-admin",
        terms_reviewed_at=reviewed,
        privacy_reviewed_at=reviewed,
        policy_evidence="no_training_and_retention",
    )
    approvals = ApprovalLedger(":memory:")
    client = Client()
    adapter = HttpJsonSearchAdapter(
        "search-source",
        "https://search.example.test/query",
        policy,
        approvals,
        client,
    )
    query = "public weather forecast"

    with pytest.raises(ApprovalRequired) as required:
        await adapter.search(query, limit=2, requester="42")
    assert query not in approvals.pending(requester="42")[0].summary
    approvals.decide(required.value.request_id, approved=True, requester="42")
    hits = await adapter.search(
        query,
        limit=2,
        requester="42",
        approval_ids={"search-source": required.value.request_id},
    )
    assert hits[0].locator == "https://docs.example.test/weather"
    assert client.calls == [
        (
            "POST",
            "https://search.example.test/query",
            {"query": query, "limit": 2},
            False,
        )
    ]

    for private_query in (
        "my email is person@example.test",
        "api_key=sk-123456789012345678901234",
    ):
        with pytest.raises(PermissionError, match="public-classified"):
            await adapter.search(private_query, limit=2, requester="42")
    assert len(client.calls) == 1

    malformed = HttpJsonSearchAdapter(
        "search-source",
        "https://search.example.test/query",
        policy,
        approvals,
        Client(Response(b'{"results":[{"title":null}]}')),
    )
    bad_query = "public river levels"
    with pytest.raises(ApprovalRequired) as required:
        await malformed.search(bad_query, limit=2, requester="42")
    approvals.decide(required.value.request_id, approved=True, requester="42")
    with pytest.raises(ResearchSearchError, match="invalid shape"):
        await malformed.search(
            bad_query,
            limit=2,
            requester="42",
            approval_ids={"search-source": required.value.request_id},
        )

    oversized = HttpJsonSearchAdapter(
        "search-source",
        "https://search.example.test/query",
        policy,
        approvals,
        Client(Response(b"x" * (512 * 1024 + 1))),
    )
    large_query = "public mountain conditions"
    with pytest.raises(ApprovalRequired) as required:
        await oversized.search(large_query, limit=2, requester="42")
    approvals.decide(required.value.request_id, approved=True, requester="42")
    with pytest.raises(ResearchSearchError, match="exceeds 512 KiB"):
        await oversized.search(
            large_query,
            limit=2,
            requester="42",
            approval_ids={"search-source": required.value.request_id},
        )
    with pytest.raises(ValueError, match="verified free"):
        HttpJsonSearchAdapter(
            "search-source",
            "https://search.example.test/query",
            replace(policy, pricing_status="unknown"),
            approvals,
            client,
        )
    approvals.close()
