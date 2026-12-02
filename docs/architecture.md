# orchestrator: architecture

How orchestrator is built. Inferred from the code and READMEs; keep it short and current, and update it in the PR that changes it.

## Overview

Two parts in one wheel. The **engine** (`orchestrator_next`, CLI `orchestrator`) is deliberately dumb: `orchestrator next` is a pure function from (workflow config + the step that just ran + how it went) to the next step, as JSON. It keeps no state, spawns no processes, calls no models and reads no environment beyond an explicit `--config` fallback. Everything else belongs to the **driver**: an agent plus the `orchestrate` skill, or the self-hosted `orchestrator_driver` (`orchestrator-driver`), which owns run history, attempt counts, gate approvals, the worktree and model choice. Packs are installed by a separate tool and handed in with `--config`; the engine never fetches one.

## Layers and where code goes

```text
orchestrator_next/
  cli.py             arg parsing, the single `next` verb, JSON output
  nextstep.py        the engine: routing, payloads, stdout protocol, out validation
  bindings.py        team tool bindings: roles, file loading, layering
  parser.py          step contracts (contract.yaml to typed dataclass)
  workflow_steps.py  workflow step-entry normalization
  tests/
orchestrator_driver/ the self-hosted driver: one worker + Postgres, any workflow in a pack
  config.py          driver.yaml + env overrides, projects, the pack's workflows
  db.py              runs / events / log tables
  driver.py          worker loop: next, steps, waits, recovery, stop
  steps.py           engine call, exec and judgment runners, process-group lock
  gitenv.py          git environment for steps
  cli.py             serve, submit, decide, answer, stop, show, list, workflows
  workers/           claude, codex, stub: one process per judgment step
tests/driver/        driver tests (stub agent; need a pack and Postgres)
deploy/              systemd unit for the driver
docs/                pack-driver-notes, driver env contract, archive
spec/changes/        per-change specs
```

The engine never imports the driver. When a decision could live in either, it lives in the driver unless the engine is the only thing that knows the answer. New routing or contract semantics go in `nextstep.py` and `parser.py`; anything stateful (history, counts, tokens, recovery) goes in the driver.

## Data

The engine has none. The driver keeps three Postgres tables, created on connect: `runs` (slug, request, status `queued|running|waiting|needs_you|done|failed|stopped`, a JSON `loop` blob with attempts, state, history), `events` (`gate.decided`, `input.provided`, `stop`) and `log`. Studio and chat bridges read them. Run folders live under `runs_root`. Packs live outside the repo (the checkout's `.orchestrator/workflows/` is gitignored and installed).

## Integrations

- A pack ([ugudlado/workflows](https://github.com/ugudlado/workflows)): workflows, step contracts, charters, scripts, `models.yaml`.
- Agent CLIs for judgment steps: `claude` (with `bwrap` and `socat` for its sandbox) or `codex`; `stub` for tests.
- Postgres (`database_url`), `git`, and an optional `notify_cmd`.
- The `orchestrate` skill drives the engine directly when no driver runs.
- Config: `driver.yaml` (see `orchestrator_driver/driver.example.yaml`) with `ORCH_*` environment overrides.

## Decisions

- Engine as a pure function so any agent or script can be the driver; state lives only in the driver.
- The engine may not guess and never copies the caller's environment into output (a past incident printed secrets to stdout).
- One worker and Postgres, nothing else to run (no Inngest, no Redis, no port). `db:` from the SQLite days is an error.
- Contract rules a driver could forget (`fail_on`, `await_input`, `requires` tokens) stay in the engine.
- Fingerprint skipping is opt-in per step and done by the driver, since the engine has no history.
