"""The config file and the secret resolver, end to end and offline.

These cover the split that this change is about: `config.json` holds policy and
*names*; the resolver turns those names into values from the environment, a
`*_FILE` path, `/run/secrets`, or `./.secrets`. Everything here uses a temporary
directory and an explicit environment, never the developer's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import PROJECT

from app.config import ConfigError, Settings, load_config_file, load_settings
from app.secrets import SecretError, SecretResolver

TOKEN = "tok_" + "a" * 40


def write_config(directory: Path, data: dict[str, object]) -> Path:
    path = directory / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def minimal_config(**token_overrides: Any) -> dict[str, Any]:
    token: dict[str, Any] = {
        "token_ref": "open-webui",
        "name": "open-webui",
        "grant": "developer",
        "upstream": "default",
        "projects": [PROJECT],
    }
    token.update(token_overrides)
    return {
        "plane": {"url": "https://plane.example.test", "workspace_slug": "demo"},
        "upstreams": {"default": {"plane_key_ref": "agent", "states": ["Backlog", "Todo", "In Progress"]}},
        "tokens": {"open-webui": token},
    }


def resolver(tmp_path: Path, environ: dict[str, str]) -> SecretResolver:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    return SecretResolver(environ, secret_dirs=(tmp_path / "run", secrets_dir))


# --- config file -------------------------------------------------------------


def test_missing_policy_fails_even_with_matching_secrets(tmp_path: Path) -> None:
    env = {"PLANE_KEY__AGENT": "key", "MCP_TOKEN__open-webui": TOKEN}
    with pytest.raises(ConfigError, match="missing configuration"):
        load_settings(tmp_path / "absent.json", environ=env, resolver=resolver(tmp_path, env))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("url", None),
        ("workspace_slug", None),
        ("url", "plane.example.test"),
        ("url", "ftp://host"),
        ("url", "https://"),
        ("url", "https://user:pass@host"),
        ("url", "https://host/api/v1"),
        ("url", "https://host//"),
        ("url", "http://host?"),
        ("url", "https://host#frag"),
        ("url", "http://host:65536"),
        ("url", "http://host:0"),
        ("url", "http://[::x]"),
        ("url", "https://bad host"),
        ("url", "https://host\\path"),
        ("host_header", "https://proxy"),
        ("host_header", "host\r\nOther: yes"),
        ("host_header", ""),
        ("workspace_slug", "../test"),
        ("workspace_slug", "one%2ftwo"),
        ("workspace_slug", "two words"),
        ("workspace_slug", ""),
    ],
)
def test_bad_connection_fails_before_resolving_secrets(tmp_path: Path, field: str, value: str | None) -> None:
    data = minimal_config()
    if value is None:
        del data["plane"][field]
    else:
        data["plane"][field] = value
    with pytest.raises(ConfigError, match=rf"plane\.{field}"):
        load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, {}))


def test_the_config_path_can_come_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_config(tmp_path, minimal_config())
    config = load_config_file(environ={"PLANE_CONFIG_FILE": str(path)})
    assert "open-webui" in config.tokens


def test_malformed_json_is_refused_not_ignored(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot read"):
        load_config_file(path, environ={})


def test_unknown_keys_are_refused(tmp_path: Path) -> None:
    data = minimal_config()
    data["surprise"] = True
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError, match="surprise"):
        load_config_file(path, environ={})


def test_a_token_without_a_default_upstream_is_refused() -> None:
    data = minimal_config()
    data["upstreams"] = {"agent": {"plane_key_ref": "agent", "states": ["*"]}}
    del data["tokens"]["open-webui"]["upstream"]
    from app.config import ConfigFile

    with pytest.raises(ValueError, match="named 'default'"):
        ConfigFile.model_validate(data)


# --- secret resolution -------------------------------------------------------


def test_a_full_config_loads_its_secrets(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config())
    env = {"PLANE_KEY__AGENT": "plane-secret", "MCP_TOKEN__open-webui": TOKEN}
    settings = load_settings(path, environ=env, resolver=resolver(tmp_path, env))
    entry = settings.token_for(TOKEN)
    assert entry is not None and entry.name == "open-webui"
    assert settings.upstream_for(entry).plane_key.get_secret_value() == "plane-secret"


def test_the_default_upstream_accepts_the_plane_api_key_shorthand(tmp_path: Path) -> None:
    data = minimal_config()
    data["upstreams"] = {"default": {"plane_key_ref": "default", "states": ["*"]}}
    del data["tokens"]["open-webui"]["upstream"]
    path = write_config(tmp_path, data)
    env = {"PLANE_API_KEY": "the-one-key", "MCP_TOKEN__open-webui": TOKEN}
    settings = load_settings(path, environ=env, resolver=resolver(tmp_path, env))
    token = settings.token_for(TOKEN)
    assert token is not None
    assert settings.upstream_for(token).plane_key.get_secret_value() == "the-one-key"


def test_a_file_secret_is_read_from_var_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("from-file\n", encoding="utf-8")
    env = {"PLANE_KEY__AGENT_FILE": str(key_file)}
    assert SecretResolver(env).plane_key("agent").get_secret_value() == "from-file"


def test_a_file_secret_is_read_from_the_secret_directory(tmp_path: Path) -> None:
    """Docker `secrets:` mounts land at /run/secrets/<ref>; .secrets/<ref> mirrors it."""
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "coder").write_text("dir-secret\n", encoding="utf-8")
    resolved = SecretResolver({}, secret_dirs=(secrets_dir,))
    assert resolved.plane_key("coder").get_secret_value() == "dir-secret"


def test_the_first_secret_directory_with_the_name_wins(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "x").write_text("first\n", encoding="utf-8")
    (second / "x").write_text("second\n", encoding="utf-8")
    resolved = SecretResolver({}, secret_dirs=(first, second))
    assert resolved.plane_key("x").get_secret_value() == "first"


def test_a_missing_secret_names_the_directories_it_searched(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    resolved = SecretResolver({}, secret_dirs=(secrets_dir,))
    with pytest.raises(SecretError, match=str(secrets_dir / "missing")):
        resolved.plane_key("missing")


def test_a_roles_config_resolves_every_reference(tmp_path: Path) -> None:
    """The three-role shape: three upstreams, one explicit-permission token."""
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    for role in ("coder", "reviewer", "pm"):
        (secrets_dir / role).write_text(f"key-{role}", encoding="utf-8")
    pm = '["project:list","work_item:update","work_item:update:state","state:set-completed"]'
    (secrets_dir / "tokens").write_text(
        "coder-agent-a=" + "c" * 40 + "\nreviewer-agent-a=" + "r" * 40 + f"\nopen-webui-pm={'p' * 40}\n",
        encoding="utf-8",
    )
    data: dict[str, Any] = {
        "plane": {"url": "http://plane:8080", "workspace_slug": "demo"},
        "upstreams": {
            "coder": {"plane_key_ref": "coder", "states": ["Backlog", "Todo"]},
            "reviewer": {"plane_key_ref": "reviewer", "states": ["*"]},
            "pm": {"plane_key_ref": "pm", "states": ["*"]},
        },
        "tokens": {
            "a": {
                "token_ref": "coder-agent-a",
                "name": "coder",
                "grant": "developer",
                "upstream": "coder",
                "projects": [PROJECT],
            },
            "b": {
                "token_ref": "reviewer-agent-a",
                "name": "reviewer",
                "grant": "reviewer",
                "upstream": "reviewer",
                "projects": [PROJECT],
            },
            "c": {
                "token_ref": "open-webui-pm",
                "name": "pm",
                "upstream": "pm",
                "permissions": json.loads(pm),
                "projects": ["*"],
            },
        },
    }
    path = write_config(tmp_path, data)
    resolved = SecretResolver({}, secret_dirs=(secrets_dir,))
    settings = load_settings(path, environ={}, resolver=resolved)
    assert set(settings.token_names()) == {"coder", "reviewer", "pm"}
    pm_token = settings.token_for("p" * 40)
    assert pm_token is not None
    assert settings.upstream_for(pm_token).plane_key.get_secret_value() == "key-pm"
    assert not pm_token.can("work_item:delete")


def test_a_missing_secret_aborts_with_its_sources(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config())
    with pytest.raises(ConfigError, match="no secret found for upstream 'agent'"):
        load_settings(path, environ={"MCP_TOKEN__open-webui": TOKEN}, resolver=resolver(tmp_path, {}))


def test_blank_is_an_error_not_a_fallthrough(tmp_path: Path) -> None:
    data = minimal_config()
    path = write_config(tmp_path, data)
    # PLANE_KEY__AGENT is set but blank; a file would otherwise answer.
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "agent").write_text("file-value", encoding="utf-8")
    env = {"PLANE_KEY__AGENT": "  ", "MCP_TOKEN__open-webui": TOKEN}
    with pytest.raises(ConfigError, match="is blank"):
        load_settings(path, environ=env, resolver=resolver(tmp_path, env))


def test_setting_both_var_and_var_file_is_an_error(tmp_path: Path) -> None:
    env = {"PLANE_KEY__AGENT": "a", "PLANE_KEY__AGENT_FILE": str(tmp_path / "x")}
    with pytest.raises(SecretError, match="not both"):
        SecretResolver(env).plane_key("agent")


def test_a_token_reference_in_both_env_and_file_is_an_error(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "tokens").write_text("open-webui=from-file\n", encoding="utf-8")
    env = {"MCP_TOKEN__open-webui": TOKEN}
    with pytest.raises(SecretError, match="both in the environment"):
        SecretResolver(env, secret_dirs=(secrets_dir,)).tokens()


def test_a_shared_tokens_file_resolves_every_reference(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "tokens").write_text(f"open-webui={TOKEN}\nreviewer={'tok_' + 'b' * 40}\n", encoding="utf-8")
    resolved = SecretResolver({}, secret_dirs=(secrets_dir,))
    assert resolved.token("open-webui").get_secret_value() == TOKEN


def test_plane_block_is_required(tmp_path: Path) -> None:
    data = minimal_config()
    del data["plane"]
    with pytest.raises(ConfigError, match="plane"):
        load_config_file(write_config(tmp_path, data))


# --- the defaults are safe ---------------------------------------------------


def test_example_upstream_states_exclude_completion() -> None:
    config = load_config_file(Path(__file__).resolve().parents[1] / "config.example.json", environ={})
    states = config.upstreams["default"].states
    assert "Done" not in states
    assert "In Progress" in states


def test_secrets_are_not_printed_by_repr(tmp_path: Path) -> None:
    path = write_config(tmp_path, minimal_config())
    env = {"PLANE_KEY__AGENT": "super-secret", "MCP_TOKEN__open-webui": TOKEN}
    settings: Settings = load_settings(path, environ=env, resolver=resolver(tmp_path, env))
    token = settings.token_for(TOKEN)
    assert token is not None
    assert "super-secret" not in repr(settings)
    assert "super-secret" not in repr(settings.upstream_for(token))
    assert TOKEN not in repr(settings)
    assert TOKEN not in settings.model_dump_json()
    assert "super-secret" not in settings.model_dump_json()


@pytest.mark.parametrize("ref", ["..", "../outside", "/outside", "nested/key", "bad\nname", "tokens"])
def test_key_names_cannot_escape_or_read_bearers(tmp_path: Path, ref: str) -> None:
    with pytest.raises(SecretError):
        SecretResolver({}, secret_dirs=(tmp_path,)).plane_key(ref)


def test_secret_files_cannot_redirect_reads(tmp_path: Path) -> None:
    store = tmp_path / "secrets"
    store.mkdir()
    other = tmp_path / "other"
    other.write_text(f"client={TOKEN}\n")
    (store / "tokens").symlink_to(other)
    (store / "key").hardlink_to(other)
    reader = SecretResolver({}, secret_dirs=(store,))
    with pytest.raises(SecretError):
        reader.token("client")
    with pytest.raises(SecretError):
        reader.plane_key("key")


def test_ambiguous_bearers_are_refused_without_values(tmp_path: Path) -> None:
    data = minimal_config()
    data["tokens"]["other"] = dict(data["tokens"]["open-webui"], token_ref="other", grant="maintainer")
    env = {"PLANE_KEY__AGENT": "plane-secret", "MCP_TOKEN__open-webui": TOKEN, "MCP_TOKEN__other": TOKEN}
    with pytest.raises(ConfigError, match="duplicate bearer") as caught:
        load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, env))
    assert TOKEN not in str(caught.value)
    (tmp_path / "tokens").write_text(f"client={TOKEN}\nclient=another\n")
    with pytest.raises(SecretError, match="duplicate token"):
        SecretResolver({}, secret_dirs=(tmp_path,)).token("client")
