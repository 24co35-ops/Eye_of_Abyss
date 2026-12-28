"""Local-first configuration resolver for standalone EOA CLI and storage."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


def resolve_eob_home() -> Path:
    """Return the local EOA state directory (~/.eob or $EOA_HOME)."""
    override = os.getenv("EOA_HOME", "").strip()
    if override:
        home = Path(override).expanduser().resolve()
    else:
        home = (Path.home() / ".eob").resolve()
    home.mkdir(parents=True, exist_ok=True)
    return home


def load_config_file(config_path: Optional[Path] = None) -> dict[str, Any]:
    """Load optional JSON configuration from ~/.eob/config.json or EOA_CONFIG_PATH."""
    path = config_path
    if path is None:
        env_path = os.getenv("EOA_CONFIG_PATH", "").strip()
        path = Path(env_path).expanduser() if env_path else (resolve_eob_home() / "config.json")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@dataclass(frozen=True)
class StorageConfig:
    """Resolved storage & external service settings (local-first defaults)."""

    eob_home: Path
    database_url: str
    artifacts_dir: Path
    dead_letter_path: Path
    is_remote_db: bool = False
    is_remote_artifacts: bool = False
    neo4j_uri: Optional[str] = None
    neo4j_user: str = "neo4j"
    neo4j_password: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def resolve(
        cls,
        db_url: Optional[str] = None,
        artifacts_dir: Optional[Path] = None,
        config_path: Optional[Path] = None,
    ) -> "StorageConfig":
        """Resolve local-first config, upgrading only when explicit remote DSNs are present."""
        home = resolve_eob_home()
        file_cfg = load_config_file(config_path)

        # 1. Database resolution: explicit arg -> EOA_DATABASE_URL -> DATABASE_URL (if remote/explicit) -> local SQLite
        raw_db = (
            (db_url or "").strip()
            or os.getenv("EOA_DATABASE_URL", "").strip()
            or str(file_cfg.get("database_url", "")).strip()
        )

        # Only auto-upgrade to global DATABASE_URL if it points to a remote/Postgres DSN
        if not raw_db:
            global_db = os.getenv("DATABASE_URL", "").strip()
            if global_db.startswith(("postgresql://", "postgresql+asyncpg://")):
                raw_db = global_db

        if not raw_db:
            sqlite_path = home / "eoa.db"
            raw_db = f"sqlite+aiosqlite:///{sqlite_path.as_posix()}"

        # Normalize Postgres / SQLite async drivers
        if raw_db.startswith("postgresql://"):
            async_db = raw_db.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif raw_db.startswith("sqlite://") and not raw_db.startswith("sqlite+aiosqlite://"):
            async_db = raw_db.replace("sqlite://", "sqlite+aiosqlite://", 1)
        else:
            async_db = raw_db

        is_remote_db = async_db.startswith("postgresql")

        # 2. Artifacts resolution: local filesystem unless explicit S3/MinIO remote mode requested
        art_dir = (
            Path(artifacts_dir).expanduser().resolve()
            if artifacts_dir
            else Path(str(file_cfg.get("artifacts_dir") or (home / "artifacts"))).expanduser().resolve()
        )
        art_dir.mkdir(parents=True, exist_ok=True)

        use_remote_artifacts = (
            os.getenv("EOA_ARTIFACT_BACKEND", "").lower() == "s3"
            or bool(file_cfg.get("use_remote_artifacts"))
        )

        # 3. Optional Neo4j configuration (never required locally)
        neo4j_uri = (
            os.getenv("NEO4J_URI", "").strip()
            or str(file_cfg.get("neo4j_uri", "")).strip()
            or None
        )
        neo4j_user = os.getenv("NEO4J_USER", "").strip() or str(file_cfg.get("neo4j_user", "neo4j"))
        neo4j_password = (
            os.getenv("NEO4J_PASSWORD", "").strip()
            or str(file_cfg.get("neo4j_password", "")).strip()
            or None
        )

        dead_letter_path = home / "dead_letter.jsonl"

        return cls(
            eob_home=home,
            database_url=async_db,
            artifacts_dir=art_dir,
            dead_letter_path=dead_letter_path,
            is_remote_db=is_remote_db,
            is_remote_artifacts=use_remote_artifacts,
            neo4j_uri=neo4j_uri,
            neo4j_user=neo4j_user,
            neo4j_password=neo4j_password,
            extra=file_cfg,
        )

