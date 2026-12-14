-- enaid schema -- one file for SQLite and Turso (libsql).
--
-- Applied automatically:
--   * offline mode  -> Database.initialize() executes it against enaid.db
--   * direct turso  -> executed over /v2/pipeline when the tables are missing
--   * relay worker  -> executes the same statements once per isolate
--
-- Passcodes are never stored: only PBKDF2-HMAC-SHA256
-- ("pbkdf2_sha256$<iterations>$<salt>$<digest>"). Legacy "sha256$..." rows
-- still verify and are upgraded on the next correct login.
-- is_owner marks the official account. A handle matching
-- ENAID_OWNER_HANDLE no longer grants it: the role comes from an existing
-- is_owner row, a verified ENAID_OWNER_GITHUB_ID match, or the
-- ENAID_OWNER_BOOTSTRAP secret. It is never accepted from a client request.
-- is_mod marks a community moderator the [owner] appointed; the backend sets
-- it only through the owner-only set_mod action.

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    passcode_hash TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    ascii_avatar TEXT NOT NULL DEFAULT '',
    accent_color TEXT NOT NULL DEFAULT '#7bd88f',
    status TEXT NOT NULL DEFAULT 'offline',
    is_owner INTEGER NOT NULL DEFAULT 0,
    is_mod INTEGER DEFAULT 0,
    -- the verified github account id, once an operator signs in with github
    github_id INTEGER,
    -- the verified github login, kept so the profile can show who is linked
    github_login TEXT NOT NULL DEFAULT '',
    -- 1 closes passcode login: only the linked github account may sign in
    github_only INTEGER DEFAULT 0,
    -- optional RFC 6238 two-factor for passcode accounts: the base32 secret,
    -- whether setup was confirmed, the SHA-256 of five single-use backup
    -- codes (comma separated), and the last counter step a code was accepted
    -- for -- a code from that step or earlier can never sign in again
    totp_secret TEXT DEFAULT '',
    totp_enabled INTEGER DEFAULT 0,
    totp_backup_hashes TEXT DEFAULT '',
    totp_last_step INTEGER DEFAULT 0,
    -- comma-separated lowercase badges an [owner] has granted ("vip,bug-hunter");
    -- earned badges are derived from activity and never stored here
    extra_badges TEXT NOT NULL DEFAULT '',
    -- bumped on logout, ban and [mod] demotion: a session token carries the
    -- version it was minted with, and an older one no longer authenticates
    token_version INTEGER NOT NULL DEFAULT 0,
    -- live presence: the unix second of the last heartbeat, and the temporary
    -- state the operator was in ("", "posting", "in sandbox"). Presence is
    -- derived from the age of last_seen_at, never stored as an online flag.
    last_seen_at INTEGER NOT NULL DEFAULT 0,
    activity TEXT NOT NULL DEFAULT '',
    -- a timed mute set by the [owner] or a [mod]: the unix second it expires
    -- at (0 = not suspended) and the one-line reason the muted operator sees.
    -- Suspensions never touch banned_usernames and never reach the wall.
    suspended_until INTEGER DEFAULT 0,
    suspend_reason TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M', 'now'))
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    caption TEXT NOT NULL,
    code_snippet TEXT NOT NULL,
    language TEXT NOT NULL,
    created_at TEXT NOT NULL,
    yanks INTEGER NOT NULL DEFAULT 0,
    -- 1 for the one post an [owner] pinned to the top of the feed
    is_pinned INTEGER DEFAULT 0
);

-- One row per (operator, post): the first yank bumps posts.yanks, every
-- later press still copies the snippet but never counts twice.
CREATE TABLE IF NOT EXISTS post_yanks (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, post_id)
);

-- Private post bookmarks: one row per (operator, post). The list is scoped to
-- the caller's own user_id on every read, so it is never visible to anyone
-- else, and `*` toggles a row on and off.
CREATE TABLE IF NOT EXISTS post_bookmarks (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, post_id)
);

-- Handles a moderator banned for good. The row outlives the account: banned
-- operators may never register the same handle again, by passcode or github.
-- banned_by records who issued it ('owner' or 'mod'), so a [mod] can only lift
-- bans a [mod] issued; the safe default for legacy rows is 'owner'. `reason`
-- is the one line the Wall of Shame (`w`) shows beside the handle.
-- on_wall_of_shame is opt-in per ban: 0 locks the handle quietly, 1 publishes
-- it on the wall.
CREATE TABLE IF NOT EXISTS banned_usernames (
    username TEXT PRIMARY KEY,
    banned_at TEXT DEFAULT CURRENT_TIMESTAMP,
    banned_by TEXT NOT NULL DEFAULT 'owner',
    reason TEXT DEFAULT '',
    on_wall_of_shame INTEGER DEFAULT 0,
    -- The credential the banned operator proves ownership with when it
    -- appeals: the passcode hash it was banned under, and/or the github id it
    -- was linked to. Either may be empty; a legacy row with neither can only
    -- be settled by a moderator directly.
    passcode_hash TEXT DEFAULT '',
    github_id INTEGER
);

-- One unban appeal per locked handle. The handle is submitted without signing
-- in, but only its real owner may do it: the passcode (or linked github
-- account) recorded on banned_usernames has to match first. A moderator reads
-- the message in `x:mod` and approves (unban) or dismisses it.
CREATE TABLE IF NOT EXISTS ban_appeals (
    username TEXT PRIMARY KEY,
    message TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Comments on a post. A reply belongs to one post and one author, and can
-- be removed by that author, a [mod] or an [owner].
CREATE TABLE IF NOT EXISTS post_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- One row per private message. `is_read` flips when the recipient opens the
-- inbox; the unread count is derived from it, never stored on the user row.
CREATE TABLE IF NOT EXISTS direct_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- The public [ CHAT ] room: a rolling window, not a history. username and
-- role are copied onto every row so rendering never joins users, and each
-- send deletes everything past the newest 100 rows, which is what keeps the
-- table off a read bill.
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    role TEXT DEFAULT 'user',
    body TEXT NOT NULL,
    is_action INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Append-only moderator trail: who did what, to whom, and why. It outlives
-- the account and the message a row points at.
CREATE TABLE IF NOT EXISTS mod_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER,
    actor_username TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M', 'now'))
);

CREATE TABLE IF NOT EXISTS friendships (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    friend_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
    PRIMARY KEY (user_id, friend_id),
    CHECK (user_id != friend_id)
);

-- One row per alert an operator should see: a reply, a yank, an @mention or
-- a friend request. Self-actions are never recorded, and every insert prunes
-- the recipient down to the newest ALERT_LIMIT (50) rows.
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('reply', 'yank', 'mention', 'friend')),
    post_id INTEGER,
    snippet TEXT NOT NULL DEFAULT '',
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_github ON users (github_id)
    WHERE github_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_posts_created ON posts (created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_post_yanks_post ON post_yanks (post_id);
CREATE INDEX IF NOT EXISTS idx_friendships_friend ON friendships (friend_id, status);
CREATE INDEX IF NOT EXISTS idx_post_replies_post ON post_replies (post_id, id);
CREATE INDEX IF NOT EXISTS idx_direct_messages_recipient
    ON direct_messages (recipient_id, is_read);
CREATE INDEX IF NOT EXISTS idx_chat_messages_id ON chat_messages (id);
CREATE INDEX IF NOT EXISTS idx_direct_messages_sender
    ON direct_messages (sender_id, id);
CREATE INDEX IF NOT EXISTS idx_notifications_user
    ON notifications (user_id, id DESC);
