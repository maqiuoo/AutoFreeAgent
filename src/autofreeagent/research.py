"""Composable, offline search adapters and a citation-preserving research cycle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TYPE_CHECKING
from urllib.parse import SplitResult, quote, urlsplit

import httpx

from autofreeagent.approvals import ApprovalLedger
from autofreeagent.classification import classify_text
from autofreeagent.data_policy import Classification, ProviderPolicy

if TYPE_CHECKING:
    from autofreeagent.skills import SkillVersion


@dataclass(frozen=True)
class ResearchHit:
    source_id: str
    locator: str
    title: str
    snippet: str


@dataclass(frozen=True)
class SearchFailure:
    source_id: str
    error_type: str


@dataclass(frozen=True)
class SearchBatch:
    hits: tuple[ResearchHit, ...]
    failures: tuple[SearchFailure, ...]


@dataclass(frozen=True)
class ResearchRun:
    skill_name: str
    skill_version: int
    query_hash: str
    batch: SearchBatch | None
    reused: bool


class ResearchSearchError(RuntimeError):
    """The configured research sources did not return usable evidence."""


class SearchAdapter(Protocol):
    source_id: str

    async def search(
        self,
        query: str,
        *,
        limit: int,
        requester: str,
        approval_ids: dict[str, str],
    ) -> Sequence[ResearchHit]:
        ...


class SkillLibraryPort(Protocol):
    def list_skills(self) -> list[SkillVersion]: ...

    def find_research(
        self, query: str, *, skill_name: str | None = None
    ) -> SkillVersion | None: ...

    def record_research(
        self,
        name: str,
        query: str,
        summary: str,
        *,
        sources: tuple[tuple[str, str, str], ...],
        refresh: bool = False,
    ) -> SkillVersion: ...


class JsonSearchClient(Protocol):
    def stream(
        self,
        method: str,
        url: str,
        *,
        json: object,
        follow_redirects: bool,
    ) -> AbstractAsyncContextManager[JsonSearchResponse]: ...


class JsonSearchResponse(Protocol):
    status_code: int

    def aiter_bytes(self) -> AsyncIterator[bytes]: ...


class FileCorpusAdapter(SearchAdapter):
    """Searches a bounded local text corpus without following out-of-root links."""

    _EXTENSIONS = frozenset({".md", ".rst", ".txt", ".json", ".yaml", ".yml"})

    def __init__(
        self,
        source_id: str,
        root: str | Path,
        *,
        max_file_bytes: int = 256 * 1024,
        max_files: int = 2000,
        max_scan_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", source_id):
            raise ValueError("Research source ID contains invalid characters")
        if max_file_bytes <= 0 or max_files <= 0 or max_scan_bytes <= 0:
            raise ValueError("Research corpus limits must be positive")
        self.source_id = source_id
        self.root = Path(root).resolve()
        self.max_file_bytes = max_file_bytes
        self.max_files = max_files
        self.max_scan_bytes = max_scan_bytes

    async def search(
        self,
        query: str,
        *,
        limit: int,
        requester: str = "local-admin",
        approval_ids: dict[str, str] | None = None,
    ) -> Sequence[ResearchHit]:
        return await asyncio.to_thread(self._search_sync, query, limit)

    def _search_sync(self, query: str, limit: int) -> list[ResearchHit]:
        if limit <= 0:
            raise ValueError("Search result limit must be positive")
        if not self.root.is_dir():
            raise FileNotFoundError("Configured local research corpus is unavailable")
        terms = _query_terms(query)
        if not terms:
            raise ValueError("Research query must contain searchable text")
        hits: list[ResearchHit] = []
        visited = 0
        scanned_bytes = 0
        for path in self.root.rglob("*"):
            if path.is_symlink() or not path.is_file() or path.suffix.casefold() not in self._EXTENSIONS:
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(self.root):
                continue
            visited += 1
            if visited > self.max_files:
                break
            file_size = resolved.stat().st_size
            if (
                file_size > self.max_file_bytes
                or scanned_bytes + file_size > self.max_scan_bytes
            ):
                continue
            scanned_bytes += file_size
            text = resolved.read_text(encoding="utf-8", errors="replace")
            matching_lines = [
                line.strip()
                for line in text.splitlines()
                if all(term in line.casefold() for term in terms)
            ]
            if not matching_lines:
                continue
            relative = resolved.relative_to(self.root).as_posix()
            locator = f"local://{self.source_id}/{quote(relative, safe='/._-')}"
            snippet = " ".join(matching_lines[:3])[:1200]
            hits.append(
                ResearchHit(
                    self.source_id,
                    locator,
                    path.stem[:200] or path.name[:200],
                    snippet,
                )
            )
            if len(hits) >= limit:
                break
        return hits


class SkillHistoryAdapter(SearchAdapter):
    """Searches saved skills and cites their exact immutable version."""

    def __init__(
        self, library: SkillLibraryPort, *, source_id: str = "skill-history"
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", source_id):
            raise ValueError("Research source ID contains invalid characters")
        self.library = library
        self.source_id = source_id

    async def search(
        self,
        query: str,
        *,
        limit: int,
        requester: str = "local-admin",
        approval_ids: dict[str, str] | None = None,
    ) -> Sequence[ResearchHit]:
        if limit <= 0:
            raise ValueError("Search result limit must be positive")
        terms = _query_terms(query)
        hits: list[ResearchHit] = []
        for version in self.library.list_skills():
            if all(term in version.content.casefold() for term in terms):
                snippet = " ".join(version.content.split())[:1200]
                hits.append(
                    ResearchHit(
                        self.source_id,
                        f"skill://{version.name}/v{version.version}",
                        version.name,
                        snippet,
                    )
                )
                if len(hits) >= limit:
                    break
        return hits


class HttpJsonSearchAdapter(SearchAdapter):
    """Optional reviewed, free HTTPS search endpoint; not enabled by default."""

    def __init__(
        self,
        source_id: str,
        endpoint: str,
        policy: ProviderPolicy,
        approvals: ApprovalLedger,
        client: JsonSearchClient,
        *,
        timeout_seconds: int = 15,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", source_id):
            raise ValueError("Research source ID contains invalid characters")
        if source_id != policy.provider_id:
            raise ValueError("Search source ID must match its reviewed provider ID")
        if timeout_seconds <= 0:
            raise ValueError("Search timeout must be positive")
        _validate_search_endpoint(endpoint, policy)
        if not policy.eligible:
            raise ValueError("Search source requires a current reviewed no-training policy")
        if policy.pricing_status != "verified_free" or not policy.pricing_verified:
            raise ValueError("Search source must be explicitly verified free")
        self.source_id = source_id
        self.endpoint = endpoint
        self.policy = policy
        self.approvals = approvals
        self.client = client
        self.timeout_seconds = timeout_seconds

    async def search(
        self,
        query: str,
        *,
        limit: int,
        requester: str = "local-admin",
        approval_ids: dict[str, str] | None = None,
    ) -> Sequence[ResearchHit]:
        if not query.strip() or limit <= 0 or limit > 50:
            raise ValueError("Search query and result limit must be valid")
        if not self.policy.eligible:
            raise PermissionError("Search provider policy review is missing or expired")
        if self.policy.pricing_status != "verified_free" or not self.policy.pricing_verified:
            raise PermissionError("External search requires verified-free pricing")
        if classify_text(query) is not Classification.L0_PUBLIC:
            raise PermissionError("External search only accepts public-classified queries")
        query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()
        resource_id = hashlib.sha256(
            f"{self.endpoint}\0{query_hash}\0{limit}".encode("utf-8")
        ).hexdigest()
        self.approvals.require(
            "external_send",
            resource_id,
            (
                f"Send one public-classified search query to reviewed free provider "
                f"{self.policy.domain}; query hash {query_hash[:16]}"
            ),
            (approval_ids or {}).get(self.source_id),
            requester=requester,
        )
        try:
            async with asyncio.timeout(self.timeout_seconds):
                async with self.client.stream(
                    "POST",
                    self.endpoint,
                    json={"query": query, "limit": limit},
                    follow_redirects=False,
                ) as response:
                    if response.status_code != 200:
                        raise ResearchSearchError(
                            "Reviewed search provider returned an error status"
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 512 * 1024:
                            raise ResearchSearchError(
                                "Reviewed search provider response exceeds 512 KiB"
                            )
        except TimeoutError:
            raise ResearchSearchError("Reviewed search provider timed out") from None
        except ResearchSearchError:
            raise
        except (httpx.HTTPError, OSError):
            raise ResearchSearchError("Reviewed search provider request failed") from None
        try:
            document = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ResearchSearchError("Reviewed search provider returned invalid JSON") from None
        if not isinstance(document, dict) or not isinstance(document.get("results"), list):
            raise ResearchSearchError("Reviewed search response must contain a results array")
        hits = []
        for item in document["results"][:limit]:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("url"), str)
                or not isinstance(item.get("title"), str)
                or not isinstance(item.get("snippet"), str)
            ):
                raise ResearchSearchError("Reviewed search result has an invalid shape")
            hit = ResearchHit(
                self.source_id,
                item.get("url", ""),
                item.get("title", ""),
                item.get("snippet", ""),
            )
            _validate_hit(self.source_id, hit)
            hits.append(hit)
        return hits


class CompositeResearchSearch:
    """Runs independent adapters concurrently and reports each source failure."""

    def __init__(self, adapters: Sequence[SearchAdapter]) -> None:
        source_ids = [adapter.source_id for adapter in adapters]
        if not adapters or len(set(source_ids)) != len(source_ids):
            raise ValueError("Research adapters must have unique source IDs")
        self._adapters = tuple(adapters)

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        requester: str = "local-admin",
        approval_ids: dict[str, str] | None = None,
    ) -> SearchBatch:
        if not query.strip() or limit <= 0:
            raise ValueError("Research query and result limit must be valid")
        results = await asyncio.gather(
            *(
                adapter.search(
                    query,
                    limit=limit,
                    requester=requester,
                    approval_ids=approval_ids or {},
                )
                for adapter in self._adapters
            ),
            return_exceptions=True,
        )
        source_hits: list[list[ResearchHit]] = []
        failures: list[SearchFailure] = []
        for adapter, result in zip(self._adapters, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                failures.append(SearchFailure(adapter.source_id, type(result).__name__))
                continue
            adapter_hits: list[ResearchHit] = []
            for hit in result[:limit]:
                _validate_hit(adapter.source_id, hit)
                adapter_hits.append(hit)
            source_hits.append(adapter_hits)
        hits: list[ResearchHit] = []
        seen: set[str] = set()
        for index in range(limit):
            for adapter_hits in source_hits:
                if index >= len(adapter_hits):
                    continue
                hit = adapter_hits[index]
                if hit.locator not in seen:
                    seen.add(hit.locator)
                    hits.append(hit)
                    if len(hits) >= limit:
                        break
            if len(hits) >= limit:
                break
        return SearchBatch(tuple(hits), tuple(failures))


class ResearchService:
    """Searches, records citations, and reuses a saved result unless refreshed."""

    def __init__(
        self, search: CompositeResearchSearch, library: SkillLibraryPort
    ) -> None:
        self._search = search
        self._library = library

    async def research(
        self,
        query: str,
        *,
        skill_name: str,
        refresh: bool = False,
        limit: int = 10,
        requester: str = "local-admin",
        approval_ids: dict[str, str] | None = None,
    ) -> ResearchRun:
        from autofreeagent.skills import query_digest

        query_hash = query_digest(query)
        if not refresh:
            existing = self._library.find_research(query, skill_name=skill_name)
            if existing is not None:
                return ResearchRun(
                    existing.name,
                    existing.version,
                    query_hash,
                    None,
                    True,
                )
        batch = await self._search.search(
            query,
            limit=limit,
            requester=requester,
            approval_ids=approval_ids,
        )
        if not batch.hits:
            failed = ", ".join(item.source_id for item in batch.failures)
            detail = f" Sources failed: {failed}." if failed else ""
            raise ResearchSearchError(f"No sources returned matching evidence.{detail}")
        report = "\n".join(
            f"- {hit.title}: {hit.snippet} [{hit.locator}]"
            for hit in batch.hits
        )
        sources = tuple(
            (
                hit.locator,
                hit.title,
                "local_user_supplied" if hit.locator.startswith("local://") else "unverified_reference",
            )
            for hit in batch.hits
        )
        version = self._library.record_research(
            skill_name,
            query,
            report,
            sources=sources,
            refresh=refresh,
        )
        return ResearchRun(
            version.name,
            version.version,
            query_hash,
            batch,
            False,
        )


def _query_terms(query: str) -> tuple[str, ...]:
    return tuple(
        term
        for term in re.findall(r"[\w'-]+", query.casefold())
        if len(term) > 1
    )


def _validate_hit(source_id: str, hit: ResearchHit) -> None:
    if hit.source_id != source_id or not hit.title.strip() or len(hit.title) > 200:
        raise ValueError("Search adapter returned invalid source metadata")
    if not hit.snippet.strip() or len(hit.snippet) > 1200:
        raise ValueError("Search adapter returned an invalid snippet")
    parts = urlsplit(hit.locator)
    if parts.scheme in {"http", "https"}:
        if (
            not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or not _has_valid_https_port(parts)
        ):
            raise ValueError("External citations must use a valid host without credentials")
        return
    if parts.scheme == "local":
        if not parts.netloc or not parts.path or ".." in parts.path.split("/"):
            raise ValueError("Local citations must be relative to a named corpus")
        return
    if parts.scheme == "skill":
        if not parts.netloc or not re.fullmatch(r"/v[1-9][0-9]*", parts.path):
            raise ValueError("Skill citations must identify an exact version")
        return
    raise ValueError("Search result citation scheme is not supported")


def _validate_search_endpoint(endpoint: str, policy: ProviderPolicy) -> None:
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or not _has_valid_https_port(parts)
        or parts.hostname.casefold() != policy.domain.casefold()
        and not parts.hostname.casefold().endswith("." + policy.domain.casefold())
    ):
        raise ValueError(
            "Search endpoint must be HTTPS on the reviewed provider domain without credentials or query"
        )


def _has_valid_https_port(parts: SplitResult) -> bool:
    try:
        return parts.port in {None, 443}
    except ValueError:
        return False
