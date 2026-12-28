"""Artifact storage drivers (local filesystem with SHA-256 verification, optional S3/MinIO)."""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from shared.storage import scan_for_malware, validate_file_content


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_filename(filename: str) -> str:
    base = Path(filename).name.strip() or "artifact.bin"
    cleaned = _SAFE_NAME_RE.sub("_", base).lstrip(".")
    return cleaned or "artifact.bin"


@dataclass(frozen=True)
class StoredArtifact:
    """Metadata returned after persisting a binary forensic artifact."""

    filename: str
    sha256: str
    size_bytes: int
    storage_uri: str


class ArtifactStore(ABC):
    """Abstract artifact blob storage interface."""

    @abstractmethod
    def save_bytes(
        self,
        case_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredArtifact:
        """Validate and persist artifact bytes, returning URI and SHA-256."""

    @abstractmethod
    def read_bytes(self, storage_uri: str, expected_sha256: Optional[str] = None) -> bytes:
        """Load artifact bytes and optionally verify SHA-256 integrity."""


class LocalArtifactStore(ArtifactStore):
    """Local filesystem artifact store rooted under ~/.eob/artifacts."""

    def __init__(self, root_dir: Path):
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def save_bytes(
        self,
        case_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredArtifact:
        safe_name = _sanitize_filename(filename)
        validate_file_content(data, safe_name)
        scan_for_malware(data, safe_name)

        safe_case = _sanitize_filename(str(case_id))
        digest = hashlib.sha256(data).hexdigest()

        case_dir = (self.root_dir / safe_case).resolve()
        if not str(case_dir).startswith(str(self.root_dir)):
            raise ValueError(f"Invalid case directory path traversal attempt: {case_id}")
        case_dir.mkdir(parents=True, exist_ok=True)

        target = (case_dir / f"{digest[:16]}_{safe_name}").resolve()
        if not str(target).startswith(str(case_dir)):
            raise ValueError(f"Invalid artifact filename path traversal attempt: {filename}")

        if not target.exists():
            target.write_bytes(data)

        return StoredArtifact(
            filename=safe_name,
            sha256=digest,
            size_bytes=len(data),
            storage_uri=target.as_uri(),
        )

    def read_bytes(self, storage_uri: str, expected_sha256: Optional[str] = None) -> bytes:
        if storage_uri.startswith("file://"):
            from urllib.parse import unquote, urlparse
            from urllib.request import url2pathname

            parsed = urlparse(storage_uri)
            local_path = Path(url2pathname(unquote(parsed.path))).resolve()
        else:
            local_path = Path(storage_uri).resolve()

        if not str(local_path).startswith(str(self.root_dir)):
            raise ValueError("Refusing to read artifact outside configured artifacts root.")
        if not local_path.exists():
            raise FileNotFoundError(f"Artifact not found: {local_path}")

        data = local_path.read_bytes()
        if expected_sha256:
            actual = hashlib.sha256(data).hexdigest()
            if actual.lower() != expected_sha256.lower().removeprefix("0x"):
                raise ValueError(
                    f"Artifact SHA-256 mismatch for {local_path.name}: expected {expected_sha256}, got {actual}"
                )
        return data


class S3ArtifactStore(ArtifactStore):
    """Remote MinIO / S3 artifact adapter wrapping shared.storage."""

    def save_bytes(
        self,
        case_id: str,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredArtifact:
        from shared.storage import ensure_buckets, upload_file

        safe_name = _sanitize_filename(filename)
        digest = hashlib.sha256(data).hexdigest()
        ensure_buckets()
        bucket = "audio" if content_type.startswith("audio/") else "graphs"
        if content_type == "application/pdf":
            bucket = "pdfs"
        elif content_type.startswith("image/"):
            bucket = "spectrograms"

        key = f"cases/{_sanitize_filename(str(case_id))}/{digest[:16]}_{safe_name}"
        uri = upload_file(bucket, key, data, content_type=content_type)
        return StoredArtifact(
            filename=safe_name,
            sha256=digest,
            size_bytes=len(data),
            storage_uri=uri,
        )

    def read_bytes(self, storage_uri: str, expected_sha256: Optional[str] = None) -> bytes:
        raise NotImplementedError("Direct byte reads via S3 URI should use presigned URLs")

