"""Case package export and import utility for Eye of Abyss.

Enables full offline transfer and restoration of cases with strict ZIP
integrity, path traversal protection, and decompression bomb caps.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import posixpath
import zipfile
from datetime import UTC, datetime
from typing import Any

from shared.logging_config import setup_logger

logger = setup_logger("eob.transfer")

MAX_ZIP_ENTRIES = int(os.getenv("EOB_MAX_ZIP_ENTRIES", "200"))
MAX_ZIP_UNCOMPRESSED_BYTES = int(os.getenv("EOB_MAX_ZIP_BYTES", str(100 * 1024 * 1024)))
MAX_ZIP_COMPRESSED_BYTES = int(os.getenv("EOB_MAX_ZIP_COMPRESSED_BYTES", str(64 * 1024 * 1024)))


def _validate_archive_member_name(name: str) -> str:
    """Reject absolute paths, Windows drive prefixes, backslashes, or '..' traversal."""
    if not name or "\x00" in name:
        raise ValueError(f"Unsafe archive path: {name!r}")
    if "\\" in name or name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise ValueError(f"Unsafe archive path (non-relative): {name}")
    normalized = posixpath.normpath(name)
    if normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
        raise ValueError(f"Archive path traversal rejected: {name}")
    parts = [p for p in name.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"Archive path traversal rejected: {name}")
    return name


def export_case_package(
    case_dict: dict[str, Any],
    evidence_list: list[dict[str, Any]],
    artifacts_map: dict[str, bytes] | None = None,
) -> bytes:
    """Build a self-contained, verifiable ZIP archive of a case."""
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        manifest = {
            "version": "1.0.0",
            "exported_at": datetime.now(UTC).isoformat(),
            "case": case_dict,
            "evidence": evidence_list,
            "artifact_count": len(artifacts_map) if artifacts_map else 0,
        }
        manifest_bytes = json.dumps(manifest, indent=2, default=str).encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()

        zf.writestr("manifest.json", manifest_bytes)
        zf.writestr("checksum.sha256", f"{manifest_hash}  manifest.json\n")

        if artifacts_map:
            for filename, data in artifacts_map.items():
                clean_name = os.path.basename(filename)
                if not clean_name or clean_name in (".", ".."):
                    raise ValueError(f"Invalid artifact filename: {filename!r}")
                zf.writestr(f"artifacts/{clean_name}", data)
                art_hash = hashlib.sha256(data).hexdigest()
                zf.writestr(f"artifacts/{clean_name}.sha256", f"{art_hash}  {clean_name}\n")

    return buf.getvalue()


def _parse_checksum(raw_bytes: bytes) -> str:
    text = raw_bytes.decode("utf-8").strip()
    if not text:
        raise ValueError("Empty SHA-256 checksum file")
    digest = text.split()[0].lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Malformed SHA-256 checksum digest")
    return digest


def import_case_package(
    zip_bytes: bytes,
    *,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_uncompressed_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, bytes]]:
    """Unpack and strictly verify an exported case archive against size, path, and hash rules."""
    if len(zip_bytes) > MAX_ZIP_COMPRESSED_BYTES:
        raise ValueError(f"Case archive exceeds compressed limit ({len(zip_bytes)} > {MAX_ZIP_COMPRESSED_BYTES})")

    buf = io.BytesIO(zip_bytes)
    with zipfile.ZipFile(buf, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError(f"Case archive exceeds max entry count ({len(infos)} > {max_entries})")

        total_declared_size = 0
        names: set[str] = set()
        for info in infos:
            _validate_archive_member_name(info.filename)
            if info.file_size < 0:
                raise ValueError(f"Invalid negative entry size: {info.filename}")
            total_declared_size += info.file_size
            if total_declared_size > max_uncompressed_bytes:
                raise ValueError(
                    f"Case archive exceeds uncompressed size limit ({total_declared_size} > {max_uncompressed_bytes})"
                )
            names.add(info.filename)

        if "manifest.json" not in names:
            raise ValueError("Invalid case archive: manifest.json is missing.")
        if "checksum.sha256" not in names:
            raise ValueError("Invalid case archive: checksum.sha256 is required.")

        manifest_data = _read_bounded(zf, "manifest.json", max_uncompressed_bytes)
        expected_hash = _parse_checksum(_read_bounded(zf, "checksum.sha256", 1024))
        actual_hash = hashlib.sha256(manifest_data).hexdigest()
        if not hmac.compare_digest(actual_hash, expected_hash):
            raise ValueError(f"Integrity check failed: manifest SHA256 mismatch ({actual_hash} != {expected_hash})")

        manifest = json.loads(manifest_data.decode("utf-8"))
        case_dict = manifest.get("case", {})
        evidence_list = manifest.get("evidence", [])

        artifacts_map: dict[str, bytes] = {}
        actual_total = len(manifest_data)
        for info in infos:
            name = info.filename
            if info.is_dir() or not name.startswith("artifacts/") or name.endswith(".sha256"):
                continue
            art_name = posixpath.basename(name)
            if not art_name:
                continue
            sha_member = f"{name}.sha256"
            if sha_member not in names:
                raise ValueError(f"Integrity check failed: missing checksum file for {name}")
            remaining = max_uncompressed_bytes - actual_total
            art_data = _read_bounded(zf, name, remaining)
            actual_total += len(art_data)
            expected_art_hash = _parse_checksum(_read_bounded(zf, sha_member, 1024))
            actual_art_hash = hashlib.sha256(art_data).hexdigest()
            if not hmac.compare_digest(actual_art_hash, expected_art_hash):
                raise ValueError(
                    f"Integrity check failed for {name}: {actual_art_hash} != {expected_art_hash}"
                )
            artifacts_map[art_name] = art_data

        return case_dict, evidence_list, artifacts_map


def _read_bounded(zf: zipfile.ZipFile, member: str, max_bytes: int) -> bytes:
    """Read a single ZIP entry while guarding against lying zip header file_size."""
    chunks: list[bytes] = []
    total = 0
    with zf.open(member, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Case archive decompression limit exceeded while reading {member}")
            chunks.append(chunk)
    return b"".join(chunks)
