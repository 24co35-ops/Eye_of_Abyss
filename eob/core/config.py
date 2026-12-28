"""Explicit configuration object for headless EOB core functions and CLI."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EOBConfig:
    db_path: Path = Path.home() / ".eob" / "eob.db"
    cache_dir: Path | None = Path.home() / ".eob" / "cache"
    no_cache: bool = False
    offline: bool = False
    simulate: bool = False
    device: str = "auto"
    seed: int | None = None
    officer_id: str = "CLI_INVESTIGATOR"
    chain_rpc_url: str | None = None
    contract_address: str | None = None
    private_key: str | None = None
    pinata_jwt: str | None = None
    alchemy_api_key: str | None = None
    etherscan_api_key: str | None = None

    @classmethod
    def from_env(
        cls,
        *,
        db_path: Path | None = None,
        cache_dir: Path | None = None,
        no_cache: bool = False,
        offline: bool = False,
        simulate: bool = False,
        device: str = "auto",
        seed: int | None = None,
        officer_id: str = "CLI_INVESTIGATOR",
    ) -> EOBConfig:
        env_db = os.getenv("EOB_DB_PATH", "").strip()
        resolved_db = db_path or (Path(env_db) if env_db else Path.home() / ".eob" / "eob.db")
        resolved_cache = None if no_cache else (cache_dir or Path.home() / ".eob" / "cache")
        return cls(
            db_path=resolved_db,
            cache_dir=resolved_cache,
            no_cache=no_cache,
            offline=offline,
            simulate=simulate,
            device=device,
            seed=seed,
            officer_id=officer_id,
            chain_rpc_url=os.getenv("POLYGON_RPC_URL", "").strip() or None,
            contract_address=(
                os.getenv("EVIDENCE_REGISTRY_ADDRESS", "").strip()
                or os.getenv("CONTRACT_ADDRESS", "").strip()
                or None
            ),
            private_key=os.getenv("ANCHOR_PRIVATE_KEY", "").strip() or os.getenv("PRIVATE_KEY", "").strip() or None,
            pinata_jwt=os.getenv("PINATA_JWT", "").strip() or None,
            alchemy_api_key=os.getenv("ALCHEMY_API_KEY", "").strip() or None,
            etherscan_api_key=os.getenv("ETHERSCAN_API_KEY", "").strip() or None,
        )

