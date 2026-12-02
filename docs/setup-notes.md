# Setup notes

Decisions about orchestrator's tooling and checks, the upkeep log, and gaps that are known but not yet fixed. Newest first.

## 2026-12-02: agent docs

- `AGENTS.md` (repo facts plus the synced shared rules, the only agent instruction file) and this file follow Hawkeye's agent-files standard; `.tmp/` is git-ignored for worktrees.
- Added `PRODUCT.md` and `docs/architecture.md`, written from the READMEs and code (facts inferred, not owner-confirmed). Rewrote the repo's part of `AGENTS.md`: dropped the old agentmemory and `.worktrees/` text, and kept the engine rules (no guessing, no environment in output).
- `.pre-commit-config.yaml`: the prettier hook now excludes `AGENTS.md`, because it reformatted the verbatim shared-rules block (which the sync then reports as out of date).
- Skills are pinned in `skills-lock.json`. The sync reported the restore as failed; re-running `npx -y skills@1.10.0 install -a claude-code codex -y` succeeds and every lock entry is installed (`commit-group` comes from `ugudlado/skills`, `systematic-debugging` from `obra/superpowers`).

## Known gaps

- No CI; the pre-commit hooks use the checkout's `.venv`, so a fresh worktree needs `uv sync --extra dev` before it can commit.
- No type checker.
- Driver tests need a pack and Postgres, and skip without them, so a plain `make test-driver` can pass vacuously.
- `docs/pack-driver-notes.md` is marked as belonging upstream in the pack and hasn't moved.
- `.gitignore` still lists `.worktrees/` and a few `.claude/skills/*` entries from before the per-repo skills install.
