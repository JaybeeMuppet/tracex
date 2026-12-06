"""Settings, read from environment variables (and a local .env file)."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass(frozen=True)
class Settings:
    database_url: str
    etherscan_api_key: str | None
    chain_id: int
    confirmations: int


def get_settings() -> Settings:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SystemExit("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return Settings(
        database_url=database_url,
        etherscan_api_key=os.getenv("ETHERSCAN_API_KEY") or None,
        chain_id=int(os.getenv("CHAIN_ID", "1")),
        confirmations=int(os.getenv("CONFIRMATIONS", "64")),
    )


def normalize_address(address: str) -> str:
    """Validate an Ethereum address and return it lowercased."""
    address = (address or "").strip()
    if not ADDRESS_RE.match(address):
        raise ValueError(f"Not a valid Ethereum address: {address!r}")
    return address.lower()
