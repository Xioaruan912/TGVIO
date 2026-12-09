"""Scope persistence for visual Telegram selection cards."""

from __future__ import annotations


class SQLiteLinkDraftRepositoryMixin:
    async def put_link_draft(
        self, token: str, chat_id: int, owner_id: int, payload: str, expires_at: int, *, now: int,
    ) -> None:
        if expires_at <= now:
            raise ValueError("link draft expired")
        async with self._write_transaction() as conn:
            await conn.execute("DELETE FROM link_drafts WHERE expires_at <= ?", (now,))
            await conn.execute(
                """
                INSERT INTO link_drafts(token, chat_id, owner_id, payload, expires_at, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(token) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at
                WHERE link_drafts.chat_id=excluded.chat_id AND link_drafts.owner_id=excluded.owner_id
                """,
                (token, chat_id, owner_id, payload, expires_at, now),
            )
            await conn.execute(
                """
                DELETE FROM link_drafts WHERE chat_id = ? AND owner_id = ? AND token IN (
                    SELECT token FROM link_drafts WHERE chat_id = ? AND owner_id = ? AND token <> ?
                    ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET 19
                )
                """,
                (chat_id, owner_id, chat_id, owner_id, token),
            )

    async def get_link_draft(self, token: str, chat_id: int, owner_id: int, *, now: int) -> str | None:
        conn = self._require()
        async with conn.execute(
            "SELECT payload FROM link_drafts WHERE token=? AND chat_id=? AND owner_id=? AND expires_at>?",
            (token, chat_id, owner_id, now),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["payload"]) if row is not None else None

    async def latest_link_draft(self, chat_id: int, owner_id: int, *, now: int) -> tuple[str, str] | None:
        conn = self._require()
        async with conn.execute(
            "SELECT token,payload FROM link_drafts WHERE chat_id=? AND owner_id=? AND expires_at>? "
            "ORDER BY updated_at DESC,rowid DESC LIMIT 1",
            (chat_id, owner_id, now),
        ) as cursor:
            row = await cursor.fetchone()
        return (str(row["token"]), str(row["payload"])) if row is not None else None

    async def delete_link_draft(self, token: str, chat_id: int, owner_id: int) -> None:
        async with self._write_transaction() as conn:
            await conn.execute(
                "DELETE FROM link_drafts WHERE token=? AND chat_id=? AND owner_id=?",
                (token, chat_id, owner_id),
            )
