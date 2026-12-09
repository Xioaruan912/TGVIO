from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
from pathlib import Path
import re
import ssl
import time
import urllib.parse
import xml.etree.ElementTree as ET
import uuid

from tgvio.domain.archive import (
    ArchiveCapabilities,
    ArchiveDeleteReceipt,
    ArchiveEvidenceError,
    ArchiveRemoteStat,
    ArchiveStoreReceipt,
)


class WebDavArchiveError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        formatted = f"{message} (HTTP {status})" if status is not None else message
        super().__init__(formatted)
        self.status = status


class WebDavArchiveSafetyError(WebDavArchiveError):
    """The exact remote target no longer matches its durable receipt."""


class WebDavArchiveEvidenceError(WebDavArchiveError, ArchiveEvidenceError):
    """An ambiguous DAV result must not release the canonical local copy."""
