# orchestrator: product

What orchestrator is, who it's for and the rules it must keep. Facts are inferred from the README, driver docs and code unless marked as confirmed by the owner.

## What it does

orchestrator runs multi-step agent workflows (design, implement, review, ship and the like) defined in a pack of workflow configs, step contracts, charters and scripts. The **engine** is a pure function that says what step runs next given what just ran and how it went; it keeps no state and calls no models. The **driver** is the stateful part: it calls the engine in a loop, runs each step (an exec script, or a judgment step handed to Claude Code or Codex), waits where a person must approve or answer, records history in Postgres, and recovers after a crash. (Inferred; README.)

## Users

The owner and the agents that drive workflows: an agent running the `orchestrate` skill against the CLI, or the self-hosted driver run as a worker (a systemd unit), with Studio and chat bridges reading its Postgres tables. A person is involved only at gates and questions. (Inferred.)

## Must

- Keep the engine a pure, stateless function: same inputs, same answer, JSON out, exit 0 for a protocol answer (`ready`, `done`, `needs_you`, `error`), exit 3 for a usage or infrastructure error.
- Enforce contract rules the driver might forget, such as `fail_on`, `max_retries`, `await_input`, output validation and `requires` tokens.
- Stay agent-agnostic: no vendor names in the engine, schemas or steps.
- Let the driver run any workflow in any pack from config alone, with `agent: stub` available to run without a model.
- Keep run history in Postgres (`runs`, `events`, `log` tables) in the shape Studio and chat bridges read.

## Must not

- Keep state, spawn processes or call models from the engine; or guess a number or path it can't know.
- Print the caller's environment: payload `env` blocks are engine-set only.
- Fetch or vendor a pack; packs are installed separately and handed in with `--config`.
- Let the engine depend on the driver or on psycopg.

## Not now

- A second state store, a network port or a queue for the driver (no Inngest, no Redis); it is one worker and Postgres.
- Per-step metrics and observability backends in the engine; those are driver or machine config.
