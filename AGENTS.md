# AGENTS.md — project instructions for agents working on swarmboard

Read this first when you get a task in this repo. It tells you what the
project is, where things live, and the rules that are easy to break.

## What this project is

**swarmboard** is the `swrm` command: a CLI-first kanban board that any
number of agents (and humans) work on at the same time. One SQLite database
in WAL mode, atomic claims, an append-only event feed, a live terminal board
(`swrm dash`) and change stream (`swrm watch`), and a leader-follower HTTP
mode (`swrm serve` on one PC, `$KANBAN_URL` on the rest) for multi-PC use.
No server, no dependencies — a single Python 3 module using only the standard
library. See `README.md` for the full tour.

## Layout

| Path | What it is |
|---|---|
| `swrm` | executable two-line shim; runs `swrm.py` |
| `swrm.py` | the entire CLI (~2.6k lines). `__version__` near the top is the single source of truth for the version |
| `tests/` | `unittest` suite; runs the real CLI as a subprocess against throwaway boards with an isolated `SWRM_HOME` |
| `docs/src/` | MkDocs + Material doc sources; `mkdocs.yml` at the root; built static site in `docs/site/` |
| `assets/` | brand set: `logo.svg`, `logo-mark.svg`, `logo-wordmark.svg`, favicons |
| `packaging/homebrew/swrm.rb` | Homebrew formula (the tap repo is separate) |
| `.vibe/skills/swarmboard/SKILL.md` | orchestrator playbook for routing a swarm through the board with `swrm` commands |
| `.github/workflows/` | `tests.yml` (unittest matrix on push/PR), `release.yml` (publish to PyPI + cut tag on push to main), `docs.yml` (build docs, deploy Pages on push to main touching `docs/src/**`) |
| `CHANGELOG.md` | Keep a Changelog style |

## Hard rules

- **Python 3.9+** (`requires-python = ">=3.9"`) and **standard library only**
  in `swrm.py`. Never add a runtime dependency; the zero-dependency promise
  is a feature. Dev-only deps belong in `docs/requirements.txt`.
- Keep the CLI **single-file**: `swrm` stays a thin shim over `swrm.py`.
- Every command keeps `--json` output, `--actor`/`$KANBAN_ACTOR`, and
  `--db`/`$KANBAN_DB` (default `./.kanban/kanban.db`). Remote mode via
  `--url`/`$KANBAN_URL` + `--passkey`/`$KANBAN_PASSKEY` must keep working.
- All mutations stay in **one transaction together with their `events` row**,
  and claims stay **atomic** — concurrent agents must never grab the same
  card. Schema: `tasks`, `links` (parent→child), `events`, `label_colors`,
  `connector_state`.
- Statuses are `todo ready doing done blocked archived`; the lifecycle and
  parent-gating rules are documented in the README and the skill — don't
  invent new transitions.

## Style

- `swrm.py` uses **2-space indentation**; `tests/` uses standard 4-space.
  Match the surrounding code. Keep output concise and terminal-first.
- Commit messages and PR titles are **conventional commits** with a scope
  where useful: `feat:`, `fix:`, `chore:`, `test:`, `ci:`, `docs:`
  (e.g. `fix(release): skip guard checks PyPI, tag only if missing`).
  Linear-style ticket ids (`NER-328`) appear in changelog entries when used.
- Docs and README are in **English**, Markdown, MkDocs-compatible
  (`fenced_code`, `tables`, `admonition`). Keep the README command table in
  sync with `swrm --help`.

## Verify before pushing

```bash
python -m unittest discover -s tests -v     # the whole suite (also what CI runs)
python3 swrm.py --version                    # smoke: CLI still imports and runs
```

For doc changes: `pip install -r docs/requirements.txt && python3 -m mkdocs
build` must succeed. `docs/site/` is checked in — regenerate it when you
change `docs/src/`.

## Releasing

1. Bump `__version__` in `swrm.py` and add a `CHANGELOG.md` section.
2. Merge to `main`; `release.yml` runs the tests, builds sdist+wheel, and
   publishes to PyPI via trusted publishing, then cuts the `vX.Y.Z` tag
   itself. Never publish or tag by hand from a workstation.
3. Update `packaging/homebrew/swrm.rb` in the tap repo with the new version
   and the sdist `sha256` from the PyPI release page.

## Working with the board itself

When you route work through this project's own board, load
`.vibe/skills/swarmboard/SKILL.md` (`/swarmboard`): decompose with
`swrm add` + `swrm link`/`--parent`, let workers self-serve with
`swrm claim --any`, and follow its anti-temptation rules (route, don't
execute). Use `--json` when parsing output in scripts.
