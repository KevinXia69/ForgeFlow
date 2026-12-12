"""Locate and read the Odoo API key without hard-coding one path.

The benchmark image writes the admin key to ``/etc/odoo/api_key``. The
permission profile gives the agent a read-only key instead and points
``FORGEFLOW_ODOO_KEY_FILE`` at it, while the root verifier and executor keep
using the admin path. One helper keeps every reader consistent and makes the
choice visible in the environment rather than in five duplicated literals.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

DEFAULT_KEY_PATH = "/etc/odoo/api_key"
ENV_NAME = "FORGEFLOW_ODOO_KEY_FILE"


def key_path() -> Path:
    """Return the configured key file, defaulting to the benchmark admin key."""
    value = os.environ.get(ENV_NAME)
    return Path(value) if value else Path(DEFAULT_KEY_PATH)


def read_key() -> str:
    """Read the key, stripping one trailing newline and nothing else."""
    return key_path().read_text(encoding="utf-8").strip()


def read_key_text(path: Path) -> str:
    """Read a mode-0400 Odoo key without following links or exposing its bytes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise RuntimeError("key_not_readable") from None
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o400:
                raise RuntimeError("key_not_readable")
            raw = os.read(fd, info.st_size + 1)
        except OSError:
            raise RuntimeError("key_not_readable") from None
    finally:
        os.close(fd)
    if len(raw) != info.st_size:
        raise RuntimeError("key_not_readable")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError("key_not_readable") from None
    return text[:-1] if text.endswith("\n") else text
