#!/usr/bin/env python3
"""Canonicalize GitHub issue webhooks before Hermes durably admits them."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Callable

DEFAULT_REPOSITORIES = frozenset({"professahx-code/zoe-workspace"})
ISSUE_ACTIONS = frozenset({"opened", "edited", "closed", "labeled", "unlabeled", "reopened"})
COMMENT_ACTIONS = frozenset({"created"})
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37})$")


class RetryableReadbackError(RuntimeError):
    """Canonical GitHub state could not be fetched or validated; do not acknowledge."""


def _positive_int(value: Any) -> int:
    if isinstance(value, bool):
        raise RetryableReadbackError("invalid_identifier")
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RetryableReadbackError("invalid_identifier") from exc
    if result <= 0 or str(result) != str(value).strip():
        raise RetryableReadbackError("invalid_identifier")
    return result


def _run_gh_json(endpoint: str, run: Callable[..., Any]) -> dict[str, Any]:
    """Fetch one canonical REST object. All transport/auth/HTTP/JSON failures fail closed."""
    try:
        result = run(
            ["gh", "api", endpoint],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RetryableReadbackError("github_api_unavailable") from exc
    if result.returncode != 0:
        raise RetryableReadbackError("github_api_unavailable")
    try:
        value = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RetryableReadbackError("github_api_invalid_json") from exc
    if not isinstance(value, dict):
        raise RetryableReadbackError("github_api_invalid_object")
    return value


def _repositories_from_env() -> frozenset[str]:
    raw = os.environ.get("HERMES_GITHUB_REPOSITORY_ALLOWLIST", "")
    values = {item.strip().casefold() for item in raw.split(",") if item.strip()}
    return frozenset(values) if values else DEFAULT_REPOSITORIES


def _self_actors_from_env() -> frozenset[str]:
    raw = os.environ.get("HERMES_GITHUB_SELF_ACTORS", "")
    return frozenset(item.strip().casefold() for item in raw.split(",") if item.strip())


def _canonical_issue(repo: str, number: int, run: Callable[..., Any]) -> dict[str, Any]:
    issue = _run_gh_json(f"repos/{repo}/issues/{number}", run)
    expected_url = f"https://github.com/{repo}/issues/{number}"
    if (
        _positive_int(issue.get("id")) <= 0
        or _positive_int(issue.get("number")) != number
        or issue.get("html_url") != expected_url
        or issue.get("state") not in {"open", "closed"}
        or not isinstance(issue.get("title"), str)
        or not issue["title"].strip()
        or not isinstance(issue.get("body"), (str, type(None)))
        or not isinstance(issue.get("updated_at"), str)
        or not isinstance(issue.get("user"), dict)
        or not isinstance(issue["user"].get("login"), str)
        or not issue["user"]["login"].strip()
        or not isinstance(issue.get("labels"), list)
    ):
        raise RetryableReadbackError("canonical_issue_incomplete")
    labels: list[dict[str, str]] = []
    for label in issue["labels"]:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            raise RetryableReadbackError("canonical_issue_incomplete")
        labels.append({"name": label["name"]})
    return {
        "id": issue["id"],
        "number": number,
        "title": issue["title"],
        "body": issue.get("body"),
        "state": issue["state"],
        "state_reason": issue.get("state_reason"),
        "html_url": expected_url,
        "updated_at": issue["updated_at"],
        "user": {"login": issue["user"]["login"]},
        "labels": labels,
    }


def canonicalize_event(
    payload: dict[str, Any],
    event_type: str,
    *,
    run: Callable[..., Any] = subprocess.run,
    repositories: frozenset[str] | None = None,
    self_actors: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return an agent-safe event built from canonical GitHub REST objects only."""
    if not isinstance(payload, dict):
        raise RetryableReadbackError("webhook_payload_invalid")

    action = payload.get("action")
    if event_type == "issues":
        if action not in ISSUE_ACTIONS:
            return {"__hermes_ignore__": True, "ignore_reason": "unsupported_action"}
    elif event_type == "issue_comment":
        if action not in COMMENT_ACTIONS:
            return {"__hermes_ignore__": True, "ignore_reason": "unsupported_action"}
    else:
        return {"__hermes_ignore__": True, "ignore_reason": "unsupported_event"}

    repository = payload.get("repository")
    repo = repository.get("full_name") if isinstance(repository, dict) else None
    if not isinstance(repo, str) or not _REPOSITORY_RE.fullmatch(repo):
        return {"__hermes_ignore__": True, "ignore_reason": "repository_not_allowed"}
    allowed = repositories if repositories is not None else _repositories_from_env()
    if repo.casefold() not in allowed:
        return {"__hermes_ignore__": True, "ignore_reason": "repository_not_allowed"}

    sender = payload.get("sender")
    sender_login = sender.get("login") if isinstance(sender, dict) else None
    if not isinstance(sender_login, str) or not _LOGIN_RE.fullmatch(sender_login):
        raise RetryableReadbackError("sender_identity_missing")
    actors = self_actors if self_actors is not None else _self_actors_from_env()
    if not actors:
        raise RetryableReadbackError("self_actor_policy_missing")
    if sender_login.casefold() in actors:
        return {"__hermes_ignore__": True, "ignore_reason": "self_authored"}

    issue_payload = payload.get("issue")
    if not isinstance(issue_payload, dict):
        raise RetryableReadbackError("issue_reference_missing")
    number = _positive_int(issue_payload.get("number"))
    canonical_issue = _canonical_issue(repo, number, run)
    result: dict[str, Any] = {
        "_hermes_canonical_github_event": True,
        "event_type": event_type,
        "action": action,
        "sender": {"login": sender_login},
        "repository": {"full_name": repo},
        "issue": canonical_issue,
    }

    if event_type == "issue_comment":
        comment_payload = payload.get("comment")
        if not isinstance(comment_payload, dict):
            raise RetryableReadbackError("comment_reference_missing")
        comment_id = _positive_int(comment_payload.get("id"))
        comment = _run_gh_json(f"repos/{repo}/issues/comments/{comment_id}", run)
        expected_issue_url = f"https://api.github.com/repos/{repo}/issues/{number}"
        expected_comment_url = f"https://github.com/{repo}/issues/{number}#issuecomment-{comment_id}"
        user = comment.get("user")
        if (
            _positive_int(comment.get("id")) != comment_id
            or comment.get("issue_url") != expected_issue_url
            or comment.get("html_url") != expected_comment_url
            or not isinstance(comment.get("body"), str)
            or not isinstance(comment.get("created_at"), str)
            or not isinstance(user, dict)
            or not isinstance(user.get("login"), str)
            or user["login"].casefold() != sender_login.casefold()
        ):
            raise RetryableReadbackError("canonical_comment_incomplete")
        result["comment"] = {
            "id": comment_id,
            "body": comment["body"],
            "html_url": expected_comment_url,
            "created_at": comment["created_at"],
            "user": {"login": user["login"]},
        }
    return result


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise RetryableReadbackError("webhook_payload_invalid")
        event_type = payload.pop("_hermes_event_type", "")
        result = canonicalize_event(payload, event_type)
        sys.stdout.write(json.dumps(result, separators=(",", ":"), ensure_ascii=False))
        return 0
    except (RetryableReadbackError, json.JSONDecodeError, UnicodeDecodeError):
        sys.stderr.write("canonical GitHub readback unavailable or invalid\n")
        return 75


if __name__ == "__main__":
    raise SystemExit(main())
