#!/usr/bin/env python3
"""Execute a search plan across literature APIs and build an auditable candidate pool."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from _common import load_data, write_json


BACKENDS = ("pubmed", "europe_pmc", "crossref", "openalex")
DEFAULT_BACKENDS = ("pubmed", "europe_pmc", "crossref")
USER_AGENT = "medical-imaging-report-template-skill/0.2 (research-only evidence discovery)"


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
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.last_request: Dict[str, float] = {}

    def get_json(
        self,
        url: str,
        params: Dict[str, Any],
        *,
        backend: str,
        minimum_interval: float = 0.15,
        retries: int = 3,
    ) -> Dict[str, Any]:
        elapsed = time.monotonic() - self.last_request.get(backend, 0.0)
        if elapsed < minimum_interval:
            time.sleep(minimum_interval - elapsed)
        for attempt in range(retries):
            response = self.session.get(url, params=params, timeout=self.timeout)
            self.last_request[backend] = time.monotonic()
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
    rows: List[Dict[str, Any]] = []
    for pmid in ids:
        item = summary.get(pmid, {})
        identifiers = {
            str(entry.get("idtype", "")).lower(): entry.get("value", "")
            for entry in item.get("articleids", [])
            if isinstance(entry, dict)
        }
        rows.append(candidate(
            title=item.get("title", ""),
            authors=[entry.get("name", "") for entry in item.get("authors", []) if isinstance(entry, dict)],
            published_date=item.get("epubdate") or item.get("pubdate", ""),
            container_title=item.get("fulljournalname") or item.get("source", ""),
            url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            doi=identifiers.get("doi", ""),
            pmid=pmid,
            pmcid=identifiers.get("pmc", ""),
            publication_type=", ".join(item.get("pubtype", [])),
            backend_id=f"pubmed:{pmid}",
        ))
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
    for row in rows:
        if not row.get("title"):
            continue
        match = next((index for index, existing in enumerate(groups) if same_candidate(existing, row)), None)
        if match is None:
            groups.append(dict(row))
        else:
            groups[match] = merge_candidate(groups[match], row)
    for item in groups:
        identity = item.get("doi") or item.get("pmid") or item.get("pmcid") or normalized_title(item.get("title"))
        item["candidate_id"] = "candidate_" + hashlib.sha256(str(identity).encode("utf-8")).hexdigest()[:16]
        item["matched_buckets"] = sorted({entry["bucket"] for entry in item.get("provenance", []) if entry.get("bucket")})
        item["discovered_by"] = sorted({entry["backend"] for entry in item.get("provenance", []) if entry.get("backend")})
    return sorted(groups, key=lambda item: (min(item.get("matched_buckets", ["zzz"])), -(item.get("cited_by_count") or 0), item["title"].casefold()))


def plan_queries(bucket: Dict[str, Any], backend: str, maximum: int) -> List[str]:
    database_queries = bucket.get("database_queries", {})
    values = database_queries.get(backend, []) if isinstance(database_queries, dict) else []
    return unique_text(values or bucket.get("queries", []))[:maximum]


def official_web_queries(plan: Dict[str, Any], maximum_queries: int) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for bucket in plan.get("buckets", []):
        queries = unique_text(bucket.get("queries", []))[:maximum_queries]
        domains = unique_text(bucket.get("preferred_domains", []))
        if not domains:
            domains = [""]
        limit = 12 if domains else maximum_queries
        for domain in domains:
            for query in queries:
                text = query if query.startswith("site:") or not domain else f"site:{domain} {query}"
                rows.append({
                    "bucket": bucket["bucket"],
                    "channel": "official_web",
                    "domain": domain or None,
                    "query": text,
                    "status": "pending_agent_or_search_connector",
                    "required_metadata": ["title", "issuing_organization", "version", "publication_date", "url", "current_or_superseded", "license_status"],
                })
                if sum(1 for item in rows if item["bucket"] == bucket["bucket"]) >= limit:
                    break
            if sum(1 for item in rows if item["bucket"] == bucket["bucket"]) >= limit:
                break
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
    columns = [
        "candidate_id", "title", "year", "doi", "pmid", "pmcid", "url", "matched_buckets", "discovered_by",
        "source_type_screen", "authority_tier_screen", "current_status_screen", "decision", "exclusion_reason", "reviewer_notes",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                **{key: row.get(key, "") for key in columns},
                "matched_buckets": "|".join(row.get("matched_buckets", [])),
                "discovered_by": "|".join(row.get("discovered_by", [])),
                "decision": "pending",
            })


def build_summary(
    plan: Dict[str, Any],
    raw: Sequence[Dict[str, Any]],
    deduplicated: Sequence[Dict[str, Any]],
    logs: Sequence[Dict[str, Any]],
    web_queries: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    buckets: Dict[str, Any] = {}
    for bucket in plan.get("buckets", []):
        bucket_id = bucket["bucket"]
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
        "search_execution_version": "1.0",
        "generated_at": utc_now(),
        "research_only": True,
        "raw_candidates": len(raw),
        "unique_candidates": len(deduplicated),
        "duplicates_collapsed": len(raw) - len(deduplicated),
        "successful_query_pages": successful_calls,
        "failed_query_pages": failed_calls,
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
) -> Dict[str, Any]:
    unknown = sorted(set(backends) - set(BACKENDS))
    if unknown:
        raise ValueError("unknown search backends: " + ", ".join(unknown))
    client = client or HttpClient()
    raw: List[Dict[str, Any]] = read_external(external_results)
    logs: List[Dict[str, Any]] = []
    selected = set(selected_buckets)
    for bucket in plan.get("buckets", []):
        bucket_id = bucket["bucket"]
        if selected and bucket_id not in selected:
            continue
        for backend in backends:
            queries = plan_queries(bucket, backend, max_queries_per_bucket)
            for query_index, query in enumerate(queries, start=1):
                results, query_logs = query_backend(client, backend, query, page_size, max_pages, email)
                for rank, item in enumerate(results, start=1):
                    item["provenance"].append({
                        "backend": backend,
                        "bucket": bucket_id,
                        "query": query,
                        "query_family": query_index,
                        "rank": rank,
                    })
                for entry in query_logs:
                    entry["bucket"] = bucket_id
                    entry["query_family"] = query_index
                raw.extend(results)
                logs.extend(query_logs)

    deduplicated = deduplicate_candidates(raw)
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
    write_jsonl(output_dir / "candidates.deduplicated.jsonl", deduplicated)
    write_jsonl(output_dir / "query-log.jsonl", logs)
    write_jsonl(output_dir / "official-web-queries.jsonl", web_queries)
    write_screening_ledger(output_dir / "screening-ledger.csv", deduplicated)
    summary = build_summary(
        {**plan, "buckets": [bucket for bucket in plan.get("buckets", []) if not selected or bucket["bucket"] in selected]},
        raw,
        deduplicated,
        logs,
        web_queries,
    )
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
    parser.add_argument("--max-queries-per-bucket", type=int, default=4)
    parser.add_argument("--email", default=os.getenv("SEARCH_CONTACT_EMAIL", ""), help="Contact email for NCBI/Crossref polite usage; or set SEARCH_CONTACT_EMAIL.")
    parser.add_argument("--external-results", type=Path, action="append", default=[], help="Import JSONL results from agent/web/library searches.")
    parser.add_argument("--official-query-log", type=Path, action="append", default=[], help="Import audited completed/failed official-web query outcomes, including zero-result searches.")
    args = parser.parse_args()

    plan = load_data(args.search_plan)
    policy = plan.get("retrieval_policy", {})
    page_size = args.page_size or int(policy.get("default_results_per_query", 25))
    max_pages = args.max_pages or int(policy.get("default_max_pages_per_query", 2))
    if not 1 <= page_size <= 1000:
        parser.error("--page-size must be between 1 and 1000")
    if not 1 <= max_pages <= 20:
        parser.error("--max-pages must be between 1 and 20")
    if not 1 <= args.max_queries_per_bucket <= 16:
        parser.error("--max-queries-per-bucket must be between 1 and 16")
    try:
        summary = execute(
            plan,
            args.output_dir,
            backends=args.backends,
            page_size=page_size,
            max_pages=max_pages,
            max_queries_per_bucket=args.max_queries_per_bucket,
            email=args.email,
            selected_buckets=args.buckets,
            external_results=args.external_results,
            official_query_logs=args.official_query_log,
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
