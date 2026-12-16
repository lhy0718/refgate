from __future__ import annotations

from dataclasses import dataclass
import re
from pathlib import Path

from .models import AuditIssue


MAX_TEX_INCLUDE_DEPTH = 20


@dataclass(frozen=True)
class TexSource:
    path: Path
    display_path: str
    text: str


@dataclass(frozen=True)
class TexDocument:
    root: Path
    sources: list[TexSource]
    issues: list[AuditIssue]

    @property
    def combined_text(self) -> str:
        return "\n\n".join(source.text for source in self.sources)


def strip_tex_comment(line: str) -> str:
    """Return the line up to its first unescaped ``%``."""
    escaped = False
    for index, char in enumerate(line):
        if char == "%" and not escaped:
            return line[:index]
        escaped = char == "\\" and not escaped
        if char != "\\":
            escaped = False
    return line


@dataclass(frozen=True)
class IncludeTarget:
    target: str
    line: int


def _include_targets(text: str) -> list[IncludeTarget]:
    targets: list[IncludeTarget] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = strip_tex_comment(raw_line)
        for match in re.finditer(r"\\(?:input|include)\s*\{([^{}]+)\}", line):
            target = match.group(1).strip()
            if target:
                targets.append(IncludeTarget(target=target, line=line_number))
    return targets


def is_dynamic_include_target(target: str) -> bool:
    """True when the include path is only known at TeX run time.

    ``\\input{#1}`` inside a macro definition, or ``\\input{\\figdir/x}``,
    names a macro parameter or another macro; no file of that literal name
    exists or is meant to.
    """
    return "#" in target or "\\" in target


def _resolve_include(root_dir: Path, target: str) -> Path:
    path = Path(target)
    if not path.suffix:
        path = path.with_suffix(".tex")
    if path.is_absolute():
        return path
    return root_dir / path


def load_tex_document(
    tex_path: str | Path,
    *,
    submission: bool = False,
    max_depth: int = MAX_TEX_INCLUDE_DEPTH,
) -> TexDocument:
    root = Path(tex_path)
    root_dir = root.parent
    sources: list[TexSource] = []
    issues: list[AuditIssue] = []
    visiting: set[Path] = set()
    visited: set[Path] = set()

    def severity() -> str:
        return "blocking" if submission else "warning"

    def display(path: Path) -> str:
        try:
            return str(path.relative_to(root_dir))
        except ValueError:
            return str(path)

    def visit(path: Path, depth: int, included_from: str | None = None) -> None:
        resolved = path.resolve(strict=False)
        if depth > max_depth:
            issues.append(
                AuditIssue(
                    code="TEX_INCLUDE_DEPTH_EXCEEDED",
                    message="TeX include recursion exceeded the configured depth limit.",
                    severity=severity(),
                    evidence=[display(path), str(max_depth)],
                )
            )
            return
        if resolved in visiting:
            issues.append(
                AuditIssue(
                    code="TEX_INCLUDE_CYCLE",
                    message="TeX include graph contains a cycle.",
                    severity=severity(),
                    evidence=[display(path)],
                )
            )
            return
        if resolved in visited:
            return
        if not path.exists():
            evidence = [display(path)]
            if included_from:
                evidence.append(f"included from {included_from}")
            issues.append(
                AuditIssue(
                    code="TEX_INCLUDE_MISSING",
                    message=f"Referenced TeX include file is missing: {display(path)}"
                    + (f" (included from {included_from})." if included_from else "."),
                    severity=severity(),
                    evidence=evidence,
                )
            )
            return

        visiting.add(resolved)
        text = path.read_text(encoding="utf-8")
        sources.append(TexSource(path=path, display_path=display(path), text=text))
        source_display = display(path)
        for include in _include_targets(text):
            location = f"{source_display}:{include.line}"
            if is_dynamic_include_target(include.target):
                # Not a file reference Refgate can follow; the file it names at
                # TeX run time is reported by LaTeX itself if it is missing.
                issues.append(
                    AuditIssue(
                        code="TEX_INCLUDE_UNRESOLVABLE",
                        message=f"TeX include argument {{{include.target}}} at {location} uses a macro or macro parameter and was not followed.",
                        severity="warning",
                        evidence=[include.target, location],
                    )
                )
                continue
            visit(_resolve_include(root_dir, include.target), depth + 1, included_from=location)
        visiting.remove(resolved)
        visited.add(resolved)

    visit(root, 0)
    return TexDocument(root=root, sources=sources, issues=issues)


def load_tex_documents(
    tex_paths: list[str | Path],
    *,
    submission: bool = False,
    max_depth: int = MAX_TEX_INCLUDE_DEPTH,
) -> TexDocument:
    """Load multiple standalone TeX roots and return their source union."""

    if not tex_paths:
        raise ValueError("At least one TeX root is required")

    documents = [
        load_tex_document(path, submission=submission, max_depth=max_depth)
        for path in tex_paths
    ]
    sources: list[TexSource] = []
    issues: list[AuditIssue] = []
    seen: set[Path] = set()
    for document in documents:
        issues.extend(document.issues)
        for source in document.sources:
            resolved = source.path.resolve(strict=False)
            if resolved in seen:
                continue
            seen.add(resolved)
            sources.append(source)
    return TexDocument(root=documents[0].root, sources=sources, issues=issues)
