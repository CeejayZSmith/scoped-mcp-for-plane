"""Resolve named Plane keys and client bearers. See .env.example for source rules."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path

from pydantic import SecretStr

__all__ = [
    "SecretError",
    "SecretResolver",
    "plane_variable",
    "secret_name",
]


class SecretError(RuntimeError):
    """A referenced secret could not be resolved. Startup must abort."""


DEFAULT_SECRET_DIR = Path("/run/secrets")
LOCAL_SECRET_DIR = Path(".secrets")
TOKENS_FILE = "tokens"


def secret_name(ref: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", ref):
        raise SecretError("use a simple secret reference (letters, digits, underscore, dot or hyphen)")
    if ref.endswith("_FILE"):
        raise SecretError("the _FILE suffix is reserved for secret file variables")
    return ref


def plane_variable(ref: str) -> str:
    """Map a key reference to exactly one unambiguous environment name."""
    normalized = re.sub(r"[.-]", "_", secret_name(ref)).upper()
    if normalized == "TOKENS":
        raise SecretError("the tokens file is reserved for MCP credentials")
    if normalized.endswith("_FILE"):
        raise SecretError("Plane key reference normalizes to a reserved _FILE suffix")
    return f"PLANE_KEY__{normalized}"


class SecretResolver:
    """Resolve one startup snapshot with an explicit environment and search path."""

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        *,
        secret_dirs: tuple[Path, ...] = (DEFAULT_SECRET_DIR, LOCAL_SECRET_DIR),
    ) -> None:
        self._environ = dict(environ if environ is not None else os.environ)
        self._secret_dirs = secret_dirs

    # --- file helpers -----------------------------------------------------

    def _managed(self, directory: Path, name: str) -> str | None:
        """Open only a regular file immediately inside a real secret directory."""
        try:
            # Existing deployments may grant search but not listing on the directory.
            parent = os.open(directory, os.O_DIRECTORY | getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            finally:
                os.close(parent)
            with os.fdopen(fd, encoding="utf-8") as file:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise SecretError(f"expected a regular secret file: {directory / name}")
                return file.read()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            raise SecretError(f"cannot read secret {directory / name}; check permissions and links") from None

    def _from_dirs(self, name: str) -> str | None:
        """The first `dir/<name>` that exists, across the secret directories."""
        for directory in self._secret_dirs:
            value = self._managed(directory, name)
            if value is not None:
                return value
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
            if not path.strip():
                raise SecretError(f"{file_var} is blank")
            source = Path(path)
            try:
                content = self._managed(source.parent, source.name)
            except (SecretError, ValueError):
                raise SecretError(f"cannot read regular file named by {file_var}") from None
            if content is None:
                raise SecretError(f"missing file named by {file_var}")
            return content
        return None

    # --- plane keys -------------------------------------------------------

    def plane_key(self, ref: str) -> SecretStr:
        """The Plane API key for an upstream, by config reference."""
        var = plane_variable(ref)
        names = (var, "PLANE_API_KEY") if ref == "default" else (var,)
        found = None
        for name in names:
            value = self._from_env(name)
            if value is not None:
                if found is not None:
                    raise SecretError(f"set only one of {var} and PLANE_API_KEY (including _FILE)")
                found = _secret(name, value)
        managed = self._from_dirs(ref)
        if managed is not None:
            if found is not None:
                raise SecretError(f"Plane key {ref!r} is set both in the environment and in a secret directory")
            return _secret(self._dirs_hint(ref), managed)
        if found is not None:
            return found
        looked = ", ".join((*names, self._dirs_hint(ref)))
        raise SecretError(f"no secret found for upstream {ref!r} (looked in: {looked})")

    def _dirs_hint(self, name: str) -> str:
        return " or ".join(str(directory / name) for directory in self._secret_dirs)

    # --- MCP bearer tokens ------------------------------------------------

    def tokens(self, required: Iterable[str] = ()) -> dict[str, SecretStr]:
        """Read each source once, including when many clients share a tokens file."""
        merged = self._tokens_from_file()
        prefix = "MCP_TOKEN__"
        refs = {key[len(prefix) :].removesuffix("_FILE") for key in self._environ if key.startswith(prefix)}
        for ref in sorted(refs):
            name = prefix + secret_name(ref)
            if ref in merged:
                raise SecretError(
                    f"token reference {ref!r} is set both in the environment ({name}) and in the tokens file"
                )
            value = self._from_env(name)
            assert value is not None
            merged[ref] = value
        result: dict[str, SecretStr] = {}
        seen: set[str] = set()
        for ref, raw in merged.items():
            credential = _secret(f"token reference {ref!r}", raw)
            if credential.get_secret_value() in seen:
                raise SecretError(f"duplicate bearer credential at {ref!r}; use distinct tokens")
            seen.add(credential.get_secret_value())
            result[ref] = credential
        for ref in required:
            if secret_name(ref) not in result:
                raise SecretError(
                    f"no secret found for token reference {ref!r} (looked in: {prefix}{ref}, "
                    f"{prefix}{ref}_FILE, {self._dirs_hint(TOKENS_FILE)})"
                )
        return result

    def token(self, ref: str) -> SecretStr:
        """Resolve a single exact reference."""
        return self.tokens((ref,))[ref]

    def _tokens_from_file(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for directory in self._secret_dirs:
            path = directory / TOKENS_FILE
            content = self._managed(directory, TOKENS_FILE)
            if content is None:
                continue
            for line_number, line in enumerate(content.splitlines(), start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                ref, sep, value = stripped.partition("=")
                if not sep or not ref.strip():
                    raise SecretError(f"{path}:{line_number}: expected 'ref=value'")
                name = secret_name(ref.strip())
                if name in found:
                    raise SecretError(f"{path}:{line_number}: duplicate token reference {name!r}")
                found[name] = value.strip()
        return found


def _secret(origin: str, value: str) -> SecretStr:
    cleaned = value.strip()
    if not cleaned:
        raise SecretError(f"secret at {origin} is blank")
    if not cleaned.isascii() or not cleaned.isprintable() or " " in cleaned:
        raise SecretError(f"secret at {origin} must be printable ASCII without whitespace")
    return SecretStr(cleaned)
