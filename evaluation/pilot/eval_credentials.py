"""Configured credentials, read without Django and without network access (#518).

The production settings read ``/etc/integreat-chat.ini`` if it exists, else
the repository's ``integreat-chat.ini``. Importing them also contacts the CMS
(region names), so evaluation commands that only need to know which values
must never appear in an artifact (reports, PR checks) read the files directly.
Both files are read, so a value from either is protected.

Values are compared in memory and never printed. A configuration file that
exists but cannot be read or parsed is an error, not an empty list: a silently
skipped credential scan would look like a passed one.
"""

from __future__ import annotations

import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_FILES = (Path("/etc/integreat-chat.ini"), ROOT / "integreat-chat.ini")
CREDENTIAL_KEYS = ("api_key", "password", "secret", "token")
PLACEHOLDERS = frozenset({"", "changeme"})
MIN_LENGTH = 8  # shorter values would match ordinary text


class CredentialConfigError(ValueError):
    """A configuration file exists but cannot be read or parsed."""


def is_credential_key(key: str) -> bool:
    return any(k in key.lower() for k in CREDENTIAL_KEYS)


def credential_entries(text: str, source: str = "configuration") -> list[tuple[str, str]]:
    """``(section.key, value)`` of credential keys whose value is not a placeholder."""
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read_string(text)
    except configparser.Error as exc:
        # The parser message can quote a line (possibly a credential): name the type only.
        raise CredentialConfigError(
            f"{source}: cannot parse configuration ({type(exc).__name__})") from None
    return [(f"{sec}.{key}", value.strip()) for sec in cfg.sections()
            for key, value in cfg[sec].items()
            if is_credential_key(key) and value.strip() not in PLACEHOLDERS]


def configured_credentials(files: tuple[Path, ...] | list[Path] | None = None) -> list[str]:
    """Credential values of the configuration files (memory only, never printed)."""
    values: set[str] = set()
    for path in CONFIG_FILES if files is None else files:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as exc:
            raise CredentialConfigError(
                f"{path}: cannot read configuration ({type(exc).__name__}); the "
                "credential scan needs it") from None
        values.update(v for _, v in credential_entries(text, str(path))
                      if len(v) >= MIN_LENGTH)
    return sorted(values)
