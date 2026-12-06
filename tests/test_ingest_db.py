"""Integration tests against a real Postgres.

Set TEST_DATABASE_URL to a throwaway database (never your Neon production
database: these tests drop and recreate the tables). Skipped when unset.
"""

import os

import httpx
import psycopg
import pytest

from tests.fake_explorer import FakeExplorer, internal_item, token_item, tx_item
from tracex.config import Settings
from tracex.db import migrate
from tracex.ingest import ingest_wallet
from tracex.sources.explorer import ExplorerClient, Provider

DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="TEST_DATABASE_URL not set")

A = "0x" + "a1" * 20
B = "0x" + "b2" * 20
C = "0x" + "c3" * 20
TABLES = ["raw_transactions", "raw_internal_transfers", "raw_token_transfers",
          "wallet_ingestion_state", "api_call_log", "schema_migrations"]


@pytest.fixture
def conn():
    with psycopg.connect(DB) as c:
        for t in TABLES:
            c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
        c.commit()
        migrate(c)
        yield c


def settings(confirmations=64):
    return Settings(database_url=DB, etherscan_api_key="x", chain_id=1, confirmations=confirmations)


def client(fake, page_size=4):
    return ExplorerClient([Provider("etherscan", "https://api.etherscan.io/v2/api", 0, api_key="x", chain_id=1),
                           Provider("blockscout", "https://eth.blockscout.com/api", 0)],
                          http=httpx.Client(transport=fake.transport()), page_size=page_size,
                          base_delay=0, sleep=lambda s: None, max_attempts=2)


def counts(c):
    return tuple(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                 for t in ("raw_transactions", "raw_internal_transfers", "raw_token_transfers"))


def seed(fake):
    fake.add("txlist", A, [tx_item(b, f"0x{b:064x}", A, B, str(b)) for b in range(1, 11)])
    fake.add("txlistinternal", A, [internal_item(20, "0x" + "e" * 64, C, A, "3")])
    fake.add("tokentx", A, [token_item(b, f"0x{b + 100:064x}", A, B, "5") for b in range(1, 8)]
             + [token_item(9, "0x" + "9" * 64, A, B, "5")] * 2)   # two identical transfers in one tx


def test_ingest_is_idempotent(conn):
    fake = FakeExplorer(latest_block=1_000)
    seed(fake)
    s1 = ingest_wallet(conn, client(fake), settings(), A)
    assert counts(conn) == (10, 1, 9)
    assert s1.complete and s1.final_block == 1_000 - 64
    s2 = ingest_wallet(conn, client(fake), settings(), A)
    assert counts(conn) == (10, 1, 9)
    assert all(r.fetched == 0 and r.inserted == 0 for r in s2.endpoints.values())  # nothing re-fetched


def test_reingesting_from_scratch_adds_zero_rows(conn):
    fake = FakeExplorer(latest_block=1_000)
    seed(fake)
    ingest_wallet(conn, client(fake), settings(), A)
    conn.execute("UPDATE wallet_ingestion_state SET last_block_txlist = -1, last_block_internal = -1, last_block_tokentx = -1")
    conn.commit()
    fake.shuffle_within_block = True      # provider returns rows in a different order this time
    s = ingest_wallet(conn, client(fake), settings(), A)
    assert counts(conn) == (10, 1, 9)
    assert sum(r.inserted for r in s.endpoints.values()) == 0
    assert sum(r.fetched for r in s.endpoints.values()) == 20


def test_counterparty_ingest_reuses_shared_transfers(conn):
    fake = FakeExplorer(latest_block=1_000)
    shared = token_item(50, "0x" + "5" * 64, A, B, "77")
    fake.add("tokentx", A, [shared])
    fake.add("tokentx", B, [shared, token_item(60, "0x" + "6" * 64, B, C, "70")])
    ingest_wallet(conn, client(fake), settings(), A)
    ingest_wallet(conn, client(fake), settings(), B)
    assert counts(conn)[2] == 2      # A->B stored once, not once per wallet


def test_finality_buffer_and_resume_after_row_cap(conn):
    fake = FakeExplorer(latest_block=200)
    fake.add("tokentx", A, [token_item(b, f"0x{b:064x}", A, B, "1") for b in range(1, 151)])
    s1 = ingest_wallet(conn, client(fake, page_size=10), settings(confirmations=64), A, max_rows=40)
    assert not s1.complete
    state = conn.execute("SELECT last_block_tokentx, complete FROM wallet_ingestion_state").fetchone()
    assert state[1] is False and state[0] < 136
    while not ingest_wallet(conn, client(fake, page_size=10), settings(confirmations=64), A, max_rows=40).complete:
        pass
    # blocks after 200 - 64 = 136 are not final yet, so they are not loaded
    assert counts(conn)[2] == 136
    fake.latest_block = 300                                   # chain moves on
    ingest_wallet(conn, client(fake, page_size=10), settings(confirmations=64), A)
    assert counts(conn)[2] == 150


def test_provider_failure_keeps_earlier_progress(conn):
    fake = FakeExplorer(latest_block=1_000)
    seed(fake)
    c = client(fake)
    ingest_wallet(conn, c, settings(), A)
    fake.add("txlist", A, [tx_item(950, "0x" + "a" * 64, A, B, "1")])
    fake.latest_block = 2_000
    fake.fail_next["etherscan"] = [500, 500]
    fake.fail_next["blockscout"] = [500, 500]
    with pytest.raises(Exception):
        ingest_wallet(conn, c, settings(), A)
    status, err = conn.execute("SELECT last_status, last_error FROM wallet_ingestion_state").fetchone()
    assert status == "error" and "HTTP 500" in err
    assert counts(conn) == (10, 1, 9)       # nothing half-written
    ingest_wallet(conn, c, settings(), A)   # next run resumes cleanly
    assert counts(conn) == (11, 1, 9)
