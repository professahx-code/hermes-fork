"""Native Kanban pause/resume lifecycle tests.

Pause is an operator-controlled hold, not a new workflow column or retry:
the task parks in the existing blocked lane, preserves its source phase and
block-loop history, and can resume only after a running local worker has been
safely terminated.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task_row(conn, task_id: str):
    return conn.execute(
        "SELECT status, block_kind, block_recurrences, current_run_id, "
        "claim_lock, worker_pid, consecutive_failures, last_failure_error "
        "FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()


def _events(conn, task_id: str, kind: str | None = None):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
        (task_id,),
    ).fetchall()
    out = [
        (row["kind"], json.loads(row["payload"]) if row["payload"] else None)
        for row in rows
    ]
    return [event for event in out if kind is None or event[0] == kind]


def test_pause_is_sticky_and_resumes_ready_without_retrying(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="pause ready task", assignee="worker")
        assert kb.get_task(conn, task_id).status == "ready"

        assert kb.pause_task(conn, task_id, reason="operator hold")
        paused = _task_row(conn, task_id)
        assert paused["status"] == "blocked"
        assert paused["block_kind"] == "paused"
        assert paused["block_recurrences"] == 0
        assert kb._has_sticky_block(conn, task_id)
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, task_id).status == "blocked"

        pause_event = _events(conn, task_id, "paused")[-1][1]
        assert pause_event["resume_status"] == "ready"
        assert pause_event["reason"] == "operator hold"
        assert pause_event["worker_termination"]["not_running"] is True

        assert kb.unblock_task(conn, task_id)
        resumed = _task_row(conn, task_id)
        assert resumed["status"] == "ready"
        assert resumed["block_kind"] is None
        assert resumed["block_recurrences"] == 0
        assert not kb._has_sticky_block(conn, task_id)
        assert kb.unblock_task(conn, task_id) is False
        assert kb.pause_task(conn, task_id) is True
        assert kb.pause_task(conn, task_id) is False


def test_pause_preserves_existing_block_loop_history(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="preserve retry history", assignee="worker")
        assert kb.block_task(conn, task_id, reason="transient failure", kind="transient")
        blocked = _task_row(conn, task_id)
        assert blocked["status"] == "blocked"
        assert blocked["block_kind"] == "transient"
        assert blocked["block_recurrences"] == 1

        assert kb.unblock_task(conn, task_id)
        reopened = _task_row(conn, task_id)
        assert reopened["status"] == "ready"
        assert reopened["block_kind"] == "transient"
        assert reopened["block_recurrences"] == 1

        # Pause is an operator hold, not a retry: retain both the retry budget
        # and last failure detail in addition to the block-loop counters.
        conn.execute(
            "UPDATE tasks SET consecutive_failures = 1, last_failure_error = ? WHERE id = ?",
            ("provider timeout", task_id),
        )
        conn.commit()

        assert kb.pause_task(conn, task_id, reason="operator hold")
        paused = _task_row(conn, task_id)
        assert paused["status"] == "blocked"
        assert paused["block_kind"] == "paused"
        pause_payload = _events(conn, task_id, "paused")[-1][1]
        assert pause_payload["previous_block_kind"] == "transient"
        assert pause_payload["previous_block_recurrences"] == 1
        assert pause_payload["previous_consecutive_failures"] == 1
        assert pause_payload["previous_last_failure_error"] == "provider timeout"

        assert kb.unblock_task(conn, task_id)
        resumed = _task_row(conn, task_id)
        assert resumed["status"] == "ready"
        assert resumed["block_kind"] == "transient"
        assert resumed["block_recurrences"] == 1
        assert resumed["consecutive_failures"] == 1
        assert resumed["last_failure_error"] == "provider timeout"


def test_pause_and_resume_preserve_review_lane(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="pause reviewer handoff", assignee="builder")
        claimed = kb.claim_task(conn, task_id)
        assert claimed is not None
        assert kb.request_review(conn, task_id, summary="ready for review", reviewer="reviewer",
                                 expected_run_id=claimed.current_run_id)
        assert kb.get_task(conn, task_id).status == "review"

        assert kb.pause_task(conn, task_id, reason="reviewer unavailable")
        assert kb.get_task(conn, task_id).status == "blocked"
        assert kb.unblock_task(conn, task_id)
        resumed = kb.get_task(conn, task_id)
        assert resumed.status == "review"
        assert resumed.assignee == "reviewer"


def test_pause_resume_rechecks_parent_gate(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        parent_id = kb.create_task(conn, title="upstream task", assignee="planner")
        child_id = kb.create_task(conn, title="dependent task", assignee="worker",
                                  parents=[parent_id])
        assert kb.get_task(conn, child_id).status == "todo"

        assert kb.pause_task(conn, child_id, reason="hold dependent work")
        assert kb.get_task(conn, child_id).status == "blocked"
        assert kb.complete_task(conn, parent_id, result="upstream complete")

        assert kb.unblock_task(conn, child_id)
        assert kb.get_task(conn, child_id).status == "todo"
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child_id).status == "ready"


def test_pause_running_worker_terminates_before_releasing_run(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[tuple] = []

    def terminate(pid, claim_lock, *, signal_fn=None, started_at=None):
        called.append((pid, claim_lock, started_at))
        return {"prev_pid": pid, "host_local": True, "termination_attempted": True,
                "terminated": True, "sigkill": False}

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", terminate)

    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="pause active worker", assignee="worker")
        claimed = kb.claim_task(conn, task_id)
        assert claimed is not None
        run_id = claimed.current_run_id
        claim = conn.execute(
            "SELECT claim_lock FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()["claim_lock"]
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
            (43210, "test-worker-fingerprint", task_id),
        )
        conn.commit()

        assert kb.pause_task(conn, task_id, reason="operator requested pause")
        assert called == [(43210, claim, "test-worker-fingerprint")]

        paused = _task_row(conn, task_id)
        assert paused["status"] == "blocked"
        assert paused["block_kind"] == "paused"
        assert paused["current_run_id"] is None
        assert paused["claim_lock"] is None
        assert paused["worker_pid"] is None
        event = _events(conn, task_id, "paused")[-1][1]
        assert event["resume_status"] == "ready"
        assert event["worker_termination"]["terminated"] is True

        run = conn.execute(
            "SELECT status, outcome, ended_at FROM task_runs WHERE id = ?", (run_id,),
        ).fetchone()
        assert run["status"] == "blocked"
        assert run["outcome"] == "blocked"
        assert run["ended_at"] is not None

        assert kb.unblock_task(conn, task_id)
        assert kb.get_task(conn, task_id).status == "ready"


def test_pause_refuses_unverifiable_running_worker_without_mutation(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def terminate(*args, **kwargs):
        nonlocal called
        called = True
        return {"terminated": True}

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", terminate)
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="remote worker", assignee="worker")
        assert kb.claim_task(conn, task_id) is not None
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, claim_lock = ? WHERE id = ?",
            (43211, "another-host:claim", task_id),
        )
        conn.commit()

        with pytest.raises(RuntimeError, match="host-local PID/claim identity"):
            kb.pause_task(conn, task_id)

        assert called is False
        row = _task_row(conn, task_id)
        assert row["status"] == "running"
        assert row["worker_pid"] == 43211
        assert not _events(conn, task_id, "paused")


def test_failed_worker_termination_leaves_running_claim_unchanged(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        kb, "_terminate_reclaimed_worker",
        lambda *args, **kwargs: {"host_local": True, "terminated": False, "signal_refused": True},
    )
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="worker remains live", assignee="worker")
        assert kb.claim_task(conn, task_id) is not None
        claim = conn.execute(
            "SELECT claim_lock FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()["claim_lock"]
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
            (43212, "unverified", task_id),
        )
        conn.commit()

        with pytest.raises(RuntimeError, match="termination was not confirmed"):
            kb.pause_task(conn, task_id)

        row = _task_row(conn, task_id)
        assert row["status"] == "running"
        assert row["claim_lock"] == claim
        assert row["worker_pid"] == 43212
        assert row["current_run_id"] is not None
        assert not _events(conn, task_id, "paused")


def test_pause_command_is_available_through_hermes_kanban(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="CLI pause", assignee="worker")

    output = kc.run_slash(f"pause {task_id} manual hold")
    assert f"Paused {task_id}: manual hold" in output

    with kbc.connect() as conn:
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "blocked"
        assert task.block_kind == "paused"


def test_unblock_preserves_loop_parked_human_override(kanban_home: Path) -> None:
    """Non-pause sticky blocks still require the explicit human override."""
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="human-held task", assignee="worker")
        assert kb.claim_task(conn, task_id) is not None
        assert kb.block_task(conn, task_id, reason="needs owner input", kind="needs_input")
        assert kb.get_task(conn, task_id).status == "blocked"
        assert kb.is_loop_parked(conn, task_id)

        assert kb.unblock_task(conn, task_id) is False
        assert kb.get_task(conn, task_id).status == "blocked"
        assert kb.unblock_task(conn, task_id, allow_loop_parked=True) is True
        assert kb.get_task(conn, task_id).status == "ready"

