"""Structured error and exit codes for agent-hub."""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_VALIDATION = 2
# Exit code 3 is reserved by the site-capabilities contract ("not provided").
EXIT_NOT_FOUND = 10
EXIT_CONFLICT = 11
EXIT_FENCING = 12
EXIT_GPU_LEASE = 13
EXIT_KNOWLEDGE = 14
EXIT_SECURITY = 15
EXIT_BUSY = 16
EXIT_STORAGE = 17


class HubError(Exception):
    """Domain error with stable machine code and process exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_INTERNAL,
        data: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.data = data or {}
        self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "error": self.message,
            "retryable": self.retryable,
            "data": self.data,
        }


def validation_error(message: str, **data: Any) -> HubError:
    return HubError("E_VALIDATION", message, exit_code=EXIT_VALIDATION, data=data)


def not_found_error(message: str, **data: Any) -> HubError:
    return HubError("E_NOT_FOUND", message, exit_code=EXIT_NOT_FOUND, data=data)


def conflict_error(code: str, message: str, **data: Any) -> HubError:
    return HubError(code, message, exit_code=EXIT_CONFLICT, data=data, retryable=True)


def fencing_error(code: str, message: str, **data: Any) -> HubError:
    return HubError(code, message, exit_code=EXIT_FENCING, data=data)


def gpu_lease_error(message: str, **data: Any) -> HubError:
    return HubError("E_USE_GPU_LEASE", message, exit_code=EXIT_GPU_LEASE, data=data)


def knowledge_error(code: str, message: str, **data: Any) -> HubError:
    return HubError(code, message, exit_code=EXIT_KNOWLEDGE, data=data)


def security_error(code: str, message: str, **data: Any) -> HubError:
    return HubError(code, message, exit_code=EXIT_SECURITY, data=data)


def busy_error(message: str, **data: Any) -> HubError:
    return HubError("E_DB_BUSY", message, exit_code=EXIT_BUSY, data=data, retryable=True)


def storage_error(code: str, message: str, **data: Any) -> HubError:
    return HubError(code, message, exit_code=EXIT_STORAGE, data=data)
