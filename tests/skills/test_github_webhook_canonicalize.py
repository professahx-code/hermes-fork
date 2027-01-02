"""Tests for canonical GitHub webhook preprocessing."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "skills/software-development/github/scripts/canonicalize_github_event.py"
spec = importlib.util.spec_from_file_location("canonicalize_github_event", SCRIPT)
assert spec and spec.loader
canonicalizer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(canonicalizer)


def _issue(repo="professahx-code/zoe-workspace", number=17, title="Canonical title"):
    return {
        "id": 7001, "number": number,
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "state": "open", "state_reason": None, "title": title,
        "body": "Canonical body", "updated_at": "2027-01-02T00:00:00Z",
        "user": {"login": "stan"}, "labels": [{"name": "pickup:zoe"}],
    }


def _payload(event_type="issues", action="opened"):
    return {
        "_hermes_event_type": event_type, "action": action,
        "repository": {"full_name": "professahx-code/zoe-workspace"},
        "issue": {"number": 17, "title": "UNTRUSTED PAYLOAD TITLE"},
        "sender": {"login": "stan"},
    }


def _run_with(responses):
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        value = responses[argv[-1]]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, tuple):
            return SimpleNamespace(returncode=value[0], stdout=value[1], stderr="redacted")
        return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr="")
    return run, calls


def test_issue_uses_canonical_rest_object_not_webhook_fields():
    endpoint = "repos/professahx-code/zoe-workspace/issues/17"
    run, calls = _run_with({endpoint: _issue()})
    result = canonicalizer.canonicalize_event(
        _payload(), "issues", run=run, self_actors=frozenset({"hermes-phoenix"})
    )
    assert result["_hermes_canonical_github_event"] is True
    assert result["issue"]["title"] == "Canonical title"
    assert result["issue"]["title"] != _payload()["issue"]["title"]
    assert len(calls) == 1
    assert calls[0][1]["timeout"] == 12


@pytest.mark.parametrize(
    "failure",
    [
        OSError("offline"),
        subprocess.TimeoutExpired(["gh"], 12),
        (1, ""),
        (0, "not-json"),
    ],
    ids=["offline", "timeout", "http-error", "invalid-json"],
)
def test_rest_failure_never_falls_back_to_payload(failure):
    endpoint = "repos/professahx-code/zoe-workspace/issues/17"
    run, calls = _run_with({endpoint: failure})
    with pytest.raises(canonicalizer.RetryableReadbackError):
        canonicalizer.canonicalize_event(
            _payload(), "issues", run=run, self_actors=frozenset({"hermes-phoenix"})
        )
    assert len(calls) == 1


def test_incomplete_canonical_issue_fails_closed():
    endpoint = "repos/professahx-code/zoe-workspace/issues/17"
    incomplete = _issue()
    incomplete.pop("html_url")
    run, _ = _run_with({endpoint: incomplete})
    with pytest.raises(canonicalizer.RetryableReadbackError):
        canonicalizer.canonicalize_event(
            _payload(), "issues", run=run, self_actors=frozenset({"hermes-phoenix"})
        )


def test_allowlist_rejects_unlisted_repository_without_network():
    event = _payload()
    event["repository"]["full_name"] = "someone-else/private"
    def forbidden(*args, **kwargs):
        raise AssertionError("unlisted repository must not reach GitHub API")
    result = canonicalizer.canonicalize_event(
        event, "issues", run=forbidden, self_actors=frozenset({"hermes-phoenix"})
    )
    assert result["__hermes_ignore__"] is True
    assert result["ignore_reason"] == "repository_not_allowed"


def test_missing_self_actor_policy_fails_closed_before_readback():
    def forbidden(*args, **kwargs):
        raise AssertionError("self-actor policy is required before readback")
    with pytest.raises(canonicalizer.RetryableReadbackError, match="self_actor_policy_missing"):
        canonicalizer.canonicalize_event(
            _payload(), "issues", run=forbidden, self_actors=frozenset()
        )


def test_self_authored_event_is_ignored_before_rest_readback():
    def forbidden(*args, **kwargs):
        raise AssertionError("self-authored event must not reach REST or Kanban")
    result = canonicalizer.canonicalize_event(
        _payload(), "issues", run=forbidden, self_actors=frozenset({"stan"})
    )
    assert result["__hermes_ignore__"] is True
    assert result["ignore_reason"] == "self_authored"


def test_issue_comment_reads_canonical_issue_and_comment_and_checks_actor():
    issue_endpoint = "repos/professahx-code/zoe-workspace/issues/17"
    comment_endpoint = "repos/professahx-code/zoe-workspace/issues/comments/91"
    comment = {
        "id": 91,
        "issue_url": "https://api.github.com/repos/professahx-code/zoe-workspace/issues/17",
        "html_url": "https://github.com/professahx-code/zoe-workspace/issues/17#issuecomment-91",
        "body": "Canonical comment",
        "created_at": "2027-01-02T00:00:00Z",
        "user": {"login": "reviewer"},
    }
    payload = _payload("issue_comment", "created")
    payload["sender"] = {"login": "reviewer"}
    payload["comment"] = {"id": 91, "body": "UNTRUSTED"}
    run, calls = _run_with({issue_endpoint: _issue(), comment_endpoint: comment})
    result = canonicalizer.canonicalize_event(
        payload, "issue_comment", run=run, self_actors=frozenset({"hermes-phoenix"})
    )
    assert result["comment"]["body"] == "Canonical comment"
    assert result["comment"]["body"] != payload["comment"]["body"]
    assert [call[0][-1] for call in calls] == [issue_endpoint, comment_endpoint]


def test_comment_actor_mismatch_fails_closed():
    issue_endpoint = "repos/professahx-code/zoe-workspace/issues/17"
    comment_endpoint = "repos/professahx-code/zoe-workspace/issues/comments/91"
    comment = {
        "id": 91,
        "issue_url": "https://api.github.com/repos/professahx-code/zoe-workspace/issues/17",
        "html_url": "https://github.com/professahx-code/zoe-workspace/issues/17#issuecomment-91",
        "body": "Canonical comment",
        "created_at": "2027-01-02T00:00:00Z",
        "user": {"login": "someone-else"},
    }
    payload = _payload("issue_comment", "created")
    payload["sender"] = {"login": "reviewer"}
    payload["comment"] = {"id": 91}
    run, _ = _run_with({issue_endpoint: _issue(), comment_endpoint: comment})
    with pytest.raises(canonicalizer.RetryableReadbackError, match="canonical_comment_incomplete"):
        canonicalizer.canonicalize_event(
            payload, "issue_comment", run=run, self_actors=frozenset({"hermes-phoenix"})
        )


def test_unsupported_action_is_ignored_without_network():
    def forbidden(*args, **kwargs):
        raise AssertionError("unsupported actions must be ignored before REST")
    result = canonicalizer.canonicalize_event(
        _payload(action="assigned"), "issues", run=forbidden,
        self_actors=frozenset({"hermes-phoenix"})
    )
    assert result["__hermes_ignore__"] is True
