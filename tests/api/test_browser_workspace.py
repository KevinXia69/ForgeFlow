"""Login-free workspaces preserve owner scope, server bindings and existing identities."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from forgeflow.api.app import create_app
from forgeflow.api.auth import workspace_scope
from forgeflow.api.restore import RestoreGuard
from forgeflow.api.settings import create_settings
from forgeflow.product.executor import FakeProductExecutor

OPERATOR = "a" * 26
LOCAL_URL = "http://127.0.0.1:17800"


def test_developer_workspaces_can_prepare_cases_without_sharing_them(settings):
    executor = FakeProductExecutor()
    app = create_app(replace(settings, invite_codes=(), public_runs=()), product_executor=executor)
    with TestClient(app, base_url="https://testserver") as first, TestClient(
            app, base_url="https://testserver") as second:
        first_me = first.post("/api/auth/guest").json()
        assert first_me["guest"] is True
        assert first.get("/api/auth/me").json() == first_me
        assert first.post("/api/auth/guest").json() == first_me
        assert second.post("/api/auth/guest").json()["scope_id"] != first_me["scope_id"]
        assert first.get("/api/runs").json() == []
        assert first.get("/api/product/cases").json() == []
        assert first.get("/api/config").json()["dsh_web_url"] == ""
        assert first.get("/api/capabilities").json()["live_execute"] is False
        assert first.get("/api/restore/status").status_code == 403
        created = first.post("/api/product/cases", json={"scenario": "A"})
        assert created.status_code == 201, created.text
        assert executor.prepare_calls == 1 and executor.apply_calls == 0
        assert second.get("/api/product/cases").json() == []
        assert second.get("/api/product/cases/" + created.json()["case_id"]).status_code == 404
        assert first.delete("/api/settings/model").status_code == 403


def test_offline_review_serves_only_explicitly_published_runs(settings):
    app = create_app(replace(settings, deployment="review", invite_codes=(), public_runs=("trial-new",)))
    with TestClient(app, base_url="https://testserver") as client:
        assert client.post("/api/auth/guest").status_code == 200
        assert [row["run_id"] for row in client.get("/api/runs").json()] == ["trial-new"]
        assert client.get("/api/runs/trial-new").status_code == 200
        assert client.get("/api/runs/trial-old").status_code == 404


def test_installed_workbench_uses_existing_operator_without_an_invite(tmp_path):
    settings = create_settings({
        "FORGEFLOW_SESSION_SECRET": "s" * 48, "FORGEFLOW_LOCAL_OPERATOR_PRINCIPAL": OPERATOR,
        "FORGEFLOW_SECURE_COOKIE": "false", "FORGEFLOW_DATA_ROOT": str(tmp_path / "runs")})
    app = create_app(settings)
    with TestClient(app, base_url=LOCAL_URL) as client:
        assert client.post("/api/auth/guest").status_code == 403
        for headers in ({"Origin": "http://elsewhere.invalid"},
                        {"Origin": LOCAL_URL, "X-Forwarded-Host": "external.invalid"},
                        {"Origin": LOCAL_URL, "Sec-Fetch-Site": "cross-site"}):
            assert client.post("/api/auth/guest", headers=headers).status_code == 403
        response = client.post("/api/auth/guest", headers={"Origin": LOCAL_URL},
                               json={"principal_id": "b" * 26})
        assert response.status_code == 200
        assert response.json()["scope_id"] == workspace_scope(settings, OPERATOR)
        assert client.get("/api/auth/me").json() == response.json()
        assert client.get("/api/environment").status_code == 200
        assert client.get("/api/auth/me", headers={"Forwarded": "for=proxy"}).status_code == 401
        token = client.cookies.get(settings.cookie_name)
        assert client.delete("/api/auth/session").status_code == 204
        client.cookies.set(settings.cookie_name, token)
        assert client.get("/api/auth/me").status_code == 401
    with TestClient(app, base_url="https://external.invalid") as outsider:
        assert outsider.post("/api/auth/guest", headers={"Origin": "https://external.invalid"}).status_code == 403


def test_open_preserves_existing_member_workspace(settings):
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        assert client.post("/api/auth/session", json={"invite_code": settings.invite_codes[0]}).status_code == 201
        original = client.get("/api/auth/me").json()
        assert client.post("/api/auth/guest").json() == original
        assert "guest" not in original


def test_public_demo_provisions_independent_business_workspaces(settings, monkeypatch):
    from forgeflow.api import app as api

    hosted = replace(settings, deployment="hosted", environment_generation="e" * 32,
                     public_runs=(), trusted_hosts=("demo.test",), demo_operator=OPERATOR,
                     demo_tenant="synthetic", invite_codes=())
    monkeypatch.setenv("FORGEFLOW_CONTROL_DATABASE_URL", "fake")
    store = Mock()
    bind = Mock()
    monkeypatch.setattr(api.control_store, "ControlStore", lambda url: store)
    monkeypatch.setattr(api.bindings, "bind_demo_workspace", bind)
    app = create_app(hosted)
    with TestClient(app, base_url="https://demo.test") as first, TestClient(
            app, base_url="https://demo.test") as second:
        first_me = first.post("/api/auth/guest", json={"role": "admin", "tenant_id": "private"}).json()
        assert first_me["guest"] is True
        uid = bind.call_args.kwargs["principal_id"]
        assert len(uid) == 26 and uid != OPERATOR
        bind.assert_called_once_with(store, operator=OPERATOR, tenant_id="synthetic", principal_id=uid)
        assert first_me["scope_id"] == workspace_scope(hosted, uid)
        assert first.post("/api/auth/guest").json() == first_me
        assert bind.call_count == 1
        assert first.get("/api/environment").status_code == 200
        assert first.post("/api/restore/verify").status_code == 403
        assert second.post("/api/auth/guest").json()["scope_id"] != first_me["scope_id"]
        assert bind.call_count == 2
        second.cookies.clear()
        bind.side_effect = ValueError("demo_operator_unavailable")
        refused = second.post("/api/auth/guest")
        assert refused.status_code == 503 and "set-cookie" not in refused.headers


def test_local_operator_is_never_accepted_as_public_configuration(settings):
    with pytest.raises(ValueError, match="LOCAL_OPERATOR"):
        replace(settings, deployment="hosted", local_operator=OPERATOR)


def test_restored_installation_can_open_the_operator_workspace_without_business_writes(settings, tmp_path):
    guard = RestoreGuard(tmp_path / "RESTORE_REQUIRED")
    guard.pause(reason="restored_backup", expected={})
    local = replace(settings, local_operator=OPERATOR, invite_codes=(), secure_cookie=False)
    with TestClient(create_app(local, restore_guard=guard), base_url=LOCAL_URL) as client:
        assert client.post("/api/auth/guest", headers={"Origin": LOCAL_URL}).status_code == 200
        assert client.get("/api/restore/status").json()["paused"] is True
        assert client.post("/api/product/cases", json={"scenario": "A"}).status_code == 503
        assert client.post("/api/restore/verify").status_code == 200


@pytest.mark.parametrize("deployment", ["local", "hosted"])
def test_direct_entry_ignores_legacy_sign_in_configuration(
        settings, tmp_path, monkeypatch, deployment):
    from forgeflow.api import app as api
    from forgeflow.api.auth import issue_cookie

    old_store = tmp_path / "unused-accounts.sqlite3"
    monkeypatch.setenv("FORGEFLOW_ACCOUNTS_DB", str(old_store))
    if deployment == "local":
        url = LOCAL_URL
        direct = replace(settings, local_operator=OPERATOR, secure_cookie=False)
    else:
        url = "https://demo.test"
        direct = replace(settings, deployment="hosted", trusted_hosts=("demo.test",),
                         environment_generation="c" * 32, public_runs=(),
                         demo_tenant="synthetic", demo_operator=OPERATOR)
        monkeypatch.setenv("FORGEFLOW_CONTROL_DATABASE_URL", "synthetic")
        monkeypatch.setattr(api.control_store, "ControlStore", lambda _: Mock())
        monkeypatch.setattr(api.bindings, "bind_demo_workspace", Mock())
    # A pre-upgrade browser can still have a signed invite cookie.
    code = direct.invite_codes[0]
    legacy = issue_cookie(direct, code, audience=url.split("://")[1])
    app = create_app(direct)
    with TestClient(app, base_url=url) as client:
        client.cookies.set(direct.cookie_name, legacy)
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/config").json()["accounts_enabled"] is False
        assert client.post("/api/accounts/login", json={}).status_code in {404, 405}
        assert client.post("/api/auth/session", json={"invite_code": code}).status_code in {404, 405}
        first = client.post("/api/auth/guest", headers={"Origin": url})
        assert first.status_code == 200 and first.json()["guest"] is True
        assert client.get("/api/auth/me").json() == first.json()
        assert (first.json()["scope_id"] == workspace_scope(direct, OPERATOR)) == (deployment == "local")
        assert not old_store.exists()
