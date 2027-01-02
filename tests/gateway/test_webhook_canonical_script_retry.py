"""HTTP retry semantics for required webhook preprocessing."""
import hashlib
import hmac
import json
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter


def _signature(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _app(adapter):
    app = web.Application(client_max_size=adapter._max_body_bytes)
    from tests.gateway.fixtures.webhook_route_authority import mount_authority
    mount_authority(app, adapter)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    return app


def _event():
    return json.dumps({
        "action": "opened",
        "repository": {"full_name": "professahx-code/zoe-workspace"},
        "issue": {"number": 17, "title": "Untrusted"},
        "sender": {"login": "stan"},
    }).encode()


@pytest.mark.asyncio
async def test_retry_mode_returns_503_without_durable_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "canonicalizer.py").write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "print('canonical readback unavailable', file=sys.stderr)\n"
        "raise SystemExit(75)\n",
        encoding="utf-8",
    )
    secret = "fixture-github-secret"
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": secret, "signature": "github", "events": ["issues"],
            "script": "canonicalizer.py", "script_failure_mode": "retry",
            "prompt": "Canonical issue: {issue.title}",
        }},
    }))
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-delivery-1",
        "X-Hub-Signature-256": _signature(body, secret),
    }
    with patch.object(adapter, "_dispatch_agent_run", new_callable=AsyncMock) as dispatch:
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/webhooks/github-issues", data=body, headers=headers)
            assert response.status == 503
            assert response.headers.get("Retry-After") == "30"
            assert await response.json() == {
                "error": "Webhook preprocessing unavailable; retry this delivery"
            }
        dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_mode_requires_json_and_returns_503(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "canonicalizer.py").write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "print('not-json')\n",
        encoding="utf-8",
    )
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": "fixture-secret", "signature": "github", "events": ["issues"],
            "script": "canonicalizer.py", "script_failure_mode": "retry",
            "prompt": "Issue {issue.number}",
        }},
    }))
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-delivery-2",
        "X-Hub-Signature-256": _signature(body, "fixture-secret"),
    }
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/webhooks/github-issues", data=body, headers=headers)
        assert response.status == 503
        assert response.headers.get("Retry-After") == "30"


@pytest.mark.asyncio
async def test_empty_json_object_in_retry_mode_fails_closed_without_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "canonicalizer.py").write_text(
        "import sys\\n"
        "sys.stdin.read()\\n"
        "print('{}')\\n",
        encoding="utf-8",
    )
    secret = "fixture-empty-secret"
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": secret, "signature": "github", "events": ["issues"],
            "script": "canonicalizer.py", "script_failure_mode": "retry",
            "prompt": "Issue title: {issue.title}",
        }},
    }))
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-empty-transform",
        "X-Hub-Signature-256": _signature(body, secret),
    }
    with patch.object(adapter, "_dispatch_agent_run", new_callable=AsyncMock) as dispatch:
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/webhooks/github-issues", data=body, headers=headers)
            assert response.status == 503
            assert response.headers.get("Retry-After") == "30"
            assert await response.json() == {
                "error": "Webhook preprocessing unavailable; retry this delivery"
            }
        dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_intentional_ignore_is_still_http_200_in_retry_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "canonicalizer.py").write_text(
        "import json, sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'__hermes_ignore__': True}))\n",
        encoding="utf-8",
    )
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": "fixture-secret", "signature": "github", "events": ["issues"],
            "script": "canonicalizer.py", "script_failure_mode": "retry",
            "prompt": "Issue {issue.number}",
        }},
    }))
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-delivery-3",
        "X-Hub-Signature-256": _signature(body, "fixture-secret"),
    }
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/webhooks/github-issues", data=body, headers=headers)
        assert response.status == 200
        assert (await response.json())["status"] == "ignored"


@pytest.mark.asyncio
async def test_successful_canonical_transform_is_admitted_and_deduplicated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "canonicalizer.py").write_text(
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "assert payload['_hermes_event_type'] == 'issues'\n"
        "print(json.dumps({"
        "'_hermes_canonical_github_event': True, "
        "'event_type': 'issues', 'action': 'opened', "
        "'repository': {'full_name': 'professahx-code/zoe-workspace'}, "
        "'issue': {'number': 17, 'title': 'Canonical from REST'}"
        "}))\n",
        encoding="utf-8",
    )
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": "fixture-secret", "signature": "github", "events": ["issues"],
            "script": "canonicalizer.py", "script_failure_mode": "retry",
            "prompt": "Issue title: {issue.title}",
        }},
    }))
    captured = []
    async def observe(event):
        captured.append(event)
    adapter.handle_message = observe
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-delivery-success",
        "X-Hub-Signature-256": _signature(body, "fixture-secret"),
    }
    async with TestClient(TestServer(app)) as client:
        first = await client.post("/webhooks/github-issues", data=body, headers=headers)
        assert first.status == 202
        assert len(captured) == 1
        assert captured[0].text == "Issue title: Canonical from REST"

        duplicate = await client.post("/webhooks/github-issues", data=body, headers=headers)
        assert duplicate.status == 200
        assert (await duplicate.json())["status"] == "duplicate"
        assert len(captured) == 1


@pytest.mark.asyncio
async def test_default_script_mode_keeps_legacy_ignore_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ignored.py").write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "raise SystemExit(75)\n",
        encoding="utf-8",
    )
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0,
        "routes": {"github-issues": {
            "secret": "fixture-secret", "signature": "github", "events": ["issues"],
            "script": "ignored.py", "prompt": "Issue {issue.number}",
        }},
    }))
    app = _app(adapter)
    body = _event()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "fixture-delivery-4",
        "X-Hub-Signature-256": _signature(body, "fixture-secret"),
    }
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/webhooks/github-issues", data=body, headers=headers)
        assert response.status == 200
        assert (await response.json())["status"] == "ignored"


def test_retry_mode_requires_script_and_valid_value():
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={}))
    with pytest.raises(ValueError, match="script_failure_mode"):
        adapter._validate_route("invalid", {"secret": "secret", "script_failure_mode": "sometimes"})
    with pytest.raises(ValueError, match="without a script"):
        adapter._validate_route("missing", {"secret": "secret", "script_failure_mode": "retry"})
