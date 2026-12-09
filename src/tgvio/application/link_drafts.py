"""Persisted visual-link draft use case; queue outcomes come from the intake service."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Protocol

DRAFT_TTL_SECONDS = 3600


class LinkDraftRepository(Protocol):
    async def put_link_draft(
        self, token: str, chat_id: int, owner_id: int, payload: str, expires_at: int, *, now: int,
    ) -> None: ...

    async def get_link_draft(
        self, token: str, chat_id: int, owner_id: int, *, now: int,
    ) -> str | None: ...

    async def latest_link_draft(self, chat_id: int, owner_id: int, *, now: int) -> tuple[str, str] | None: ...

    async def delete_link_draft(self, token: str, chat_id: int, owner_id: int) -> None: ...


class LinkDraftStore:
    def __init__(self, repository: LinkDraftRepository) -> None:
        self._repository = repository

    async def save(self, token: str, chat_id: int, owner_id: int, payload: str, expires_at: int) -> None:
        await self._repository.put_link_draft(token, chat_id, owner_id, payload, expires_at, now=int(time.time()))

    async def load(self, token: str, chat_id: int, owner_id: int) -> str | None:
        return await self._repository.get_link_draft(token, chat_id, owner_id, now=int(time.time()))

    async def latest(self, chat_id: int, owner_id: int) -> tuple[str, str] | None:
        return await self._repository.latest_link_draft(chat_id, owner_id, now=int(time.time()))

    async def delete(self, token: str, chat_id: int, owner_id: int) -> None:
        await self._repository.delete_link_draft(token, chat_id, owner_id)


@dataclass(frozen=True, slots=True)
class LinkSubmitResult:
    queued: int
    already_received: int
    interrupted: bool = False
    job_numbers: tuple[int, ...] = ()

    @property
    def processed(self) -> int:
        return self.queued + self.already_received
