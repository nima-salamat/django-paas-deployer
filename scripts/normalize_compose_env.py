#!/usr/bin/env python3
"""Quote Compose .env secret values that contain dollar signs.

Docker Compose interpolates unquoted and double-quoted values in .env files.
A generated password such as abc$EyHC123 can therefore be truncated when
Compose treats the suffix as a variable reference. This utility converts only
known secret-valued keys to single-quoted literal values and never prints the
secret contents.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import tempfile
from pathlib import Path


_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:PASS(?:WORD)?|SECRET|TOKEN|API_KEY|ACCESS_KEY|"
    r"ENCRYPTION_KEY|PRIVATE_KEY)(?:_|$)",
    flags=re.IGNORECASE,
)
_ASSIGNMENT_RE = re.compile(
    r"^(?P<prefix>\s*(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*)(?P<value>.*)$"
)


def _split_suffix_comment(value: str) -> tuple[str, str]:
    """Split a trailing Compose inline comment, when separated by whitespace."""
    match = re.search(r"\s+#", value)
    if not match:
        return value, ""
    return value[: match.start()], value[match.start() :]


def _quoted_token(raw: str, quote: str) -> tuple[str, str] | None:
    """Extract one balanced quoted .env token plus a valid trailing comment."""
    if not raw.startswith(quote):
        return None

    index = 1
    closing = -1
    while index < len(raw):
        char = raw[index]
        if quote == '"' and char == "\\":
            # Skip the escaped character while locating the closing quote.
            index += 2
            continue
        if quote == "'" and char == "\\" and index + 1 < len(raw) and raw[index + 1] == "'":
            # Compose single-quoted values escape apostrophes as \'.
            index += 2
            continue
        if char == quote:
            closing = index
            break
        index += 1

    if closing < 0:
        return None

    suffix = raw[closing + 1 :]
    if suffix.strip() and not re.match(r"^\s+#", suffix):
        return None
    return raw[: closing + 1], suffix


def _literal_value(raw_value: str) -> tuple[str | None, str]:
    """Return the semantic value and a preserved inline comment.

    Existing single-quoted values are already literal and must not be rewritten.
    Double-quoted values are decoded first, then rewritten with single quotes
    only when their secret value contains a dollar sign.
    """
    value = raw_value.strip()

    if value.startswith("'"):
        token = _quoted_token(value, "'")
        if token is None:
            return None, ""
        # A valid single-quoted Compose value is already protected from
        # interpolation. Leave it byte-for-byte unchanged.
        return None, ""

    if value.startswith('"'):
        token = _quoted_token(value, '"' )
        if token is None:
            return None, ""
        quoted, comment = token
        try:
            decoded = json.loads(quoted)
        except (TypeError, ValueError):
            return None, ""
        return (decoded if isinstance(decoded, str) else None), comment

    return _split_suffix_comment(value)


def _single_quote(value: str) -> str | None:
    """Encode a single-line value using Compose single-quoted literal syntax."""
    if "\n" in value or "\r" in value:
        return None
    return "'" + value.replace("'", "\\'") + "'"

def normalize_text(text: str) -> tuple[str, list[str]]:
    output: list[str] = []
    changed: list[str] = []

    for line in text.splitlines(keepends=True):
        newline = ""
        body = line
        if body.endswith("\r\n"):
            body, newline = body[:-2], "\r\n"
        elif body.endswith("\n"):
            body, newline = body[:-1], "\n"

        match = _ASSIGNMENT_RE.match(body)
        if not match:
            output.append(line)
            continue

        key = match.group("key")
        if not _SECRET_KEY_RE.search(key):
            output.append(line)
            continue

        value, comment = _literal_value(match.group("value"))
        if value is None or "$" not in value:
            output.append(line)
            continue

        quoted = _single_quote(value)
        if quoted is None:
            output.append(line)
            continue

        output.append(match.group("prefix") + quoted + comment + newline)
        changed.append(key)

    return "".join(output), sorted(set(changed))


def normalize_file(path: Path) -> list[str]:
    if not path.is_file():
        return []

    original = path.read_text(encoding="utf-8")
    normalized, changed = normalize_text(original)
    if not changed or normalized == original:
        return []

    mode = stat.S_IMODE(path.stat().st_mode)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

    return changed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preserve literal dollar signs in secret values in a Docker Compose .env file."
    )
    parser.add_argument("env_file", nargs="?", default=".env", type=Path)
    args = parser.parse_args()

    try:
        changed = normalize_file(args.env_file)
    except (OSError, UnicodeError) as exc:
        print(f"Could not normalize {args.env_file}: {type(exc).__name__}: {exc}")
        return 2

    if changed:
        print(
            "Quoted Compose secret values containing '$' (values hidden): "
            + ", ".join(changed)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
