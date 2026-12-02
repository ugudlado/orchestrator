"""`orchestrator next` — the whole engine.

Given a workflow, the step that just ran, and how it went, say what runs
next. That is the entire contract. The engine keeps no state: no history, no
attempt counters, no gate tokens, no run documents. The driver owns all of
that and passes back whatever this function needs to decide.

Routing, in full:

  no ``--after``        → the workflow's first step
  completed             → the first matching ``routes:`` case's ``goto``
                          (``route: branch``), else the following entry
                          (``route: next``); past the end
                          → ``{"status": "done"}``
  failed                → ``outputs.reset_to`` when the step named one and it
                          points at or before itself (``route: reset_to``),
                          else the entry's ``on_failure`` target
                          (``route: on_failure``); when ``--attempt`` has
                          reached ``max_retries`` → ``needs_you``
  abandoned             → the same step again (``route: retry``)

A ``routes:`` case lists ``when:`` (every key must match the step's ``out``:
a list means "one of", a scalar means "equals") and a ``goto:`` step id.
A case with no ``when:`` is a default: it always matches, so only the last
case may be one. A gate has no outputs, so it may declare only a default
(``routes: [{goto: X}]``), taken when it is reported ``completed``.
Cases are tried in order and only after ``fail_on`` has been applied, so a
rejected verdict still goes ``on_failure``. A ``goto`` at or before the step
itself is a loop and is capped by ``max_retries`` like ``on_failure``.

A judgment step whose contract marks an out value ``fail_on:`` is routed as
``failed`` even when the driver reports it ``completed`` — a review that says
``needs_work`` must not advance onto the work it just rejected.

Attempts, precisely. ``--attempt N`` is **how many times the step being
reported has run in this whole run, counting this one**. It is a per-step
lifetime counter, never reset by routing: a review that fails, sends the run
back to an earlier step, and is then reached again reports ``--attempt 2``
the second time, even though the run "arrived" at it afresh. The cap is
checked against the *failing* step's own counter (the step named by
``--after``), not the ``on_failure`` target's — the same step whose
``max_retries`` bounds it.

The answer carries no ``attempt``: the engine has no history, so any number
it echoed would be a guess. A driver that trusted such a guess over its own
history would reset the counter on every forward move and never exhaust a
retry cap.

A gate is emitted as a ready step with its ``show:`` artifacts resolved; the
driver approves it however it likes and calls back with
``--after <gate> --status completed``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from orchestrator_next.bindings import BindingsError, load_bindings, tool_roles
from orchestrator_next.parser import (
    KIND_EXEC,
    KIND_GATE,
    KIND_JUDGMENT,
    AgentStepContract,
    ContractError,
    ContractNotFoundError,
    GateStepContract,
    ScriptStepContract,
    load_contract_for_step,
)
from orchestrator_next.workflow_steps import is_gate_entry, normalize_step_entry

#: Retries allowed on an ``on_failure`` back-edge when the entry names no
#: ``max_retries:``. Matches the engine's historical default.
DEFAULT_MAX_RETRIES = 3

#: Terminal step statuses a driver may report.
VALID_STATUSES = ("completed", "failed", "abandoned")


class NextError(RuntimeError):
    """The call could not be served: bad workflow, unknown step, bad flags."""


# ---------------------------------------------------------------------------
# workflow loading
# ---------------------------------------------------------------------------
def load_workflow(workflow: str, config_root: Path) -> dict[str, Any]:
    """Load ``<config_root>/workflows/<workflow>.yaml``."""
    name = (workflow or "").strip()
    if not name or "/" in name or ".." in name:
        raise NextError(f"workflow must be a bare name (got {workflow!r})")
    path = config_root / "workflows" / f"{name}.yaml"
    if not path.is_file():
        available = (
            sorted(p.stem for p in (config_root / "workflows").glob("*.yaml"))
            if (config_root / "workflows").is_dir()
            else []
        )
        raise NextError(
            f"unknown workflow {name!r} in {config_root / 'workflows'} (available: {', '.join(available) or 'none'})"
        )
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise NextError(f"{path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise NextError(f"{path}: workflow must be a YAML mapping")
    return doc


def step_entries(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The workflow's steps, normalized to dicts carrying at least ``id``."""
    raw = doc.get("steps")
    if not isinstance(raw, list):
        raise NextError("workflow has no steps: list")
    out = []
    for entry in raw:
        norm = normalize_step_entry(entry)
        if norm.get("id"):
            norm["_gate"] = is_gate_entry(entry)
            out.append(norm)
    if not out:
        raise NextError("workflow has no usable steps")
    ids = {e["id"] for e in out}
    for entry in out:
        _check_edges(entry, ids)
    return out


def _check_edges(entry: dict[str, Any], ids: set[str]) -> None:
    """Reject an entry whose ``on_failure`` or ``routes:`` cannot be followed."""
    step_id = entry["id"]
    on_failure = entry.get("on_failure")
    if on_failure and str(on_failure) not in ids:
        raise NextError(f"step {step_id!r}: on_failure {on_failure!r} is not a step in this workflow")
    if "routes" not in entry:
        return
    routes = entry["routes"]
    if not isinstance(routes, list):
        raise NextError(f"step {step_id!r}: routes: must be a list")
    for n, case in enumerate(routes, 1):
        where = f"step {step_id!r}: routes[{n}]"
        if not isinstance(case, dict):
            raise NextError(f"{where} must be a mapping with when: and goto:")
        if "when" not in case:
            # A default always matches, so any case after it would be dead.
            if n < len(routes):
                raise NextError(f"{where} has no when: (a default), so it must be the last case")
        elif entry["_gate"]:
            raise NextError(f"{where}: a gate has no outputs, so it can only declare a default case (no when:)")
        elif not isinstance(case["when"], dict) or not case["when"]:
            raise NextError(f"{where}.when must be a non-empty mapping")
        goto = case.get("goto")
        if not isinstance(goto, str):
            raise NextError(f"{where}.goto must be a step id (string)")
        if goto not in ids:
            raise NextError(f"{where}.goto {goto!r} is not a step in this workflow")


def _branch_target(routes: list[dict[str, Any]], out: dict[str, Any]) -> str:
    """The ``goto`` of the first ``routes:`` case whose ``when:`` matches ``out``, or "".

    A list matches when the reported value is one of its items, a scalar when
    it equals the value; every key must match, and a key ``out`` does not
    carry never does. A case with no ``when:`` is a default and always matches.
    """
    for case in routes:
        if all(
            key in out and (out[key] in want if isinstance(want, list) else out[key] == want)
            for key, want in case.get("when", {}).items()
        ):
            return case["goto"]
    return ""


def _index_of(entries: list[dict[str, Any]], step_id: str) -> int:
    for i, entry in enumerate(entries):
        if entry["id"] == step_id:
            return i
    raise NextError(f"step {step_id!r} is not in this workflow")


# ---------------------------------------------------------------------------
# artifact paths
# ---------------------------------------------------------------------------
def artifacts_base(doc: dict[str, Any], slug: str, artifacts_dir: str = "") -> PurePosixPath:
    """Where this run's named artifacts live.

    ``artifacts_dir`` — the absolute dir the driver named with
    ``--artifacts-dir`` — wins outright; the workflow's ``artifacts_root`` is
    then ignored. Otherwise, RELATIVE to the working dir: the workflow's ``artifacts_root`` template with ``{slug}`` filled in, or
    the engine's default location when the workflow declares none.

    Relative on purpose. A run's artifacts live in its worktree, and the
    worktree is the driver's — it created it and knows its path. An absolute
    path rendered here against some "repo root" would be wrong the moment a
    worktree exists, so the engine says *where under the working dir* and the
    driver joins that to the tree it is actually running in.
    """
    if artifacts_dir:
        return PurePosixPath(artifacts_dir)
    template = str(doc.get("artifacts_root") or "").strip()
    if template:
        if "{slug}" in template and not slug:
            raise NextError(f"workflow artifacts_root is {template!r} but no --slug was given")
        return PurePosixPath(template.format(slug=slug))
    if not slug:
        raise NextError("no --slug: artifact paths cannot be resolved without one")
    return PurePosixPath(".orchestrator") / "runs" / slug / "artifacts"


def _resolve_io(specs: dict[str, dict], base: PurePosixPath) -> tuple[dict[str, str], dict[str, dict]]:
    """Split an ``in:``/``out:`` block into paths and a value schema.

    Paths are relative to the driver's working dir (see ``artifacts_base``).
    """
    paths: dict[str, str] = {}
    schema: dict[str, dict] = {}
    for name, spec in (specs or {}).items():
        artifact = spec.get("artifact")
        if artifact:
            paths[name] = str(base / str(artifact))
            # An artifact out otherwise has no schema entry, so `optional`
            # would be invisible — and a driver that cannot see it writes a
            # stub to be safe, which is worse than the missing file: the next
            # step reads the stub as real work.
            if spec.get("optional"):
                schema[name] = {"artifact": True, "optional": True}
        else:
            # `fail_on` rides along so a reader can see which values the
            # contract treats as a rejection — the engine derives routing
            # from it, but a driver should be able to see the same rule.
            schema[name] = {k: v for k, v in spec.items() if k != "artifact"}
    return paths, schema


def _show_paths(
    entries: list[dict[str, Any]],
    show: list[str],
    base: PurePosixPath,
    config_root: Path,
) -> dict[str, str]:
    """Resolve a gate's ``show:`` names to paths, by asking who declares them.

    A name is whatever an upstream step declared under ``out:``; the last
    declaring step wins, which is the one a reviewer wants to see.
    """
    wanted, found = set(show or []), {}
    for entry in entries:
        try:
            contract = load_contract_for_step(entry["id"], config_root)
        except (OSError, ValueError):
            # A gate preview is best-effort: a step whose contract will not
            # load simply contributes no paths.
            continue
        for name, spec in (getattr(contract, "outputs", None) or {}).items():
            if name in wanted and spec.get("artifact"):
                found[name] = str(base / str(spec["artifact"]))
    return found


# ---------------------------------------------------------------------------
# the step payload
# ---------------------------------------------------------------------------
ASK_VALUE = "await_input"


def asking_out(contract: Any, out: dict[str, Any] | None) -> str:
    """Name of the enum out that reported the reserved ask value, or ""."""
    if not isinstance(out, dict):
        return ""
    for name, spec in (getattr(contract, "outputs", None) or {}).items():
        if spec.get("type") == "enum" and ASK_VALUE in (spec.get("values") or []) and out.get(name) == ASK_VALUE:
            return name
    return ""


def failing_verdict(contract: Any, out: dict[str, Any] | None) -> str:
    """The contract-declared negative verdict this payload reported, or "".

    A judgment contract may mark enum outs with ``fail_on:``::

        out:
          verdict: {type: enum, values: [pass, needs_work], fail_on: [needs_work]}

    A step reporting one of those values has judged its own subject
    unacceptable. The step itself ran fine — the driver reports it
    ``completed`` — but the workflow must not advance, or the next step
    consumes work the reviewer just rejected. Routing treats it as a failure
    and takes the ``on_failure`` edge, bounded by ``max_retries``.

    Deriving this here rather than in the driver is what keeps a rejected
    review from being waved through by a driver that forgot the rule.
    """
    if not isinstance(out, dict):
        return ""
    for name, spec in (getattr(contract, "outputs", None) or {}).items():
        fail_on = spec.get("fail_on")
        if not isinstance(fail_on, list):
            continue
        if out.get(name) in fail_on:
            return f"{name}={out[name]}"
    return ""


_ROLE_SKILL_RE = re.compile(r"installed\s+`([A-Za-z0-9][\w.-]*)`\s+skill")


def _source_pack_root(config_root: Path) -> Path | None:
    """The pack checkout a pulled config copy came from, if it is still there.

    ``config_root`` is often a pulled copy (``.orchestrator/workflows``) of a
    pack whose ``config-lock.yaml`` records ``source``. Learned scenarios must
    land in that source, not in the throwaway copy. The pack root inside the
    source is ``<source>/config`` when it holds the lock's entries, else
    ``<source>`` itself; neither matching means keep the pulled path.
    """
    try:
        lock = yaml.safe_load((Path(config_root) / "config-lock.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(lock, dict) or not isinstance(lock.get("source"), str):
        return None
    source = Path(lock["source"]).expanduser()
    if not source.is_dir():
        return None
    entries = [e for e in (lock.get("entries") or []) if isinstance(e, str) and e]
    for candidate in (source / "config", source):
        if candidate.is_dir() and any((candidate / e).exists() for e in entries):
            return candidate.resolve()
    return None


def _to_source(path: str, config_root: Path, source: Path | None) -> str:
    """Re-root ``path`` from the pulled config copy onto the source pack, if it exists there."""
    if source is None:
        return path
    for root in (Path(config_root), Path(config_root).resolve()):
        try:
            rel = Path(path).relative_to(root)
        except ValueError:
            continue
        moved = source / rel
        return str(moved) if moved.exists() else path
    return path


def _skill_search_dirs(config_root: Path, source: Path | None) -> list[Path]:
    """Where a role skill (`<dir>/<role>/SKILL.md`) is looked up, first hit wins.

    1. ``<source pack parent>/skills`` (the pack's own suites; the source pack
       when the config is a pulled copy, else the pack itself),
    2. ``$ORCHESTRATOR_SKILLS_DIR``,
    3. ``~/code/agent-skills``,
    4. ``~/.agents/skills`` (the installed-skills default; it usually lacks the
       dev-role suites, so it comes last).
    """
    base = source if source is not None else Path(config_root)
    dirs = [base.parent / "skills"]
    override = os.environ.get("ORCHESTRATOR_SKILLS_DIR")
    if override:
        dirs.append(Path(override).expanduser())
    dirs.append(Path("~/code/agent-skills").expanduser())
    dirs.append(Path("~/.agents/skills").expanduser())
    return dirs


def _role_skill_dirs(
    entries: list[dict[str, Any]], config_root: Path, source: Path | None = None
) -> dict[str, str]:
    """role → resolved installed-skill dir for agent steps whose charter names one.

    A charter says "read the installed `<role>` skill's `SKILL.md`"; the skill
    owns its own eval suite, so the learn step may target it by role name.
    ``source`` is the lock's source pack root (see ``_source_pack_root``).
    """
    search = _skill_search_dirs(config_root, source)
    roles: dict[str, str] = {}
    for entry in entries:
        if entry.get("_gate"):
            continue
        try:
            contract = load_contract_for_step(entry["id"], config_root)
            if not (isinstance(contract, AgentStepContract) and contract.prompt_path):
                continue
            text = Path(contract.prompt_path).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for role in _ROLE_SKILL_RE.findall(text):
            if role in roles:
                continue
            for skills_dir in search:
                try:
                    resolved = (skills_dir / role).resolve()
                except (OSError, RuntimeError):
                    continue
                if (resolved / "SKILL.md").is_file():
                    roles[role] = str(resolved)
                    break
    return roles


def _prompt_roots(
    config_root: Path,
    entries: list[dict[str, Any]] | None = None,
    *,
    source: Path | None = None,
    role_dirs: dict[str, str] | None = None,
) -> str:
    """The roots a step's charter dir may live under, os.pathsep-joined.

    This is a *confinement* list, not the charter search path: a pack script
    that appends beside a charter (persist-learnings) checks the dir it is
    about to write into against these roots, so an append can never escape
    the pack. Both layouts are allowed — charters inside the step dir
    (``<pack>/steps/<id>``) and the ``skills/`` convention beside the pack —
    and only dirs that exist are offered, so a nonexistent root cannot make
    every legitimate path look unconfined. A pulled config also offers its
    source pack, and each role skill a charter names is offered too.

    Order matters: persist-learnings' ``resolve_charter_dir`` takes the first
    root that holds a charter, so the source pack goes FIRST. Learnings must
    land there, never in the throwaway pulled copy.
    """
    if source is None:
        source = _source_pack_root(config_root)
    roots = [source] if source is not None else []
    roots += [Path(config_root), Path(config_root).parent / "skills"]
    if role_dirs is None and entries:
        role_dirs = _role_skill_dirs(entries, config_root, source)
    roots.extend(Path(d) for d in (role_dirs or {}).values())
    seen: list[str] = []
    for r in roots:
        if r.is_dir() and str(r) not in seen:
            seen.append(str(r))
    return os.pathsep.join(seen)


def _prompt_dir_map(
    entries: list[dict[str, Any]],
    config_root: Path,
    *,
    source: Path | None = None,
    role_dirs: dict[str, str] | None = None,
) -> dict[str, str]:
    """step_id → charter dir for every judgment step in this workflow.

    Config-derived, so the engine can answer it without any run state. The
    learn charter needs it to know where a proposed scenario could land.
    Dirs are re-rooted onto the lock's source pack when config_root is a
    pulled copy, and role skills are added by role name (never over a step id).
    """
    dirs: dict[str, str] = {}
    if source is None:
        source = _source_pack_root(config_root)
    if role_dirs is None:
        role_dirs = _role_skill_dirs(entries, config_root, source)
    for entry in entries:
        step_id = entry["id"]
        if step_id in dirs or entry.get("_gate"):
            continue
        try:
            contract = load_contract_for_step(step_id, config_root)
        except (OSError, ValueError):
            continue
        if isinstance(contract, AgentStepContract) and contract.prompt_dir:
            dirs[step_id] = _to_source(contract.prompt_dir, config_root, source)
    for role, role_dir in role_dirs.items():
        dirs.setdefault(role, role_dir)
    return dirs


def _step_env(
    step_id: str, step_dir: str, slug: str, prompt_dirs: dict[str, str] | None = None, prompt_path: str = "", artifacts_dir: str = "",
    bindings: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The variables the ENGINE contributes to a step's environment.

    Only what the engine actually knows: which step, which attempt, where the
    step's own files are, and the run's slug. Everything else a script reads
    — the repo root, the worktree, the branch — belongs to the driver, which
    is the thing that created them.

    The caller's environment is deliberately absent: this block is printed as
    part of the payload, and copying os.environ into it would print every
    secret the engine was started with. The driver merges it over its own.
    """
    # No ORCHESTRATOR_ATTEMPT: how many times a step has run is run history,
    # which the driver owns. The engine guessing it is how a retry cap gets
    # silently disarmed.
    env = {"ORCHESTRATOR_STEP_ID": step_id}
    if slug:
        env["ORCHESTRATOR_CHANGE_ID"] = slug
        env["CHANGE_ID"] = slug
    if step_dir:
        env["ORCHESTRATOR_STEP_DIR"] = step_dir
    if prompt_dirs:
        # Every judgment step's charter dir in this workflow. The learn
        # charter reads it to know where a proposed scenario could land.
        env["ORCHESTRATOR_PROMPT_DIRS"] = json.dumps(prompt_dirs, sort_keys=True)
    if prompt_path:
        # The roots persist-learnings confines an append to. Pack-derived, so
        # the engine knows it; without it every proposed row is skipped.
        env["ORCHESTRATOR_PROMPT_PATH"] = prompt_path
    if artifacts_dir:
        env["ORCHESTRATOR_ARTIFACTS_DIR"] = artifacts_dir  # echoes the driver's argv
    if bindings:
        # The step's tool bindings, so a charter can read them. None = unbound.
        env["ORCHESTRATOR_BINDINGS"] = json.dumps(bindings, sort_keys=True, separators=(",", ":"))
    return env


def _fingerprint(step_id: str, step_dir: str, in_paths: dict[str, str], config_root: Path) -> str:
    """sha256 over everything a side-effect-free step's result can depend on.

    The step's contract dir and charter/script dir (relative path + bytes of
    every regular file, sorted) and each ``in`` artifact (name, path, bytes, or
    a marker when absent). Relative ``in`` paths resolve against cwd, as in
    ``validate_out``. Two equal fingerprints mean the same step would run on
    the same inputs; deciding to skip is the driver's, which has the history.
    """
    digest = hashlib.sha256()

    def feed(*parts: bytes) -> None:
        for part in parts:
            digest.update(len(part).to_bytes(8, "big") + part)

    roots = [config_root / "steps" / step_id]
    if step_dir and Path(step_dir) not in roots:
        roots.append(Path(step_dir))
    for n, root in enumerate(roots):
        files = sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        for path in files:
            feed(f"dir{n}/{path.relative_to(root).as_posix()}".encode(), path.read_bytes())
    for name, rel in sorted(in_paths.items()):
        path = Path(rel) if Path(rel).is_absolute() else Path.cwd() / rel
        feed(f"in/{name}={rel}".encode(), path.read_bytes() if path.is_file() else b"\0missing")
    return digest.hexdigest()


def build_step(
    entry: dict[str, Any],
    doc: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    config_root: Path,
    slug: str,
    route: str,
    artifacts_dir: str = "",
    bindings: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build the ready-step answer for one workflow entry."""
    step_id = entry["id"]
    base = artifacts_base(doc, slug, artifacts_dir)
    # Resolve the source pack and role skills once; both helpers share them.
    source = _source_pack_root(config_root)
    role_dirs = _role_skill_dirs(entries, config_root, source)
    prompt_dirs = _prompt_dir_map(entries, config_root, source=source, role_dirs=role_dirs)
    prompt_path_env = _prompt_roots(config_root, entries, source=source, role_dirs=role_dirs)
    result: dict[str, Any] = {
        "status": "ready",
        "step_id": step_id,
        "route": route,
    }

    # A gate has no contract file: the workflow entry IS the contract.
    if entry.get("_gate"):
        result["kind"] = KIND_GATE
        result["payload"] = {
            "step_id": step_id,
            "show": _show_paths(entries, entry.get("show") or [], base, config_root),
            "approve_as": str(entry.get("approve_as") or ""),
        }
        return result

    try:
        contract = load_contract_for_step(step_id, config_root)
    except (FileNotFoundError, ContractError, ContractNotFoundError) as exc:
        raise NextError(str(exc)) from exc

    if isinstance(contract, GateStepContract):
        result["kind"] = KIND_GATE
        result["payload"] = {
            "step_id": step_id,
            "show": _show_paths(entries, list(contract.show), base, config_root),
            "approve_as": contract.approve_as,
        }
        return result

    in_paths, _in_schema = _resolve_io(contract.inputs, base)
    out_paths, out_schema = _resolve_io(contract.outputs, base)

    step_bindings = {r: (bindings or {}).get(r) for r in tool_roles(contract.tools)}
    payload: dict[str, Any] = {
        "step_id": step_id,
        "in": in_paths,
        "out": out_paths,
        "out_schema": out_schema,
        "tools": list(contract.tools),
        # Only the roles this step's tools name; an unbound role is None —
        # the engine does not guess, the driver falls back to detection.
        "bindings": step_bindings,
        "side_effects": list(contract.side_effects),
        # Declared by the workflow, echoed as data: with no state to check
        # against, the engine cannot enforce that a token was ever issued.
        # Whoever honours `requires:` is the driver holding the approvals.
        "requires": str(entry.get("requires") or ""),
    }

    if isinstance(contract, ScriptStepContract):
        result["kind"] = KIND_EXEC
        step_dir = str(Path(contract.run).parent)
        payload["run_path"] = contract.run
        payload["state_mutating"] = bool(contract.state_mutating)
    else:
        result["kind"] = KIND_JUDGMENT
        step_dir = contract.prompt_dir or ""
        payload["prompt_path"] = contract.prompt_path
        payload["max_turns"] = contract.max_turns

    payload["step_dir"] = step_dir
    # Opt-in only: the fingerprint covers the step's own files and declared
    # `in` artifacts, and the engine cannot know what else a step reads.
    payload["fingerprint"] = (
        _fingerprint(step_id, step_dir, in_paths, config_root) if contract.skip_when_unchanged else None
    )
    payload["env"] = _step_env(step_id, step_dir, slug, prompt_dirs, prompt_path_env, artifacts_dir, step_bindings)
    if isinstance(contract, ScriptStepContract):
        for key, value in contract.params.items():
            payload["env"].setdefault(key, value)

    result["payload"] = payload
    return result


# ---------------------------------------------------------------------------
# the exec stdout protocol
# ---------------------------------------------------------------------------
def parse_script_stdout(stdout: str) -> dict[str, Any]:
    """Parse a script step's stdout into ``{status, outputs, state_patch}``.

    The protocol is the last JSON line of stdout, in either shape:

      ``{"status": "...", "outputs": {...}}``   — explicit status
      ``{"status": "...", "k": v, ...}``        — status plus flat outputs
      ``{"k": v, ...}``                         — flat outputs, status completed

    ``state_patch`` is lifted from the top level or from ``outputs``. The
    engine parses it so every driver does not have to, then hands the pieces
    straight back — it applies nothing, because it stores nothing.
    """
    parsed: Any = {}
    lines = (stdout or "").strip().splitlines()
    if lines:
        try:
            parsed = json.loads(lines[-1])
        except (json.JSONDecodeError, ValueError):
            parsed = {}
    if not isinstance(parsed, dict):
        return {"status": "completed", "outputs": {}, "state_patch": None}

    raw_status, raw_outputs = parsed.get("status"), parsed.get("outputs")
    if isinstance(raw_status, str) and isinstance(raw_outputs, dict):
        status, outputs = raw_status, dict(raw_outputs)
    elif isinstance(raw_status, str):
        status = raw_status
        outputs = {k: v for k, v in parsed.items() if k not in ("status", "state_patch")}
    else:
        status, outputs = "completed", dict(parsed)

    patch = parsed.get("state_patch")
    if not isinstance(patch, dict):
        patch = outputs.get("state_patch")
    return {
        "status": status,
        "outputs": outputs,
        "state_patch": patch if isinstance(patch, dict) else None,
    }


# ---------------------------------------------------------------------------
# judgment output validation — the trust boundary for agent output
# ---------------------------------------------------------------------------
def _check_artifact(name: str, path: Path, checks: dict[str, Any]) -> list[str]:
    """Every way an existing artifact fails its out's ``checks:`` block."""
    problems: list[str] = []
    if "min_bytes" in checks and path.stat().st_size < checks["min_bytes"]:
        problems.append(f"out.{name}: {path.stat().st_size} bytes, need at least {checks['min_bytes']}")
    if "contains" not in checks and "parses" not in checks:
        return problems
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [*problems, f"out.{name}: not valid UTF-8 text"]
    problems += [f"out.{name}: does not contain {s!r}" for s in checks.get("contains") or [] if s not in text]
    fmt = checks.get("parses")
    if fmt:
        try:
            json.loads(text) if fmt == "json" else yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as exc:
            problems.append(f"out.{name}: does not parse as {fmt}: {str(exc).splitlines()[0] if str(exc) else exc!r}")
    return problems


def validate_out(contract: Any, out: dict[str, Any], base: PurePosixPath) -> list[str]:
    """Every way ``out`` fails the contract's ``out:`` block.

    Artifact outs must exist on disk; ``type: enum`` outs must carry a
    declared value; any other declared out must simply be present. An artifact
    out's ``checks:`` (``min_bytes``, ``contains``, ``parses``) run against the
    file once it exists. An empty list means the payload satisfies the contract.

    A relative path — the engine's own ``out`` paths are relative — resolves
    against the process cwd, which is the worktree the driver invoked the CLI
    from. An absolute path is checked exactly as given.
    """
    declared = getattr(contract, "outputs", None) or {}
    problems: list[str] = []
    for name, spec in declared.items():
        optional = bool(spec.get("optional"))
        artifact = spec.get("artifact")
        if artifact:
            reported = str(out.get(name) or "")
            # Optional means the step may not produce it at all. Naming a
            # path is a claim that it exists, and a claim is checked — an
            # unchecked claim is how a stub gets read as real work.
            if optional and not reported:
                continue
            path = Path(reported) if reported else Path(base / str(artifact))
            if not path.is_absolute():
                path = Path.cwd() / path
            if not path.is_file():
                problems.append(f"out.{name}: artifact not found at {path}")
            else:
                problems.extend(_check_artifact(name, path, spec.get("checks") or {}))
            continue
        if name not in out or out[name] is None:
            if not optional:
                problems.append(f"out.{name}: missing (declared type: {spec.get('type')})")
            continue
        if spec.get("type") == "enum":
            values = spec.get("values") or []
            if out[name] not in values:
                problems.append(f"out.{name}: {out[name]!r} not one of {values}")
    return problems


# ---------------------------------------------------------------------------
# the verb
# ---------------------------------------------------------------------------
def next_step(
    workflow: str,
    *,
    config_root: Path,
    slug: str = "",
    after: str = "",
    status: str = "",
    exit_code: int | None = None,
    stdout_file: str = "",
    out: dict[str, Any] | None = None,
    attempt: int = 1,
    artifacts_dir: str = "",
    bindings_files: list[Path] | None = None,
) -> dict[str, Any]:
    """Answer what runs next. Pure: reads config and disk, writes nothing."""
    try:
        bindings = load_bindings(config_root, bindings_files)
    except BindingsError as exc:
        raise NextError(str(exc)) from exc
    doc = load_workflow(workflow, config_root)
    entries = step_entries(doc)
    out = dict(out or {})

    if not after:
        return build_step(
            entries[0],
            doc,
            entries,
            config_root=config_root,
            slug=slug,
            route="next",
            artifacts_dir=artifacts_dir,
            bindings=bindings,
        )

    index = _index_of(entries, after)
    entry = entries[index]
    base = artifacts_base(doc, slug, artifacts_dir)
    recorded: dict[str, Any] = {}

    # --- derive the outcome ------------------------------------------------
    if exit_code is not None:
        # An exec step: the driver reports what it observed, and the engine
        # parses the stdout protocol so every driver need not reimplement it.
        if exit_code != 0:
            status = "failed"
            recorded = {
                "status": "failed",
                "outputs": {"reason": f"script exited {exit_code}"},
                "state_patch": None,
                "exit_code": exit_code,
            }
        else:
            stdout = ""
            if stdout_file:
                try:
                    stdout = Path(stdout_file).read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    raise NextError(f"--stdout-file unreadable: {exc}") from exc
            parsed = parse_script_stdout(stdout)
            recorded = {**parsed, "exit_code": exit_code}
            if parsed["status"] == "await_input":
                # The step asked a question. Nothing is parked — the engine
                # holds nothing; the driver answers and calls back with
                # `--after` this same step.
                return {
                    "status": "needs_you",
                    "step_id": after,
                    "await_input": parsed["outputs"],
                    "recorded": recorded,
                }
            status = parsed["status"]
            out = {**parsed["outputs"], **out}

    if status not in VALID_STATUSES:
        raise NextError(f"--status must be one of {', '.join(VALID_STATUSES)} (got {status!r})")
    recorded.setdefault("status", status)
    recorded.setdefault("outputs", out)

    # --- validate a judgment step's declared output ------------------------
    # The trust boundary: an agent's claim that it produced what the contract
    # asked for is checked against the contract and the filesystem.
    if status in ("completed", "failed") and not entry.get("_gate") and exit_code is None:
        try:
            contract = load_contract_for_step(after, config_root)
        except (FileNotFoundError, ContractError, ContractNotFoundError):
            contract = None
        # A judgment step may ask a human instead of finishing. Checked before
        # validation (artifacts may be missing) and wins over failed/fail_on/
        # reset_to/on_failure/max_retries.
        if isinstance(contract, AgentStepContract) and asking_out(contract, out):
            return {
                "status": "needs_you",
                "step_id": after,
                "await_input": out,
                "recorded": {"status": "await_input", "outputs": out},
            }
        if status == "completed" and isinstance(contract, AgentStepContract):
            problems = validate_out(contract, out, base)
            if problems:
                return {
                    "status": "error",
                    "step_id": after,
                    "error": "invalid out: " + "; ".join(problems),
                }
            # A contract-declared negative verdict IS a failure, whatever the
            # driver called it. The step ran fine; the work it judged did not
            # pass, so the workflow takes the on_failure edge rather than
            # advancing onto rejected work.
            verdict = failing_verdict(contract, out)
            if verdict:
                status = "failed"
                recorded["status"] = "failed"
                recorded["derived_from"] = f"fail_on ({verdict})"

    def _emit(target_entry, route):
        result = build_step(
            target_entry,
            doc,
            entries,
            config_root=config_root,
            slug=slug,
            route=route,
            artifacts_dir=artifacts_dir,
            bindings=bindings,
        )
        result["recorded"] = recorded
        return result

    # --- route -------------------------------------------------------------
    if status == "abandoned":
        # Re-queue the same step, unchanged: current semantics.
        return _emit(entry, "retry")

    max_retries = int(entry.get("max_retries") or DEFAULT_MAX_RETRIES)

    if status == "failed":
        target_id, route = "", ""

        # A step may name its own rework target, which wins over the static
        # edge — but only at or before itself, so a failure cannot skip work.
        reset_to = str(out.get("reset_to") or "").strip()
        if reset_to:
            ids = [e["id"] for e in entries]
            if reset_to in ids and ids.index(reset_to) <= index:
                target_id, route = reset_to, "reset_to"

        if not target_id and entry.get("on_failure"):
            target_id, route = str(entry["on_failure"]), "on_failure"

        if not target_id:
            return {
                "status": "needs_you",
                "step_id": after,
                "reason": f"{after} failed and declares no on_failure target",
                "recorded": recorded,
            }
        if attempt >= max_retries:
            return {
                "status": "needs_you",
                "step_id": after,
                "reason": "retries exhausted",
                "recorded": recorded,
            }
        return _emit(entries[_index_of(entries, target_id)], route)

    # completed
    goto = _branch_target(entry.get("routes") or [], out)
    if goto:
        target = _index_of(entries, goto)
        # A backward or self goto is a loop, bounded like an on_failure edge.
        if target <= index and attempt >= max_retries:
            return {"status": "needs_you", "step_id": after, "reason": "retries exhausted", "recorded": recorded}
        return _emit(entries[target], "branch")
    if index + 1 >= len(entries):
        return {"status": "done", "recorded": recorded}
    return _emit(entries[index + 1], "next")
