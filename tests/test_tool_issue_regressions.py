"""Regression tests for issues found while auditing a paper bibliography.

Every manuscript, bibliography and lockfile here is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from refgate import official_monitor
from refgate.adapters import arxiv as arxiv_adapter
from refgate.adapters import base as adapter_base
from refgate.audit import audit_bibliography_result
from refgate.bootstrap import bootstrap_lock_from_bib
from refgate.claim_audit import audit_tex_bib_consistency
from refgate.cli import main
from refgate.lockfile import load_lockfile, write_lockfile
from refgate.official_monitor import build_official_monitor_plan, run_official_monitor
from refgate.tex import load_tex_document


FIXTURES = Path(__file__).parent / "fixtures"

PREPRINT_BIB = """@misc{alpha2025agents,
  title = {Alpha Agents for Synthetic Planning},
  author = {Doe, Jane and Roe, Rick},
  year = {2025},
  eprint = {2501.00001},
  archivePrefix = {arXiv},
}

@article{beta2025memory,
  title = {Beta Memory Folding},
  author = {Poe, Pat},
  journal = {arXiv preprint arXiv:2502.00002},
  year = {2025},
}

@misc{gamma2025stale,
  title = {Gamma Masking of Stale Observations},
  author = {Moe, Max},
  year = {2025},
  url = {https://arxiv.org/abs/2503.00003v2},
}

@inproceedings{delta2024published,
  title = {Delta Published Results},
  author = {Kay, Kim},
  booktitle = {Proceedings of the Synthetic Conference},
  year = {2024},
  doi = {10.5555/synthetic.0004},
}
"""

PUBLISHED_ONLY_BIB = """@inproceedings{delta2024published,
  title = {Delta Published Results},
  author = {Kay, Kim},
  booktitle = {Proceedings of the Synthetic Conference},
  year = {2024},
  doi = {10.5555/synthetic.0004},
}
"""


def run_cli(capsys, args: list[str]) -> tuple[int, dict]:
    exit_code = main(args)
    return exit_code, json.loads(capsys.readouterr().out)


def paper_audit_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "paper-audit",
        "--tex",
        str(tmp_path / "main.tex"),
        "--bib",
        str(tmp_path / "refs.bib"),
        "--lock",
        str(tmp_path / ".refgate" / "lock.json"),
        "--claims",
        str(tmp_path / ".refgate" / "claims.tsv"),
        "--report",
        str(tmp_path / ".refgate" / "audit.md"),
        "--resolver-output",
        str(tmp_path / ".refgate" / "queries.json"),
        *extra,
        "--json",
    ]


# Issue: TEX_INCLUDE_MISSING false positive for \input{#1} in a macro body.


def test_macro_parameter_include_is_not_reported_as_missing_file(tmp_path):
    (tmp_path / "macros.tex").write_text(
        "\\newcommand{\\MaybeFigure}[2]{%\n"
        "  \\IfFileExists{#1}{\\input{#1}}{\\fbox{#2}}}\n"
        "\\newcommand{\\figdir}{figures}\n"
        "\\input{\\figdir/plot}\n",
        encoding="utf-8",
    )
    root = tmp_path / "main.tex"
    root.write_text("\\input{macros}\nBody text.\n", encoding="utf-8")

    document = load_tex_document(root, submission=True)

    codes = [issue.code for issue in document.issues]
    assert "TEX_INCLUDE_MISSING" not in codes
    unresolvable = [issue for issue in document.issues if issue.code == "TEX_INCLUDE_UNRESOLVABLE"]
    assert [issue.severity for issue in unresolvable] == ["warning", "warning"]
    assert unresolvable[0].evidence == ["#1", "macros.tex:2"]
    assert unresolvable[1].evidence == ["\\figdir/plot", "macros.tex:4"]


# Issue: summary drops the evidence of issues that have no citation key.


def test_missing_include_summary_and_report_name_the_path_and_including_line(tmp_path, capsys):
    (tmp_path / "main.tex").write_text("Intro.\n\n\\input{sections/missing}\n", encoding="utf-8")
    (tmp_path / "refs.bib").write_text(PUBLISHED_ONLY_BIB, encoding="utf-8")
    (tmp_path / ".refgate").mkdir()

    exit_code, payload = run_cli(capsys, paper_audit_args(tmp_path, "--submission"))

    assert exit_code == 1
    summary = next(item for item in payload["blocking_issues"] if item["code"] == "TEX_INCLUDE_MISSING")
    assert summary["evidence_sample"] == ["sections/missing.tex | included from main.tex:3"]
    # The bootstrap section reports the same issue with the same severity as
    # the top-level gate.
    bootstrap_tex = payload["data"]["created"]["bootstrap"]["tex_warnings"]
    assert [issue["severity"] for issue in bootstrap_tex if issue["code"] == "TEX_INCLUDE_MISSING"] == ["blocking"]
    report = (tmp_path / ".refgate" / "audit.md").read_text(encoding="utf-8")
    assert "sections/missing.tex (included from main.tex:3)" in report


# Issue: paper-audit compares an edited .bib with its own stale starter lock.


def test_paper_audit_refreshes_stale_starter_lock_instead_of_reporting_mismatches(tmp_path, capsys):
    (tmp_path / "main.tex").write_text(
        "We cite \\cite{alpha2025agents,beta2025memory,gamma2025stale,delta2024published}.\n",
        encoding="utf-8",
    )
    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    (tmp_path / ".refgate").mkdir()
    first_exit, first = run_cli(capsys, paper_audit_args(tmp_path))
    assert first_exit == 1
    assert "bootstrap" in first["data"]["created"]

    # The author replaces a preprint with its published version.
    bib.write_text(
        PREPRINT_BIB.replace(
            "@misc{alpha2025agents,\n  title = {Alpha Agents for Synthetic Planning},",
            "@inproceedings{alpha2025agents,\n  title = {Alpha Agents for Synthetic Long-Horizon Planning},\n  booktitle = {Proceedings of Machine Learning Research},",
        ).replace("year = {2025},\n  eprint", "year = {2026},\n  eprint"),
        encoding="utf-8",
    )
    second_exit, second = run_cli(capsys, paper_audit_args(tmp_path, "--include-issues"))

    codes = {issue["code"] for issue in second["blocking_issues"] + second["warnings"]}
    assert not {"TITLE_MISMATCH", "YEAR_MISMATCH", "AUTHOR_MISMATCH", "STARTER_LOCK_STALE"} & codes
    refresh = second["data"]["created"]["starter_lock_refresh"]
    assert refresh["refreshed"] == ["alpha2025agents"]
    record = load_lockfile(tmp_path / ".refgate" / "lock.json").by_citation_key()["alpha2025agents"].record
    assert record["title"] == "Alpha Agents for Synthetic Long-Horizon Planning"
    assert record["year"] == 2026
    # Still blocking: the entry has no provenance yet.
    assert second_exit == 1
    assert "NON_PASSING_STATUS" in codes


def test_audit_reports_stale_starter_entry_but_keeps_mismatch_for_resolved_entry(tmp_path):
    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)
    lockfile = load_lockfile(lock_path)
    resolved = lockfile.by_citation_key()["delta2024published"]
    resolved.status = "verified_manual_fallback"
    resolved.authority = {"source": "crossref", "record_url": "https://doi.org/10.5555/synthetic.0004"}
    resolved.bibtex["source_kind"] = "publisher_metadata_manual_normalized"
    resolved.bibtex["fallback_reason"] = "synthetic test"
    write_lockfile(lockfile, lock_path)

    edited = PREPRINT_BIB.replace("Beta Memory Folding", "Beta Memory Folding Revisited").replace(
        "Delta Published Results", "Delta Results, Retitled"
    )
    result = audit_bibliography_result(edited, load_lockfile(lock_path), submission=True)

    by_key = {(issue.code, issue.citation_key): issue for issue in result.issues}
    stale = by_key[("STARTER_LOCK_STALE", "beta2025memory")]
    assert stale.severity == "warning"
    assert stale.evidence == ["TITLE_MISMATCH"]
    assert ("TITLE_MISMATCH", "beta2025memory") not in by_key
    assert by_key[("TITLE_MISMATCH", "delta2024published")].severity == "blocking"


# Issue: monitor-official-records skipped every starter entry and said ok.


def test_monitor_checks_starter_preprint_entries_and_counts_skipped_ones(tmp_path):
    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)

    plan = build_official_monitor_plan(lock_path, sources=["pmlr", "neurips", "acl"])

    assert plan["entry_count"] == 4
    assert [item["citation_key"] for item in plan["items"]] == ["alpha2025agents", "beta2025memory", "gamma2025stale"]
    assert all(item["starter_entry"] for item in plan["items"])
    assert {item["citation_key"]: item["query"]["arxiv_id"] for item in plan["items"]} == {
        "alpha2025agents": "2501.00001",
        "beta2025memory": "2502.00002",
        "gamma2025stale": "2503.00003v2",
    }
    assert plan["items"][0]["recommended_sources"] == ["pmlr", "neurips", "acl"]
    assert plan["skipped"] == [
        {"citation_key": "delta2024published", "status": "missing_bibtex_provenance", "reason": "unverified_starter_entry"}
    ]

    result = run_official_monitor(lock_path, sources=["pmlr"])
    assert result["ok"] is True
    assert result["warnings"][0]["code"] == "OFFICIAL_MONITOR_ENTRIES_NOT_CHECKED"
    assert "1 of 4 entries were not checked" in result["warnings"][0]["message"]


def test_monitor_live_run_passes_starter_preprints_to_reference_check(tmp_path, monkeypatch):
    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)
    calls = []

    def fake_reference_check(lock, **kwargs):
        calls.append(kwargs)
        return {"blocking_issues": [], "next_actions": []}

    monkeypatch.setattr(official_monitor, "run_reference_check", fake_reference_check)

    result = run_official_monitor(lock_path, sources=["pmlr"], live=True)

    assert result["ok"] is True
    assert calls[0]["citation_keys"] == ["alpha2025agents", "beta2025memory", "gamma2025stale"]
    assert calls[0]["sources"] == ["pmlr"]


def test_monitor_that_checks_nothing_on_an_unverified_lock_is_not_ok(tmp_path, capsys):
    bib = tmp_path / "refs.bib"
    bib.write_text(PUBLISHED_ONLY_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)

    exit_code, payload = run_cli(capsys, ["monitor-official-records", "--lock", str(lock_path), "--source", "pmlr", "--json"])

    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["blocking_issues"][0]["code"] == "OFFICIAL_MONITOR_NOTHING_CHECKED"
    assert payload["blocking_issues"][0]["message"] == "0 of 1 lock entries were checked for official records."
    assert payload["data"]["plan"]["monitor_count"] == 0
    assert payload["data"]["plan"]["unverified_skipped_count"] == 1


# Issue: a nonexistent --lock path was treated as an empty lock.


@pytest.mark.parametrize(
    "command",
    [
        ["monitor-official-records"],
        ["reference-check"],
        ["resolver-assist"],
        ["audit-bib", "--bib", str(FIXTURES / "sample.bib")],
    ],
)
def test_missing_lockfile_path_is_an_error(tmp_path, capsys, command):
    missing = tmp_path / "does-not-exist.json"

    exit_code, payload = run_cli(capsys, [*command, "--lock", str(missing), "--json"])

    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["status"] == "lockfile_not_found"
    assert payload["blocking_issues"][0]["code"] == "LOCKFILE_NOT_FOUND"
    assert payload["blocking_issues"][0]["evidence"] == [str(missing)]


def test_write_lock_target_may_still_be_created(tmp_path):
    assert load_lockfile(tmp_path / "new.json", missing_ok=True).entries == []


# Issue: discover --arxiv-id required --title.


def test_discover_arxiv_by_identifier_only(capsys, monkeypatch):
    requested = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return (FIXTURES / "arxiv_exact_id.xml").read_bytes()

    def fake_urlopen(url, timeout):
        requested.append((url, timeout))
        return FakeResponse()

    monkeypatch.setattr(arxiv_adapter, "urlopen", fake_urlopen)

    exit_code, payload = run_cli(capsys, ["discover", "--source", "arxiv", "--arxiv-id", "2601.00001v2", "--live", "--json"])

    assert exit_code == 0
    assert payload["status"] == "candidates_found"
    assert payload["data"]["candidates"][0]["arxiv_id"] == "2601.00001"
    assert "id_list=2601.00001v2" in requested[0][0]


def test_discover_without_title_or_identifier_names_the_accepted_flags(capsys):
    exit_code, payload = run_cli(capsys, ["discover", "--source", "arxiv", "--live", "--json"])

    assert exit_code == 1
    assert payload["blocking_issues"][0]["message"] == "ValueError: --title, --query or --arxiv-id is required"


# Issue: the arXiv adapter used a 20 s timeout and never retried.


def test_arxiv_fetcher_retries_timeouts_with_backoff(monkeypatch):
    attempts = []
    waits = []

    def flaky_fetch(url):
        attempts.append(url)
        if len(attempts) < 3:
            raise TimeoutError("The read operation timed out")
        return "<feed/>"

    monkeypatch.setattr(arxiv_adapter, "_fetch_once", flaky_fetch)
    monkeypatch.setattr(adapter_base, "_sleep", waits.append)

    assert arxiv_adapter._url_fetcher("https://export.arxiv.org/api/query?id_list=1") == "<feed/>"
    assert len(attempts) == 3
    assert waits == [3.0, 6.0]
    assert arxiv_adapter.ARXIV_TIMEOUT_SECONDS > 20


def test_fetch_with_retry_is_bounded_and_skips_permanent_errors():
    waits = []
    calls = []

    def always_timeout():
        calls.append("timeout")
        raise TimeoutError("slow")

    with pytest.raises(TimeoutError):
        adapter_base.fetch_with_retry(always_timeout, attempts=3, backoff_seconds=1, sleep=waits.append)
    assert len(calls) == 3
    assert waits == [1, 2]

    not_found_calls = []

    def not_found():
        not_found_calls.append(1)
        raise HTTPError("https://example.invalid", 404, "Not Found", hdrs=None, fp=None)

    with pytest.raises(HTTPError):
        adapter_base.fetch_with_retry(not_found, attempts=3, sleep=waits.append)
    assert len(not_found_calls) == 1


# Issue: uncited entries and DOI_MISSING were too strict for submission.


def test_uncited_entry_is_a_warning_unless_policy_requires_all_cited():
    tex = "Text \\cite{a}.\n\\nocite{b}\n"
    bib = "@misc{a, title={A}}\n@misc{b, title={B}}\n@misc{c, title={C}}\n"

    default = audit_tex_bib_consistency(tex, bib, submission=True)
    strict = audit_tex_bib_consistency(tex, bib, submission=True, require_all_cited=True)
    everything = audit_tex_bib_consistency("\\nocite{*}\n", bib, submission=True, require_all_cited=True)

    assert [(issue.citation_key, issue.severity) for issue in default] == [("c", "warning")]
    assert [(issue.citation_key, issue.severity) for issue in strict] == [("c", "blocking")]
    assert everything == []


def test_doi_missing_is_not_raised_for_preprints_and_doi_less_venues(tmp_path):
    bib_text = PREPRINT_BIB + """
@inproceedings{epsilon2026pmlr,
  title = {Epsilon in PMLR},
  author = {Lee, Lou},
  booktitle = {Proceedings of the 43rd International Conference on Machine Learning},
  series = {Proceedings of Machine Learning Research},
  publisher = {PMLR},
  year = {2026},
}

@article{zeta2026journal,
  title = {Zeta Journal Article},
  author = {Ng, Noa},
  journal = {Synthetic Journal},
  year = {2026},
}
"""
    bib = tmp_path / "refs.bib"
    bib.write_text(bib_text, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)
    lockfile = load_lockfile(lock_path)

    result = audit_bibliography_result(bib_text, lockfile, submission=True)

    warned = {issue.citation_key for issue in result.issues if issue.code == "DOI_MISSING"}
    noted = {issue.citation_key: issue for issue in result.accepted_provenance_notes if issue.code == "DOI_MISSING"}
    assert warned == {"zeta2026journal"}
    assert set(noted) == {"alpha2025agents", "beta2025memory", "gamma2025stale", "epsilon2026pmlr"}
    assert noted["gamma2025stale"].evidence == ["10.48550/arXiv.2503.00003"]
    assert noted["epsilon2026pmlr"].evidence == ["PMLR"]

    lockfile.audit_policy = {"require_doi": True}
    strict = audit_bibliography_result(bib_text, lockfile, submission=True)
    strict_doi = {issue.citation_key: issue.severity for issue in strict.issues if issue.code == "DOI_MISSING"}
    assert strict_doi == {
        "alpha2025agents": "blocking",
        "beta2025memory": "blocking",
        "gamma2025stale": "blocking",
        "epsilon2026pmlr": "blocking",
        "zeta2026journal": "blocking",
    }


# Issue: official venue sources that cannot search by title made no request,
# and the result read as NO_CANDIDATES ("searched, nothing found").


@pytest.fixture
def no_network(monkeypatch):
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("test attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.mark.parametrize("source", ["pmlr", "neurips", "iclr", "openreview"])
def test_url_only_source_without_record_url_reports_lookup_not_run(tmp_path, capsys, no_network, source):
    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)

    exit_code, payload = run_cli(
        capsys,
        [
            "monitor-official-records",
            "--lock",
            str(lock_path),
            "--source",
            source,
            "--cache-root",
            str(tmp_path / "cache"),
            "--live",
            "--no-fetch-official-bibtex",
            "--json",
        ],
    )

    assert exit_code == 1
    assert payload["ok"] is False
    codes = [issue["code"] for issue in payload["blocking_issues"]]
    assert "NO_CANDIDATES" not in codes
    not_run = [issue for issue in payload["blocking_issues"] if issue["code"] == "REFERENCE_LIVE_LOOKUP_NOT_RUN"]
    assert sorted(issue["citation_key"] for issue in not_run) == ["alpha2025agents", "beta2025memory", "gamma2025stale"]
    assert all(issue["source"] == source and "no request was made" in issue["reason"] for issue in not_run)
    assert payload["data"]["live_lookup_summary"] == {
        source: {"searched": 0, "not_run": 3, "failed": 0, "with_candidates": 0}
    }
    warning_codes = [warning["code"] for warning in payload["warnings"]]
    assert "OFFICIAL_MONITOR_LOOKUPS_NOT_RUN" in warning_codes
    assert any(action["code"] == "PROVIDE_OFFICIAL_RECORD_URL" for action in payload["next_actions"])


def test_searched_source_with_no_match_still_reports_no_candidates(tmp_path, monkeypatch):
    from refgate import reference_check

    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)

    def searched_nothing_found(source, query, **kwargs):
        return {"source": source, "candidate_count": 0, "candidates": [], "cache_paths": ["cache/x.json"], "ok": False}

    monkeypatch.setattr(reference_check, "run_live_smoke", searched_nothing_found)

    result = reference_check.run_reference_check(lock_path, live=True, sources=["crossref"], citation_keys=["alpha2025agents"])

    codes = [issue["code"] for issue in result["blocking_issues"]]
    assert "NO_CANDIDATES" in codes
    assert "REFERENCE_LIVE_LOOKUP_NOT_RUN" not in codes
    assert result["live_lookup_summary"]["crossref"]["searched"] == 1


def test_failed_lookup_replaces_no_candidates(tmp_path, monkeypatch):
    from refgate import reference_check

    bib = tmp_path / "refs.bib"
    bib.write_text(PREPRINT_BIB, encoding="utf-8")
    lock_path = tmp_path / "lock.json"
    bootstrap_lock_from_bib(bib, lock_path)

    def forbidden(source, query, **kwargs):
        raise HTTPError("https://example.invalid", 403, "Forbidden", hdrs=None, fp=None)

    monkeypatch.setattr(reference_check, "run_live_smoke", forbidden)

    result = reference_check.run_reference_check(lock_path, live=True, sources=["openreview"], citation_keys=["alpha2025agents"])

    codes = [issue["code"] for issue in result["blocking_issues"]]
    assert codes == ["REFERENCE_LIVE_LOOKUP_FAILED"]
    assert result["live_lookup_summary"]["openreview"] == {"searched": 0, "not_run": 0, "failed": 1, "with_candidates": 0}
