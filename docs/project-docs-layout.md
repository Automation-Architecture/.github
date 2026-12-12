# Project docs layout

GAAA-7663. Feature documentation lives as Markdown in the repository that owns
the code. Publishing is opt-in. A `docs/` directory by itself is not published.

This repository does not opt in. Nothing here adds a `docs/wiki-manifest.yml`,
and the workflow below does not deploy this tree.

## Layout

Use `docs/<theme>/`. Theme names are a convention, not a schema the build
enforces. The usual set:

| Directory | What belongs there |
|---|---|
| `docs/spec/` | Authoritative specs and contracts |
| `docs/adr/` | Decision records |
| `docs/ops/` | Deployment notes, runbooks, provider notes |
| `docs/guides/` | How-to and onboarding |

`docs/README.md` may index the folder for people reading the repo. It is not
published unless the allowlist names it. When the allowlist names `README.md`,
`README.markdown`, `index.md`, or `index.markdown` at the docs root (any
casing), that file is the site index. The build does not add a second index
page beside it. List only one of those names. Per-app docs, when a repo has them,
live at `apps/<app>/docs/<theme>/` and follow the same opt-in rule for that
tree only if a later caller points the build at that root. This pipeline reads
`<root>/docs/`.

Repositories that must not publish say so in the folder itself. `aios-cdp`
`docs/README.md` says product docs are internal and to never publish that
folder. Those trees stay git-only: omit `docs/wiki-manifest.yml`, and add an
empty `docs/NO-PUBLISH` file so a manifest added later still fails the build.

## Opt-in allowlist

The build reads only `docs/wiki-manifest.yml`. A root `mkdocs.yml` is not
permission to publish and is ignored. MkDocs is given a staging directory that
contains the listed Markdown and nothing else.

```yaml
version: 1
publish: true
site_name: Example project
include:
  - guides/overview.md
  - spec/architecture.md
  - adr/
```

Rules, all fail-closed:

- Missing `docs/wiki-manifest.yml`: no build.
- `publish` must be boolean `true`. `false`, a string, or a missing key: no build.
- `include` is a non-empty list of paths relative to `docs/`. No globs, no
  absolute paths, no `..`, and `.` is rejected because it would take the whole
  tree.
- A path is a Markdown file (`.md`, `.markdown`) or a directory. A directory
  includes the Markdown files under it and nothing else.
- A file named `NO-PUBLISH` anywhere under `docs/` refuses the build even when
  the manifest would otherwise pass.
- Unsupported keys are rejected. The manifest cannot set `docs_dir` or point
  MkDocs at the real `docs/` folder.

`version` must be `1`. `site_name` is optional.

## Pull request checklist

The organization template (`PULL_REQUEST_TEMPLATE.md` in this repository) asks:

`- [ ] Updated docs/ (or confirmed no documentation change needed)`

That line is a prompt for the author. No workflow reads the checkbox, and it
is not a required check. The delivery gate is unchanged.

## Static build

`.github/workflows/docs-site-build.yml` is the reusable build. It installs
MkDocs (`mkdocs==1.6.1`, the built-in `mkdocs` theme) and uploads the HTML as
an Actions artifact named `docs-site`. It does not deploy, and it uses no
repository secrets.

Triggers:

- `workflow_call` from another repository. In a called workflow
  `github.event_name` is the caller's event, so the build job runs when
  `github.repository` is not `Automation-Architecture/.github`. It checks out
  that repository, validates the allowlist, and builds. A missing allowlist or
  a `NO-PUBLISH` marker fails the job.
- `workflow_dispatch` and `pull_request` in this repository (on the layout
  doc, the workflow, `scripts/docs-site/**`, and `tests/docs-site/**`) run the
  unit tests and build the fixture under `tests/docs-site/fixtures/opted-in/`.
  They do not build this repository's `docs/`.

Caller, added only in a repository that already has a valid manifest:

```yaml
name: Docs site
on:
  pull_request:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  docs:
    uses: Automation-Architecture/.github/.github/workflows/docs-site-build.yml@main
    permissions:
      contents: read
```

The called workflow's `permissions` block is `contents: read`. It does not
request `contents: write` or `actions: write`. Artifact upload uses the
Actions runtime token.

The allowlist script is checked out from `Automation-Architecture/.github` at
`main`, into a separate directory, and is not taken from the caller. Callers
pin the workflow at `@main` so the workflow file and the script stay on the
same branch. A file the caller adds at `scripts/docs-site/` is not the script
that runs.

## Private publishing

Decision (CEO, 2026-12-11, GAAA-7663): live private publishing for living
project wikis uses the existing private client dashboard
(`aaa-client-dashboard`), through the opt-in `dashboard-docs/manifest.json`
and the `aaa-dashboard-bot` sync path described below. GitHub Pages is ruled
out for private repositories because it requires GitHub Enterprise Cloud.
`aios-cdp` `docs/` stays excluded from publishing under its no-publish rule.
Publishing stays opt-in by allowlist only.

Two existing channels, neither started by the build:

**Cloudflare Pages and Cloudflare Access.** The artifact is the input a later
change would upload to Cloudflare Pages, with Cloudflare Access (free plan,
up to 50 users) in front of the hostname. This workflow does not create a
Pages project, an Access application, a token, or a DNS record. Those stay as
they are until a separate change.

**Client dashboard.** A client-facing subset is a different allowlist:
`dashboard-docs/manifest.json` at the repository root. `aaa-client-dashboard`
`scripts/sync_documents.py` copies only the paths that file names into the
dashboard data repo when that client's `slugs.yaml` has
`sync.dashboard_docs: true`. Absence of the manifest skips the repo. See
aaa-runbooks `dashboard/client-comms-and-dashboard-docs.md`. Listing a file
for the dashboard does not put it on the static site, and a wiki manifest
does not put it on the dashboard.

Internal product docs, including `aios-cdp` `docs/`, use neither file.
