# Changelog

All notable changes to swarmboard are documented here (Keep a Changelog style).
The version lives in one place: `__version__` in `swrm.py`; `pyproject.toml`
reads it dynamically and `swrm --version` prints it.

## [Unreleased]

Nothing yet.

## [0.2.0] - 2026-12-01

### Added

- MIT license: `LICENSE` in the repo, `license = "MIT"` in `pyproject.toml`,
  `license "MIT"` in the Homebrew formula.
- `swrm help` quick-start guide is now grouped: **For humans** on top
  (init/add/ls/dash/help), **For agents** below (claim/complete/link,
  `--json` everywhere, `watch --json`, `serve` + `$KANBAN_URL`).
- `AGENTS.md` with project instructions for agents working on this repo.

### Fixed

- `swrm dash`: Ctrl-C (or `c`) copies the selected card's id to the clipboard,
  with a footer confirmation — re-landed in `swrm.py` after the `swrm` ->
  `swrm.py` packaging migration had dropped it.
- CLI surface is English-only: leftover Dutch placeholders (`naam`/`pad`/
  `kleur`/`oud`/`nieuw`) in `boards`, `label` and `connector` usage strings
  replaced with English.

## [0.1.0] - 2026-11-26

First tagged release: multi-agent kanban CLI, live dash, leader-follower
 mode, labels, multi-board, two-way Linear sync, pipx/Homebrew distribution
 and first-run onboarding.

### Added

- `NER-328` card labels: per-board label colors, repeatable `--label` filters
  on `ls` / `board` / `watch` / `dash`, and `swrm label` management commands.
- `NER-330` multi-board: board registry (`swrm boards` / `swrm switch`),
  `-b/--board` selection next to `--db`.
- `NER-331` connectors: two-way Linear sync (`swrm connector add|auth|sync|
  pause|resume|status`) with cursors, last-write-wins conflict policy and
  tokens kept out of the board database.
- `NER-329` distribution: `pipx install swarmboard`, a Homebrew formula
  (`packaging/homebrew/swrm.rb`) and `swrm update` self-update against the
  PyPI JSON API.
- Onboarding: a one-time welcome guide on `swrm init` and the first
  interactive `swrm dash`, and `swrm help` to show it any time.

### Release steps

1. Bump `__version__` in `swrm.py`.
2. Add a section to this file.
3. Commit, then tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
4. The `release` workflow builds an sdist/wheel and publishes to PyPI via
   [trusted publishing](https://docs.pypi.org/trusted-publishers/) - no tokens.
5. Update `packaging/homebrew/swrm.rb`: fill in the new `version` and the
   sdist's `sha256` (available on the PyPI release page), then push the tap.

The `pypi` GitHub environment needs trusted publishing configured once:
project `swarmboard`, workflow `release.yml`, from this repository.
