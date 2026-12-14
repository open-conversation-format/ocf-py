"""Where the Meilisearch API key comes from.

In this order (the first hit wins):

1. a key given for the current run (``--key``),
2. the system credential store via ``keyring`` (Windows Credential
   Manager, macOS Keychain, Secret Service), stored per Meilisearch URL by
   the app's Settings or ``ocf sync --key KEY --save``,
3. the environment variable ``MEILI_MASTER_KEY``,
4. the environment files of the Linux service: ``~/.config/ocf/ocf-sync.env``
   (``$XDG_CONFIG_HOME``), then ``/etc/ocf/ocf-sync.env``. systemd hands
   these to ``ocf-sync.service``; reading them here gives shell commands
   (``ocf sync --status``, ``--once``, ``ocf index``) the same key.

The key is never written into the settings file.
"""

from __future__ import annotations

import os
from pathlib import Path

SERVICE = "ocf-sync"
ENV_VAR = "MEILI_MASTER_KEY"


def _account(url: str) -> str:
    return url.strip().rstrip("/")


def available() -> bool:
    try:
        import keyring  # noqa: F401
    except ImportError:
        return False
    return True


def get_key(url: str | None) -> str | None:
    if not url:
        return None
    try:
        import keyring

        return keyring.get_password(SERVICE, _account(url)) or None
    except Exception:  # noqa: BLE001 - missing package or backend
        return None


def set_key(url: str, key: str) -> None:
    """Store ``key`` for ``url``; an empty key removes the stored one."""
    import keyring

    if key:
        keyring.set_password(SERVICE, _account(url), key)
    else:
        delete_key(url)


def delete_key(url: str) -> None:
    try:
        import keyring
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(SERVICE, _account(url))
        except PasswordDeleteError:
            pass
    except ImportError:
        pass


def env_files() -> list[Path]:
    """The service's environment files, the one that wins first."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return [config_home / "ocf" / "ocf-sync.env", Path("/etc/ocf/ocf-sync.env")]


def key_from_env_file(path: Path) -> str | None:
    """``MEILI_MASTER_KEY=...`` from a systemd-style environment file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    value = None
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, raw = line.partition("=")
        if not sep or name.strip() != ENV_VAR:
            continue
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        value = raw or None  # the last assignment counts, as in systemd
    return value


def find_key(url: str | None, explicit: str | None = None) -> tuple[str, str]:
    """``(key, where it came from)``; ``("", "")`` when there is none."""
    if explicit:
        return explicit, "--key"
    stored = get_key(url)
    if stored:
        return stored, "credential store"
    if os.environ.get(ENV_VAR):
        return os.environ[ENV_VAR], ENV_VAR
    for path in env_files():
        key = key_from_env_file(path)
        if key:
            return key, str(path)
    return "", ""


__all__ = [
    "ENV_VAR",
    "SERVICE",
    "available",
    "delete_key",
    "env_files",
    "find_key",
    "get_key",
    "key_from_env_file",
    "set_key",
]
