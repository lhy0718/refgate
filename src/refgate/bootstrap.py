from __future__ import annotations

from datetime import date
import json
import re
from pathlib import Path
from typing import Any

from .bibtex import arxiv_id_from_bib_fields, parse_bibtex_entry, parse_bibtex_file, sha256_text, split_bibtex_entries
from .claim_audit import update_claim_stub_file_from_sources
from .lockfile import STARTER_AUTHORITY_SOURCE, STARTER_STATUS, is_starter_lock_entry, load_lockfile
from .models import LockEntry, Lockfile
from .tex import load_tex_documents


def _authors(value: str) -> list[str]:
    return [author.strip() for author in re.split(r"\s+and\s+", value) if author.strip()]


def _year(value: str | None) -> int | str | None:
    if not value:
        return None
    return int(value) if value.isdigit() else value


def _short_title(title: str | None, citation_key: str) -> str:
    if not title:
        return citation_key
    return title.split(":", 1)[0].strip() or title[:40].strip()


def starter_lock_entry(citation_key: str, bib_entry: dict[str, Any], raw_text: str, *, checked_at: str) -> LockEntry:
    title = bib_entry.get("title")
    url = bib_entry.get("url") or ""
    return LockEntry(
        citation_key=citation_key,
        short_title=_short_title(title, citation_key),
        status=STARTER_STATUS,
        record={
            "title": title,
            "authors": _authors(bib_entry.get("author", "")),
            "year": _year(bib_entry.get("year")),
            "venue": bib_entry.get("booktitle") or bib_entry.get("journal") or bib_entry.get("howpublished"),
            "doi": bib_entry.get("doi"),
            "arxiv_id": arxiv_id_from_bib_fields(bib_entry),
            "url": url,
            "accessed_at": None,
        },
        authority={
            "source": STARTER_AUTHORITY_SOURCE,
            "record_url": url,
            "record_type": "paper_record",
            "source_priority": 99,
            "bibtex_url": None,
        },
        bibtex={
            "entry_type": bib_entry.get("entry_type", "misc"),
            "citation_key": citation_key,
            "source_kind": "unknown",
            "raw_sha256": sha256_text(raw_text),
            "normalized_sha256": sha256_text(raw_text.strip() + "\n"),
            "field_checks": {
                "title": "present" if title else "missing",
                "first_author": "present" if bib_entry.get("author") else "missing",
                "year": "present" if bib_entry.get("year") else "missing",
                "doi": "present" if bib_entry.get("doi") else "missing",
                "url": "present" if url else "missing",
                "bibtex_source": "missing_provenance",
            },
        },
        resolver={
            "score": 0,
            "blocking_issues": [
                {
                    "code": "MISSING_BIBTEX_PROVENANCE",
                    "message": "Starter lock entry was bootstrapped from BibTeX only and still needs official or fallback provenance.",
                    "citation_key": citation_key,
                }
            ],
            "warnings": [],
            "decision_trace": ["bootstrapped from existing BibTeX without authority verification"],
        },
        checked_at=checked_at,
    )


def _bib_entries_with_raw(bib_text: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    bib_entries = parse_bibtex_file(bib_text)
    raw_entries = {parse_bibtex_entry(entry)["citation_key"]: entry for entry in split_bibtex_entries(bib_text)}
    return bib_entries, raw_entries


def _write_lock(lockfile: Lockfile, output_path: str | Path) -> None:
    Path(output_path).write_text(json.dumps(lockfile.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def bootstrap_lock_from_bib(
    bib_path: str | Path,
    output_path: str | Path,
    *,
    project: str | None = None,
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Create a blocking starter lockfile from an existing BibTeX file.

    This is the generic onboarding path for manuscript repositories that have
    only `.tex` and `.bib`. Entries are intentionally marked as missing
    provenance so they cannot pass submission until resolved through Refgate.
    """

    bib_text = Path(bib_path).read_text(encoding="utf-8")
    bib_entries, raw_entries = _bib_entries_with_raw(bib_text)
    checked = checked_at or date.today().isoformat()
    entries = [
        starter_lock_entry(citation_key, bib_entry, raw_entries.get(citation_key, ""), checked_at=checked)
        for citation_key, bib_entry in sorted(bib_entries.items())
    ]

    lockfile = Lockfile(project=project, generated_at=checked, entries=entries)
    _write_lock(lockfile, output_path)
    return {
        "bib": str(bib_path),
        "output": str(output_path),
        "entries": len(entries),
        "status": "starter_lock_requires_resolution",
    }


def refresh_starter_lock_entries(
    bib_path: str | Path,
    lock_path: str | Path,
    *,
    checked_at: str | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """Bring bootstrap-only lock entries back in line with the BibTeX file.

    Only entries that are still starter copies (see ``is_starter_lock_entry``)
    are touched: a stale one is rebuilt from the current BibTeX entry, a BibTeX
    entry with no lock entry gets a new starter entry, and a starter entry whose
    BibTeX entry was removed is dropped. Entries with any resolved provenance
    are left exactly as they are, so their mismatches still reach the audit.
    """
    bib_text = Path(bib_path).read_text(encoding="utf-8")
    bib_entries, raw_entries = _bib_entries_with_raw(bib_text)
    lockfile = load_lockfile(lock_path)
    checked = checked_at or date.today().isoformat()
    refreshed: list[str] = []
    added: list[str] = []
    removed: list[str] = []
    entries: list[LockEntry] = []
    seen: set[str] = set()
    for entry in lockfile.entries:
        seen.add(entry.citation_key)
        if not is_starter_lock_entry(entry):
            entries.append(entry)
            continue
        bib_entry = bib_entries.get(entry.citation_key)
        if bib_entry is None:
            removed.append(entry.citation_key)
            continue
        raw_text = raw_entries.get(entry.citation_key, "")
        if entry.bibtex.get("raw_sha256") == sha256_text(raw_text):
            entries.append(entry)
            continue
        entries.append(starter_lock_entry(entry.citation_key, bib_entry, raw_text, checked_at=checked))
        refreshed.append(entry.citation_key)
    for citation_key, bib_entry in sorted(bib_entries.items()):
        if citation_key in seen:
            continue
        entries.append(starter_lock_entry(citation_key, bib_entry, raw_entries.get(citation_key, ""), checked_at=checked))
        added.append(citation_key)
    changed = bool(refreshed or added or removed)
    if changed and write:
        entries.sort(key=lambda item: item.citation_key)
        _write_lock(
            Lockfile(
                schema_version=lockfile.schema_version,
                project=lockfile.project,
                generated_at=lockfile.generated_at,
                entries=entries,
                audit_policy=lockfile.audit_policy,
            ),
            lock_path,
        )
    return {
        "lock": str(lock_path),
        "bib": str(bib_path),
        "changed": changed,
        "written": changed and write,
        "refreshed": refreshed,
        "added": added,
        "removed": removed,
    }


def bootstrap_paper(
    tex_path: str | Path,
    bib_path: str | Path,
    lock_output: str | Path,
    claims_output: str | Path,
    *,
    project: str | None = None,
    extra_tex: list[str | Path] | None = None,
    submission: bool = False,
) -> dict[str, Any]:
    lock_result = bootstrap_lock_from_bib(bib_path, lock_output, project=project)
    tex_document = load_tex_documents([tex_path, *(extra_tex or [])], submission=submission)
    stubs = update_claim_stub_file_from_sources(
        [{"source_file": source.display_path, "text": source.text} for source in tex_document.sources],
        claims_output,
    )
    return {
        "tex": str(tex_path),
        "tex_sources": [source.display_path for source in tex_document.sources],
        "tex_warnings": [issue.to_dict() for issue in tex_document.issues],
        "bib": str(bib_path),
        "lock": lock_result,
        "claims": {
            "output": str(claims_output),
            "created": len(stubs),
            "status": "claim_stubs_require_review",
        },
    }
