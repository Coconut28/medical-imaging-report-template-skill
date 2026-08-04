#!/usr/bin/env python3
"""Execute a search plan across literature APIs and build an auditable candidate pool."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from _common import load_data, write_json


BACKENDS = ("pubmed", "europe_pmc", "crossref", "openalex")
DEFAULT_BACKENDS = ("pubmed", "europe_pmc", "crossref")
USER_AGENT = "medical-imaging-report-template-skill/0.5 (research-only evidence discovery)"
WEB_BACKENDS = {"official_web"}
CAP_EXEMPT_BACKENDS = {
    "backward_citation", "forward_citation", "user_seed", "institutional_library",
}
TEMPLATE_METHOD_BUCKETS = {"structured_template_evidence", "ai_template_methods"}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def unique_text(values: Iterable[Any]) -> List[str]:
    result: List[str] = []
    seen = set()
    for value in values:
        cleaned = " ".join(str(value or "").split())
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def clean_doi(value: Any) -> str:
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    doi = re.sub(r"^doi:\s*", "", doi)
    return doi.rstrip(" .")


def normalized_title(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def year_from(value: Any) -> Optional[int]:
    match = re.search(r"\b(19|20)\d{2}\b", str(value or ""))
    return int(match.group(0)) if match else None


def date_parts(value: Any) -> str:
    try:
        parts = value.get("date-parts", [[]])[0]
        return "-".join(str(part).zfill(2) if index else str(part) for index, part in enumerate(parts))
    except (AttributeError, IndexError, TypeError):
        return ""


def candidate(
    *,
    title: Any,
    authors: Iterable[Any] = (),
    published_date: Any = "",
    container_title: Any = "",
    url: Any = "",
    doi: Any = "",
    pmid: Any = "",
    pmcid: Any = "",
    abstract: Any = "",
    publication_type: Any = "",
    cited_by_count: Any = None,
    open_access: Any = None,
    backend_id: Any = "",
) -> Dict[str, Any]:
    title_text = " ".join(str(title or "").split())
    date_text = str(published_date or "")
    try:
        cited = int(cited_by_count) if cited_by_count not in (None, "") else None
    except (TypeError, ValueError):
        cited = None
    return {
        "title": title_text,
        "authors": unique_text(authors),
        "published_date": date_text,
        "year": year_from(date_text),
        "container_title": " ".join(str(container_title or "").split()),
        "url": str(url or "").strip(),
        "doi": clean_doi(doi),
        "pmid": str(pmid or "").strip(),
        "pmcid": str(pmcid or "").strip(),
        "abstract": " ".join(str(abstract or "").split()),
        "publication_type": " ".join(str(publication_type or "").split()),
        "cited_by_count": cited,
        "open_access": open_access if isinstance(open_access, bool) else None,
        "backend_ids": unique_text([backend_id]),
        "provenance": [],
    }


class HttpClient:
    def __init__(self, timeout: int = 30) -> None:
        self.timeout = timeout
        self._local = threading.local()
        self.last_request: Dict[str, float] = {}
        self.rate_locks: Dict[str, threading.Lock] = {
            backend: threading.Lock() for backend in BACKENDS
        }

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
            self._local.session = session
        return session

    def _wait_for_slot(self, backend: str, minimum_interval: float) -> None:
        lock = self.rate_locks.setdefault(backend, threading.Lock())
        with lock:
            elapsed = time.monotonic() - self.last_request.get(backend, 0.0)
            if elapsed < minimum_interval:
                time.sleep(minimum_interval - elapsed)
            self.last_request[backend] = time.monotonic()

    def get_json(
        self,
        url: str,
        params: Dict[str, Any],
        *,
        backend: str,
        minimum_interval: float = 0.15,
        retries: int = 3,
    ) -> Dict[str, Any]:
        for attempt in range(retries):
            self._wait_for_slot(backend, minimum_interval)
            response = self._session().get(url, params=params, timeout=self.timeout)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt + 1 == retries:
                    response.raise_for_status()
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 2 ** attempt
                except ValueError:
                    delay = 2 ** attempt
                time.sleep(min(delay, 15.0))
                continue
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError(f"{backend} returned a non-object JSON response")
            return data
        raise RuntimeError(f"{backend} request failed after retries")

    def get_text(
        self,
        url: str,
        params: Dict[str, Any],
        *,
        backend: str,
        minimum_interval: float = 0.15,
        retries: int = 3,
    ) -> str:
        for attempt in range(retries):
            self._wait_for_slot(backend, minimum_interval)
            response = self._session().get(
                url,
                params=params,
                timeout=self.timeout,
                headers={"Accept": "application/xml, text/xml;q=0.9, */*;q=0.1"},
            )
            if response.status_code == 429 or response.status_code >= 500:
                if attempt + 1 == retries:
                    response.raise_for_status()
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 2 ** attempt
                except ValueError:
                    delay = 2 ** attempt
                time.sleep(min(delay, 15.0))
                continue
            response.raise_for_status()
            return response.text
        raise RuntimeError(f"{backend} request failed after retries")


def pubmed_abstracts(
    client: HttpClient,
    ids: Sequence[str],
    common: Dict[str, Any],
    minimum_interval: float,
) -> Dict[str, str]:
    """Fetch PubMed abstracts before title/abstract screening."""

    if not ids:
        return {}
    xml_text = client.get_text(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
        {
            **common,
            "db": "pubmed",
            "id": ",".join(ids),
            "retmode": "xml",
        },
        backend="pubmed",
        minimum_interval=minimum_interval,
    )
    root = ET.fromstring(xml_text)
    result: Dict[str, str] = {}
    for article in root.findall(".//PubmedArticle"):
        pmid_node = article.find("./MedlineCitation/PMID")
        if pmid_node is None or not (pmid_node.text or "").strip():
            continue
        parts: List[str] = []
        for node in article.findall("./MedlineCitation/Article/Abstract/AbstractText"):
            text = " ".join("".join(node.itertext()).split())
            if not text:
                continue
            label = " ".join(str(node.attrib.get("Label", "")).split())
            parts.append(f"{label}: {text}" if label else text)
        if parts:
            result[(pmid_node.text or "").strip()] = " ".join(parts)
    return result


def pubmed_page(
    client: HttpClient,
    query: str,
    page: int,
    page_size: int,
    email: str,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    api_key = os.getenv("NCBI_API_KEY", "")
    common: Dict[str, Any] = {"tool": "medical_imaging_report_template_skill"}
    if email:
        common["email"] = email
    if api_key:
        common["api_key"] = api_key
    minimum_interval = 0.11 if api_key else 0.36
    search = client.get_json(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
        {
            **common,
            "db": "pubmed",
            "term": query,
            "retmode": "json",
            "retstart": page * page_size,
            "retmax": page_size,
            "sort": "relevance",
        },
        backend="pubmed",
        minimum_interval=minimum_interval,
    )
    result = search.get("esearchresult", {})
    ids = [str(value) for value in result.get("idlist", [])]
    total = int(result.get("count", 0) or 0)
    if not ids:
        return [], total, True
    summary = client.get_json(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
        {**common, "db": "pubmed", "id": ",".join(ids), "retmode": "json"},
        backend="pubmed",
        minimum_interval=minimum_interval,
    ).get("result", {})
    abstract_fetch_error = ""
    try:
        abstracts = pubmed_abstracts(client, ids, common, minimum_interval)
    except Exception as exc:
        # Preserve title-level recall if EFetch is temporarily unavailable. The
        # screening policy includes plausible records with missing abstracts.
        abstracts = {}
        abstract_fetch_error = str(exc)
    rows: List[Dict[str, Any]] = []
    for pmid in ids:
        item = summary.get(pmid, {})
        identifiers = {
            str(entry.get("idtype", "")).lower(): entry.get("value", "")
            for entry in item.get("articleids", [])
            if isinstance(entry, dict)
        }
        row = candidate(
            title=item.get("title", ""),
            authors=[entry.get("name", "") for entry in item.get("authors", []) if isinstance(entry, dict)],
            published_date=item.get("epubdate") or item.get("pubdate", ""),
            container_title=item.get("fulljournalname") or item.get("source", ""),
            url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            doi=identifiers.get("doi", ""),
            pmid=pmid,
            pmcid=identifiers.get("pmc", ""),
            abstract=abstracts.get(pmid, ""),
            publication_type=", ".join(item.get("pubtype", [])),
            backend_id=f"pubmed:{pmid}",
        )
        row["abstract_enrichment_status"] = "failed" if abstract_fetch_error else "completed"
        row["abstract_enrichment_error"] = abstract_fetch_error or None
        rows.append(row)
    exhausted = (page + 1) * page_size >= total or len(ids) < page_size
    return rows, total, exhausted


def europe_pmc_page(
    client: HttpClient,
    query: str,
    cursor: str,
    page_size: int,
    email: str,
) -> Tuple[List[Dict[str, Any]], int, str, bool]:
    params: Dict[str, Any] = {
        "query": query,
        "format": "json",
        "resultType": "core",
        "pageSize": page_size,
        "cursorMark": cursor,
    }
    if email:
        params["email"] = email
    data = client.get_json(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        params,
        backend="europe_pmc",
    )
    results = data.get("resultList", {}).get("result", [])
    rows: List[Dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        pmid = item.get("pmid") or (item.get("id") if item.get("source") == "MED" else "")
        pmcid = item.get("pmcid", "")
        doi = item.get("doi", "")
        if pmcid:
            url = f"https://europepmc.org/articles/{pmcid}"
        elif doi:
            url = f"https://doi.org/{clean_doi(doi)}"
        else:
            url = f"https://europepmc.org/article/{item.get('source', '')}/{item.get('id', '')}"
        author_list = item.get("authorList", {}).get("author", [])
        rows.append(candidate(
            title=item.get("title", ""),
            authors=[entry.get("fullName", "") for entry in author_list if isinstance(entry, dict)]
            or str(item.get("authorString", "")).split(", "),
            published_date=item.get("firstPublicationDate") or item.get("journalInfo", {}).get("printPublicationDate") or item.get("pubYear", ""),
            container_title=item.get("journalInfo", {}).get("journal", {}).get("title") or item.get("journalTitle", ""),
            url=url,
            doi=doi,
            pmid=pmid,
            pmcid=pmcid,
            abstract=item.get("abstractText", ""),
            publication_type=item.get("pubType", ""),
            cited_by_count=item.get("citedByCount"),
            open_access=str(item.get("isOpenAccess", "")).upper() == "Y",
            backend_id=f"europe_pmc:{item.get('source', '')}:{item.get('id', '')}",
        ))
    next_cursor = str(data.get("nextCursorMark") or cursor)
    total = int(data.get("hitCount", 0) or 0)
    exhausted = len(results) < page_size or next_cursor == cursor
    return rows, total, next_cursor, exhausted


def crossref_page(
    client: HttpClient,
    query: str,
    cursor: str,
    page_size: int,
    email: str,
) -> Tuple[List[Dict[str, Any]], int, str, bool]:
    params: Dict[str, Any] = {
        "query.bibliographic": query,
        "rows": page_size,
        "cursor": cursor,
        "select": "DOI,title,author,published,published-print,published-online,container-title,URL,type,is-referenced-by-count,abstract,license",
    }
    if email:
        params["mailto"] = email
    message = client.get_json(
        "https://api.crossref.org/works",
        params,
        backend="crossref",
        minimum_interval=0.25 if email else 1.0,
    ).get("message", {})
    results = message.get("items", [])
    rows: List[Dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        authors = []
        for author in item.get("author", []):
            if isinstance(author, dict):
                authors.append(" ".join(part for part in (author.get("given", ""), author.get("family", "")) if part))
        published = item.get("published-online") or item.get("published-print") or item.get("published") or {}
        rows.append(candidate(
            title=(item.get("title") or [""])[0],
            authors=authors,
            published_date=date_parts(published),
            container_title=(item.get("container-title") or [""])[0],
            url=item.get("URL", ""),
            doi=item.get("DOI", ""),
            abstract=item.get("abstract", ""),
            publication_type=item.get("type", ""),
            cited_by_count=item.get("is-referenced-by-count"),
            # A Crossref licence URL is metadata, not sufficient proof of open-access status.
            open_access=None,
            backend_id=f"crossref:{item.get('DOI', '')}",
        ))
    next_cursor = str(message.get("next-cursor") or cursor)
    total = int(message.get("total-results", 0) or 0)
    exhausted = len(results) < page_size or next_cursor == cursor
    return rows, total, next_cursor, exhausted


def openalex_page(
    client: HttpClient,
    query: str,
    cursor: str,
    page_size: int,
    email: str,
) -> Tuple[List[Dict[str, Any]], int, str, bool]:
    api_key = os.getenv("OPENALEX_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENALEX_API_KEY is required by the current OpenAlex API")
    params: Dict[str, Any] = {
        "search": query,
        "per-page": page_size,
        "cursor": cursor,
        "api_key": api_key,
        "select": "id,doi,display_name,publication_date,publication_year,authorships,primary_location,type,cited_by_count,open_access,ids",
    }
    if email:
        params["mailto"] = email
    data = client.get_json("https://api.openalex.org/works", params, backend="openalex")
    results = data.get("results", [])
    rows: List[Dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        authors = [
            entry.get("author", {}).get("display_name", "")
            for entry in item.get("authorships", [])
            if isinstance(entry, dict)
        ]
        location = item.get("primary_location") or {}
        source = location.get("source") or {}
        ids = item.get("ids") or {}
        rows.append(candidate(
            title=item.get("display_name", ""),
            authors=authors,
            published_date=item.get("publication_date") or item.get("publication_year", ""),
            container_title=source.get("display_name", ""),
            url=location.get("landing_page_url") or item.get("doi") or item.get("id", ""),
            doi=item.get("doi", ""),
            pmid=str(ids.get("pmid", "")).rsplit("/", 1)[-1],
            pmcid=str(ids.get("pmcid", "")).rsplit("/", 1)[-1],
            publication_type=item.get("type", ""),
            cited_by_count=item.get("cited_by_count"),
            open_access=(item.get("open_access") or {}).get("is_oa"),
            backend_id=f"openalex:{item.get('id', '')}",
        ))
    meta = data.get("meta", {})
    next_cursor = str(meta.get("next_cursor") or cursor)
    total = int(meta.get("count", 0) or 0)
    exhausted = len(results) < page_size or next_cursor == cursor
    return rows, total, next_cursor, exhausted


def query_backend(
    client: HttpClient,
    backend: str,
    query: str,
    page_size: int,
    max_pages: int,
    email: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    rows: List[Dict[str, Any]] = []
    logs: List[Dict[str, Any]] = []
    cursor = "*"
    for page in range(max_pages):
        started = utc_now()
        try:
            if backend == "pubmed":
                page_rows, total, exhausted = pubmed_page(client, query, page, page_size, email)
            elif backend == "europe_pmc":
                page_rows, total, cursor, exhausted = europe_pmc_page(client, query, cursor, page_size, email)
            elif backend == "crossref":
                page_rows, total, cursor, exhausted = crossref_page(client, query, cursor, page_size, email)
            elif backend == "openalex":
                page_rows, total, cursor, exhausted = openalex_page(client, query, cursor, page_size, email)
            else:
                raise ValueError(f"unknown backend: {backend}")
            rows.extend(page_rows)
            logs.append({
                "backend": backend,
                "query": query,
                "page": page + 1,
                "requested": page_size,
                "returned": len(page_rows),
                "total_available": total,
                "status": "success",
                "error": None,
                "started_at": started,
                "completed_at": utc_now(),
                "abstract_enrichment_failures": sum(
                    row.get("abstract_enrichment_status") == "failed" for row in page_rows
                ),
            })
            if exhausted:
                break
        except Exception as exc:
            logs.append({
                "backend": backend,
                "query": query,
                "page": page + 1,
                "requested": page_size,
                "returned": 0,
                "total_available": None,
                "status": "failed",
                "error": str(exc),
                "started_at": started,
                "completed_at": utc_now(),
            })
            break
    return rows, logs


def same_candidate(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    for key in ("doi", "pmid", "pmcid"):
        if left.get(key) and left.get(key) == right.get(key):
            return True
    left_title, right_title = normalized_title(left.get("title")), normalized_title(right.get("title"))
    if not left_title or not right_title:
        return False
    years_compatible = not left.get("year") or not right.get("year") or abs(left["year"] - right["year"]) <= 1
    if not years_compatible:
        return False
    if left_title == right_title:
        return True
    return min(len(left_title), len(right_title)) >= 40 and SequenceMatcher(None, left_title, right_title).ratio() >= 0.96


def merge_candidate(left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(left)
    for key in ("title", "published_date", "year", "container_title", "url", "doi", "pmid", "pmcid", "abstract", "publication_type", "open_access"):
        if not merged.get(key) and right.get(key) not in (None, ""):
            merged[key] = right[key]
    if len(str(right.get("abstract", ""))) > len(str(merged.get("abstract", ""))):
        merged["abstract"] = right["abstract"]
    merged["authors"] = unique_text(list(merged.get("authors", [])) + list(right.get("authors", [])))
    merged["backend_ids"] = unique_text(list(merged.get("backend_ids", [])) + list(right.get("backend_ids", [])))
    merged["provenance"] = list(merged.get("provenance", [])) + list(right.get("provenance", []))
    counts = [value for value in (merged.get("cited_by_count"), right.get("cited_by_count")) if isinstance(value, int)]
    merged["cited_by_count"] = max(counts) if counts else None
    return merged


def deduplicate_candidates(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: List[Dict[str, Any]] = []
    identifier_index: Dict[Tuple[str, str], int] = {}
    title_index: Dict[str, set[int]] = {}
    token_index: Dict[str, set[int]] = {}

    def blocking_tokens(title: str) -> List[str]:
        tokens = {token for token in title.split() if len(token) >= 5}
        return sorted(tokens, key=lambda token: (-len(token), token))[:5]

    def index_row(row: Dict[str, Any], group_index: int) -> None:
        for key in ("doi", "pmid", "pmcid"):
            value = str(row.get(key, ""))
            if value:
                identifier_index[(key, value)] = group_index
        title = normalized_title(row.get("title"))
        if title:
            title_index.setdefault(title, set()).add(group_index)
            for token in blocking_tokens(title):
                token_index.setdefault(token, set()).add(group_index)

    for row in rows:
        if not row.get("title"):
            continue
        candidates = set()
        for key in ("doi", "pmid", "pmcid"):
            value = str(row.get(key, ""))
            if value and (key, value) in identifier_index:
                candidates.add(identifier_index[(key, value)])
        title = normalized_title(row.get("title"))
        candidates.update(title_index.get(title, set()))
        for token in blocking_tokens(title):
            candidates.update(token_index.get(token, set()))
        match = next(
            (index for index in sorted(candidates) if same_candidate(groups[index], row)),
            None,
        )
        if match is None:
            groups.append(dict(row))
            index_row(row, len(groups) - 1)
        else:
            groups[match] = merge_candidate(groups[match], row)
            index_row(row, match)
    for item in groups:
        identity = item.get("doi") or item.get("pmid") or item.get("pmcid") or normalized_title(item.get("title"))
        item["candidate_id"] = "candidate_" + hashlib.sha256(str(identity).encode("utf-8")).hexdigest()[:16]
        item["matched_buckets"] = sorted({entry["bucket"] for entry in item.get("provenance", []) if entry.get("bucket")})
        item["discovered_by"] = sorted({entry["backend"] for entry in item.get("provenance", []) if entry.get("backend")})
        item["screening_channel"] = (
            "web" if WEB_BACKENDS & set(item["discovered_by"]) else "scholarly"
        )
    return sorted(groups, key=lambda item: (min(item.get("matched_buckets", ["zzz"])), -(item.get("cited_by_count") or 0), item["title"].casefold()))


def academic_rrf_score(row: Dict[str, Any], bucket: str) -> float:
    """Fuse native scholarly ranks without treating citations as relevance."""

    backend_weights = {"pubmed": 1.0, "europe_pmc": 1.0, "crossref": 0.8, "openalex": 0.9}
    score = 0.0
    for entry in row.get("provenance", []):
        backend = str(entry.get("backend", ""))
        if backend not in backend_weights or entry.get("bucket") != bucket:
            continue
        try:
            rank = max(1, int(entry.get("rank") or 1000))
        except (TypeError, ValueError):
            rank = 1000
        score += backend_weights[backend] / (60.0 + rank)
    return score


def cap_academic_candidates(
    rows: Sequence[Dict[str, Any]],
    plan: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Apply auditable per-bucket and global caps to initial scholarly API results."""

    policy = plan.get("retrieval_policy", {}).get("academic_candidate_limits", {})
    ordinary_limit = int(policy.get("ordinary_bucket", 60))
    template_limit = int(policy.get("template_method_bucket", 80))
    global_limit = int(policy.get("global_unique", 600))
    reserve_per_family = int(policy.get("reserve_per_query_family", 5))
    by_id = {str(row["candidate_id"]): row for row in rows}
    selected_ids: set[str] = set()
    reserved_ids: set[str] = set()
    bucket_selected_ids: Dict[str, set[str]] = {}
    bucket_reserved_ids: Dict[str, set[str]] = {}
    per_bucket: Dict[str, Dict[str, int]] = {}

    for bucket_row in plan.get("buckets", []):
        if bucket_row.get("status") == "not_applicable":
            continue
        bucket = str(bucket_row.get("bucket", ""))
        eligible = [
            row for row in rows
            if any(
                entry.get("backend") in BACKENDS and entry.get("bucket") == bucket
                for entry in row.get("provenance", [])
            )
        ]
        limit = template_limit if bucket in TEMPLATE_METHOD_BUCKETS else ordinary_limit
        scores = {str(row["candidate_id"]): academic_rrf_score(row, bucket) for row in eligible}
        families = sorted({
            int(entry["query_family"])
            for row in eligible
            for entry in row.get("provenance", [])
            if entry.get("backend") in BACKENDS
            and entry.get("bucket") == bucket
            and isinstance(entry.get("query_family"), int)
        })
        bucket_reserved: set[str] = set()
        for family in families:
            family_rows = [
                row for row in eligible
                if any(
                    entry.get("backend") in BACKENDS
                    and entry.get("bucket") == bucket
                    and entry.get("query_family") == family
                    for entry in row.get("provenance", [])
                )
            ]
            family_rows.sort(key=lambda row: (-scores[str(row["candidate_id"])], str(row["candidate_id"])))
            bucket_reserved.update(str(row["candidate_id"]) for row in family_rows[:reserve_per_family])
        ranked = sorted(
            eligible,
            key=lambda row: (-scores[str(row["candidate_id"])], str(row["candidate_id"])),
        )
        bucket_selected = list(sorted(bucket_reserved))
        for row in ranked:
            candidate_id = str(row["candidate_id"])
            if candidate_id not in bucket_selected:
                bucket_selected.append(candidate_id)
            if len(bucket_selected) >= limit:
                break
        bucket_selected = bucket_selected[:limit]
        selected_ids.update(bucket_selected)
        reserved_ids.update(set(bucket_selected) & bucket_reserved)
        bucket_selected_ids[bucket] = set(bucket_selected)
        bucket_reserved_ids[bucket] = set(bucket_selected) & bucket_reserved
        for candidate_id in bucket_selected:
            target = by_id[candidate_id]
            target.setdefault("academic_relevance_scores", {})[bucket] = round(scores[candidate_id], 8)
            target.setdefault("academic_cap_buckets", []).append(bucket)
        per_bucket[bucket] = {
            "before_cap": len(eligible),
            "after_cap": len(bucket_selected),
            "limit": limit,
            "query_family_reserves": len(set(bucket_selected) & bucket_reserved),
        }

    protected_ids = {
        str(row["candidate_id"])
        for row in rows
        if WEB_BACKENDS & set(row.get("discovered_by", []))
        or CAP_EXEMPT_BACKENDS & set(row.get("discovered_by", []))
        or not (set(row.get("discovered_by", [])) & set(BACKENDS))
    }
    academic_selected = selected_ids - protected_ids
    if len(academic_selected) > global_limit:
        global_scores = {
            candidate_id: sum(by_id[candidate_id].get("academic_relevance_scores", {}).values())
            for candidate_id in academic_selected
        }
        keep = set(sorted(
            academic_selected,
            key=lambda candidate_id: (
                "structured_template_evidence" not in by_id[candidate_id].get("matched_buckets", []),
                candidate_id not in reserved_ids,
                -global_scores[candidate_id],
                candidate_id,
            ),
        )[:global_limit])
        selected_ids = (selected_ids - academic_selected) | keep
        academic_selected = keep

    for bucket, metrics in per_bucket.items():
        final_bucket_ids = bucket_selected_ids.get(bucket, set()) & selected_ids
        metrics["after_cap"] = len(final_bucket_ids)
        metrics["query_family_reserves"] = len(
            bucket_reserved_ids.get(bucket, set()) & final_bucket_ids
        )

    keep_ids = selected_ids | protected_ids
    kept = [row for row in rows if str(row["candidate_id"]) in keep_ids]
    academic_before = sum(bool(set(row.get("discovered_by", [])) & set(BACKENDS)) for row in rows)
    report = {
        "policy": {
            "ordinary_bucket": ordinary_limit,
            "template_method_bucket": template_limit,
            "global_unique": global_limit,
            "reserve_per_query_family": reserve_per_family,
        },
        "academic_candidates_before_cap": academic_before,
        "academic_candidates_after_cap": len(academic_selected),
        "candidates_preserved_outside_academic_cap": len(protected_ids),
        "total_candidates_after_cap": len(kept),
        "dropped_by_academic_cap": len(rows) - len(kept),
        "per_bucket": per_bucket,
    }
    return kept, report


AUTHORITY_SIGNALS = (
    "guideline", "consensus", "practice parameter", "standard", "recommendation",
    "reporting system", "structured reporting", "report template", "data elements",
    "lexicon", "classification", "position statement",
)


def annotate_screening_priority(rows: Sequence[Dict[str, Any]]) -> None:
    """Rank screening work without excluding any candidate or weakening recall."""

    for row in rows:
        text = " ".join(
            str(row.get(key, "")) for key in ("title", "publication_type", "container_title")
        ).casefold()
        signals: List[str] = []
        score = min(30, 10 * len(row.get("discovered_by", [])))
        if "structured_template_evidence" in row.get("matched_buckets", []):
            score += 110
            signals.append("highest_priority:existing_structured_template")
        if row.get("abstract"):
            score += 10
            signals.append("abstract_available")
        if row.get("doi") or row.get("pmid") or row.get("pmcid"):
            score += 10
            signals.append("stable_identifier")
        authority_hits = [term for term in AUTHORITY_SIGNALS if term in text]
        if authority_hits:
            score += min(30, 10 + 5 * len(authority_hits))
            signals.extend(f"authority_term:{term}" for term in authority_hits[:4])
        bucket_count = len(row.get("matched_buckets", []))
        if bucket_count > 1:
            score += min(15, 5 * (bucket_count - 1))
            signals.append("multi_bucket")
        cited = row.get("cited_by_count")
        if isinstance(cited, int) and cited > 0:
            score += min(10, 2 + len(str(cited)))
            signals.append("cited")
        row["screening_priority"] = min(200, score)
        row["screening_signals"] = signals


def screening_fingerprint(row: Dict[str, Any]) -> str:
    payload = {
        key: row.get(key)
        for key in (
            "title", "published_date", "year", "doi", "pmid", "pmcid", "url",
            "abstract", "publication_type", "matched_buckets", "discovered_by",
            "screening_channel",
        )
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def plan_queries(bucket: Dict[str, Any], backend: str, maximum: int) -> List[str]:
    database_queries = bucket.get("database_queries", {})
    values = database_queries.get(backend, []) if isinstance(database_queries, dict) else []
    return unique_text(values or bucket.get("queries", []))[:maximum]


def official_web_queries(plan: Dict[str, Any], maximum_queries: int) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for bucket in plan.get("buckets", []):
        if bucket.get("status") == "not_applicable":
            continue
        queries = unique_text(bucket.get("queries", []))[:maximum_queries]
        domains = unique_text(bucket.get("preferred_domains", []))
        if not queries:
            continue
        # Cover every preferred domain and every query family at least once without
        # executing the old domains x queries Cartesian product.
        pairs: List[Tuple[str, int, str]] = []
        if domains:
            # The first query is the highest-priority scenario/role query and is
            # searched on every authority domain. Remaining families are spread
            # across domains once to add breadth without a full Cartesian product.
            pairs.extend((domain, 0, queries[0]) for domain in domains)
            for query_index, query in enumerate(queries[1:], start=1):
                pairs.append((domains[(query_index - 1) % len(domains)], query_index, query))
        else:
            pairs = [("", index, query) for index, query in enumerate(queries)]
        seen = set()
        for domain, query_index, query in pairs:
            text = query if query.startswith("site:") or not domain else f"site:{domain} {query}"
            key = (domain.casefold(), text.casefold())
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "bucket": bucket["bucket"],
                "channel": "official_web",
                "domain": domain or None,
                "query_family": query_index + 1,
                "query": text,
                "status": "pending_agent_or_search_connector",
                "matrix_strategy": "cover_each_domain_and_query_family_once",
                "required_metadata": ["title", "issuing_organization", "version", "publication_date", "url", "current_or_superseded", "license_status"],
            })
    return rows


def read_external(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            raw = json.loads(line)
            if not isinstance(raw, dict) or not raw.get("title"):
                raise ValueError(f"{path}:{line_number}: external result requires a title")
            item = candidate(
                title=raw["title"], authors=raw.get("authors", []), published_date=raw.get("published_date") or raw.get("year", ""),
                container_title=raw.get("container_title", ""), url=raw.get("url", ""), doi=raw.get("doi", ""),
                pmid=raw.get("pmid", ""), pmcid=raw.get("pmcid", ""), abstract=raw.get("abstract", ""),
                publication_type=raw.get("publication_type", ""), cited_by_count=raw.get("cited_by_count"),
                open_access=raw.get("open_access"), backend_id=raw.get("backend_id") or f"external:{path.name}:{line_number}",
            )
            item["provenance"] = [{
                "backend": raw.get("backend", "external"),
                "bucket": raw.get("bucket", "unassigned"),
                "query": raw.get("query", "imported external search result"),
                "rank": raw.get("rank"),
                "import_file": str(path),
            }]
            rows.append(item)
    return rows


def read_official_query_logs(paths: Sequence[Path]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    outcomes: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for path in paths:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            raw = json.loads(line)
            if not isinstance(raw, dict) or not raw.get("bucket") or not raw.get("query"):
                raise ValueError(f"{path}:{line_number}: official query log requires bucket and query")
            status = str(raw.get("status", "")).strip()
            if status not in {"completed", "failed"}:
                raise ValueError(f"{path}:{line_number}: official query status must be completed or failed")
            try:
                returned_count = int(raw.get("returned_count", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: returned_count must be an integer") from exc
            outcomes[(str(raw["bucket"]), str(raw["query"]))] = {
                "status": status,
                "returned_count": returned_count,
                "error": raw.get("error"),
                "completed_at": raw.get("completed_at") or utc_now(),
                "audit_file": str(path),
            }
    return outcomes


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def write_screening_ledger(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: Dict[str, Dict[str, str]] = {}
    if path.is_file():
        with path.open(encoding="utf-8", newline="") as handle:
            existing = {
                str(row.get("candidate_id", "")): row
                for row in csv.DictReader(handle)
                if row.get("candidate_id")
            }
    columns = [
        "candidate_id", "title", "year", "doi", "pmid", "pmcid", "url", "matched_buckets", "discovered_by",
        "screening_channel", "screening_priority", "abstract_available", "screening_fingerprint",
        "screening_run_fingerprint", "source_type_screen", "authority_tier_screen", "current_status_screen",
        "decision", "reason_code", "screening_confidence", "exclusion_reason", "reviewer_notes",
    ]
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            candidate_id = str(row.get("candidate_id", ""))
            prior = existing.get(candidate_id, {})
            record = {
                **{key: row.get(key, "") for key in columns},
                "matched_buckets": "|".join(row.get("matched_buckets", [])),
                "discovered_by": "|".join(row.get("discovered_by", [])),
                "screening_channel": row.get("screening_channel", "scholarly"),
                "abstract_available": "yes" if row.get("abstract") else "no",
                "screening_fingerprint": screening_fingerprint(row),
                "decision": "pending",
            }
            prior_fingerprint = prior.get("screening_fingerprint", "")
            metadata_changed = bool(
                prior_fingerprint and prior_fingerprint != record["screening_fingerprint"]
            )
            if metadata_changed:
                record["reviewer_notes"] = "candidate screening metadata changed; rescreen required"
            else:
                for key in (
                    "source_type_screen", "authority_tier_screen", "current_status_screen",
                    "screening_run_fingerprint", "decision", "reason_code", "screening_confidence",
                    "exclusion_reason", "reviewer_notes",
                ):
                    if prior.get(key, "") != "":
                        record[key] = prior[key]
            writer.writerow(record)
    temporary.replace(path)


def build_summary(
    plan: Dict[str, Any],
    raw: Sequence[Dict[str, Any]],
    deduplicated_before_cap: Sequence[Dict[str, Any]],
    deduplicated: Sequence[Dict[str, Any]],
    logs: Sequence[Dict[str, Any]],
    web_queries: Sequence[Dict[str, Any]],
    academic_cap: Dict[str, Any],
) -> Dict[str, Any]:
    buckets: Dict[str, Any] = {}
    for bucket in plan.get("buckets", []):
        bucket_id = bucket["bucket"]
        if bucket.get("status") == "not_applicable":
            continue
        unique_count = sum(bucket_id in row.get("matched_buckets", []) for row in deduplicated)
        bucket_logs = [row for row in logs if row.get("bucket") == bucket_id]
        successful_backends = sorted({row["backend"] for row in bucket_logs if row.get("status") == "success"})
        targets = bucket.get("discovery_targets", {})
        minimum = int(targets.get("minimum_unique_candidates_before_gap_or_saturation", 0))
        required_backends = int(targets.get("minimum_scholarly_backends_attempted", 0))
        query_families = len({row.get("query_family") for row in bucket_logs if row.get("query_family") is not None})
        query_backend_pairs = len({(row.get("backend"), row.get("query")) for row in bucket_logs})
        minimum_queries = int(targets.get("minimum_query_families", 0))
        pending_official = sum(
            row["bucket"] == bucket_id and not str(row.get("status", "")).startswith("completed")
            for row in web_queries
        )
        completed_official = sum(
            row["bucket"] == bucket_id and str(row.get("status", "")).startswith("completed")
            for row in web_queries
        )
        official_required = bool(plan.get("retrieval_policy", {}).get("require_official_domain_pass", True))
        target_met = (
            unique_count >= minimum
            and len(successful_backends) >= required_backends
            and query_families >= minimum_queries
            and (not official_required or pending_official == 0)
        )
        buckets[bucket_id] = {
            "raw_candidates": sum(any(entry.get("bucket") == bucket_id for entry in row.get("provenance", [])) for row in raw),
            "unique_candidates": unique_count,
            "successful_scholarly_backends": successful_backends,
            "query_families_attempted": query_families,
            "query_backend_pairs_attempted": query_backend_pairs,
            "official_web_queries_pending": pending_official,
            "official_web_queries_completed": completed_official,
            "minimum_unique_candidates": minimum,
            "discovery_target_met": target_met,
            "saturation_assessment_allowed": target_met,
        }
    successful_calls = sum(row.get("status") == "success" for row in logs)
    failed_calls = sum(row.get("status") == "failed" for row in logs)
    return {
        "search_execution_version": "1.1",
        "generated_at": utc_now(),
        "research_only": True,
        "raw_candidates": len(raw),
        "unique_candidates": len(deduplicated),
        "unique_candidates_before_academic_cap": len(deduplicated_before_cap),
        "duplicates_collapsed": len(raw) - len(deduplicated_before_cap),
        "academic_candidate_cap": academic_cap,
        "successful_query_pages": successful_calls,
        "failed_query_pages": failed_calls,
        "pubmed_abstract_enrichment_failures": sum(
            int(row.get("abstract_enrichment_failures", 0) or 0) for row in logs
        ),
        "official_web_queries_pending": sum(not str(row.get("status", "")).startswith("completed") for row in web_queries),
        "official_web_queries_completed": sum(str(row.get("status", "")).startswith("completed") for row in web_queries),
        "all_bucket_discovery_targets_met": all(item["discovery_target_met"] for item in buckets.values()),
        "buckets": buckets,
        "interpretation": "Candidate counts measure discovery recall, not eligible or retained evidence. Official-source verification and screening remain required.",
    }


def execute(
    plan: Dict[str, Any],
    output_dir: Path,
    *,
    backends: Sequence[str],
    page_size: int,
    max_pages: int,
    max_queries_per_bucket: int,
    email: str,
    selected_buckets: Sequence[str] = (),
    external_results: Sequence[Path] = (),
    official_query_logs: Sequence[Path] = (),
    client: Optional[HttpClient] = None,
    max_workers: int = 6,
    cache_dir: Optional[Path] = None,
    use_cache: bool = True,
    refresh_cache: bool = False,
) -> Dict[str, Any]:
    unknown = sorted(set(backends) - set(BACKENDS))
    if unknown:
        raise ValueError("unknown search backends: " + ", ".join(unknown))
    if not 1 <= max_workers <= 32:
        raise ValueError("max_workers must be between 1 and 32")
    started = time.monotonic()
    client = client or HttpClient()
    cache_dir = cache_dir or output_dir / ".query-cache"
    raw: List[Dict[str, Any]] = read_external(external_results)
    logs: List[Dict[str, Any]] = []
    selected = set(selected_buckets)
    jobs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for bucket in plan.get("buckets", []):
        bucket_id = bucket["bucket"]
        if bucket.get("status") == "not_applicable":
            continue
        if selected and bucket_id not in selected:
            continue
        for backend in backends:
            queries = plan_queries(bucket, backend, max_queries_per_bucket)
            for query_index, query in enumerate(queries, start=1):
                key = (backend, query)
                if key not in jobs:
                    jobs[key] = {
                        "order": len(jobs),
                        "backend": backend,
                        "query": query,
                        "uses": [],
                    }
                jobs[key]["uses"].append({"bucket": bucket_id, "query_family": query_index})

    def run_job(job: Dict[str, Any]) -> Dict[str, Any]:
        cache_key = hashlib.sha256(json.dumps({
            "backend": job["backend"],
            "query": job["query"],
            "page_size": page_size,
            "max_pages": max_pages,
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        cache_path = cache_dir / f"{cache_key}.json"
        if use_cache and not refresh_cache and cache_path.is_file():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("cache_version") == "1.2" and all(
                row.get("status") == "success" for row in cached.get("logs", [])
            ):
                return {**job, "results": cached.get("results", []), "logs": cached.get("logs", []), "cache_hit": True}
        results, query_logs = query_backend(
            client, job["backend"], job["query"], page_size, max_pages, email
        )
        if use_cache and query_logs and all(row.get("status") == "success" for row in query_logs):
            cache_dir.mkdir(parents=True, exist_ok=True)
            write_json(cache_path, {
                "cache_version": "1.2",
                "backend": job["backend"],
                "query": job["query"],
                "page_size": page_size,
                "max_pages": max_pages,
                "results": results,
                "logs": query_logs,
            })
        return {**job, "results": results, "logs": query_logs, "cache_hit": False}

    completed_jobs: List[Dict[str, Any]] = []
    if jobs:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as executor:
            futures = {executor.submit(run_job, job): job for job in jobs.values()}
            progress_interval = max(1, len(futures) // 20)
            for completed, future in enumerate(as_completed(futures), start=1):
                completed_jobs.append(future.result())
                if completed == 1 or completed == len(futures) or completed % progress_interval == 0:
                    print(f"SEARCH progress {completed}/{len(futures)}", flush=True)
    completed_jobs.sort(key=lambda item: item["order"])
    for job in completed_jobs:
        uses = job["uses"]
        for rank, base_item in enumerate(job["results"], start=1):
            item = dict(base_item)
            item["provenance"] = list(item.get("provenance", [])) + [
                {
                    "backend": job["backend"],
                    "bucket": use["bucket"],
                    "query": job["query"],
                    "query_family": use["query_family"],
                    "rank": rank,
                }
                for use in uses
            ]
            raw.append(item)
        for use in uses:
            for base_log in job["logs"]:
                entry = dict(base_log)
                entry["bucket"] = use["bucket"]
                entry["query_family"] = use["query_family"]
                entry["cache_hit"] = job["cache_hit"]
                entry["shared_query_uses"] = len(uses)
                logs.append(entry)

    deduplicated_before_cap = deduplicate_candidates(raw)
    deduplicated, academic_cap = cap_academic_candidates(deduplicated_before_cap, plan)
    annotate_screening_priority(deduplicated)
    deduplicated.sort(key=lambda row: (-int(row.get("screening_priority", 0)), str(row["candidate_id"])))
    web_queries = official_web_queries(plan, max_queries_per_bucket)
    if selected:
        web_queries = [row for row in web_queries if row["bucket"] in selected]
    completed_official = {
        (entry.get("bucket"), entry.get("query"))
        for item in raw
        for entry in item.get("provenance", [])
        if entry.get("backend") == "official_web"
    }
    for row in web_queries:
        if (row["bucket"], row["query"]) in completed_official:
            row["status"] = "completed_imported"
    official_outcomes = read_official_query_logs(official_query_logs)
    for row in web_queries:
        outcome = official_outcomes.get((row["bucket"], row["query"]))
        if not outcome:
            continue
        if row.get("status") == "completed_imported" and outcome["status"] == "failed":
            row["audit_conflict"] = "query log says failed but an imported candidate cites this exact query"
            continue
        row.update(outcome)
        if outcome["status"] == "completed":
            row["status"] = "completed_with_results" if outcome["returned_count"] else "completed_no_results"
    output_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(output_dir / "candidates.raw.jsonl", raw)
    write_jsonl(output_dir / "candidates.deduplicated.pre-cap.jsonl", deduplicated_before_cap)
    write_jsonl(output_dir / "candidates.deduplicated.jsonl", deduplicated)
    write_json(output_dir / "academic-cap-report.json", academic_cap)
    write_jsonl(output_dir / "query-log.jsonl", logs)
    write_jsonl(output_dir / "official-web-queries.jsonl", web_queries)
    write_screening_ledger(output_dir / "screening-ledger.csv", deduplicated)
    summary = build_summary(
        {**plan, "buckets": [
            bucket
            for bucket in plan.get("buckets", [])
            if bucket.get("status") != "not_applicable"
            and (not selected or bucket["bucket"] in selected)
        ]},
        raw,
        deduplicated_before_cap,
        deduplicated,
        logs,
        web_queries,
        academic_cap,
    )
    summary["performance"] = {
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "selected_backends": list(backends),
        "results_per_query": page_size,
        "max_pages_per_query": max_pages,
        "max_queries_per_bucket": max_queries_per_bucket,
        "query_uses": sum(len(job["uses"]) for job in completed_jobs),
        "unique_query_jobs": len(completed_jobs),
        "shared_query_uses_saved": sum(max(0, len(job["uses"]) - 1) for job in completed_jobs),
        "cache_hits": sum(bool(job["cache_hit"]) for job in completed_jobs),
        "network_query_jobs": sum(not bool(job["cache_hit"]) for job in completed_jobs),
        "max_workers": max_workers,
    }
    write_json(output_dir / "search-summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("search_plan", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--backends", nargs="+", choices=BACKENDS, default=list(DEFAULT_BACKENDS))
    parser.add_argument("--buckets", nargs="*", default=[], help="Run only these bucket IDs; default is all buckets.")
    parser.add_argument("--page-size", type=int, default=None)
    parser.add_argument("--max-pages", type=int, default=None)
    parser.add_argument("--max-queries-per-bucket", type=int, default=None)
    parser.add_argument("--max-workers", type=int, default=6, help="Concurrent unique query jobs; per-backend rate limits remain enforced.")
    parser.add_argument("--cache-dir", type=Path, help="Persistent query cache; default is OUTPUT_DIR/.query-cache.")
    parser.add_argument("--no-cache", action="store_true", help="Disable reading and writing the query cache.")
    parser.add_argument("--refresh-cache", action="store_true", help="Refresh cached query jobs while preserving existing screening decisions.")
    parser.add_argument("--email", default=os.getenv("SEARCH_CONTACT_EMAIL", ""), help="Contact email for NCBI/Crossref polite usage; or set SEARCH_CONTACT_EMAIL.")
    parser.add_argument("--external-results", type=Path, action="append", default=[], help="Import JSONL results from agent/web/library searches.")
    parser.add_argument("--official-query-log", type=Path, action="append", default=[], help="Import audited completed/failed official-web query outcomes, including zero-result searches.")
    parser.add_argument("--import-only", action="store_true", help="Skip scholarly API calls and only rebuild from supplied external results/query logs.")
    args = parser.parse_args()

    plan = load_data(args.search_plan)
    policy = plan.get("retrieval_policy", {})
    page_size = args.page_size or int(policy.get("default_results_per_query", 25))
    max_pages = args.max_pages or int(policy.get("default_max_pages_per_query", 2))
    max_queries_per_bucket = args.max_queries_per_bucket or int(policy.get("default_max_queries_per_bucket", 4))
    strict_limited_search = plan.get("plan_version") in {"1.2", "2.2"}
    if not 1 <= page_size <= 1000:
        parser.error("--page-size must be between 1 and 1000")
    if not 1 <= max_pages <= 20:
        parser.error("--max-pages must be between 1 and 20")
    if not 1 <= max_queries_per_bucket <= 16:
        parser.error("--max-queries-per-bucket must be between 1 and 16")
    if strict_limited_search:
        if page_size > int(policy.get("default_results_per_query", 25)):
            parser.error("this search plan caps --page-size at its retrieval-policy default")
        if max_pages > int(policy.get("default_max_pages_per_query", 1)):
            parser.error("this search plan caps --max-pages at its retrieval-policy default")
        if max_queries_per_bucket > int(policy.get("default_max_queries_per_bucket", 4)):
            parser.error("this search plan caps --max-queries-per-bucket at its retrieval-policy default")
    if not 1 <= args.max_workers <= 32:
        parser.error("--max-workers must be between 1 and 32")
    try:
        selected_backends = [] if args.import_only else args.backends
        summary = execute(
            plan,
            args.output_dir,
            backends=selected_backends,
            page_size=page_size,
            max_pages=max_pages,
            max_queries_per_bucket=max_queries_per_bucket,
            email=args.email,
            selected_buckets=args.buckets,
            external_results=args.external_results,
            official_query_logs=args.official_query_log,
            max_workers=args.max_workers,
            cache_dir=args.cache_dir,
            use_cache=not args.no_cache,
            refresh_cache=args.refresh_cache,
        )
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 1
    print(
        f"PASS: {summary['raw_candidates']} raw candidates -> {summary['unique_candidates']} unique; "
        f"{summary['failed_query_pages']} query-page failures; outputs in {args.output_dir}"
    )
    if not summary["all_bucket_discovery_targets_met"]:
        print("WARNING: one or more discovery targets are not met; do not declare saturation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
