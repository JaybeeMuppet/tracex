"""Read the owners of a Safe (Gnosis Safe) multisig wallet from the chain.

Why it matters: if a wallet that moved stolen funds is also an owner (signer)
of the Safe the funds went into, the two are under shared control. That is an
on-chain fact, not a guess, and it is exactly the link an investigator looks
for on Arkham or Etherscan.

How: two read-only calls on the address,
    getOwners()    selector 0xa0e67e2b -> address[]
    getThreshold() selector 0xe75235b8 -> uint256 (signatures needed)
A plain wallet answers "0x" and any other contract reverts or returns
something that does not decode as an owner list, so a non-Safe is never
mistaken for one. Results are cached in contract_owners.
"""

from __future__ import annotations

import logging
from typing import Callable

import psycopg

from tracex.sources.explorer import AllProvidersFailed

log = logging.getLogger(__name__)

GET_OWNERS = "0xa0e67e2b"
GET_THRESHOLD = "0xe75235b8"
MAX_OWNERS = 50


def decode_address_array(hex_result: str) -> list[str] | None:
    """ABI-decode a returned address[]; None if the bytes are not a plausible owner list."""
    data = hex_result[2:] if hex_result.startswith("0x") else hex_result
    if len(data) < 128 or len(data) % 64:
        return None
    words = [data[i:i + 64] for i in range(0, len(data), 64)]
    try:
        offset, length = int(words[0], 16), int(words[1], 16)
    except ValueError:
        return None
    if offset != 32 or not 1 <= length <= MAX_OWNERS or len(words) < 2 + length:
        return None
    owners = []
    for w in words[2:2 + length]:
        if w[:24] != "0" * 24:          # an address is 20 bytes, left-padded with zeros
            return None
        owners.append("0x" + w[24:].lower())
    return owners


def read_safe(client, address: str) -> dict | None:
    """{"owners": [...], "threshold": k} if the address is a Safe, else None."""
    try:
        owners = decode_address_array(client.eth_call(address, GET_OWNERS))
    except AllProvidersFailed:
        return None
    if not owners:
        return None
    threshold = None
    try:
        raw = client.eth_call(address, GET_THRESHOLD)
        if raw and len(raw) == 66:
            threshold = int(raw, 16)
    except AllProvidersFailed:
        pass
    return {"owners": owners, "threshold": threshold}


def make_owner_lookup(conn: psycopg.Connection, client) -> Callable[[str], dict | None]:
    """A cached lookup for the tracer: reads the chain once per address, then the database."""
    def lookup(address: str) -> dict | None:
        row = conn.execute("SELECT is_safe, owners, threshold FROM contract_owners WHERE address = %s",
                           (address,)).fetchone()
        if row:
            return {"owners": row[1], "threshold": row[2]} if row[0] else None
        try:
            safe = read_safe(client, address)
        except Exception as exc:          # enrichment must never break a trace
            log.warning("Safe owner check for %s failed: %s", address, exc)
            return None
        conn.execute("""
            INSERT INTO contract_owners (address, is_safe, owners, threshold) VALUES (%s, %s, %s, %s)
            ON CONFLICT (address) DO UPDATE SET is_safe = EXCLUDED.is_safe, owners = EXCLUDED.owners,
                threshold = EXCLUDED.threshold, checked_at = now()
        """, (address, safe is not None, safe["owners"] if safe else None, safe["threshold"] if safe else None))
        conn.commit()
        return safe
    return lookup
