#!/usr/bin/env python3
"""Canonical Bills tx_id generation.

Rule (v1, numeric):

    tx_id = zero_pad_20( int.from_bytes(sha256(source + "\x1f" + key)[:8], "big") )

`key` is the source-native unique key:

- Alipay: platform transaction number; a refund without its own number uses
  ``original_refund`` as documented in README.md.
- WeChat: platform transaction number.
- ICBC / CNCB: structured bank event key.
- Manual: ``manual:YYYYMMDD:NN``.

The result is always a 20-digit decimal string. The same source and canonical
key always produce the same tx_id, so an existing tx_id means the transaction
is already booked.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys

HASH_BYTES = 8
TX_ID_DIGITS = 20

CANONICAL_SOURCES = ("Alipay", "WeChat", "ICBC", "CNCB", "Manual")
TX_ID_RE = re.compile(r"^\d{20}$")


def normalize_source(source: str) -> str:
    """Return the canonical source enum, accepting any letter case."""
    text = str(source or "").strip()
    for canonical in CANONICAL_SOURCES:
        if text.lower() == canonical.lower():
            return canonical
    raise ValueError(f"unsupported source: {source!r}")


def normalize_key(source: str, raw_key: str) -> str:
    """Normalize a source-native key without changing its identity."""
    key = " ".join(str(raw_key or "").strip().split())
    if not key:
        raise ValueError("raw_key must not be empty")
    if source in {"ICBC", "CNCB"}:
        parts = [part.strip() for part in key.split(":")]
        if parts:
            parts[0] = parts[0].lower()
        key = ":".join(parts)
    return key


def make_tx_id(source: str, raw_key: str) -> str:
    """Return the canonical numeric tx_id for one source-native key."""
    canonical_source = normalize_source(source)
    key = normalize_key(canonical_source, raw_key)
    material = f"{canonical_source}\x1f{key}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    value = int.from_bytes(digest[:HASH_BYTES], "big")
    return f"{value:0{TX_ID_DIGITS}d}"


def is_tx_id(value: str) -> bool:
    """Whether a string has the canonical tx_id shape."""
    return bool(TX_ID_RE.fullmatch(str(value or "")))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a canonical Bills tx_id")
    parser.add_argument(
        "--source",
        required=True,
        help="Alipay / WeChat / ICBC / CNCB / Manual (case-insensitive)",
    )
    parser.add_argument("--key", required=True, help="source-native canonical key")
    args = parser.parse_args(argv)
    try:
        print(make_tx_id(args.source, args.key))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
