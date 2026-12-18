"""File transactions for the one-shot installer. Never run during server startup."""

from __future__ import annotations

import os
import secrets
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from pydantic import SecretStr

from app.config import ConfigFile, load_config_file, load_settings
from app.secrets import SecretResolver, secret_name

PENDING = ".pending-policy"


class SetupError(Exception):
    """An operator-correctable input or installation error."""


@contextmanager
def exclusive(root: Path) -> Iterator[None]:
    """Serialize cooperating installers, including across Compose runs."""
    import fcntl

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("another setup is running") from None
        yield
    finally:
        os.close(fd)


def _protect(fd: int, mode: int) -> None:
    # An enclosing setgid directory can silently override our primary group.
    # Only adjust newly created objects via their open descriptors.
    gid = os.getegid()
    try:
        os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
    except OSError:
        raise SetupError("cannot secure files; check POSIX group ownership and mode support") from None
    info = os.fstat(fd)
    if info.st_gid != gid or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
        raise SetupError("filesystem did not preserve the required owner, group and mode")


def _write(path: Path, text: str) -> None:
    with path.open("x", encoding="utf-8", newline="") as file:
        _protect(file.fileno(), 0o640)
        file.write(text)
        file.flush()
        os.fsync(file.fileno())


def _key(value: str) -> str:
    value = value.strip()
    if not value or not value.isascii() or not value.isprintable():
        raise SetupError("expected a non-empty, single-line Plane key")
    return value + "\n"


def _validate(policy: Path, store: Path) -> None:
    # Use the startup loader against the candidate policy and on-disk secrets
    # only, so environment variables cannot mask missing secret references.
    load_settings(policy, environ={}, resolver=SecretResolver({}, secret_dirs=(store,)))


def require_empty(root: Path) -> None:
    if any(os.path.lexists(root / name) for name in ("config.json", ".secrets")):
        raise SetupError("existing or partial installation; see docs/setup.md for changes or recovery")


def publish(root: Path, config: ConfigFile, keys: Mapping[str, SecretStr]) -> None:
    require_empty(root)
    with tempfile.TemporaryDirectory(dir=root, prefix=".plane-setup-") as tmp:
        store = Path(tmp) / ".secrets"
        store.mkdir(mode=0o700)
        for name, key in keys.items():
            _write(store / secret_name(name), _key(key.get_secret_value()))
        lines = (f"{entry.token_ref}={secrets.token_urlsafe(32)}\n" for entry in config.tokens.values())
        _write(store / "tokens", "".join(lines))
        _write(store / PENDING, config.model_dump_json(indent=2, exclude_none=True) + "\n")
        _validate(store / PENDING, store)
        fd = os.open(store, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            _protect(fd, 0o750)
        finally:
            os.close(fd)
        require_empty(root)
        # Publish credentials with their matching policy inside. A process kill
        # between these renames leaves a complete set for --recover.
        store.rename(root / ".secrets")
        try:
            (root / ".secrets" / PENDING).rename(root / "config.json")
        except BaseException:
            (root / ".secrets").rename(store)
            raise


def _managed_file(path: Path) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise SetupError("expected a regular, unlinked installation file; restore from backup")
    return path


def _store(root: Path) -> Path:
    store = root / ".secrets"
    if store.is_symlink() or not store.is_dir():
        raise SetupError("expected a local .secrets directory; restore from backup")
    return store


def recover(root: Path) -> None:
    store = _store(root)
    if os.path.lexists(root / "config.json"):
        raise SetupError("config.json already exists; refusing recovery")
    pending = _managed_file(store / PENDING)
    _validate(pending, store)
    pending.rename(root / "config.json")


def apply_policy(root: Path, replacement: str) -> None:
    store = _store(root)
    current = _managed_file(root / "config.json")
    with tempfile.TemporaryDirectory(dir=root, prefix=".plane-setup-") as tmp:
        candidate = Path(tmp) / "config.json"
        _write(candidate, replacement)
        _validate(candidate, store)
        candidate.replace(current)


def _rotate_line(text: str, ref: str) -> str:
    lines = text.splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines) if line.partition("=")[0].strip() == ref]
    if len(matches) != 1:
        raise SetupError("expected exactly one matching entry in .secrets/tokens")
    lines[matches[0]] = f"{ref}={secrets.token_urlsafe(32)}\n"
    return "".join(lines)


def rotate(root: Path, ref: str, *, new_key: str | None = None) -> None:
    """Validate the full candidate set, replacing only the file being rotated."""
    secret_name(ref)
    store = _store(root)
    policy = _managed_file(root / "config.json")
    _validate(policy, store)
    config = load_config_file(policy)
    keys = {upstream.plane_key_ref for upstream in config.upstreams.values()}
    tokens = {entry.token_ref for entry in config.tokens.values()}
    if ref not in (keys if new_key is not None else tokens):
        raise SetupError("unknown credential reference")
    target = ref if new_key is not None else "tokens"
    with tempfile.TemporaryDirectory(dir=root, prefix=".plane-setup-") as tmp:
        stage = Path(tmp)
        for name in keys | {"tokens"}:
            text = _managed_file(store / name).read_bytes().decode("utf-8")
            if name == target:
                text = _key(new_key) if new_key is not None else _rotate_line(text, ref)
            _write(stage / name, text)
        _validate(policy, stage)
        (stage / target).replace(store / target)
