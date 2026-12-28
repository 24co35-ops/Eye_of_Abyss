"""Typed domain errors mapped to deterministic CLI exit codes."""

from __future__ import annotations

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_PROVIDER_UNAVAILABLE = 4
EXIT_INTEGRITY = 5


class EOBError(Exception):
    exit_code: int = EXIT_INTERNAL


class UsageError(EOBError):
    exit_code = EXIT_USAGE


class NotFoundError(EOBError):
    exit_code = EXIT_NOT_FOUND


class ProviderUnavailableError(EOBError):
    exit_code = EXIT_PROVIDER_UNAVAILABLE


class IntegrityError(EOBError):
    exit_code = EXIT_INTEGRITY

