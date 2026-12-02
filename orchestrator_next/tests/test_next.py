"""`orchestrator next` — the whole engine, exercised as a pure function.

Given a workflow, the step that just ran and how it went, `next` says what
runs next. It stores nothing, so every test here is one call in and one
answer out.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from orchestrator_next.nextstep import NextError, next_step

WORKFLOW = {
    "name": "mini",
    "artifacts_root": "spec/changes/{slug}",
    "steps": [
        "prep",  # exec
        {"gate": "signoff", "show": ["notes"], "approve_as": "impl_token"},
        {"id": "think", "on_failure": "prep", "max_retries": 2, "requires": "impl_token"},  # judgment
        "finish",  # exec
    ],
}


@pytest.fixture
def pack(tmp_path) -> Path:
    """A four-step pack: exec, gate, judgment (with out:), exec."""
    root = tmp_path / "pack"
    (root / "workflows").mkdir(parents=True)
    (root / "workflows" / "mini.yaml").write_text(yaml.safe_dump(WORKFLOW), encoding="utf-8")
    for step_id in ("prep", "finish"):
        d = root / "steps" / step_id
        d.mkdir(parents=True)
        (d / "contract.yaml").write_text(
            yaml.safe_dump({"id": step_id, "kind": "exec", "run": "script.sh"}),
            encoding="utf-8",
        )
        (d / "script.sh").write_text('#!/usr/bin/env bash\necho \'{"reason": "ran"}\'\n', encoding="utf-8")
    think = root / "steps" / "think"
    think.mkdir(parents=True)
    (think / "contract.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "think",
                "kind": "judgment",
                "prompt": "SKILL.md",
                "max_turns": 12,
                "tools": ["fs.read"],
                "out": {
                    "notes": {"artifact": "notes.md"},
                    "complexity": {"type": "enum", "values": ["S", "M", "L"]},
                    "verdict": {"type": "enum", "values": ["pass", "needs_work", "await_input"], "fail_on": ["needs_work"]},
                    "sketch": {"artifact": "sketch.md", "optional": True},
                },
            }
        ),
        encoding="utf-8",
    )
    (think / "SKILL.md").write_text("# think\n", encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """The worktree the driver runs from — the CLI's working directory."""
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def _next(pack, repo, **kw):
    return next_step("mini", config_root=pack, slug="s1", **kw)


# --------------------------------------------------------------- the basics
def test_no_after_returns_the_first_step(pack, repo):
    r = _next(pack, repo)
    assert r["status"] == "ready"
    assert r["step_id"] == "prep"
    assert r["kind"] == "exec"
    assert r["route"] == "next"
    assert r["payload"]["run_path"].endswith("prep/script.sh")
    assert "recorded" not in r, "nothing ran yet"


def test_completed_returns_the_following_entry(pack, repo):
    r = _next(pack, repo, after="prep", exit_code=0)
    assert r["status"] == "ready"
    assert r["step_id"] == "signoff"
    assert r["route"] == "next"


def test_the_last_step_completing_ends_the_run(pack, repo):
    r = _next(pack, repo, after="finish", exit_code=0)
    assert r == {"status": "done", "recorded": r["recorded"]}
    assert r["recorded"]["status"] == "completed"


def test_an_unknown_step_is_an_error(pack, repo):
    with pytest.raises(NextError, match="not in this workflow"):
        _next(pack, repo, after="nope", status="completed")


# ------------------------------------------------------------------- gates
def test_a_gate_is_emitted_with_resolved_show_paths(pack, repo):
    r = _next(pack, repo, after="prep", exit_code=0)
    assert r["kind"] == "gate"
    payload = r["payload"]
    assert payload["approve_as"] == "impl_token"
    # `notes` is declared by think's out:, so the gate shows that path.
    # Relative: the driver joins it to the worktree it owns.
    assert payload["show"]["notes"] == "spec/changes/s1/notes.md"


def test_a_gate_is_passed_by_reporting_it_completed(pack, repo):
    r = _next(pack, repo, after="signoff", status="completed")
    assert r["status"] == "ready"
    assert r["step_id"] == "think"
    assert r["kind"] == "judgment"
    # `requires:` rides along as data; with no state the engine cannot check it.
    assert r["payload"]["requires"] == "impl_token"
    assert r["payload"]["prompt_path"].endswith("think/SKILL.md")


# --------------------------------------------------------- failure routing
def test_failed_routes_to_on_failure(pack, repo):
    r = _next(pack, repo, after="think", status="failed", attempt=1)
    assert r["status"] == "ready"
    assert r["step_id"] == "prep"
    assert r["route"] == "on_failure"
    # No attempt echo: the engine keeps no history, so it cannot count.
    assert "attempt" not in r


def test_retries_exhausted_needs_you(pack, repo):
    """think declares max_retries: 2, so a 2nd failure stops the run."""
    r = _next(pack, repo, after="think", status="failed", attempt=2)
    assert r["status"] == "needs_you"
    assert r["reason"] == "retries exhausted"


def test_failure_with_no_on_failure_target_needs_you(pack, repo):
    r = _next(pack, repo, after="finish", status="failed")
    assert r["status"] == "needs_you"
    assert "no on_failure" in r["reason"]


def test_reset_to_wins_over_the_static_edge(pack, repo):
    """A step may name its own rework target, at or before itself."""
    r = _next(pack, repo, after="think", status="failed", out={"reset_to": "signoff"}, attempt=1)
    assert r["step_id"] == "signoff"
    assert r["route"] == "reset_to"


def test_reset_to_after_the_current_step_is_ignored(pack, repo):
    """A failure must never skip work: a later target falls back to on_failure."""
    r = _next(pack, repo, after="think", status="failed", out={"reset_to": "finish"}, attempt=1)
    assert r["step_id"] == "prep"
    assert r["route"] == "on_failure"


def test_abandoned_re_queues_the_same_step(pack, repo):
    r = _next(pack, repo, after="think", status="abandoned", attempt=1)
    assert r["step_id"] == "think"
    assert r["route"] == "retry"
    assert "attempt" not in r


# ------------------------------------------------- the exec stdout protocol
def test_exec_stdout_is_parsed_and_echoed_not_applied(pack, repo, tmp_path):
    out = tmp_path / "out.json"
    out.write_text(
        '{"status": "completed", "outputs": {"reason": "did it"}, "state_patch": {"branch": "feat/x"}}\n',
        encoding="utf-8",
    )
    r = _next(pack, repo, after="prep", exit_code=0, stdout_file=str(out))
    assert r["step_id"] == "signoff"
    rec = r["recorded"]
    assert rec["outputs"] == {"reason": "did it"}
    assert rec["state_patch"] == {"branch": "feat/x"}
    # Echoed, never applied: the engine wrote nothing anywhere.
    assert list(repo.iterdir()) == []


def test_a_nonzero_exit_takes_the_failure_route(pack, repo):
    r = _next(pack, repo, after="think", exit_code=3, attempt=1)
    assert r["step_id"] == "prep"
    assert r["route"] == "on_failure"
    assert r["recorded"]["status"] == "failed"
    assert r["recorded"]["exit_code"] == 3


def test_await_input_needs_you(pack, repo, tmp_path):
    out = tmp_path / "out.json"
    out.write_text(
        '{"status": "await_input", "outputs": {"ask": "Ship it?", "options": [{"label": "yes"}]}}\n',
        encoding="utf-8",
    )
    r = _next(pack, repo, after="prep", exit_code=0, stdout_file=str(out))
    assert r["status"] == "needs_you"
    assert r["step_id"] == "prep"
    assert r["await_input"]["ask"] == "Ship it?"


def test_judgment_await_input_needs_you_before_validation(pack, repo, tmp_path):
    """No notes.md written: an ask must not trip `invalid out`."""
    out = {"verdict": "await_input", "ask": "Which scope?"}
    r = _next(pack, repo, after="think", status="completed", out=out, attempt=1)
    assert r["status"] == "needs_you"
    assert r["step_id"] == "think"
    assert r["await_input"] == out
    assert r["recorded"] == {"status": "await_input", "outputs": out}
    assert "route" not in r
    # same response shape as the exec ask
    ex = tmp_path / "out.json"
    ex.write_text('{"status": "await_input", "outputs": {"ask": "q"}}\n', encoding="utf-8")
    e = _next(pack, repo, after="prep", exit_code=0, stdout_file=str(ex))
    assert set(r) == set(e)


def test_judgment_await_input_wins_over_failed(pack, repo):
    out = {"verdict": "await_input", "ask": "Which scope?", "reset_to": "prep"}
    r = _next(pack, repo, after="think", status="failed", out=out, attempt=2)
    assert r["status"] == "needs_you"
    assert r["step_id"] == "think"
    assert r["await_input"] == out
    assert "route" not in r


def test_await_input_on_enum_without_value_is_invalid(pack, repo):
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "await_input"})
    assert r["status"] == "error"
    assert "invalid out" in r["error"]


def test_unparseable_stdout_is_a_plain_completion(pack, repo, tmp_path):
    out = tmp_path / "out.json"
    out.write_text("just some log lines\nnot json\n", encoding="utf-8")
    r = _next(pack, repo, after="prep", exit_code=0, stdout_file=str(out))
    assert r["step_id"] == "signoff"
    assert r["recorded"]["status"] == "completed"


# ------------------------------------- judgment output validation (trust boundary)
def _artifacts(repo) -> Path:
    return repo / "spec" / "changes" / "s1"


def test_invalid_out_is_an_error_not_a_route(pack, repo):
    """The agent claimed a value the contract does not allow."""
    _artifacts(repo).mkdir(parents=True)
    (_artifacts(repo) / "notes.md").write_text("notes\n", encoding="utf-8")
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "XXL"})
    assert r["status"] == "error"
    assert "complexity" in r["error"]


def test_a_missing_artifact_is_an_error(pack, repo):
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "M"})
    assert r["status"] == "error"
    assert "notes" in r["error"]


def test_a_satisfied_out_advances(pack, repo):
    _artifacts(repo).mkdir(parents=True)
    (_artifacts(repo) / "notes.md").write_text("notes\n", encoding="utf-8")
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "M", "verdict": "pass"})
    assert r["status"] == "ready"
    assert r["step_id"] == "finish"


# -------------------------------------------------------------- invariants
def test_the_engine_never_spawns_a_process(pack, repo, monkeypatch):
    """The driver owns every subprocess; `next` is a pure function."""

    def boom(*args, **kwargs):
        raise AssertionError(f"the engine spawned a process: {args!r}")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "check_output", boom)

    _next(pack, repo)
    _next(pack, repo, after="prep", exit_code=0)
    _next(pack, repo, after="think", status="failed")


def test_the_payload_never_leaks_the_engines_environment(pack, repo, monkeypatch):
    """`next` prints its payload, so env must carry no ambient secrets."""
    monkeypatch.setenv("MY_API_TOKEN", "super-secret-value")
    r = _next(pack, repo)
    env = r["payload"]["env"]
    assert "MY_API_TOKEN" not in env
    assert "super-secret-value" not in str(r)
    assert env["ORCHESTRATOR_STEP_ID"] == "prep"
    assert env["CHANGE_ID"] == "s1"
    # The repo root is the driver's to know, not the engine's — and so is how
    # many times a step has run.
    assert "REPO_ROOT" not in env and "ORCHESTRATOR_REPO_ROOT" not in env
    assert "ORCHESTRATOR_ATTEMPT" not in env
    assert "ORCHESTRATOR_ARTIFACTS_DIR" not in env, "set only when the driver passes the flag"
    # With the flag, that key joins the engine-set allow-list and nothing else changes.
    keys = set(env)
    with_dir = _next(pack, repo, artifacts_dir="/abs")["payload"]["env"]
    assert set(with_dir) - keys == {"ORCHESTRATOR_ARTIFACTS_DIR"}
    assert "MY_API_TOKEN" not in with_dir


def test_next_writes_nothing(pack, repo):
    """No state: a full sweep of calls must leave the filesystem untouched."""
    before = sorted(p.name for p in repo.iterdir())
    _next(pack, repo)
    _next(pack, repo, after="prep", exit_code=0)
    _next(pack, repo, after="signoff", status="completed")
    _next(pack, repo, after="think", status="abandoned")
    assert sorted(p.name for p in repo.iterdir()) == before


# ------------------------------------------- every real workflow terminates
def test_every_real_workflow_walks_to_done(real_pack, tmp_path, monkeypatch):
    """Walk each shipped workflow start→finish with all-completed outcomes."""
    workflows = sorted(p.stem for p in (real_pack / "workflows").glob("*.yaml"))
    assert workflows, "no workflows in the pack"
    for name in workflows:
        repo = tmp_path / name
        repo.mkdir()
        monkeypatch.chdir(repo)  # an empty dir: artifacts must not depend on it
        adir = str(tmp_path / f"{name}-artifacts")
        seen, step = [], next_step(name, config_root=real_pack, slug="s1", artifacts_dir=adir)
        for _ in range(200):
            if step["status"] == "done":
                break
            assert step["status"] == "ready", (name, step)
            seen.append(step["step_id"])
            # Play the driver: write whatever the step declared it produces,
            # then report the declared values back.
            out = {}
            for out_name, path in (step["payload"].get("out") or {}).items():
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_text(f"{out_name}\n", encoding="utf-8")
                out[out_name] = path
            for out_name, spec in (step["payload"].get("out_schema") or {}).items():
                if spec.get("artifact"):
                    continue  # an optional artifact: leave it unclaimed
                values = spec.get("values") or []
                out[out_name] = next((v for v in values if v != "await_input"), "ok")
            step = next_step(
                name,
                config_root=real_pack,
                slug="s1",
                after=step["step_id"],
                status="completed",
                out=out,
                artifacts_dir=adir,
            )
        else:
            raise AssertionError(f"{name} did not terminate: {seen}")
        # It visited every step the workflow declares, in order. A workflow
        # with routes: branches, so its walk is an in-order subsequence.
        raw = yaml.safe_load((real_pack / "workflows" / f"{name}.yaml").read_text())["steps"]
        declared = [s if isinstance(s, str) else (s.get("id") or s.get("gate")) for s in raw]
        if any(isinstance(s, dict) and s.get("routes") for s in raw):
            remaining = iter(declared)
            assert all(s in remaining for s in seen), (name, seen)
            assert seen[-1] == declared[-1], (name, seen)
        else:
            assert seen == declared, name


# --------------------------------------------- relative paths & the slug
def test_artifact_paths_are_relative_to_the_working_dir(pack, repo):
    """The engine names a location under the worktree; it does not own one."""
    r = _next(pack, repo, after="signoff", status="completed")
    payload = r["payload"]
    assert payload["out"]["notes"] == "spec/changes/s1/notes.md"
    assert not Path(payload["out"]["notes"]).is_absolute()
    # The step's own files DO come back absolute: they derive from --config.
    assert Path(payload["prompt_path"]).is_absolute()
    assert Path(payload["step_dir"]).is_absolute()


def test_a_template_needing_a_slug_errors_without_one(pack):
    """No silent default: `{slug}` with no --slug is a loud failure."""
    with pytest.raises(NextError, match="no --slug"):
        next_step("mini", config_root=pack, slug="")


def test_out_artifact_check_resolves_against_the_cwd(pack, repo, tmp_path):
    """A relative --out path is checked in the tree the CLI runs from."""
    (repo / "spec" / "changes" / "s1").mkdir(parents=True)
    (repo / "spec" / "changes" / "s1" / "notes.md").write_text("n\n")
    r = _next(
        pack,
        repo,
        after="think",
        status="completed",
        out={"notes": "spec/changes/s1/notes.md", "complexity": "M", "verdict": "pass"},
    )
    assert r["status"] == "ready", r

    # The same relative path from a different cwd must NOT be found.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    import os

    os.chdir(elsewhere)
    r = _next(
        pack,
        repo,
        after="think",
        status="completed",
        out={"notes": "spec/changes/s1/notes.md", "complexity": "M", "verdict": "pass"},
    )
    assert r["status"] == "error"


def test_an_absolute_out_path_is_checked_as_given(pack, repo, tmp_path):
    """A driver may report an absolute path; it is honoured verbatim."""
    art = tmp_path / "somewhere" / "notes.md"
    art.parent.mkdir(parents=True)
    art.write_text("n\n")
    r = _next(
        pack, repo, after="think", status="completed", out={"notes": str(art), "complexity": "M", "verdict": "pass"}
    )
    assert r["status"] == "ready", r


# ------------------------------------------- fail_on: the engine derives it
def test_a_fail_on_verdict_routes_as_failed_though_reported_completed(pack, repo):
    """A review saying needs_work must not advance onto the work it rejected."""
    (repo / "spec" / "changes" / "s1").mkdir(parents=True)
    (repo / "spec" / "changes" / "s1" / "notes.md").write_text("n\n")
    r = _next(
        pack, repo, after="think", status="completed", attempt=1, out={"complexity": "M", "verdict": "needs_work"}
    )
    assert r["status"] == "ready"
    assert r["step_id"] == "prep", "should take think's on_failure edge"
    assert r["route"] == "on_failure"
    assert r["recorded"]["status"] == "failed"
    assert "fail_on" in r["recorded"]["derived_from"]
    assert "verdict=needs_work" in r["recorded"]["derived_from"]


def test_a_passing_verdict_still_advances(pack, repo):
    (repo / "spec" / "changes" / "s1").mkdir(parents=True)
    (repo / "spec" / "changes" / "s1" / "notes.md").write_text("n\n")
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "M", "verdict": "pass"})
    assert r["step_id"] == "finish"
    assert r["recorded"]["status"] == "completed"
    assert "derived_from" not in r["recorded"]


def test_out_schema_exposes_fail_on(pack, repo):
    """The driver can see which values the contract treats as a rejection."""
    r = _next(pack, repo, after="signoff", status="completed")
    schema = r["payload"]["out_schema"]
    assert schema["verdict"]["fail_on"] == ["needs_work"]
    assert schema["complexity"].get("fail_on") is None


# --------------------------------------------------- ORCHESTRATOR_PROMPT_DIRS
def test_prompt_dirs_maps_every_judgment_step(pack, repo):
    """The learn charter needs step_id -> charter dir; it is pure config."""
    r = _next(pack, repo)
    dirs = json.loads(r["payload"]["env"]["ORCHESTRATOR_PROMPT_DIRS"])
    assert set(dirs) == {"think"}, "only judgment steps have charters"
    assert dirs["think"].endswith("steps/think")
    # Exec steps get the same map — a script may need to write beside another
    # step's charter (persist-learnings does).
    assert r["kind"] == "exec"


def test_prompt_path_roots_actually_contain_the_step_dirs(pack, repo):
    """The confinement roots must make every charter dir legitimate.

    persist-learnings checks each ORCHESTRATOR_PROMPT_DIRS value against
    ORCHESTRATOR_PROMPT_PATH and silently drops any row whose dir falls
    outside. A root that does not exist rejects everything.
    """
    r = _next(pack, repo)
    env = r["payload"]["env"]
    roots = [Path(p) for p in env["ORCHESTRATOR_PROMPT_PATH"].split(os.pathsep)]
    assert roots, "no roots emitted"
    for root in roots:
        assert root.is_dir(), f"emitted a nonexistent root: {root}"
    for step_id, charter_dir in json.loads(env["ORCHESTRATOR_PROMPT_DIRS"]).items():
        assert any(root == Path(charter_dir) or root in Path(charter_dir).parents for root in roots), (
            f"{step_id}'s charter dir is outside the roots: {charter_dir}"
        )


def _steps_entries():
    return [{"id": "think"}]


def _pulled_copy(tmp_path, pack, *, source_layout="config", entries=("steps/think",), write_lock=True):
    """A pulled copy of `pack` plus a source checkout holding the same steps."""
    import shutil

    source = tmp_path / "src"
    root = source / "config" if source_layout == "config" else source
    shutil.copytree(pack, root)
    copy = tmp_path / "pulled"
    shutil.copytree(pack, copy)
    if write_lock:
        (copy / "config-lock.yaml").write_text(
            yaml.safe_dump({"source": str(source), "entries": list(entries)}), encoding="utf-8"
        )
    return copy, root


def test_prompt_dirs_translate_to_the_lock_source(pack, repo, tmp_path):
    from orchestrator_next.nextstep import _prompt_dir_map, _prompt_roots

    copy, src_root = _pulled_copy(tmp_path, pack)
    dirs = _prompt_dir_map(_steps_entries(), copy)
    assert dirs["think"] == str(src_root.resolve() / "steps" / "think")
    assert str(src_root.resolve()) in _prompt_roots(copy).split(os.pathsep)


def test_prompt_dirs_translate_to_a_flat_source(pack, repo, tmp_path):
    from orchestrator_next.nextstep import _prompt_dir_map

    copy, src_root = _pulled_copy(tmp_path, pack, source_layout="flat")
    assert _prompt_dir_map(_steps_entries(), copy)["think"] == str(src_root.resolve() / "steps" / "think")


def test_prompt_dirs_keep_the_pulled_path_without_a_lock(pack, repo, tmp_path):
    from orchestrator_next.nextstep import _prompt_dir_map

    copy, _ = _pulled_copy(tmp_path, pack, write_lock=False)
    dirs = _prompt_dir_map(_steps_entries(), copy)
    assert dirs["think"] == str((copy / "steps" / "think").resolve())


def test_prompt_dirs_keep_the_pulled_path_when_source_is_missing(pack, repo, tmp_path):
    from orchestrator_next.nextstep import _prompt_dir_map

    copy, _ = _pulled_copy(tmp_path, pack)
    (copy / "config-lock.yaml").write_text(
        yaml.safe_dump({"source": str(tmp_path / "gone"), "entries": ["steps/think"]}), encoding="utf-8"
    )
    assert _prompt_dir_map(_steps_entries(), copy)["think"] == str((copy / "steps" / "think").resolve())


def _skill_home(tmp_path, monkeypatch, *roles):
    skills = tmp_path / "skills-home"
    real = tmp_path / "skills-real"
    skills.mkdir()
    for role in roles:
        (real / role).mkdir(parents=True)
        (real / role / "SKILL.md").write_text(f"# {role}\n", encoding="utf-8")
        (skills / role).symlink_to(real / role)
    monkeypatch.setenv("ORCHESTRATOR_SKILLS_DIR", str(skills))
    return real


def test_role_skill_is_added_and_resolved(pack, repo, tmp_path, monkeypatch):
    from orchestrator_next.nextstep import _prompt_dir_map, _prompt_roots

    real = _skill_home(tmp_path, monkeypatch, "thinker")
    (pack / "steps" / "think" / "SKILL.md").write_text(
        "Before acting, read the installed `thinker` skill's `SKILL.md`.\n", encoding="utf-8"
    )
    dirs = _prompt_dir_map(_steps_entries(), pack)
    assert dirs["thinker"] == str((real / "thinker").resolve())
    assert dirs["think"].endswith("steps/think")
    assert str((real / "thinker").resolve()) in _prompt_roots(pack, _steps_entries()).split(os.pathsep)


def test_role_skill_never_overrides_a_step_id(pack, repo, tmp_path, monkeypatch):
    from orchestrator_next.nextstep import _prompt_dir_map

    _skill_home(tmp_path, monkeypatch, "think")
    (pack / "steps" / "think" / "SKILL.md").write_text(
        "Before acting, read the installed `think` skill's `SKILL.md`.\n", encoding="utf-8"
    )
    assert _prompt_dir_map(_steps_entries(), pack)["think"].endswith("steps/think")


def test_role_skill_without_skill_md_is_ignored(pack, repo, tmp_path, monkeypatch):
    from orchestrator_next.nextstep import _prompt_dir_map

    _skill_home(tmp_path, monkeypatch)
    (pack / "steps" / "think" / "SKILL.md").write_text("read the installed `ghost` skill's `SKILL.md`\n", encoding="utf-8")
    assert "ghost" not in _prompt_dir_map(_steps_entries(), pack)


def test_prompt_roots_list_the_source_before_the_pulled_copy(pack, tmp_path):
    """persist-learnings takes the first root holding a charter: source must win."""
    from orchestrator_next.nextstep import _prompt_roots

    copy, src_root = _pulled_copy(tmp_path, pack)
    roots = _prompt_roots(copy, _steps_entries()).split(os.pathsep)
    assert roots[0] == str(src_root.resolve())
    assert roots.index(str(src_root.resolve())) < roots.index(str(copy))


def test_role_skill_prefers_the_source_pack_skills_dir(pack, repo, tmp_path, monkeypatch):
    from orchestrator_next.nextstep import _prompt_dir_map

    copy, src_root = _pulled_copy(tmp_path, pack)
    decoy = _skill_home(tmp_path, monkeypatch, "thinker")  # ORCHESTRATOR_SKILLS_DIR has one too
    suite = src_root.parent / "skills" / "thinker"
    suite.mkdir(parents=True)
    (suite / "SKILL.md").write_text("# thinker\n", encoding="utf-8")
    (copy / "steps" / "think" / "SKILL.md").write_text(
        "read the installed `thinker` skill's `SKILL.md`\n", encoding="utf-8"
    )
    dirs = _prompt_dir_map(_steps_entries(), copy)
    assert dirs["thinker"] == str(suite.resolve())
    assert dirs["thinker"] != str((decoy / "thinker").resolve())


def test_build_step_env_for_a_locked_pack_end_to_end(pack, repo, tmp_path, monkeypatch):
    """The env a driver gets: source-first roots, source charter dirs, source-pack role skills."""
    copy, src_root = _pulled_copy(tmp_path, pack)
    _skill_home(tmp_path, monkeypatch)
    suite = src_root.parent / "skills" / "thinker"
    suite.mkdir(parents=True)
    (suite / "SKILL.md").write_text("# thinker\n", encoding="utf-8")
    (copy / "steps" / "think" / "SKILL.md").write_text(
        "read the installed `thinker` skill's `SKILL.md`\n", encoding="utf-8"
    )
    env = _next(copy, repo)["payload"]["env"]
    roots = env["ORCHESTRATOR_PROMPT_PATH"].split(os.pathsep)
    dirs = json.loads(env["ORCHESTRATOR_PROMPT_DIRS"])
    assert roots[0] == str(src_root.resolve())
    assert dirs["think"] == str(src_root.resolve() / "steps" / "think")
    assert dirs["thinker"] == str(suite.resolve())
    assert str(suite.resolve()) in roots
    assert all(Path(r).is_dir() for r in roots)


def test_an_omitted_optional_artifact_is_accepted(pack, repo):
    """`ux-design` declares optional outs; a driver must not write stubs."""
    (repo / "spec" / "changes" / "s1").mkdir(parents=True)
    (repo / "spec" / "changes" / "s1" / "notes.md").write_text("n\n")
    r = _next(pack, repo, after="think", status="completed", out={"complexity": "M", "verdict": "pass"})  # no `sketch`
    assert r["status"] == "ready", r
    assert r["step_id"] == "finish"


def test_a_present_optional_artifact_is_still_validated(pack, repo):
    """Optional means "may be absent", not "unchecked when named"."""
    art = repo / "spec" / "changes" / "s1"
    art.mkdir(parents=True)
    (art / "notes.md").write_text("n\n")
    r = _next(
        pack,
        repo,
        after="think",
        status="completed",
        out={"complexity": "M", "verdict": "pass", "sketch": "spec/changes/s1/nope.md"},
    )
    assert r["status"] == "error"
    assert "sketch" in r["error"]


def test_out_schema_exposes_optional_on_artifact_outs(pack, repo):
    """Invisible `optional` is what makes a driver write a misleading stub."""
    r = _next(pack, repo, after="signoff", status="completed")
    schema = r["payload"]["out_schema"]
    assert schema["sketch"] == {"artifact": True, "optional": True}
    assert "notes" not in schema, "a required artifact out stays out of schema"


# ------------------------------------------------- attempts terminate a loop
def test_a_rejecting_review_loop_terminates_at_max_retries(pack, repo):
    """The real shape: review fails -> its on_failure target completes ->
    review runs again and fails -> ... must reach `retries exhausted`.

    This is the live infinite-loop hazard. Each hop through `prep` makes the
    run "arrive" at `think` afresh, so a driver that reset the counter on a
    forward move would never exhaust the cap. The rule that saves it: the
    counter is per-step for the WHOLE run, and the cap is checked against the
    failing step's own counter.
    """
    (repo / "spec" / "changes" / "s1").mkdir(parents=True)
    (repo / "spec" / "changes" / "s1" / "notes.md").write_text("n\n")

    runs: dict[str, int] = {}  # the driver's step_history, folded

    def report(step, **kw):
        runs[step] = runs.get(step, 0) + 1
        return _next(pack, repo, after=step, attempt=runs[step], **kw)

    step, guard = "think", 0
    while guard < 20:
        guard += 1
        if step == "think":
            r = report(
                "think",
                status="completed",  # a reviewer that
                out={
                    "complexity": "M",  # always rejects
                    "verdict": "needs_work",
                },
            )
        else:
            r = report(step, exit_code=0)
        if r["status"] == "needs_you":
            assert r["reason"] == "retries exhausted"
            # think declares max_retries: 2, so the SECOND rejection stops it,
            # even though `prep` completed in between and the run re-arrived.
            assert runs["think"] == 2, runs
            assert runs["prep"] == 1, runs
            return
        step = r["step_id"]
    raise AssertionError(f"never exhausted retries: {runs}")


def test_exec_params_preserve_engine_keys_and_reread_between_calls(pack, repo):
    path = pack / "steps" / "prep" / "contract.yaml"
    doc = yaml.safe_load(path.read_text())
    engine_env = _next(pack, repo)["payload"]["env"]
    doc["params"] = {key: "wrong" for key in engine_env}
    doc["params"].update({"COUNT": 3, "FLAG": False, 7: None})
    path.write_text(yaml.safe_dump(doc))
    env = _next(pack, repo)["payload"]["env"]
    assert env == {**engine_env, "COUNT": "3", "FLAG": "False", "7": "None"}
    doc["params"] = {"COUNT": 4}
    path.write_text(yaml.safe_dump(doc))
    assert _next(pack, repo)["payload"]["env"] == {**engine_env, "COUNT": "4"}


@pytest.mark.parametrize("step_id", ["think", "prep"])
def test_nonexec_or_nonmapping_params_are_ignored(pack, repo, step_id):
    path = pack / "steps" / step_id / "contract.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["params"] = {"EXTRA": "ignored"} if step_id == "think" else ["ignored"]
    path.write_text(yaml.safe_dump(doc))
    result = _next(pack, repo, after="signoff", status="completed") if step_id == "think" else _next(pack, repo)
    assert "EXTRA" not in result["payload"]["env"]
    assert "ignored" not in result["payload"]["env"]


def test_gate_preview_duplicate_ids_keep_last_entry_order(pack, repo):
    path = pack / "steps" / "prep" / "contract.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["out"] = {"notes": {"artifact": "prep.md"}}
    path.write_text(yaml.safe_dump(doc))
    workflow = dict(WORKFLOW, steps=[WORKFLOW["steps"][1], "prep", "missing", "think", "prep"])
    (pack / "workflows" / "mini.yaml").write_text(yaml.safe_dump(workflow))
    assert _next(pack, repo)["payload"]["show"] == {"notes": "spec/changes/s1/prep.md"}


# ------------------------------------------------ driver-named artifacts dir
def test_artifacts_dir_is_the_base_and_beats_artifacts_root(pack, repo):
    gate = _next(pack, repo, after="prep", exit_code=0, artifacts_dir="/abs")
    assert gate["payload"]["show"]["notes"] == "/abs/notes.md"
    think = _next(pack, repo, after="signoff", status="completed", artifacts_dir="/abs")
    assert think["payload"]["out"]["notes"] == "/abs/notes.md"
    assert think["payload"]["env"]["ORCHESTRATOR_ARTIFACTS_DIR"] == "/abs"
    assert "spec/changes" not in str(think)


def test_out_artifact_check_uses_artifacts_dir_from_any_cwd(pack, repo, tmp_path):
    adir = tmp_path / "elsewhere"
    adir.mkdir()
    kw = {"after": "think", "status": "completed", "artifacts_dir": str(adir)}
    out = {"notes": str(adir / "notes.md"), "complexity": "S", "verdict": "pass"}
    assert _next(pack, repo, out=out, **kw)["status"] == "error"  # file missing
    (adir / "notes.md").write_text("x\n", encoding="utf-8")
    assert _next(pack, repo, out=out, **kw)["status"] == "ready"
    # A relative-mode name is not found under cwd either: base is the dir.
    out2 = {"complexity": "S", "verdict": "pass", "notes": str(adir / "nope.md")}
    r = _next(pack, repo, out=out2, **kw)
    assert r["status"] == "error" and str(adir / "nope.md") in str(r)


def test_cli_rejects_a_relative_artifacts_dir(pack, repo):
    p = subprocess.run(
        [sys.executable, "-m", "orchestrator_next", "next", "mini", "--config", str(pack),
         "--slug", "s1", "--artifacts-dir", "rel/dir"],
        check=False, capture_output=True, text=True,
    )
    assert p.returncode == 3
    assert json.loads(p.stdout)["status"] == "error"
