#!/usr/bin/env python3
"""Allowlist failures and an MkDocs build of the opted-in fixture.

    uv run --python 3.12 --with 'PyYAML>=6,<7' --with 'mkdocs==1.6.1' \
        python -m unittest discover -s tests/docs-site -p 'test_*.py'
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/docs-site/build_docs_site.py"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "opted-in"
WORKFLOW = ROOT / ".github/workflows/docs-site-build.yml"
TEMPLATE = ROOT / "PULL_REQUEST_TEMPLATE.md"

spec = importlib.util.spec_from_file_location("build_docs_site", SCRIPT)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["build_docs_site"] = mod
spec.loader.exec_module(mod)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


MANIFEST = """version: 1
publish: true
site_name: Sample
include:
  - guides/overview.md
"""

PAGE = "# Overview\n\nAllowlisted overview page.\n"


class AllowlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _repo(self, manifest: str | None = MANIFEST, marker: bool = False) -> None:
        _write(self.root / "docs/guides/overview.md", PAGE)
        if manifest is not None:
            _write(self.root / "docs/wiki-manifest.yml", manifest)
        if marker:
            _write(self.root / "docs/NO-PUBLISH", "")

    def test_missing_manifest(self):
        self._repo(manifest=None)
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("wiki-manifest.yml is missing", str(caught.exception))

    def test_marker_without_manifest(self):
        self._repo(manifest=None, marker=True)
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("NO-PUBLISH", str(caught.exception))

    def test_marker_with_valid_manifest(self):
        self._repo(marker=True)
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("NO-PUBLISH", str(caught.exception))

    def test_nested_marker(self):
        self._repo()
        _write(self.root / "docs/ops/NO-PUBLISH", "")
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_publish_false(self):
        self._repo(manifest=MANIFEST.replace("publish: true", "publish: false"))
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("boolean true", str(caught.exception))

    def test_publish_string_rejected(self):
        self._repo(manifest=MANIFEST.replace("publish: true", 'publish: "true"'))
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_empty_include(self):
        self._repo(manifest="version: 1\npublish: true\ninclude: []\n")
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_rejects_whole_tree_and_globs(self):
        for entry in (".", "*", "**/*", "guides/*.md", "/etc/passwd", "../secrets.md"):
            text = f"version: 1\npublish: true\ninclude:\n  - '{entry}'\n"
            self._repo(manifest=text)
            with self.assertRaises(mod.AllowlistError, msg=entry):
                mod.validate_allowlist(self.root)

    def test_rejects_docs_dir_override(self):
        text = MANIFEST + "docs_dir: docs\n"
        self._repo(manifest=text)
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("unsupported keys", str(caught.exception))

    def test_rejects_bad_version(self):
        self._repo(manifest=MANIFEST.replace("version: 1", "version: 2"))
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_rejects_duplicate_include(self):
        text = (
            "version: 1\npublish: true\ninclude:\n"
            "  - guides/overview.md\n  - guides/overview.md\n"
        )
        self._repo(manifest=text)
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_rejects_missing_and_non_markdown(self):
        self._repo(manifest="version: 1\npublish: true\ninclude:\n  - guides/missing.md\n")
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)
        _write(self.root / "docs/guides/notes.txt", "nope")
        self._repo(manifest="version: 1\npublish: true\ninclude:\n  - guides/notes.txt\n")
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_symlink_escape(self):
        outside = self.root / "outside.md"
        outside.write_text("SECRET_OUTSIDE\n", encoding="utf-8")
        self._repo()
        link = self.root / "docs/guides/leak.md"
        link.symlink_to(outside)
        text = "version: 1\npublish: true\ninclude:\n  - guides/leak.md\n"
        self._repo(manifest=text)
        with self.assertRaises(mod.AllowlistError):
            mod.validate_allowlist(self.root)

    def test_directory_include_skips_unlisted_sibling(self):
        self._repo(manifest="version: 1\npublish: true\ninclude:\n  - guides/\n")
        _write(self.root / "docs/ops/internal-only.md", "SENTINEL_DO_NOT_PUBLISH_9f3c\n")
        plan = mod.validate_allowlist(self.root)
        rels = [rel for rel, _src in plan.files]
        self.assertEqual(rels, ["guides/overview.md"])

    def test_directory_symlink_cannot_publish_another_theme(self):
        self._repo(manifest="version: 1\npublish: true\ninclude:\n  - guides/\n")
        _write(self.root / "docs/ops/internal-only.md", "SENTINEL_DO_NOT_PUBLISH_9f3c\n")
        (self.root / "docs/guides/ref.md").symlink_to(
            self.root / "docs/ops/internal-only.md"
        )
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("outside that directory", str(caught.exception))

    def test_non_string_include_is_allowlist_error(self):
        self._repo(manifest="version: 1\npublish: true\ninclude:\n  - name: nested\n")
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("path string", str(caught.exception))

    def test_normalized_duplicates_rejected(self):
        text = (
            "version: 1\npublish: true\ninclude:\n"
            "  - guides/overview.md\n  - docs/guides/overview.md\n"
        )
        self._repo(manifest=text)
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(self.root)
        self.assertIn("duplicate", str(caught.exception))

    def test_valid_file_list(self):
        plan = mod.validate_allowlist(FIXTURE)
        rels = [rel for rel, _src in plan.files]
        self.assertEqual(rels, ["guides/overview.md", "spec/layout.md"])
        self.assertEqual(plan.site_name, "Opt-in fixture")


class BuildTests(unittest.TestCase):
    def test_mkdocs_build_excludes_unlisted_pages(self):
        mkdocs = shutil.which("mkdocs")
        if mkdocs is None:
            self.fail("mkdocs is not on PATH; install mkdocs==1.6.1")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "site"
            built = mod.build_site(FIXTURE, output, mkdocs)
            html = (built / "index.html").read_text(encoding="utf-8")
            self.assertIn("Opt-in fixture", html)
            overview = list(built.rglob("overview/index.html")) or list(
                built.rglob("overview.html")
            )
            layout = list(built.rglob("layout/index.html")) or list(built.rglob("layout.html"))
            self.assertTrue(overview, "allowlisted overview page was not built")
            self.assertTrue(layout, "allowlisted layout page was not built")
            blob = "\n".join(path.read_text(encoding="utf-8") for path in built.rglob("*.html"))
            self.assertIn("Allowlisted overview page.", blob)
            self.assertIn("Allowlisted spec page.", blob)
            self.assertNotIn("SENTINEL_DO_NOT_PUBLISH_9f3c", blob)
            self.assertNotIn("SENTINEL_README_NOT_LISTED", blob)

    def test_readme_allowlist_builds_strict(self):
        mkdocs = shutil.which("mkdocs")
        if mkdocs is None:
            self.fail("mkdocs is not on PATH; install mkdocs==1.6.1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _write(root / "docs/README.md", "# Readme index\n\nListed readme page.\n")
            _write(root / "docs/guides/overview.md", "# Overview\n\nAllowlisted overview page.\n")
            _write(
                root / "docs/wiki-manifest.yml",
                "version: 1\npublish: true\nsite_name: Readme fixture\ninclude:\n"
                "  - README.md\n  - guides/overview.md\n",
            )
            built = mod.build_site(root, Path(tmp) / "site", mkdocs)
            blob = "\n".join(path.read_text(encoding="utf-8") for path in built.rglob("*.html"))
            self.assertIn("Listed readme page.", blob)
            self.assertIn("Allowlisted overview page.", blob)

    def test_index_markdown_allowlist_builds_strict(self):
        mkdocs = shutil.which("mkdocs")
        if mkdocs is None:
            self.fail("mkdocs is not on PATH; install mkdocs==1.6.1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _write(root / "docs/index.markdown", "# Markdown index\n\nListed index page.\n")
            _write(
                root / "docs/wiki-manifest.yml",
                "version: 1\npublish: true\ninclude:\n  - index.markdown\n",
            )
            built = mod.build_site(root, Path(tmp) / "site", mkdocs)
            blob = (built / "index.html").read_text(encoding="utf-8")
            self.assertIn("Listed index page.", blob)

    def test_cli_rejects_missing_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "docs").mkdir(parents=True)
            (root / "docs/readme.md").write_text("# Nope\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--root", str(root), "--output", str(Path(tmp) / "out")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("wiki-manifest.yml is missing", proc.stderr)
            self.assertFalse((Path(tmp) / "out").exists())


class PipelineContractTests(unittest.TestCase):
    def test_this_repository_does_not_opt_in(self):
        with self.assertRaises(mod.AllowlistError) as caught:
            mod.validate_allowlist(ROOT)
        self.assertIn("wiki-manifest.yml is missing", str(caught.exception))

    def test_workflow_is_build_only(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lowered = text.lower()
        for banned in (
            "cloudflare",
            "wrangler",
            "deploy-pages",
            "peaceiris",
            "pages-deploy",
            "secrets:",
            "contents: write",
        ):
            self.assertNotIn(banned, lowered, banned)
        self.assertIn("workflow_call:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("pull_request:", text)
        self.assertIn("docs/project-docs-layout.md", text)
        self.assertIn("scripts/docs-site/**", text)
        self.assertIn("tests/docs-site/**", text)
        self.assertIn("actions/upload-artifact@v4", text)
        self.assertIn("if-no-files-found: error", text)
        self.assertIn("mkdocs==1.6.1", text)
        self.assertIn("repository: Automation-Architecture/.github", text)
        self.assertIn("ref: main", text)
        self.assertNotIn("job.workflow_repository", text)
        self.assertNotIn("job.workflow_sha", text)
        self.assertNotIn("actions: write", text)
        import yaml
        jobs = yaml.safe_load(text)["jobs"]
        tests_if = jobs["tests"]["if"]
        build_if = jobs["build"]["if"]
        self.assertEqual(tests_if, "github.repository == 'Automation-Architecture/.github'")
        self.assertEqual(build_if, "github.repository != 'Automation-Architecture/.github'")
        self.assertNotIn("workflow_call", tests_if)
        self.assertNotIn("workflow_call", build_if)

    def test_generated_index_escapes_markdown_specials(self):
        mkdocs = shutil.which("mkdocs")
        if mkdocs is None:
            self.fail("mkdocs is not on PATH; install mkdocs==1.6.1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            name = "my file (draft) [v1].md"
            _write(root / "docs/guides" / name, "# Odd name\n\nOdd page body.\n")
            _write(
                root / "docs/wiki-manifest.yml",
                "version: 1\npublish: true\nsite_name: 'Name # [brackets]'\ninclude:\n  - guides/\n",
            )
            plan = mod.validate_allowlist(root)
            staged = Path(tmp) / "staged"
            mod._stage(plan, staged)
            index = (staged / "index.md").read_text(encoding="utf-8")
            self.assertIn(r"\#", index)
            self.assertIn(r"\[brackets\]", index)
            self.assertIn("[my file (draft) \\[v1\\]](<guides/my file (draft) [v1].md>)", index)
            built = mod.build_site(root, Path(tmp) / "site", mkdocs)
            blob = "\n".join(path.read_text(encoding="utf-8") for path in built.rglob("*.html"))
            self.assertIn("Odd page body.", blob)

    def test_template_checklist_is_a_prompt(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(
            "- [ ] Updated `docs/` (or confirmed no documentation change needed)",
            text,
        )


if __name__ == "__main__":
    unittest.main()
