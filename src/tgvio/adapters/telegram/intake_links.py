"""Bridge visual link selections to the durable intake/collection path."""

from __future__ import annotations

import logging

from tgvio.adapters.telegram.intake_manual import _ManualCollection
from tgvio.application.intake import IncomingMedia
from tgvio.application.link_drafts import LinkDraftStore, LinkSubmitResult
from tgvio.observability import log_event


class IntakeLinkMixin:
    def _bind_link_ui(self, ui) -> None:
        if hasattr(ui, "bind_link_submit_handler"):
            ui.bind_link_submit_handler(self.submit_inspected_media)
        if hasattr(ui, "bind_link_draft_store") and hasattr(self._repository, "put_link_draft"):
            ui.bind_link_draft_store(LinkDraftStore(self._repository))

    async def submit_inspected_media(
        self, chat_id: int, sender_id: int, media: list[IncomingMedia], mode: str,
    ) -> LinkSubmitResult:
        if not self._authorized(sender_id) or mode not in {"col", "arc", "pub"}:
            return LinkSubmitResult(0, 0, interrupted=True)
        if mode == "arc" and not self._settings.archive_enabled:
            return LinkSubmitResult(0, 0, interrupted=True)
        queued = 0
        already_received = 0
        job_numbers: list[int] = []
        try:
            if mode == "col":
                key = (int(chat_id), int(sender_id))
                col = self._manual_collections.get(key)
                if col is None:
                    col = _ManualCollection(chat_id=key[0], sender_id=key[1])
                    self._manual_collections[key] = col
                added = await self._collect_manual(col, media, durable=True)
                return LinkSubmitResult(added, len(media) - added)
            if not hasattr(self._intake.repository, "create_with_intake_events") or any(
                item.source_chat_id is None or item.source_message_id is None for item in media
            ):
                return LinkSubmitResult(0, 0, interrupted=True)
            policy_extra = {"archive_only": True} if mode == "arc" else None
            max_items = max(1, int(getattr(self._settings, "batch_max_items", 100)))
            for start in range(0, len(media), max_items):
                section = media[start : start + max_items]
                accepted, duplicate = await self._accept_and_schedule(
                    chat_id, sender_id, section, policy_extra=policy_extra, announce=False, receipt_numbers=job_numbers,
                )
                if accepted + duplicate != len(section):
                    raise RuntimeError("visual batch intake was not fully accounted for")
                queued += accepted
                already_received += duplicate
        except Exception as exc:
            log_event(self._log, logging.WARNING, "intake.link.submit_interrupted", exception_type=type(exc).__name__)
            return LinkSubmitResult(queued, already_received, interrupted=True, job_numbers=tuple(job_numbers))
        return LinkSubmitResult(queued, already_received, job_numbers=tuple(job_numbers))
