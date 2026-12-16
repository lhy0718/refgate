from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from .assist import lock_entry_arxiv_id, query_from_lock_entry, recommended_sources
from .lockfile import is_starter_lock_entry, load_lockfile
from .models import LockEntry
from .reference_check import run_reference_check
from .scholar import google_scholar_discovery_search


OFFICIAL_MONITOR_SOURCES = [
    "aaai",
    "acl",
    "acm",
    "cambridge",
    "crossref",
    "cvf",
    "elsevier",
    "frontiers",
    "iclr",
    "ieee",
    "jmlr",
    "lipics",
    "mdpi",
    "nature",
    "neurips",
    "openreview",
    "oxford",
    "pmlr",
    "pnas",
    "sage",
    "science",
    "springer",
    "taylorfrancis",
    "usenix",
    "wiley",
]


PREPRINT_VENUE_HINTS = ("arxiv", "preprint", "corr", "biorxiv", "medrxiv", "ssrn")


def starter_entry_is_preprint(entry: LockEntry) -> bool:
    if not is_starter_lock_entry(entry):
        return False
    if lock_entry_arxiv_id(entry):
        return True
    venue = str(entry.record.get("venue") or "").lower()
    url = str(entry.record.get("url") or "").lower()
    return any(hint in venue or hint in url for hint in PREPRINT_VENUE_HINTS)


def needs_official_record_monitor(entry: LockEntry) -> bool:
    if starter_entry_is_preprint(entry):
        # A starter entry copied from a .bib preprint row is exactly the case
        # the monitor exists for: the paper may have been published since.
        return True
    source_kind = str(entry.bibtex.get("source_kind") or "")
    authority_source = str(entry.authority.get("source") or "")
    audit_policy_requires_official = source_kind == "publisher_metadata_manual_normalized"
    return (
        entry.status in {"arxiv_fallback_verified", "official_record_pending"}
        or source_kind == "arxiv_manual_normalized"
        or audit_policy_requires_official
        or authority_source == "arxiv"
    )


def official_monitor_sources(entry: LockEntry, requested_sources: list[str] | None = None) -> list[str]:
    if requested_sources:
        return [source for source in requested_sources if source in OFFICIAL_MONITOR_SOURCES]
    sources = [source for source in recommended_sources(entry) if source in OFFICIAL_MONITOR_SOURCES]
    if "crossref" not in sources:
        sources.append("crossref")
    return sources


def _shell_command(parts: list[str | Path]) -> str:
    return " ".join(shlex.quote(str(part)) for part in parts)


def _monitor_command(
    *,
    lock_path: str | Path,
    citation_key: str,
    sources: list[str],
    cache_root: str | Path,
    prefer_cache: bool,
    write_lock: str | Path | None,
    fetch_official_bibtex: bool,
) -> str:
    parts: list[str | Path] = ["python", "-m", "refgate", "reference-check", "--lock", lock_path]
    for source in sources:
        parts.extend(["--source", source])
    parts.extend(["--cache-root", cache_root, "--citation-key", citation_key])
    if prefer_cache:
        parts.append("--prefer-cache")
    if write_lock:
        parts.extend(["--write-lock", write_lock])
    if fetch_official_bibtex:
        parts.append("--fetch-official-bibtex")
    parts.extend(["--live", "--json"])
    return _shell_command(parts)


def _scholar_bridge_command(
    *,
    lock_path: str | Path,
    citation_key: str,
    cache_root: str | Path,
    prefer_cache: bool,
    write_lock: str | Path | None,
    fetch_official_bibtex: bool,
) -> str:
    parts: list[str | Path] = [
        "python",
        "-m",
        "refgate",
        "scholar-official-bridge",
        "--lock",
        lock_path,
        "--scholar-html-dir",
        "SCHOLAR_HTML_DIR",
        "--candidate-dir",
        "REFERENCE_CANDIDATES_DIR",
        "--cache-root",
        cache_root,
        "--citation-key",
        citation_key,
        "--live-scholar",
        "--live-official",
        "--write-candidates",
    ]
    if prefer_cache:
        parts.append("--prefer-cache")
    if write_lock:
        parts.extend(["--write-lock", write_lock])
    if fetch_official_bibtex:
        parts.append("--fetch-official-bibtex")
    parts.append("--json")
    return _shell_command(parts)


def build_official_monitor_plan(
    lock_path: str | Path,
    *,
    sources: list[str] | None = None,
    cache_root: str | Path = ".refgate/cache",
    prefer_cache: bool = False,
    write_lock: str | Path | None = None,
    fetch_official_bibtex: bool = True,
    max_entries: int | None = None,
) -> dict[str, Any]:
    lockfile = load_lockfile(lock_path)
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for entry in lockfile.entries:
        if not needs_official_record_monitor(entry):
            skipped.append(
                {
                    "citation_key": entry.citation_key,
                    "status": entry.status,
                    "reason": "unverified_starter_entry" if is_starter_lock_entry(entry) else "not_a_preprint_record",
                }
            )
            continue
        item_sources = official_monitor_sources(entry, sources)
        query = query_from_lock_entry(entry)
        items.append(
            {
                "citation_key": entry.citation_key,
                "status": entry.status,
                "starter_entry": is_starter_lock_entry(entry),
                "current_authority_source": entry.authority.get("source"),
                "current_bibtex_source_kind": entry.bibtex.get("source_kind"),
                "query": query.to_dict(),
                "recommended_sources": item_sources,
                "discovery_searches": [google_scholar_discovery_search(query)],
                "scholar_bridge_command": _scholar_bridge_command(
                    lock_path=lock_path,
                    citation_key=entry.citation_key,
                    cache_root=cache_root,
                    prefer_cache=prefer_cache,
                    write_lock=write_lock,
                    fetch_official_bibtex=fetch_official_bibtex,
                ),
                "command": _monitor_command(
                    lock_path=lock_path,
                    citation_key=entry.citation_key,
                    sources=item_sources,
                    cache_root=cache_root,
                    prefer_cache=prefer_cache,
                    write_lock=write_lock,
                    fetch_official_bibtex=fetch_official_bibtex,
                ),
            }
        )
    selected_items = items[:max_entries] if max_entries is not None else items
    truncated = items[len(selected_items):]
    for item in truncated:
        skipped.append({"citation_key": item["citation_key"], "status": item["status"], "reason": "max_entries"})
    unverified_skipped = [item for item in skipped if item["reason"] == "unverified_starter_entry"]
    return {
        "schema_version": "refgate.official_monitor.v1",
        "lock": str(lock_path),
        "entry_count": len(lockfile.entries),
        "monitor_count": len(selected_items),
        "skipped_count": len(skipped),
        "starter_monitor_count": sum(1 for item in selected_items if item.get("starter_entry")),
        "unverified_skipped_count": len(unverified_skipped),
        "max_entries_skipped_count": len(truncated),
        "items": selected_items,
        "skipped": skipped,
    }


def run_official_monitor(
    lock_path: str | Path,
    *,
    sources: list[str] | None = None,
    cache_root: str | Path = ".refgate/cache",
    prefer_cache: bool = False,
    write_lock: str | Path | None = None,
    fetch_official_bibtex: bool = True,
    max_entries: int | None = None,
    live: bool = False,
) -> dict[str, Any]:
    plan = build_official_monitor_plan(
        lock_path,
        sources=sources,
        cache_root=cache_root,
        prefer_cache=prefer_cache,
        write_lock=write_lock,
        fetch_official_bibtex=fetch_official_bibtex,
        max_entries=max_entries,
    )
    next_actions = [
        {
            "code": "CHECK_OFFICIAL_RECORD",
            "kind": "live_reference_check",
            "citation_key": item["citation_key"],
            "sources": item["recommended_sources"],
            "command": item["command"],
            "discovery_searches": item.get("discovery_searches", []),
            "scholar_bridge_command": item.get("scholar_bridge_command"),
            "network_required": True,
            "writes_files": bool(write_lock),
            "requires_review": False,
        }
        for item in plan["items"]
    ]
    blocking: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    reference_check: dict[str, Any] | None = None
    unverified_keys = [item["citation_key"] for item in plan["skipped"] if item["reason"] == "unverified_starter_entry"]
    if unverified_keys:
        warnings.append(
            {
                "code": "OFFICIAL_MONITOR_ENTRIES_NOT_CHECKED",
                "message": (
                    f"{len(unverified_keys)} of {plan['entry_count']} entries were not checked: they are starter "
                    "entries with no preprint identifier, so the monitor has no preprint record to follow. "
                    "Resolve them with reference-check or resolver-assist."
                ),
                "count": len(unverified_keys),
                "citation_key_sample": unverified_keys[:10],
            }
        )
    if plan["max_entries_skipped_count"]:
        warnings.append(
            {
                "code": "OFFICIAL_MONITOR_MAX_ENTRIES_REACHED",
                "message": f"{plan['max_entries_skipped_count']} monitorable entries were left out by --max-entries.",
                "count": plan["max_entries_skipped_count"],
            }
        )
    if plan["monitor_count"] == 0 and unverified_keys:
        # Nothing was checked while unverified entries exist: reporting success
        # here would read as "no published versions found".
        blocking.append(
            {
                "code": "OFFICIAL_MONITOR_NOTHING_CHECKED",
                "message": f"0 of {plan['entry_count']} lock entries were checked for official records.",
                "count": len(unverified_keys),
                "citation_key_sample": unverified_keys[:10],
            }
        )
    if live and plan["items"]:
        citation_keys = [item["citation_key"] for item in plan["items"]]
        selected_sources = sorted({source for item in plan["items"] for source in item["recommended_sources"]})
        reference_check = run_reference_check(
            lock_path,
            live=True,
            sources=selected_sources,
            cache_root=cache_root,
            prefer_cache=prefer_cache,
            write_lock=write_lock,
            fetch_official_bibtex=fetch_official_bibtex,
            citation_keys=citation_keys,
        )
        blocking.extend(reference_check["blocking_issues"])
        next_actions = reference_check.get("next_actions", [])
        not_run = [issue for issue in reference_check["blocking_issues"] if issue.get("code") == "REFERENCE_LIVE_LOOKUP_NOT_RUN"]
        not_run_keys = sorted({issue.get("citation_key", "") for issue in not_run})
        if not_run:
            sources_not_run = sorted({issue.get("source", "") for issue in not_run})
            warnings.append(
                {
                    "code": "OFFICIAL_MONITOR_LOOKUPS_NOT_RUN",
                    "message": (
                        f"{len(not_run)} source lookups for {len(not_run_keys)} of {plan['monitor_count']} monitored "
                        f"entries made no request ({', '.join(sources_not_run)}): these sources need an official "
                        "record URL and cannot search by title, so no published version was looked for."
                    ),
                    "count": len(not_run),
                    "citation_key_sample": not_run_keys[:10],
                }
            )
    return {
        "ok": not blocking,
        "plan": plan,
        "reference_check": reference_check,
        "blocking_issues": blocking,
        "warnings": warnings,
        "live_lookup_summary": reference_check.get("live_lookup_summary") if reference_check else None,
        "next_actions": next_actions,
    }
