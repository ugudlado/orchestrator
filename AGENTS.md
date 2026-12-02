# Working on orchestrator (for agents)

orchestrator is a Python 3.12+ workflow engine that is a pure function (`orchestrator next`: workflow config plus the step that just ran and how it went, to the next step, as JSON), plus a self-hosted **driver** (`orchestrator_driver`, `orchestrator-driver`) that loops the engine with one worker process and a Postgres database. Packs (workflows, step contracts, charters, scripts) are installed separately and passed with `--config`. Managed with uv and hatchling. [README.md](README.md) is the guide to the engine and its protocol; [orchestrator_driver/README.md](orchestrator_driver/README.md) covers the driver. Read them before changing behaviour. The engine rules below don't apply to the driver, but the driver may not make the engine depend on anything.

## Commands

| What      | Command                                                                                                                     |
| --------- | --------------------------------------------------------------------------------------------------------------------------- |
| Setup     | `uv sync --extra dev`                                                                                                       |
| Lint      | `ruff check orchestrator_next orchestrator_driver tests/driver`                                                             |
| Types     | none                                                                                                                        |
| Tests     | `make test` (engine: `pytest orchestrator_next/tests -q`); `make test-driver` (needs a pack and Postgres, see below)        |
| Dead code | `vulture orchestrator_next --exclude orchestrator_next/tests --min-confidence 80`                                           |
| Build     | none (`uv build` makes the wheel)                                                                                           |
| Dev       | `python -m orchestrator_next --help`; `orchestrator-driver serve --config driver.yaml` (`agent: stub` runs without a model) |

Driver tests (`tests/driver`) need the pack in `ORCH_TEST_PACK` (else `/home/user/workflows/config`, or the checkout's gitignored `.orchestrator/workflows/`) and Postgres in `ORCH_TEST_DATABASE_URL` (else `initdb`/`pg_ctl` on `PATH`); they skip when there is no pack.

## Read before you change

- **What it is for and its rules:** [PRODUCT.md](PRODUCT.md).
- **How it's built (design, layout, driver, data):** [docs/architecture.md](docs/architecture.md).
- **Decisions, upkeep log and known gaps:** [docs/setup-notes.md](docs/setup-notes.md).
- **What this pack's scripts need from a driver:** [docs/pack-driver-notes.md](docs/pack-driver-notes.md) (belongs upstream in the pack). Driver env contract: [docs/plan-driver-env-contract.md](docs/plan-driver-env-contract.md).
- **Change specs and history:** `spec/changes/`, `docs/archive/`.

## Rules

- There is no CI. The pre-commit config (`.pre-commit-config.yaml`: ruff, prettier, pytest, vulture) is the gate and it uses the checkout's `.venv`; don't bypass it. Run the tests yourself before you push or merge.
- Nothing runs from the main checkout except what the owner started. The driver is a systemd unit on its own box (`deploy/orchestrator-driver.service`), so don't restart or redeploy it unless asked.
- Minimal diffs: scope to the task. No vendor names in the engine, schemas or steps (agent-agnostic). Prefer Python for YAML/state logic over new bash.
- **The engine may not guess.** If it can't know something (how many times a step ran, where a worktree is, which model to use), it must not emit a number or a path that looks like an answer; a driver will trust it.
- **Nothing the engine prints may carry the caller's environment.** Payload `env` blocks are engine-set only; copying `os.environ` into one once printed a full set of secrets to stdout.
- The engine is five modules, about 1,300 lines. If a change makes it meaningfully bigger, check whether it belongs in the driver. The driver takes only pyyaml and psycopg.
- When a decision could live in the engine or the driver, it lives in the driver unless the engine is the only thing that knows the answer (the contract's `fail_on` stays here).

<!-- shared-rules:start v=246e2137 (synced from Hawkeye skills/project-setup/agent-files/shared-rules.md; edit it there) -->
## Shared rules (every project)

Every repo carries the same copy of this section, so each one works on its own without user-global instructions. Don't edit it here: change the source in Hawkeye (`skills/project-setup/agent-files/shared-rules.md`) and sync it to the repos with `pnpm agent-files`.

### Memory

- Shared memory is **Basic Memory** (MCP server `basic-memory`, project `memory`), used by Claude Code, Codex, pi and Hermes on every machine, so work can move between agents.
- Before starting, search it for this repo (`bm_search`, then `bm_read` or `bm_context`). Recent sessions from other agents are there.
- Save durable facts, decisions and preferences with `bm_write` into `<repo>/notes/` (the git repo's name; a worktree counts as its repo), or `global/notes/` when they aren't tied to one repo. Read first and update an existing note instead of adding a near-duplicate. Session notes are captured automatically; don't write them by hand.
- Decisions and known gaps about this repo's own setup also go in `docs/setup-notes.md`.

### Project docs

Every repo has the same docs, and `AGENTS.md` links them under **Read before you change**:

- `PRODUCT.md`: what the product is, who it's for, what it must and must never do. Product truth; read it before changing behaviour.
- `docs/architecture.md`: how it's built: layers and where code goes, data flow, storage, integrations, and the decisions behind them.
- `docs/setup-notes.md`: decisions about tooling, the upkeep log, known gaps.
- `README.md`: how a person runs it.

When a change alters what one of these says, update it in the same PR. Keep `AGENTS.md` to what an agent needs every session and link the rest.

### How work is done

- A change that ends in a PR follows the `develop` skill. The development skills (`explorer`, `designer`, `design-reviewer`, `developer`, `code-reviewer`, `qa-tester`, `learner`) live in `ugudlado/agent-skills` (`~/code/agent-skills`); improve them there, not in a copy.
- New projects, setup gaps, security reviews and upkeep (PR triage, green checks, branch cleanup) follow Hawkeye's `skills/project-setup` skill.
- Keep the main checkout on `main` with no uncommitted changes. Do branch work in a worktree inside the repo's own `.tmp/` folder (`git worktree add .tmp/<slug> -b <branch>`; `.tmp/` is git-ignored). Repo scratch files go in `.tmp/` too.
- Commit, push, open or merge a PR only when asked. Run the repo's checks (the Commands above) before calling a PR ready; when the repo has no CI, paste the local results in the PR.
- After a merge, delete the branch locally and on `origin`. When cleaning up, compare a branch's content with `main`: `git branch --merged` misses squash merges.
- The repo is self-sufficient: the rules, plugins and MCP servers it needs are declared in it (`AGENTS.md`, `.claude/settings.json`, `.mcp.json`), not in user-global config. `AGENTS.md` is the one instruction file every agent reads; there is no `CLAUDE.md`.
- Skills are installed per repo with `npx skills` and pinned in `skills-lock.json` (committed); `.agents/skills/` and the `.claude/skills/<name>` links are git-ignored. After cloning, and in each new `.tmp/<slug>` worktree (both folders are git-ignored), restore them with `npx -y skills@1.10.0 install -a claude-code codex -y`. Never install skills globally (`-g`).

### Working rules

- When a constraint is ambiguous (units, types, API shape), state your assumption before building.
- Before a destructive or scope-expanding change (deleting files or branches, changing tracked config), say why and check there isn't a smaller fix.
- Check versions, libraries and external APIs in their docs or on the web, not from memory. Before planning tests, check the test tooling is actually installed.
- Secrets are never printed, logged or committed. Keep `.env*` ignored and an `.env.example` instead.
- Flag a security issue outside the task's scope; don't fix it silently.
- If you don't know, say so and say how you'd find out.
- In a sandbox, `gh` and `git push` can fail with a TLS error (`x509: OSStatus -26276`), and tests that bind a local port fail when port binding is blocked. Re-run those outside the sandbox before calling it a bug.

### Communication

- Short by default, conclusions first. No filler. Don't play down technical risk.
- Disagree when you have a reason, and say how sure you are. When something is unclear, ask one focused question.

### Models

- **Opus drives**: it orchestrates, plans, scopes, integrates and makes the decisions.
- **Fable reviews**: plans before implementation, and code and PRs before merge.
- **Smaller models execute**: Sonnet by default, Haiku for mechanical edits, Opus for judgment-heavy execution (cross-cutting refactors, tricky merges, subtle debugging). The driver checks their result (runs the checks, reads the diff) before committing.
<!-- shared-rules:end -->
