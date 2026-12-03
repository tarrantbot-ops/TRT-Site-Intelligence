"""Portable development never opens deployed state or imports existing users."""
import importlib
from pathlib import Path

import pytest

from app.auth import Store
from tools import bootstrap_admin, run


def test_default_state_is_local_to_checkout_and_explicit_root_is_respected(tmp_path, monkeypatch):
    module = importlib.import_module("app.main")
    checkout = tmp_path / "checkout"
    (checkout / "frontend" / "site_intelligence").mkdir(parents=True)
    monkeypatch.setattr(module, "__file__", str(checkout / "app" / "main.py"))
    local = module.create_app(environment={})
    assert local.state.store.root == checkout / ".local-data"
    assert not local.state.store.has_users()
    assert local.state.site_runtime.enabled is False
    isolated = module.create_app(environment={"SITE_PORTAL_DATA_ROOT": str(tmp_path / "explicit")})
    assert isolated.state.store.root == tmp_path / "explicit"
    assert isolated.state.store.root != local.state.store.root


def test_literal_configuration_does_not_expand_shell_or_inherit_deployment(tmp_path, monkeypatch):
    config = tmp_path / "local.env"
    config.write_text('# Local settings\nSITE_PORTAL_DATA_ROOT="./own-data"\nOPENAI_USE_CODEX_OAUTH=0\nLITERAL=$(touch should-not-exist)\n')
    monkeypatch.setenv("TRT_SITE_INTELLIGENCE_ENABLED", "1")
    monkeypatch.setenv("SITE_PORTAL_IMPORT_USERS_JSON", "/must/not/read")
    env = run.prepare_environment(run.read_environment(config), tmp_path / "explicit")
    assert env["LITERAL"] == "$(touch should-not-exist)"
    assert env["TRT_SITE_INTELLIGENCE_ENABLED"] == "0"
    assert "SITE_PORTAL_IMPORT_USERS_JSON" not in env
    assert env["SITE_PORTAL_DATA_ROOT"] == str(tmp_path / "explicit")
    assert env["OPENAI_USE_CODEX_OAUTH"] == env["OPENAI_USE_OPENCLAW_OAUTH"] == "0"


@pytest.mark.parametrize("passwords", [("short", "short"), ("long test password", "different password")])
def test_admin_bootstrap_rejects_invalid_password_without_writing(tmp_path, monkeypatch, passwords):
    answers = iter(passwords)
    monkeypatch.setattr(bootstrap_admin, "getpass", lambda _: next(answers))
    target = tmp_path / "not-created"
    with pytest.raises(SystemExit) as error:
        bootstrap_admin.main(["--data-root", str(target), "--username", "Test admin"])
    assert error.value.code == 2
    assert not target.exists()


def test_admin_bootstrap_creates_fresh_hash_and_never_replaces_account(tmp_path, monkeypatch):
    target = tmp_path / "independent"
    monkeypatch.setattr(bootstrap_admin, "getpass", lambda _: "synthetic test password")
    args = ["--data-root", str(target), "--username", "Test admin"]
    assert bootstrap_admin.main(args) == 0
    store = Store(target)
    assert store.login("Test admin", "synthetic test password")[1]["role"] == "super_admin"
    with pytest.raises(SystemExit):
        bootstrap_admin.main(args)
    assert store.login("Test admin", "synthetic test password")


def test_ambient_oauth_files_require_explicit_opt_in(monkeypatch):
    from app import ai_oauth
    monkeypatch.delenv("OPENAI_USE_CODEX_OAUTH", raising=False)
    monkeypatch.delenv("OPENAI_USE_OPENCLAW_OAUTH", raising=False)
    reads = []
    monkeypatch.setattr(Path, "read_text", lambda self, **_: reads.append(self) or "{}")
    assert ai_oauth._codex_oauth_token() is None
    assert ai_oauth._openclaw_codex_oauth_token() is None
    assert reads == []
    monkeypatch.setenv("OPENAI_USE_CODEX_OAUTH", "1")
    monkeypatch.setenv("OPENAI_CODEX_AUTH_JSON", "/synthetic/explicit-auth.json")
    assert ai_oauth._codex_oauth_token() is None
    assert reads == [Path("/synthetic/explicit-auth.json")]
