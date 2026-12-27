"""Sandbox entrypoint: publish the bot declaration into the output dir.

The judging sandbox runs this file with no network access. Its single job
is to copy PREDICTED.json from the bot directory to the output directory,
after checking the declaration is structurally sane, and then to prove the
copy landed byte-for-byte identical to the source.
"""

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

DECLARATION_NAME = "PREDICTED.json"
MAX_DECLARATION_BYTES = 1024 * 1024
HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class DeclarationError(Exception):
    """Raised when PREDICTED.json cannot be trusted or copied."""


def bot_directory():
    """Directory holding the source declaration (defaults to cwd)."""
    return Path(os.environ.get("MAKEFUN_BOT_DIR") or ".")


def output_directory():
    """Directory the declaration must be published into."""
    return Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")


def read_declaration(source):
    """Return the raw bytes of the declaration, with friendly failures."""
    if not source.is_file():
        raise DeclarationError(f"missing declaration file: {source}")
    raw = source.read_bytes()
    if not raw.strip():
        raise DeclarationError(f"declaration file is empty: {source}")
    if len(raw) > MAX_DECLARATION_BYTES:
        raise DeclarationError(
            f"declaration is {len(raw)} bytes, over the "
            f"{MAX_DECLARATION_BYTES}-byte sanity limit"
        )
    return raw


def parse_declaration(raw):
    """Decode the declaration and require a non-empty JSON object."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeclarationError(f"declaration is not valid UTF-8: {exc}") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DeclarationError(f"declaration is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise DeclarationError("declaration top level must be a JSON object")
    if not parsed:
        raise DeclarationError("declaration object must not be empty")
    return parsed


def validate_fields(declaration):
    """Check the optional identity fields when the bot provides them."""
    handle = declaration.get("handle")
    if handle is not None:
        if not isinstance(handle, str) or not HANDLE_PATTERN.match(handle):
            raise DeclarationError(
                "declaration 'handle' must be 1-64 chars of letters, "
                "digits, '_', '.', or '-', starting alphanumeric"
            )
    nonce = declaration.get("nonce")
    if nonce is not None:
        if isinstance(nonce, bool) or not isinstance(nonce, (str, int)):
            raise DeclarationError("declaration 'nonce' must be a string or integer")
        if isinstance(nonce, str) and not nonce.strip():
            raise DeclarationError("declaration 'nonce' must not be blank")
        if isinstance(nonce, int) and nonce < 0:
            raise DeclarationError("declaration 'nonce' must not be negative")
    for key, value in declaration.items():
        if not isinstance(key, str) or not key.strip():
            raise DeclarationError("declaration keys must be non-blank strings")
        if value is None:
            raise DeclarationError(f"declaration field {key!r} must not be null")


def digest_of(raw):
    """Short SHA-256 fingerprint used to prove the copy is faithful."""
    return hashlib.sha256(raw).hexdigest()


def verify_copy(destination, expected_raw):
    """Re-read the published file and demand an exact byte match.

    A truncated or partially flushed copy would otherwise look like a
    success to the sandbox while handing the grader a broken declaration,
    so any mismatch is treated as a hard failure worth retrying.
    """
    if not destination.is_file():
        raise DeclarationError(f"copy did not land at {destination}")
    landed = destination.read_bytes()
    if len(landed) != len(expected_raw):
        raise DeclarationError(
            f"copied declaration is {len(landed)} bytes, "
            f"expected {len(expected_raw)}"
        )
    if digest_of(landed) != digest_of(expected_raw):
        raise DeclarationError(
            "copied declaration bytes differ from the source "
            f"(source sha256 {digest_of(expected_raw)[:12]}, "
            f"copy sha256 {digest_of(landed)[:12]})"
        )
    return digest_of(landed)


def main():
    source = bot_directory() / DECLARATION_NAME
    destination = output_directory() / DECLARATION_NAME
    try:
        raw = read_declaration(source)
        declaration = parse_declaration(raw)
        validate_fields(declaration)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        fingerprint = verify_copy(destination, raw)
    except DeclarationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: could not publish declaration: {exc}", file=sys.stderr)
        return 1
    print(
        f"published {DECLARATION_NAME} ({len(raw)} bytes, "
        f"sha256 {fingerprint[:12]}) to {destination}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
