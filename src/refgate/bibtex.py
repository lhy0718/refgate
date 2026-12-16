from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterator
from typing import Any


ENTRY_RE = re.compile(r"@\s*(?P<type>\w+)\s*\{\s*(?P<key>[^,\s]+)\s*,(?P<body>.*)\}\s*$", re.DOTALL)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_bibtex_entry(text: str) -> dict[str, str]:
    match = ENTRY_RE.search(text.strip())
    if not match:
        head = re.match(r"@\s*\w+\s*\{\s*([^,\s]+)", text.strip())
        where = f" near citation key {head.group(1)!r}" if head else ""
        raise ValueError(f"Could not parse BibTeX entry{where}")
    fields = {"entry_type": match.group("type").lower(), "citation_key": match.group("key").strip()}
    body = match.group("body")
    fields.update(_parse_fields(body))
    return fields


def _parse_value(body: str, index: int) -> tuple[str, int]:
    parts: list[str] = []
    length = len(body)
    while index < length:
        while index < length and body[index].isspace():
            index += 1
        value_start = index
        if index < length and body[index] == "{":
            depth = 0
            while index < length:
                char = body[index]
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        index += 1
                        break
                index += 1
        elif index < length and body[index] == '"':
            index += 1
            escaped = False
            while index < length:
                char = body[index]
                if char == '"' and not escaped:
                    index += 1
                    break
                escaped = char == "\\" and not escaped
                if char != "\\":
                    escaped = False
                index += 1
        else:
            while index < length and body[index] not in ",\n#":
                index += 1
        parts.append(clean_bibtex_value(body[value_start:index]))
        while index < length and body[index].isspace():
            index += 1
        if index < length and body[index] == "#":
            index += 1
            continue
        break
    return "".join(parts), index


def _parse_fields(body: str, string_macros: dict[str, str] | None = None) -> dict[str, str]:
    string_macros = {key.lower(): value for key, value in (string_macros or {}).items()}
    fields: dict[str, str] = {}
    index = 0
    length = len(body)
    while index < length:
        while index < length and body[index] in " \t\r\n,":
            index += 1
        name_start = index
        while index < length and re.match(r"[A-Za-z0-9_-]", body[index]):
            index += 1
        if index == name_start:
            break
        name = body[name_start:index].lower()
        while index < length and body[index].isspace():
            index += 1
        if index >= length or body[index] != "=":
            break
        index += 1
        value, index = _parse_value(body, index)
        fields[name] = string_macros.get(value.lower(), value)
        while index < length and body[index] != ",":
            if not body[index].isspace():
                break
            index += 1
        if index < length and body[index] == ",":
            index += 1
    return fields


def clean_bibtex_value(value: str) -> str:
    value = value.strip().rstrip(",").strip()
    if (value.startswith("{") and value.endswith("}")) or (value.startswith('"') and value.endswith('"')):
        value = value[1:-1]
    return re.sub(r"\s+", " ", value).strip()


def normalize_bibtex_fields(entry: dict[str, str]) -> dict[str, str]:
    normalized = dict(entry)

    doi = normalized.get("doi", "").strip()
    if doi:
        doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi, flags=re.IGNORECASE)
        doi = re.sub(r"^doi:\s*", "", doi, flags=re.IGNORECASE)
        normalized["doi"] = doi.strip().lower()

    if "pages" in normalized:
        pages = normalized["pages"].strip()
        pages = pages.replace("—", "-").replace("–", "-")
        pages = re.sub(r"\s*--+\s*", "--", pages)
        pages = re.sub(r"(?<!-)\s*-\s*(?!-)", "--", pages)
        normalized["pages"] = pages

    if "url" in normalized:
        normalized["url"] = normalized["url"].strip()

    if "publisher" in normalized:
        publisher = re.sub(r"\s+", " ", normalized["publisher"]).strip()
        publisher_aliases = {
            "association for computing machinery": "ACM",
            "acm": "ACM",
            "ieee": "IEEE",
            "ieee computer society": "IEEE Computer Society",
            "springer": "Springer",
            "springer nature": "Springer Nature",
            "elsevier": "Elsevier",
        }
        normalized["publisher"] = publisher_aliases.get(publisher.lower(), publisher)

    return normalized


_CASE_INSENSITIVE_SEMANTIC_FIELDS = {
    "address",
    "author",
    "booktitle",
    "editor",
    "howpublished",
    "institution",
    "journal",
    "organization",
    "publisher",
    "school",
    "series",
    "title",
}


def _semantic_bibtex_value(field: str, value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = re.sub(r"(?<!\\)[{}]", "", normalized)
    if field in _CASE_INSENSITIVE_SEMANTIC_FIELDS:
        normalized = normalized.casefold()
    return normalized


def bibtex_semantic_fields(text: str) -> dict[str, str]:
    """Return metadata used to compare BibTeX entries independent of serialization."""

    entry = normalize_bibtex_fields(parse_bibtex_entry(text))
    semantic = {"entry_type": entry["entry_type"].lower()}
    for field, value in entry.items():
        if field in {"entry_type", "citation_key"}:
            continue
        semantic[field] = _semantic_bibtex_value(field, value)
    return semantic


def bibtex_semantic_sha256(text: str) -> str:
    payload = json.dumps(
        bibtex_semantic_fields(text),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha256_text(payload)


def bibtex_entries_semantically_equal(left: str, right: str) -> bool:
    return bibtex_semantic_fields(left) == bibtex_semantic_fields(right)


def rekey_bibtex_entry(text: str, citation_key: str) -> str:
    match = ENTRY_RE.search(text.strip())
    if not match:
        head = re.match(r"@\s*\w+\s*\{\s*([^,\s]+)", text.strip())
        where = f" near citation key {head.group(1)!r}" if head else ""
        raise ValueError(f"Could not parse BibTeX entry{where}")
    return f"@{match.group('type')}{{{citation_key},{match.group('body')}}}\n"


def iter_bibtex_entry_bounds(text: str) -> Iterator[tuple[int, int]]:
    """Yield ``(start, end)`` offsets for each BibTeX entry in ``text``.

    Each entry ends at its own balanced closing brace rather than at the next
    ``@``. BibTeX ignores everything between entries, so comment lines and prose
    there belong to no entry and must not be absorbed by the preceding one.
    An entry whose braces never balance runs to the end of the text.
    """
    for match in re.finditer(r"@\s*\w+\s*\{", text):
        depth = 0
        end = len(text)
        for index in range(match.end() - 1, len(text)):
            char = text[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        yield match.start(), end


def split_bibtex_entries(text: str) -> list[str]:
    """Split a .bib file into entry texts, dropping the prose between them."""
    return [text[start:end].strip() for start, end in iter_bibtex_entry_bounds(text)]


def _parse_string_macro(entry_text: str) -> tuple[str, str] | None:
    match = re.search(r"@\s*string\s*\{(?P<body>.*)\}\s*$", entry_text.strip(), re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    fields = _parse_fields(match.group("body"))
    if not fields:
        return None
    key, value = next(iter(fields.items()))
    return key.lower(), value


def parse_bibtex_file(text: str) -> dict[str, dict[str, str]]:
    parsed: dict[str, dict[str, str]] = {}
    string_macros: dict[str, str] = {}
    for entry_text in split_bibtex_entries(text):
        kind = re.match(r"@\s*(\w+)", entry_text)
        entry_kind = kind.group(1).lower() if kind else ""
        if entry_kind == "string":
            macro = _parse_string_macro(entry_text)
            if macro:
                string_macros[macro[0]] = macro[1]
            continue
        if entry_kind in {"comment", "preamble"}:
            continue
        entry = parse_bibtex_entry(entry_text)
        entry.update(_parse_fields(ENTRY_RE.search(entry_text.strip()).group("body"), string_macros))  # type: ignore[union-attr]
        entry = normalize_bibtex_fields(entry)
        parsed[entry["citation_key"]] = entry
    return parsed


_ARXIV_ID_PATTERN = r"(?P<id>\d{4}\.\d{4,5}(?:v\d+)?|[A-Za-z.-]+/\d{7}(?:v\d+)?)"


def arxiv_id_from_bib_fields(fields: dict[str, Any]) -> str | None:
    """Return the arXiv identifier a BibTeX entry carries, if any.

    BibTeX writes it in several places: ``eprint`` (with ``archivePrefix``),
    an arxiv.org URL, a DataCite DOI ``10.48550/arXiv.<id>``, or a
    ``journal``/``howpublished`` string such as ``arXiv preprint arXiv:<id>``.
    """
    eprint = str(fields.get("eprint") or "").strip()
    archive = str(fields.get("archiveprefix") or fields.get("eprinttype") or "").strip().lower()
    if eprint and (not archive or archive == "arxiv"):
        match = re.search(_ARXIV_ID_PATTERN, eprint)
        if match:
            return match.group("id")
    url = str(fields.get("url") or "")
    match = re.search(r"arxiv\.org/(?:abs|pdf)/" + _ARXIV_ID_PATTERN, url, flags=re.IGNORECASE)
    if match:
        return match.group("id").removesuffix(".pdf")
    doi = str(fields.get("doi") or "")
    match = re.search(r"10\.48550/arxiv\." + _ARXIV_ID_PATTERN, doi, flags=re.IGNORECASE)
    if match:
        return match.group("id")
    if str(fields.get("journal") or "").strip().lower() == "corr":
        match = re.search(r"abs/" + _ARXIV_ID_PATTERN, str(fields.get("volume") or ""))
        if match:
            return match.group("id")
    for name in ("journal", "howpublished", "note", "booktitle", "publisher"):
        value = str(fields.get(name) or "")
        match = re.search(r"arxiv(?:\s+preprint)?\s*(?:arxiv)?\s*:?\s*" + _ARXIV_ID_PATTERN, value, flags=re.IGNORECASE)
        if match:
            return match.group("id")
    return None
