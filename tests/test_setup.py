"""Run the setup CLI against an isolated installation and use its actual tokens."""

import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from conftest import PROJECT
from mcp_http import initialize, tool_names
from starlette.testclient import TestClient

from app import installation, setup
from app.config import Settings, load_settings
from app.main import create_app
from app.secrets import SecretResolver

PLANE = {"url": "https://plane.example.test:8443/", "workspace_slug": "demo"}
KEY = "synthetic-key-never-log"


def loaded(root: Path) -> Settings:
    return load_settings(root / "config.json", resolver=SecretResolver({}, secret_dirs=(root / ".secrets",)))


def scripted(root: Path, monkeypatch: pytest.MonkeyPatch, *options: str, **changes: Any) -> int:
    data = {"plane": PLANE, "project": PROJECT, "keys": {"default": KEY}, **changes}
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(data).encode())))
    return setup.main(root, ["--json", *options])


@pytest.mark.parametrize("grant", ["", "developer"])
def test_wizard_grant_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], grant: str
) -> None:
    answers = iter((PLANE["url"], PLANE["workspace_slug"], "", PROJECT, grant, "Todo, Testing"))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _: KEY)
    assert setup.main(tmp_path, []) == 0
    settings = loaded(tmp_path)
    (bearer,) = settings.tokens
    token = settings.tokens[bearer]
    assert token.projects == (PROJECT,)
    assert token.grant == (grant or "observer")
    assert settings.upstream_for(token).states == ("Todo", "Testing")
    with TestClient(create_app(settings), base_url="http://localhost:8000") as client:
        _, headers = initialize(client, bearer)
        tools = tool_names(client, headers)
        assert "list_projects" in tools
        if grant:
            assert "create_work_item" in tools
        else:
            assert all(name.startswith(("list_", "get_")) for name in tools)
    output = capsys.readouterr()
    assert "docker compose up -d --wait scoped-mcp-for-plane" in output.out
    for secret in (KEY, bearer):
        assert secret not in output.out + output.err + (tmp_path / "config.json").read_text()


def test_scripted_roles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {"coder": "one", "reviewer": "two", "projectmanager": "three"}
    assert scripted(tmp_path, monkeypatch, "--roles", keys=keys, states={"coder": ["Testing"]}) == 0
    settings = loaded(tmp_path)
    assert len(settings.tokens) == 3
    by_name = {token.name: token for token in settings.tokens.values()}
    assert set(by_name) == {"coder", "reviewer", "projectmanager"}
    for token in by_name.values():
        upstream = settings.upstream_for(token)
        assert upstream.plane_key.get_secret_value() == keys[token.upstream]
        assert token.projects == (PROJECT,)
        assert not token.can("work_item:delete")
        if token.upstream == "coder":
            assert upstream.states == ("Testing",)
        else:
            assert not upstream.allows_state("Done")
    assert by_name["coder"].grant == "developer"
    assert by_name["reviewer"].grant == "reviewer"
    assert by_name["projectmanager"].permissions is not None
    assert "work_item:delete" not in by_name["projectmanager"].permissions


def test_basic_rerun_cannot_replace_an_existing_roles_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = {
        "coder": "synthetic-coder-key",
        "reviewer": "synthetic-reviewer-key",
        "projectmanager": "synthetic-projectmanager-key",
    }
    assert scripted(tmp_path, monkeypatch, "--roles", keys=keys) == 0
    before = snapshot(tmp_path)
    existing = loaded(tmp_path)
    assert scripted(tmp_path, monkeypatch, grant="maintainer") == 1
    assert snapshot(tmp_path) == before
    assert loaded(tmp_path).tokens == existing.tokens
    output = capsys.readouterr()
    for secret in (*keys.values(), *existing.tokens, KEY):
        assert secret not in output.out + output.err + (tmp_path / "config.json").read_text()


def test_project_wildcard_requires_explicit_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert scripted(tmp_path, monkeypatch, project="*") == 1
    assert scripted(tmp_path, monkeypatch, "--all-projects") == 1
    assert not list(tmp_path.iterdir())
    assert scripted(tmp_path, monkeypatch, "--all-projects", project="*") == 0
    assert all(token.allows_any_project for token in loaded(tmp_path).tokens.values())


@pytest.mark.parametrize(
    "bad",
    [{"grant": "unknown"}, {"project": "not-a-uuid"}, {"keys": {"default": " "}}, {"states": {"default": []}}],
)
def test_invalid_input_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bad: dict[str, Any]
) -> None:
    assert scripted(tmp_path, monkeypatch, **bad) == 1
    assert not list(tmp_path.iterdir())
    output = capsys.readouterr()
    assert KEY not in output.out + output.err


def snapshot(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_rerun_or_cancellation_preserves_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert scripted(tmp_path, monkeypatch) == 0
    before = snapshot(tmp_path)
    assert scripted(tmp_path, monkeypatch, grant="maintainer") == 1
    with installation.exclusive(tmp_path):
        assert setup.main(tmp_path, ["--rotate-token", "client"]) == 1

    def cancel(_: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("getpass.getpass", cancel)
    assert setup.main(tmp_path, ["--rotate-key", "default"]) == 1
    assert setup.main(tmp_path, ["--rotate-token", "unknown"]) == 1
    assert snapshot(tmp_path) == before
    assert loaded(tmp_path).token_names() == ["client"]


def test_duplicate_json_fields_fail_before_initial_install_or_policy_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = json.dumps({"plane": PLANE, "project": PROJECT, "keys": {"default": KEY}})
    repeated = data.replace('"project":', '"project":"*","project":')
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(repeated.encode())))
    assert setup.main(tmp_path, ["--json"]) == 1
    assert not list(tmp_path.iterdir())
    assert scripted(tmp_path, monkeypatch) == 0
    before = snapshot(tmp_path)
    changed = (tmp_path / "config.json").read_text().replace('"grant":', '"grant":"maintainer","grant":')
    monkeypatch.setattr("sys.stdin", io.StringIO(changed))
    assert setup.main(tmp_path, ["--apply-policy"]) == 1
    assert snapshot(tmp_path) == before


def test_interrupted_first_install_recovers_without_regenerating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert scripted(tmp_path, monkeypatch) == 0
    before = snapshot(tmp_path)
    (tmp_path / "config.json").rename(tmp_path / ".secrets" / installation.PENDING)
    assert scripted(tmp_path, monkeypatch) == 1
    assert setup.main(tmp_path, ["--recover"]) == 0
    assert snapshot(tmp_path) == before
    assert setup.main(tmp_path, ["--recover"]) == 1
    assert loaded(tmp_path).token_names() == ["client"]


def test_failed_publish_can_be_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = Path.rename

    def fail_policy(path: Path, target: Path) -> Path:
        if target.name == "config.json":
            raise OSError("disk failure")
        return real(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_policy)
        assert scripted(tmp_path, patch) == 1
    assert not list(tmp_path.iterdir())
    assert scripted(tmp_path, monkeypatch) == 0


def test_failed_rotation_and_invalid_policy_preserve_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert scripted(tmp_path, monkeypatch) == 0
    before = snapshot(tmp_path)
    invalid = json.loads((tmp_path / "config.json").read_text())
    invalid["tokens"]["client"]["token_ref"] = "missing"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(invalid)))
    assert setup.main(tmp_path, ["--apply-policy"]) == 1

    def fail_replace(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert setup.main(tmp_path, ["--rotate-token", "client"]) == 1
    assert snapshot(tmp_path) == before
    assert loaded(tmp_path).token_names() == ["client"]


def test_targeted_rotation_and_policy_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {"coder": "one", "reviewer": "two", "projectmanager": "three"}
    assert scripted(tmp_path, monkeypatch, "--roles", keys=keys, states={"coder": ["Testing"]}) == 0
    policy = tmp_path / "config.json"
    updated = json.loads(policy.read_text())
    updated["tokens"]["reviewer"]["grant"] = "observer"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(updated)))
    assert setup.main(tmp_path, ["--apply-policy"]) == 0
    before = snapshot(tmp_path)
    original = {token.name: value for value, token in loaded(tmp_path).tokens.items()}
    assert setup.main(tmp_path, ["--rotate-token", "coder"]) == 0
    fresh = loaded(tmp_path)
    current = {token.name: value for value, token in fresh.tokens.items()}
    assert {ref for ref in current if current[ref] != original[ref]} == {"coder"}
    with TestClient(create_app(fresh), base_url="http://localhost:8000") as client:
        old = client.post("/mcp", headers={"authorization": f"Bearer {original['coder']}"})
        assert old.status_code == 401
        for ref, value in current.items():
            _, headers = initialize(client, value)
            assert ("create_work_item" in tool_names(client, headers)) == (ref in {"coder", "projectmanager"})
    assert fresh.upstreams["coder"].states == ("Testing",)
    assert {key for key, value in snapshot(tmp_path).items() if value != before[key]} == {Path(".secrets/tokens")}
    before = snapshot(tmp_path)
    monkeypatch.setattr("getpass.getpass", lambda _: "replacement")
    assert setup.main(tmp_path, ["--rotate-key", "coder"]) == 0
    assert loaded(tmp_path).upstreams["coder"].plane_key.get_secret_value() == "replacement"
    assert {key for key, value in snapshot(tmp_path).items() if value != before[key]} == {Path(".secrets/coder")}


def test_permissions_fail_closed_and_preserve_unmanaged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied(*_: int) -> None:
        raise PermissionError(KEY)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fchown", denied)
        assert scripted(tmp_path, patch) == 1
    assert not list(tmp_path.iterdir())
    assert scripted(tmp_path, monkeypatch) == 0
    store = tmp_path / ".secrets"
    for path in (store, store / "default", store / "tokens", tmp_path / "config.json"):
        info = path.stat()
        assert stat.S_IMODE(info.st_mode) == (0o750 if path == store else 0o640)
        assert (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())
    extra = store / "unmanaged"
    extra.write_text("private")
    extra.chmod(0o600)
    assert setup.main(tmp_path, ["--rotate-token", "client"]) == 0
    assert stat.S_IMODE(extra.stat().st_mode) == 0o600
    assert extra.read_text() == "private"
    before = snapshot(tmp_path)
    monkeypatch.setattr(os, "fchown", denied)
    assert setup.main(tmp_path, ["--rotate-token", "client"]) == 1
    assert snapshot(tmp_path) == before
    output = capsys.readouterr()
    assert KEY not in output.out + output.err


def test_setup_refuses_linked_secret_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "unrelated"
    target.mkdir()
    (tmp_path / ".secrets").symlink_to(target)
    assert scripted(tmp_path, monkeypatch) == 1
    assert setup.main(tmp_path, ["--rotate-token", "client"]) == 1
    assert not list(target.iterdir())
