CREATE TABLE link_drafts (
    token TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX link_drafts_owner_chat_idx ON link_drafts(owner_id, chat_id, updated_at DESC);
CREATE INDEX link_drafts_expiry_idx ON link_drafts(expires_at);
