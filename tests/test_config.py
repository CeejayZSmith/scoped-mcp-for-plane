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
from pydantic import ValidationError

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

    with pytest.raises(ValidationError, match="named 'default'"):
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
    for role in ("coder", "reviewer", "projectmanager"):
        (secrets_dir / role).write_text(f"key-{role}", encoding="utf-8")
    manager_permissions = '["project:list","work_item:update","work_item:update:state","state:set-completed"]'
    (secrets_dir / "tokens").write_text(
        "coder=" + "c" * 40 + "\nreviewer=" + "r" * 40 + f"\nprojectmanager={'p' * 40}\n",
        encoding="utf-8",
    )
    data: dict[str, Any] = {
        "plane": {"url": "http://plane:8080", "workspace_slug": "demo"},
        "upstreams": {
            "coder": {"plane_key_ref": "coder", "states": ["Backlog", "Todo"]},
            "reviewer": {"plane_key_ref": "reviewer", "states": ["*"]},
            "projectmanager": {"plane_key_ref": "projectmanager", "states": ["*"]},
        },
        "tokens": {
            "a": {
                "token_ref": "coder",
                "name": "coder",
                "grant": "developer",
                "upstream": "coder",
                "projects": [PROJECT],
            },
            "b": {
                "token_ref": "reviewer",
                "name": "reviewer",
                "grant": "reviewer",
                "upstream": "reviewer",
                "projects": [PROJECT],
            },
            "c": {
                "token_ref": "projectmanager",
                "name": "projectmanager",
                "upstream": "projectmanager",
                "permissions": json.loads(manager_permissions),
                "projects": ["*"],
            },
        },
    }
    path = write_config(tmp_path, data)
    resolved = SecretResolver({}, secret_dirs=(secrets_dir,))
    settings = load_settings(path, environ={}, resolver=resolved)
    assert set(settings.token_names()) == {"coder", "reviewer", "projectmanager"}
    pm_token = settings.token_for("p" * 40)
    assert pm_token is not None
    assert settings.upstream_for(pm_token).plane_key.get_secret_value() == "key-projectmanager"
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
    data["tokens"]["other"] = dict(data["tokens"]["open-webui"], name="other", token_ref="other", grant="maintainer")
    env = {"PLANE_KEY__AGENT": "plane-secret", "MCP_TOKEN__open-webui": TOKEN, "MCP_TOKEN__other": TOKEN}
    with pytest.raises(ConfigError, match="duplicate bearer") as caught:
        load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, env))
    assert TOKEN not in str(caught.value)
    (tmp_path / "tokens").write_text(f"client={TOKEN}\nclient=another\n")
    with pytest.raises(SecretError, match="duplicate token"):
        SecretResolver({}, secret_dirs=(tmp_path,)).token("client")


@pytest.mark.parametrize("bad_path", ["", ".", "missing", "linked", "hardlink"])
def test_invalid_config_path_never_selects_a_fallback(tmp_path: Path, bad_path: str) -> None:
    policy = write_config(tmp_path, minimal_config())
    (tmp_path / "linked").symlink_to(policy)
    (tmp_path / "hardlink").hardlink_to(policy)
    with pytest.raises(ConfigError, match="configuration file"):
        load_config_file(environ={"PLANE_CONFIG_FILE": str(tmp_path / bad_path) if bad_path else ""})


def test_repeated_json_keys_are_rejected_before_grant_resolution(tmp_path: Path) -> None:
    policy = tmp_path / "config.json"
    text = json.dumps(minimal_config()).replace('"grant":', '"grant":"observer","grant":')
    policy.write_text(text)
    with pytest.raises(ConfigError, match="duplicate JSON key 'grant'"):
        load_config_file(policy)


@pytest.mark.parametrize("field", ["name", "token_ref"])
def test_clients_cannot_share_names_or_references(tmp_path: Path, field: str) -> None:
    data = minimal_config()
    first = data["tokens"]["open-webui"]
    second = dict(first, name="other", token_ref="other")
    second[field] = first[field]
    data["tokens"]["other"] = second
    with pytest.raises(ConfigError, match="duplicate token"):
        load_config_file(write_config(tmp_path, data))


@pytest.mark.parametrize("scope", [None, [], ["not-an-id"], [" * "], [PROJECT, "*"]])
def test_project_scope_is_explicit_before_resolving_secrets(tmp_path: Path, scope: list[str] | None) -> None:
    data = minimal_config(projects=scope)
    if scope is None:
        del data["tokens"]["open-webui"]["projects"]
    with pytest.raises(ConfigError, match="projects"):
        load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, {}))


@pytest.mark.parametrize("ref", ["agent-a", "agent.a", "AGENT_A"])
def test_ambiguous_plane_environment_names_are_rejected(tmp_path: Path, ref: str) -> None:
    data = minimal_config()
    data["upstreams"]["default"]["plane_key_ref"] = "agent_a"
    data["upstreams"]["other"] = {"plane_key_ref": ref, "states": ["Todo"]}
    with pytest.raises(ConfigError, match="PLANE_KEY__AGENT_A"):
        load_config_file(write_config(tmp_path, data))


@pytest.mark.parametrize("ref", ["agent_FILE", "agent-file", "agent.file"])
def test_plane_file_suffix_is_reserved(ref: str) -> None:
    with pytest.raises(SecretError, match="_FILE"):
        SecretResolver({}, secret_dirs=()).plane_key(ref)


def test_file_sources_work_for_default_key_and_exact_token_ref(tmp_path: Path) -> None:
    key, bearer = tmp_path / "key", tmp_path / "bearer"
    key.write_text("secret-key\n")
    bearer.write_text(TOKEN + "\n")
    data = minimal_config()
    data["upstreams"]["default"]["plane_key_ref"] = "default"
    env = {"PLANE_API_KEY_FILE": str(key), "MCP_TOKEN__open-webui_FILE": str(bearer)}
    config = load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, env))
    assert config.upstream_for(config.tokens[TOKEN]).plane_key.get_secret_value() == "secret-key"
    env["MCP_TOKEN__open-webui"] = TOKEN
    with pytest.raises(SecretError, match="not both"):
        resolver(tmp_path, env).token("open-webui")


def test_conflicting_key_and_token_sources_fail_closed(tmp_path: Path) -> None:
    env = {"PLANE_API_KEY": "one", "PLANE_KEY__DEFAULT": "another"}
    with pytest.raises(SecretError, match="PLANE_API_KEY"):
        resolver(tmp_path, env).plane_key("default")
    (tmp_path / "secrets" / "default").write_text("file-value")
    with pytest.raises(SecretError, match="both in the environment"):
        resolver(tmp_path, {"PLANE_API_KEY": "env-value"}).plane_key("default")
    (tmp_path / "secrets" / "tokens").write_text(f"ref={TOKEN}\n")
    with pytest.raises(SecretError, match="both in the environment"):
        resolver(tmp_path, {"MCP_TOKEN__ref_FILE": "ignored"}).token("ref")


def test_client_bearer_must_not_be_the_plane_key(tmp_path: Path) -> None:
    env = {"PLANE_KEY__AGENT": TOKEN, "MCP_TOKEN__open-webui": TOKEN}
    with pytest.raises(ConfigError, match="must not reuse a Plane key") as caught:
        load_settings(write_config(tmp_path, minimal_config()), resolver=resolver(tmp_path, env))
    assert TOKEN not in str(caught.value)


def test_file_variables_cannot_redirect_via_links_or_fall_back(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_text(TOKEN)
    (tmp_path / "redirect").symlink_to(source)
    (tmp_path / "alias").hardlink_to(source)
    for name in ("absent", "redirect", "alias"):
        with pytest.raises(SecretError, match="MCP_TOKEN__ref_FILE"):
            resolver(tmp_path, {"MCP_TOKEN__ref_FILE": str(tmp_path / name)}).token("ref")


@pytest.mark.parametrize("content", ["", "\n", "two\nlines", "two words", "non-ascii-é", "a\0b"])
def test_malformed_bearer_file_diagnostic_names_ref_only(tmp_path: Path, content: str) -> None:
    path = tmp_path / "private"
    path.write_text(content)
    with pytest.raises(SecretError, match="open-webui") as caught:
        resolver(tmp_path, {"MCP_TOKEN__open-webui_FILE": str(path)}).token("open-webui")
    if content.strip():
        assert content not in str(caught.value)


def test_shared_upstream_resolves_one_immutable_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = minimal_config()
    data["tokens"]["other"] = dict(data["tokens"]["open-webui"], name="other", token_ref="other", grant="observer")
    store = tmp_path / "secrets"
    store.mkdir()
    (store / "agent").write_text("synthetic")
    other = "b" * 40
    (store / "tokens").write_text(f"open-webui={TOKEN}\nother={other}\n")
    reader = SecretResolver({}, secret_dirs=(store,))
    read = reader._managed
    opened: list[str] = []

    def counted(directory: Path, name: str) -> str | None:
        opened.append(name)
        return read(directory, name)

    monkeypatch.setattr(reader, "_managed", counted)
    settings = load_settings(write_config(tmp_path, data), resolver=reader)
    assert sorted(opened) == ["agent", "tokens"]
    assert settings.upstream_for(settings.tokens[other]) is settings.upstream_for(settings.tokens[TOKEN])
    assert not settings.tokens[other].can("work_item:create")
    with pytest.raises(TypeError):
        settings.tokens[other] = settings.tokens[TOKEN]
    with pytest.raises(TypeError):
        settings.upstreams["default"].states[0] = "*"
    with pytest.raises(TypeError):
        settings.tokens[other].projects[0] = "*"
    with pytest.raises(TypeError):
        settings.plane_mcp_allowed_hosts[0] = "*"


@pytest.mark.parametrize(("bearer", "scope"), [(TOKEN, []), (TOKEN[:21], [PROJECT])])
def test_resolved_validation_errors_never_include_secret_inputs(bearer: str, scope: list[str]) -> None:
    with pytest.raises(ValidationError) as caught:
        Settings.model_validate(
            {
                "plane_base_url": "https://example.test",
                "plane_workspace_slug": "demo",
                "upstreams": {"default": {"plane_key": "key-sentinel", "states": ["Todo"]}},
                "tokens": {bearer: {"name": "client", "grant": "observer", "projects": scope}},
            }
        )
    diagnostic = str(caught.value) + repr(caught.value) + caught.value.json()
    assert bearer not in diagnostic and "key-sentinel" not in diagnostic


def test_custom_policy_migration_preserves_scope_and_names_both_replacements(tmp_path: Path) -> None:
    data = minimal_config(permissions=["project:list", "workitem:archive", "workitem:restore"])
    entry = data["tokens"]["open-webui"]
    del entry["grant"]
    with pytest.raises(ConfigError) as caught:
        load_config_file(write_config(tmp_path, data))
    for verb in ("archive", "restore"):
        assert f"replace 'workitem:{verb}' with 'work_item:{verb}'" in str(caught.value)
    entry["permissions"] = ["project:list", "work_item:archive", "work_item:restore"]
    env = {"PLANE_KEY__AGENT": "key", "MCP_TOKEN__open-webui": TOKEN}
    policy = load_settings(write_config(tmp_path, data), resolver=resolver(tmp_path, env))
    assert policy.tokens[TOKEN].effective_permissions == set(entry["permissions"])
    assert policy.projects_for(policy.tokens[TOKEN]) == {PROJECT}
