"""Secret resolution for config references.

Config files name secrets, they never contain them. A `plane_key_ref` or
`token_ref` in `config.json` is resolved here, in one fixed order:

1. the environment variable itself (e.g. `PLANE_API_KEY`);
2. `<VAR>_FILE` (e.g. `PLANE_API_KEY_FILE`), a path to a file holding it;
3. `/run/secrets/<name>` (Docker `secrets:`);
4. `./.secrets/<name>` (bind-mounted or operator-managed directory).

The first source that exists wins. A source that exists but is blank is an
error, not a fall through: a missing secret and an empty one are different
mistakes, and silently taking the next source would hide the second.

Everything read here is held as `SecretStr`, so a repr or a log line cannot
print it. Nothing in this module writes.

Two namespaces exist:

* Plane API keys: `PLANE_KEY__<ref>` / `PLANE_KEY__<ref>_FILE` /
  `/run/secrets/<ref>` / `./.secrets/<ref>`. The upstream named `default` also
  accepts the shorthand `PLANE_API_KEY`, which is what the quick-start setup
  writes so "one key" stays a one-variable experience.
* MCP bearer tokens: `MCP_TOKEN__<ref>` / `MCP_TOKEN__<ref>_FILE` /
  `/run/secrets/tokens` (a `ref=value` file) or `./.secrets/tokens`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import SecretStr

__all__ = [
    "SecretError",
    "SecretResolver",
]


class SecretError(RuntimeError):
    """A referenced secret could not be resolved. Startup must abort."""


DEFAULT_SECRET_DIR = Path("/run/secrets")
LOCAL_SECRET_DIR = Path(".secrets")
TOKENS_FILE = "tokens"


def _secret_dirs(environ: Mapping[str, str]) -> tuple[Path, ...]:
    """`/run/secrets`, then `.secrets`, plus any `PLANE_SECRETS_DIR` override.

    The override is inserted after `/run/secrets` so Docker secrets still win,
    and before the working-directory default so a mounted directory is found
    even when the process cwd is elsewhere.
    """
    dirs: list[Path] = [DEFAULT_SECRET_DIR]
    override = environ.get("PLANE_SECRETS_DIR")
    if override:
        dirs.append(Path(override))
    dirs.append(LOCAL_SECRET_DIR)
    return tuple(dirs)


class SecretResolver:
    """Resolves `*_ref` names to secret values from one fixed precedence."""

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        *,
        secret_dirs: tuple[Path, ...] | None = None,
    ) -> None:
        self._environ = environ if environ is not None else os.environ
        self._secret_dirs = secret_dirs if secret_dirs is not None else _secret_dirs(self._environ)

    # --- file helpers -----------------------------------------------------

    def _read(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SecretError(f"cannot read secret file {path}: {exc}") from exc

    def _from_dirs(self, name: str) -> str | None:
        """The first `dir/<name>` that exists, across the secret directories."""
        for directory in self._secret_dirs:
            path = directory / name
            if path.is_file():
                return self._read(path)
        return None

    def _from_env(self, var: str) -> str | None:
        """Env value, then `<var>_FILE`. Blank is an error, never a fallthrough."""
        value = self._environ.get(var)
        file_var = f"{var}_FILE"
        if value is not None and file_var in self._environ:
            raise SecretError(f"set only one of {var} and {file_var}, not both")
        if value is not None:
            return value
        path = self._environ.get(file_var)
        if path is not None:
            return self._read(Path(path))
        return None

    # --- plane keys -------------------------------------------------------

    def plane_key(self, ref: str) -> SecretStr:
        """The Plane API key for an upstream, by config reference."""
        var = f"PLANE_KEY__{_env_safe(ref)}"
        sources: list[tuple[str, Callable[[], str | None]]] = [(var, lambda: self._from_env(var))]
        if ref == "default":
            # The quick-start shorthand: one key, one variable.
            sources.append(("PLANE_API_KEY", lambda: self._from_env("PLANE_API_KEY")))
        sources.append((self._dirs_hint(ref), lambda: self._from_dirs(ref)))
        for origin, load in sources:
            value = load()
            if value is not None:
                return _secret(origin, value)
        looked = ", ".join(origin for origin, _ in sources)
        raise SecretError(f"no secret found for upstream {ref!r} (looked in: {looked})")

    def _dirs_hint(self, name: str) -> str:
        return " or ".join(str(directory / name) for directory in self._secret_dirs)

    # --- MCP bearer tokens ------------------------------------------------

    def tokens(self) -> dict[str, str]:
        """Every `ref=value` bearer token, from env or a tokens file, by exact ref.

        Environment wins per ref; the file is the fallback. A ref set in both is
        an error so a stale file cannot shadow a rotated env value silently.
        """
        merged = dict(self._tokens_from_file())
        prefix = "MCP_TOKEN__"
        for name, value in self._environ.items():
            if not name.startswith(prefix):
                continue
            ref = name[len(prefix) :]
            if ref in merged:
                raise SecretError(
                    f"token reference {ref!r} is set both in the environment ({name}) and in the tokens file"
                )
            merged[ref] = value
        return merged

    def token(self, ref: str) -> SecretStr:
        """The bearer value for one `token_ref`, or a startup error.

        The environment name is not derived: `ref` names the variable directly,
        so `token_ref: "open-webui"` reads `MCP_TOKEN__open-webui`.
        """
        tokens = self.tokens()
        value = tokens.get(ref)
        if value is None:
            dirs = ", ".join(str(directory / TOKENS_FILE) for directory in self._secret_dirs)
            raise SecretError(f"no secret found for token reference {ref!r} (looked in: MCP_TOKEN__{ref}, {dirs})")
        return _secret(f"MCP_TOKEN__{ref}", value)

    def _tokens_from_file(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for directory in self._secret_dirs:
            path = directory / TOKENS_FILE
            if not path.is_file():
                continue
            for line_number, line in enumerate(self._read(path).splitlines(), start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                ref, sep, value = stripped.partition("=")
                if not sep or not ref.strip():
                    raise SecretError(f"{path}:{line_number}: expected 'ref=value'")
                found[ref.strip()] = value.strip()
        return found


def _env_safe(ref: str) -> str:
    """A ref as an environment variable fragment: letters, digits, underscore."""
    return "".join(char if char.isalnum() else "_" for char in ref).upper()


def _secret(origin: str, value: str) -> SecretStr:
    cleaned = value.strip()
    if not cleaned:
        raise SecretError(f"secret at {origin} is blank")
    return SecretStr(cleaned)
