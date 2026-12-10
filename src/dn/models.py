from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class LinkItem:
    raw: str
    share_url: str
    code: str | None = None
    filename: str | None = None
    direct_url: str | None = None
    size: int | None = None
    status: str = "pending"
    attempts: int = 0
    error: str | None = None
    path: Path | None = None


@dataclass
class ResolvedFile:
    share_url: str
    direct_url: str
    filename: str
    size: int | None = None
    code: str | None = None
    metadata: dict = field(default_factory=dict)


class DnError(Exception):
    """Base error for the downloader."""


class ResolveError(DnError):
    def __init__(self, message: str, *, retryable: bool = True, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code


class DeadLink(ResolveError):
    def __init__(self, message: str = "file not found or removed"):
        super().__init__(message, retryable=False, code="dead")


class DownloadError(DnError):
    def __init__(self, message: str, *, retryable: bool = True, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class ExpiredLink(DownloadError):
    def __init__(self, message: str = "direct link expired"):
        super().__init__(message, retryable=True, status=403)


class BadPayload(DownloadError):
    def __init__(self, message: str = "server returned an HTML/error payload"):
        super().__init__(message, retryable=True)


class RateLimited(DownloadError):
    def __init__(self, message: str = "rate limited", status: int = 429):
        super().__init__(message, retryable=True, status=status)
