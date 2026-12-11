#!/usr/bin/env python3
"""Build a static docs site from an explicit opt-in allowlist.

Fails closed. A repository publishes nothing unless ``docs/wiki-manifest.yml``
exists, sets ``publish: true``, and lists paths. ``docs/NO-PUBLISH`` (anywhere
under ``docs/``) refuses the build even when a manifest is present. A root
``mkdocs.yml`` is not an allowlist and is ignored.

The build copies only the listed Markdown into a staging tree and runs MkDocs
there, so unlisted files under ``docs/`` cannot enter the HTML.

    python3 scripts/docs-site/build_docs_site.py --root . --output docs-site-dist
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

MANIFEST_NAME = "wiki-manifest.yml"
MARKER_NAME = "NO-PUBLISH"
ALLOWED_KEYS = frozenset({"version", "publish", "site_name", "include"})
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
# MkDocs treats these docs-root names as the site index. A generated index.md
# beside any of them makes `mkdocs build --strict` fail.
ROOT_INDEX_NAMES = frozenset(
    {"index.md", "index.markdown", "readme.md", "readme.markdown"}
)
DEFAULT_SITE_NAME = "Project docs"
MKDOCS_SPEC = "mkdocs==1.6.1"


class AllowlistError(Exception):
    """The repository did not opt in, or the opt-in is not safe to build."""


@dataclass(frozen=True)
class Allowlist:
    site_name: str
    # Repo-relative posix path under docs/, and the resolved source file.
    files: tuple[tuple[str, Path], ...]


def _load_manifest(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AllowlistError(f"cannot read {path}: {exc}") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise AllowlistError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise AllowlistError(f"{path} must be a mapping")
    unknown = sorted(set(data) - ALLOWED_KEYS)
    if unknown:
        raise AllowlistError(
            f"{path} has unsupported keys {unknown}; "
            "the allowlist cannot set docs_dir or publish the whole tree"
        )
    return data


def _markdown_rel(docs: Path, source: Path) -> str:
    docs_real = docs.resolve()
    real = source.resolve()
    try:
        rel = real.relative_to(docs_real)
    except ValueError as exc:
        raise AllowlistError(
            f"refusing {source}: resolved path is outside {docs_real}"
        ) from exc
    if not real.is_file():
        raise AllowlistError(f"refusing {source}: not a regular file")
    if real.suffix.lower() not in MARKDOWN_SUFFIXES:
        raise AllowlistError(f"refusing {source}: only Markdown files are published")
    if real.name == MARKER_NAME or real.name == MANIFEST_NAME:
        raise AllowlistError(f"refusing {source}: not a publishable page")
    return rel.as_posix()


def _check_entry(docs: Path, entry: str) -> None:
    if not isinstance(entry, str) or entry.strip() == "":
        raise AllowlistError(f"include entry must be a non-empty path, got {entry!r}")
    if "\\" in entry:
        raise AllowlistError(f"include entry must use forward slashes: {entry!r}")
    if any(ch in entry for ch in "*?[]"):
        raise AllowlistError(
            f"include entry {entry!r} contains a glob; list paths explicitly"
        )
    rel = entry.strip()
    if rel.startswith("/"):
        raise AllowlistError(f"include entry must be relative to docs/: {entry!r}")
    if rel.startswith("docs/"):
        rel = rel[len("docs/") :]
    parts = Path(rel).parts
    if not parts or rel in {".", "./"}:
        raise AllowlistError(
            "include entry '.' would publish all of docs/; list each path"
        )
    if any(part in {"", ".", ".."} for part in parts):
        raise AllowlistError(f"include entry escapes docs/: {entry!r}")


def _expand_entry(docs: Path, entry: str) -> list[tuple[str, Path]]:
    _check_entry(docs, entry)
    rel = entry.strip()
    if rel.startswith("docs/"):
        rel = rel[len("docs/") :]
    candidate = docs.joinpath(*Path(rel).parts)
    if not candidate.exists() and not candidate.is_symlink():
        raise AllowlistError(f"include entry does not exist: {entry}")
    resolved = candidate.resolve()
    docs_real = docs.resolve()
    if resolved == docs_real or not _is_inside(docs_real, resolved):
        raise AllowlistError(
            f"include entry {entry!r} is not a path inside docs/"
        )
    if resolved.is_dir():
        found: list[tuple[str, Path]] = []
        for path in sorted(resolved.rglob("*")):
            if path.name == MARKER_NAME:
                raise AllowlistError(
                    f"{MARKER_NAME} under {entry} blocks the build"
                )
            if not path.is_file():
                continue
            if path.suffix.lower() not in MARKDOWN_SUFFIXES:
                continue
            target = path.resolve()
            if not _is_inside(resolved, target):
                raise AllowlistError(
                    f"refusing {entry}: {path.name} resolves outside that directory"
                )
            found.append((_markdown_rel(docs, path), target))
        if not found:
            raise AllowlistError(f"include directory has no Markdown files: {entry}")
        return found
    return [(_markdown_rel(docs, candidate), resolved)]


def _is_inside(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _find_markers(docs: Path) -> list[Path]:
    markers = []
    if (docs / MARKER_NAME).exists() or (docs / MARKER_NAME).is_symlink():
        markers.append(docs / MARKER_NAME)
    for path in docs.rglob(MARKER_NAME):
        if path not in markers:
            markers.append(path)
    return markers


def validate_allowlist(root: Path) -> Allowlist:
    """Return the opt-in pages, or raise AllowlistError (fail closed)."""
    root = root.resolve()
    docs = root / "docs"
    manifest = docs / MANIFEST_NAME
    if docs.is_dir():
        markers = _find_markers(docs)
        if markers:
            listed = ", ".join(str(path.relative_to(root)) for path in markers)
            raise AllowlistError(
                f"{MARKER_NAME} marker present ({listed}); refusing to build"
            )
    if not manifest.is_file():
        raise AllowlistError(
            "docs/wiki-manifest.yml is missing; docs are not published "
            "unless this file opts in. A docs/ tree is never published by default."
        )
    data = _load_manifest(manifest)
    if data.get("version") != 1:
        raise AllowlistError("docs/wiki-manifest.yml version must be 1")
    if data.get("publish") is not True:
        raise AllowlistError(
            "docs/wiki-manifest.yml publish must be boolean true; "
            "refusing to build"
        )
    site_name = data.get("site_name", DEFAULT_SITE_NAME)
    if not isinstance(site_name, str) or site_name.strip() == "":
        raise AllowlistError("site_name must be a non-empty string")
    if any(ord(ch) < 32 for ch in site_name):
        raise AllowlistError("site_name must not contain control characters")
    include = data.get("include")
    if not isinstance(include, list) or len(include) == 0:
        raise AllowlistError("include must be a non-empty list of paths under docs/")
    normalized: list[str] = []
    for entry in include:
        if not isinstance(entry, str) or entry.strip() == "":
            raise AllowlistError(
                f"include entry must be a path string, got {entry!r}"
            )
        rel = entry.strip()
        if rel.startswith("docs/"):
            rel = rel[len("docs/") :]
        normalized.append(rel)
    if len(normalized) != len(set(normalized)):
        raise AllowlistError("include has duplicate entries")
    files: dict[str, Path] = {}
    for entry in normalized:
        for rel, source in _expand_entry(docs, entry):
            files.setdefault(rel, source)
    if not files:
        raise AllowlistError("include resolved to no Markdown files")
    ordered = tuple(sorted(files.items()))
    return Allowlist(site_name=site_name.strip(), files=ordered)


def _root_index_names(plan: Allowlist) -> list[str]:
    return [rel for rel, _source in plan.files if "/" not in rel and rel.lower() in ROOT_INDEX_NAMES]


def _markdown_label(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _markdown_dest(rel: str) -> str:
    return "<" + rel.replace(">", "%3E") + ">"


def _stage(plan: Allowlist, staged_docs: Path) -> None:
    staged_docs.mkdir(parents=True, exist_ok=True)
    for rel, source in plan.files:
        dest = staged_docs.joinpath(*Path(rel).parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    indexes = _root_index_names(plan)
    if len(indexes) > 1:
        raise AllowlistError(
            "include lists more than one docs-root index "
            f"({', '.join(indexes)}); keep a single index.md or README.md"
        )
    if indexes:
        return
    index = staged_docs / "index.md"
    heading = _markdown_label(plan.site_name).replace("#", "\\#")
    lines = [
        f"# {heading}",
        "",
        "Pages listed in `docs/wiki-manifest.yml`:",
        "",
    ]
    for rel, _source in plan.files:
        title = Path(rel).stem.replace("-", " ").replace("_", " ")
        lines.append(f"- [{_markdown_label(title)}]({_markdown_dest(rel)})")
    lines.append("")
    index.write_text("\n".join(lines), encoding="utf-8")


def _refuse_output(root: Path, output: Path) -> Path:
    root = root.resolve()
    docs = (root / "docs").resolve()
    dest = output if output.is_absolute() else (Path.cwd() / output)
    dest = dest.resolve()
    if dest == root or dest == docs or _is_inside(docs, dest) or _is_inside(dest, docs):
        raise AllowlistError(
            f"output {dest} must be a directory outside the repository docs/ tree"
        )
    return dest


def render_config(site_name: str) -> str:
    payload = {
        "site_name": site_name,
        "docs_dir": "docs",
        "theme": {"name": "mkdocs"},
        "strict": True,
    }
    return yaml.safe_dump(payload, sort_keys=False)


def build_site(root: Path, output: Path, mkdocs: str = "mkdocs") -> Path:
    """Validate, stage the allowlist, and build HTML. Raises on failure."""
    root = root.resolve()
    plan = validate_allowlist(root)
    dest = _refuse_output(root, output)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="docs-site-") as tmp:
        work = Path(tmp)
        _stage(plan, work / "docs")
        (work / "mkdocs.yml").write_text(render_config(plan.site_name), encoding="utf-8")
        subprocess.run(
            [
                mkdocs,
                "build",
                "--config-file",
                str(work / "mkdocs.yml"),
                "--site-dir",
                str(dest),
                "--strict",
                "--clean",
            ],
            check=True,
            cwd=work,
        )
    if not (dest / "index.html").is_file():
        raise AllowlistError(f"mkdocs produced no index.html in {dest}")
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Repository root")
    parser.add_argument("--output", type=Path, required=True, help="HTML output directory")
    parser.add_argument("--mkdocs", default="mkdocs", help="MkDocs executable")
    args = parser.parse_args(argv)
    try:
        built = build_site(args.root, args.output, args.mkdocs)
    except AllowlistError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"error: mkdocs build failed ({exc.returncode})", file=sys.stderr)
        return 1
    print(f"built {built}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
