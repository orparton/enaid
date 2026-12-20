/**
 * enaid relay -- a single-file, zero-dependency Cloudflare Worker in front of
 * Turso (libsql).
 *
 * The published client never holds a Turso credential. It posts small JSON
 * actions here; this worker validates them, authenticates the caller, and
 * forwards parameterised statements to Turso's /v2/pipeline HTTP API.
 *
 * Secrets (set with `wrangler secret put`, never committed):
 *   TURSO_DB_URL          libsql://<db>-<org>.turso.io
 *   TURSO_AUTH_TOKEN      database token with read+write on that database
 *   ENAID_SESSION_SECRET  random string used to sign session tokens
 *
 * Optional plain vars (wrangler.toml or `wrangler secret put`):
 *   ENAID_OWNER_HANDLE     reserved official handle, default "orparton"
 *   ENAID_OWNER_GITHUB_ID  numeric github id allowed to hold [owner]
 *   ENAID_OWNER_BOOTSTRAP  secret for the one-time bootstrap_owner action
 *
 * The [owner] role is never granted just because a handle matches
 * ENAID_OWNER_HANDLE: a row keeps is_owner only if it already had it, if its
 * verified github id matches ENAID_OWNER_GITHUB_ID, or if it presents the
 * ENAID_OWNER_BOOTSTRAP secret.
 *
 * Anti-squatting: handles that read as staff or as the service itself (admin,
 * mod, owner, root, enaid, bot, ...) can never be registered, by passcode or
 * by github, unless the github id is ENAID_OWNER_GITHUB_ID. One client IP may
 * create at most three accounts a day, so [early] slots cannot be farmed.
 *
 * Actions:
 *   login_or_register {username, passcode, totp_code?}
 *                                                   -> {token, user}, or
 *                                                      {requires_2fa: true}
 *   github_login      {access_token, totp_code?}    -> {token, user}, or
 *                                                      {requires_2fa: true}
 *   link_github       {token, passcode, access_token, totp_code?}
 *                                                   -> {user}, adds [gh]
 *   get_state         [token]                       -> {users, posts, friendships}
 *                                                    plus alerts + unread counts
 *                                                    and this caller's heartbeat
 *   profile_stats     {user_id}                     -> {posts, followers, following}
 *   mark_alerts_read  {token}                       -> {marked}, own alerts only
 *   create_post       {token, caption, code_snippet, language}
 *   update_profile    {token, bio?, ascii_avatar?, accent_color?, status?}
 *   delete_account    {token}                       only the signed-in, non-[owner] row
 *   toggle_friend     {token, target_id}
 *   yank_post         {token, post_id}              -> {yanks}, once per user
 *   delete_post       {token, post_id}              author, [mod] or [owner]
 *   pin_post          {token, post_id}              [mod] or [owner]
 *   get_chat          [token], {since_id?}          -> {messages, online, last_id}
 *   send_chat         {token, body}                 "/me waves" makes an emote
 *   delete_chat_message {token, message_id, reason?}
 *                                                   [mod] or [owner], audited
 *   ban_user          {token, user_id, reason?, on_wall_of_shame?}
 *                                                   [mod] or [owner], never the owner
 *   unban_username    {token, username}             [mod] or [owner]
 *   submit_appeal     {username, message, passcode?|access_token?}
 *                                                   no token; one per locked handle,
 *                                                   only from its real owner
 *   resolve_appeal    {token, username, approve?}   [mod] or [owner]
 *   suspend_user      {token, username, duration_minutes, reason?}
 *   unsuspend_user    {token, username}             [mod] or [owner]
 *   grant_badge       {token, user_id, badge}       [owner] only, custom badges
 *   set_mod           {token, user_id, is_mod}      [owner] only, appoints a [mod]
 *   logout            {token}                       revokes every live session token
 *   bootstrap_owner   {token, bootstrap}            grants [owner] via the env secret
 *   begin_totp_setup  {token}                       -> {secret, otpauth_uri}
 *   confirm_totp_setup {token, code}                -> {backup_codes}, 2fa on
 *   disable_totp      {token, code}                 2fa off, one current code
 *
 * Optional 2FA: with totp_enabled set, login_or_register, github_login and
 * link_github verify the first factor and then answer {requires_2fa: true};
 * the same call with {totp_code} (or a backup code) completes it. Codes are
 * RFC 6238 HMAC-SHA1, 30s, 6 digits. Enabling 2fa bumps token_version, so a
 * session token minted before the second factor existed stops working.
 *
 * Every write is scoped to the caller's own row: the token is the identity, so
 * a request can never edit someone else's profile, or post as someone else.
 * The exceptions are the [owner] moderation actions: delete_post on anyone's
 * post, and ban_user, which removes one account and everything it wrote.
 *
 * Tokens are signed with HMAC-SHA256 and carry an expiry, every field is
 * bounds-checked before a statement is built, and every response is written by
 * this file -- internal errors never reach the caller.
 */

const ACTIONS = new Set([
  "login_or_register",
  "github_login",
  "link_github",
  "get_state",
  "profile_stats",
  "create_post",
  "update_profile",
  "delete_account",
  "toggle_friend",
  "yank_post",
  "toggle_bookmark",
  "pin_post",
  "delete_post",
  "ban_user",
  "unban_username",
  "submit_appeal",
  "resolve_appeal",
  "suspend_user",
  "unsuspend_user",
  "grant_badge",
  "set_mod",
  "create_reply",
  "delete_reply",
  "get_chat",
  "send_chat",
  "delete_chat_message",
  "send_dm",
  "mark_dms_read",
  "mark_alerts_read",
  "logout",
  "bootstrap_owner",
  "begin_totp_setup",
  "confirm_totp_setup",
  "disable_totp",
]);

const HANDLE_RE = /^[a-z0-9_-]{3,16}$/;
const HANDLE_RULE = "handle must be 3-16 chars: a-z, 0-9, _ or -";
const ACCENT_RE = /^#[0-9a-fA-F]{6}$/;
const LANGUAGE_RE = /^[a-z0-9_+-]{1,20}$/;

// Hard ceilings, all enforced before a statement is built, so an oversized or
// malformed field can never reach Turso.
const MAX_BODY_BYTES = 64 * 1024;
const MAX_USERNAME = 16;
const MIN_PASSCODE = 6;
const MAX_PASSCODE = 128;
const MAX_CAPTION = 200;

// A program or art post can carry a whole file; a random note stays short.
// Both ceilings keep one paste from bloating `get_state` or a Turso row.
const MAX_PROGRAM_CODE = 16000;
const MAX_RANDOM_CODE = 2000;
const MAX_BIO = 240;
const MAX_STATUS = 80;
const MAX_AVATAR = 25000;

// Optional RFC 6238 two-factor: 30-second steps, six digits, one step of
// drift either way, a 20-byte (32-character base32) secret and five
// single-use 8-character backup codes.
const TOTP_STEP_SECONDS = 30;
const TOTP_DIGITS = 6;
const TOTP_DRIFT_STEPS = 1;
const TOTP_SECRET_BYTES = 20;
const TOTP_BACKUP_CODES = 5;
const TOTP_BACKUP_CODE_LENGTH = 8;
// no 0/1/i/l/o: a backup code is typed by hand off a screen
const TOTP_BACKUP_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz";
const TOTP_INVALID_ERROR = "invalid 2fa code";
// get_state is pulled on every client sync tick, so its caps stay shallow:
// 60 posts, 100 users, 100 replies and 100 DMs is far more than one screen
// shows and keeps Turso row reads per refresh predictable.
const POSTS_LIMIT = 60;
const USERS_LIMIT = 100;
const FRIENDS_LIMIT = 400;
const MAX_REPLY = 500;
const MAX_DM = 1000;
const REPLIES_LIMIT = 100;
const DM_LIMIT = 100;
// [ CHAT ] is one rolling window, not a history: CHAT_KEEP rows survive and
// every send deletes the rest, so the table can never grow into a read bill.
// A cold poll reads the newest CHAT_DEFAULT rows, an incremental poll reads
// only the ids after the client's stamp, and presence is two minutes wide.
const MAX_CHAT = 280;
const CHAT_KEEP = 100;
const CHAT_DEFAULT = 50;
const CHAT_ONLINE_SECONDS = 120;
// A person cannot type faster than this; a bot would, which is the point.
const CHAT_COOLDOWN_MS = 1500;
const CHAT_RATE = { max: 20, window: 60 };
// the screen polls every 2.5s while it is open, so twenty-four reads a minute
// is normal traffic; the ceiling only stops a flood
const CHAT_READ_LIMIT = { max: 90, window: 60 };
// a [mod] only removes a line now and then, so a tight cap costs nothing real
const CHAT_MOD_LIMIT = { max: 20, window: 60 };
const CHAT_ACTION = "/me ";
// A client refreshes last_seen_at at most once per window, so a five-second
// poll still costs one write every half minute per operator.
const HEARTBEAT_SECONDS = 30;
// Newest alerts kept per operator, and the slice get_state sends back.
const ALERT_LIMIT = 50;
const ALERTS_LIMIT = 20;
const MAX_SNIPPET = 80;
const ALERT_KINDS = new Set(["reply", "yank", "mention", "friend"]);
// `@handle` as an operator writes it: never mid-word, never inside an email.
const MENTION_RE = /(?<![\w@-])@([a-z0-9_-]{3,16})/gi;
// 30,000 rounds keeps PBKDF2 well inside the Workers free-tier CPU budget;
// workerd still accepts up to 100,000, so existing stronger hashes verify.
const PBKDF2_ITERATIONS = 30000;
const PBKDF2_PREFIX = "pbkdf2_sha256";
// workerd refuses to derive above 100,000, so a stored hash that asks for
// more is treated as invalid rather than throwing a 500 at login time
const PBKDF2_MAX_ITERATIONS = 100000;

// Passcodes rejected only when a new account or a passcode-less seeded handle
// first sets one. Existing accounts keep logging in with whatever they chose.
const COMMON_PASSCODES = new Set([
  "123456",
  "1234567",
  "12345678",
  "123456789",
  "1234567890",
  "111111",
  "11111111",
  "000000",
  "password",
  "password1",
  "passw0rd",
  "qwerty",
  "qwerty123",
  "abc123",
  "letmein",
  "welcome",
  "admin",
  "iloveyou",
  "monkey",
  "dragon",
]);
const WEAK_PASSCODE_ERROR =
  "Choose a stronger passcode (cannot match username or common passwords).";

// ------------------------------------------------------------------- badges
// Mirrors db.py. Badges are derived from live counters, never stored flags;
// only custom badges an [owner] awards live in users.extra_badges.
const BADGE_ORDER = [
  "owner",
  "mod",
  "gh",
  "early",
  "coder",
  "artist",
  "yanker",
  "social",
  "yanked",
  "polymath",
  "architect",
  "animator",
  "curator",
  "legend",
];
const BADGE_PRIORITY = [
  "owner",
  "mod",
  "legend",
  "gh",
  "architect",
  "animator",
  "polymath",
  "curator",
  "yanked",
  "yanker",
  "coder",
  "artist",
  "social",
  "early",
];
const EARLY_USER_MAX = 25;
const CODER_POSTS = 3;
const ARTIST_POSTS = 2;
const YANKER_YANKS = 10;
const SOCIAL_FRIENDS = 3;
const YANKED_YANKS = 5;
const ARCHITECT_POSTS = 15;
const ANIMATOR_POSTS = 5;
const CURATOR_YANKS = 30;
const LEGEND_YANKS = 1000;
const MAX_CUSTOM_BADGES = 8;
const CUSTOM_BADGE_RE = /^[a-z0-9][a-z0-9_-]{0,23}$/;
const RESERVED_BADGES = new Set(BADGE_ORDER);

const BADGE_LANGUAGE_SQL = `
  SELECT user_id,
         SUM(CASE WHEN language IN ('ascii', 'ascii-art') THEN 1 ELSE 0 END) AS ascii,
         SUM(CASE WHEN language IN ('ascii', 'ascii-art')
                   AND (code_snippet LIKE '%---FRAME---%'
                        OR code_snippet LIKE '%window.frames%')
                  THEN 1 ELSE 0 END) AS animated,
         SUM(CASE WHEN language = 'random' THEN 1 ELSE 0 END) AS random,
         SUM(CASE WHEN language NOT IN ('ascii', 'ascii-art', 'random')
                  THEN 1 ELSE 0 END) AS program
    FROM posts
   GROUP BY user_id`;
// Yanks on your own post are refused by yankPost, and these counts also ignore
// any such row written before that guard, so [yanker]/[yanked]/[legend] only
// ever measure other operators' presses.
const BADGE_YANKS_GIVEN_SQL = `
  SELECT y.user_id AS user_id, COUNT(*) AS total
    FROM post_yanks y JOIN posts p ON p.id = y.post_id
   WHERE y.user_id <> p.user_id
   GROUP BY y.user_id`;
const BADGE_YANKS_RECEIVED_SQL = `
  SELECT p.user_id AS user_id, COUNT(*) AS total
    FROM post_yanks y JOIN posts p ON p.id = y.post_id
   WHERE y.user_id <> p.user_id
   GROUP BY p.user_id`;
const BADGE_FRIENDS_SQL = `
  SELECT user_id, COUNT(*) AS total
    FROM friendships
   WHERE status = 'accepted'
   GROUP BY user_id`;

// A session token names its user, expires after a week, and is signed: a
// token that leaks stops being useful instead of working forever.
const TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60;

// Per-isolate rate limits. Cloudflare runs many isolates, so this throttles a
// single attacker rather than pretending to be a global quota.
const LOGIN_LIMIT = { max: 5, window: 60 };
const APPEAL_LIMIT = { max: 3, window: 300 };
const GITHUB_LOGIN_LIMIT = { max: 10, window: 60 };
const POST_LIMIT = { max: 10, window: 600 };
const YANK_LIMIT = { max: 60, window: 60 };
const BOOKMARK_LIMIT = { max: 120, window: 60 };
const REPLY_RATE = { max: 30, window: 300 };
const DM_RATE = { max: 30, window: 300 };
// mark_dms_read and toggle_friend only change rows when there is something to
// change, but a client can still call them in a loop; keep both cheap
const MARK_READ_LIMIT = { max: 30, window: 60 };
const FRIEND_LIMIT = { max: 60, window: 60 };
const BOOTSTRAP_LIMIT = { max: 5, window: 300 };
// six profile edits per ten minutes: a save is rare, and every real one makes
// every other client re-read the feed
const PROFILE_RATE = { max: 6, window: 600 };
// a wrong code is an online guess at six digits: ten tries a minute is plenty
const TWO_FACTOR_LIMIT = { max: 10, window: 60 };
// a client only needs one read every 10s; 20 a minute still leaves room for
// retries while stopping a refresh flood from draining the daily quota
const STATE_LIMIT = { max: 20, window: 60 };
const MAX_RATE_BUCKETS = 4096;

// A mirror (a proxy deployment) may forward the address it saw, but only when
// it signs that address with MIRROR_HMAC_SECRET. Without a valid signature the
// relay buckets the request under the address Cloudflare reports, so a caller
// can never choose the bucket its traffic is counted in.
const MIRROR_HMAC_WINDOW_SECONDS = 60;

// A wrong passcode is counted per handle, not only per address: spreading
// guesses over many addresses still runs into this. Five straight misses start
// a cooldown that doubles up to fifteen minutes, so a victim's own handle is
// never locked for longer than that.
const LOGIN_FAILURE_LIMIT = 5;
const LOGIN_LOCK_BASE_SECONDS = 30;
const LOGIN_LOCK_MAX_SECONDS = 15 * 60;
const LOGIN_COOLDOWN_ERROR =
  "too many failed sign-ins for that handle; try again shortly";
// Changing how an account can be opened costs proof that the caller is its
// operator, not merely the holder of a session token.
const STEP_UP_ERROR =
  "confirm with your current passcode to change sign-in security";
// The public feed carries whole portraits; one oversized row must not be able
// to turn a hundred-user snapshot into megabytes of egress.
const MAX_PUBLIC_AVATAR = 6000;

// The official handle is reserved: it is never auto-promoted from a handle
// match, and a fresh passcode registration of it is refused. [owner] comes
// only from an existing is_owner row, a verified match for
// ENAID_OWNER_GITHUB_ID, or the ENAID_OWNER_BOOTSTRAP secret.
const DEFAULT_OWNER_HANDLE = "orparton";

// Handles that read as staff or as the service itself are reserved, so a new
// account can never pass itself off as moderation or as enaid. Only
// registration is refused: an existing row with one of these names still
// signs in, and the configured owner handle is checked separately.
const RESERVED_HANDLES = new Set([
  "admin",
  "administrator",
  "mod",
  "moderator",
  "owner",
  "staff",
  "system",
  "root",
  "support",
  "enaid",
  "official",
  "bot",
  "null",
  "undefined",
]);
const RESERVED_USERNAME_ERROR = "That username is reserved.";

// Three new accounts per client IP per day: enough for a household, too few
// to farm the first [early] slots. Kept in memory like every other relay
// limit, so each isolate throttles the traffic it sees.
const REGISTRATIONS_PER_IP = 3;
const REGISTRATION_WINDOW = 24 * 60 * 60;
const REGISTRATION_LIMIT_ERROR =
  "Too many accounts created from this network. Try again tomorrow.";

// GitHub login: the client runs the OAuth device flow with this public app id,
// then hands the resulting token here. Only the public client id is needed --
// there is no client secret anywhere in this file or the repo.
const GITHUB_USER_URL = "https://api.github.com/user";
const GITHUB_TOKEN_MAX = 255;
const GITHUB_LOCK_ERROR =
  "Account is locked to GitHub login. Use [ login with github ].";
// linking a second identity changes how the account can be opened, so it
// costs the current passcode (and the 2fa code when one is set)
const GITHUB_LINK_AUTH_ERROR =
  "enter your current passcode to link a github account";

// Moderation. A banned handle is locked forever. Every submission is checked
// against two curated lists fetched at runtime from BurntRouter/filtered-word
// lists 0.1.1 -- no word list is stored in this repository -- plus the
// operator's own comma-separated ENAID_BLOCKED_TERMS.
const BANNED_USERNAME_ERROR = "This username has been permanently banned.";
const BLOCKED_CONTENT_ERROR = "Submission blocked by content filter.";
const BLOCKED_TERMS_ENV = "ENAID_BLOCKED_TERMS";
// The Wall of Shame: one public line per banned handle, newest first. A reason
// longer than BAN_REASON_MAX is cut, a blank one falls back to the default.
const BAN_REASON_MAX = 80;
const BAN_LIST_LIMIT = 50;
const DEFAULT_BAN_REASON = "violated rules";
// An unban appeal: one message per locked handle, up to 280 chars, from a
// signed-out client. A handle may appeal once while its appeal is pending.
const APPEAL_MESSAGE_MAX = 280;
const APPEAL_LIST_LIMIT = 100;
const APPEAL_REQUIRED_ERROR = "an appeal message is required";
const APPEAL_NOT_BANNED_ERROR = "that handle is not banned";
const APPEAL_PENDING_ERROR = "An appeal for this handle is already pending.";
const APPEAL_MISSING_ERROR = "no pending appeal for that handle";
// an appeal must come from the handle's real owner: its stored passcode, or
// the github account it was linked to. A stranger can neither file one for
// somebody else nor occupy their one appeal slot.
const APPEAL_OWNER_ERROR =
  "prove this handle is yours: its passcode, or its linked github account";
// A suspension is a timed mute, not a ban: it expires on its own, it never
// locks a handle, and it never appears on the Wall of Shame.
const SUSPEND_MAX_MINUTES = 365 * 24 * 60;
const SUSPEND_LIST_LIMIT = 50;
const DEFAULT_SUSPEND_REASON = "violated rules";

const BLANKET_LIST_URL =
  "https://raw.githubusercontent.com/BurntRouter/filtered-word-lists/master/worldfilter_blanketbanned";
const STANDALONE_LIST_URL =
  "https://raw.githubusercontent.com/BurntRouter/filtered-word-lists/master/wordfilter_onlyifstandalone";
const WORD_LIST_VERSION = "0.1.1";
const WORD_LIST_TTL_MS = 24 * 60 * 60 * 1000;
// after a failed fetch, wait a little before trying GitHub again
const WORD_LIST_RETRY_MS = 60 * 1000;
const WORD_LIST_TIMEOUT_MS = 8000;
const WORD_LIST_CACHE_KEY =
  "https://enaid-filter-cache.workers.dev/filtered-word-lists/0.1.1";
// The relay's own floor. If GitHub is unreachable there is nothing curated to
// load, and failing open meant sixty seconds of unfiltered feed; these few
// terms keep the worst of it blocked until the lists come back. Deliberately
// short: a substring tier that is too broad misfires on ordinary words.
const FALLBACK_BLANKET = [
  "nigger",
  "nigga",
  "faggot",
  "hitler",
  "nazi",
  "retard",
  "tranny",
];
const FALLBACK_STANDALONE = ["rape", "porn", "nsfw"];

// what this isolate has loaded: { blanket, standalone, loadedAt, ttl }
let wordLists = null;
const LEET_MAP = {
  "@": "a",
  "4": "a",
  "3": "e",
  "1": "i",
  "!": "i",
  "0": "o",
  $: "s",
  "5": "s",
  "7": "t",
};

// Starter portrait for a freshly registered handle (edit it with `e`).
const NEW_AVATAR = [
  "      .------------------.",
  "     /  enaid@new ~ $     \\",
  "    /   > whoami          \\",
  "   /    > _               \\",
  "  /________________________\\",
  "  |                        |",
  "  |   [ ]           [ ]    |",
  "  |  ####################  |",
  "  |  #   NEW OPERATOR   #  |",
  "  |  ####################  |",
  "   \\______________________/",
].join("\n");

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS users (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     username TEXT NOT NULL UNIQUE COLLATE NOCASE,
     passcode_hash TEXT NOT NULL DEFAULT '',
     bio TEXT NOT NULL DEFAULT '',
     ascii_avatar TEXT NOT NULL DEFAULT '',
     accent_color TEXT NOT NULL DEFAULT '#7bd88f',
     status TEXT NOT NULL DEFAULT '',
     is_owner INTEGER NOT NULL DEFAULT 0,
     is_mod INTEGER DEFAULT 0,
     github_id INTEGER,
     github_login TEXT NOT NULL DEFAULT '',
     github_only INTEGER DEFAULT 0,
     extra_badges TEXT NOT NULL DEFAULT '',
     token_version INTEGER NOT NULL DEFAULT 0,
     -- optional 2fa: the base32 secret, whether setup was confirmed, the
     -- SHA-256 of five single-use backup codes, and the last counter step a
     -- code was accepted for (a replay of it must fail)
     totp_secret TEXT DEFAULT '',
     totp_enabled INTEGER DEFAULT 0,
     totp_backup_hashes TEXT DEFAULT '',
     totp_last_step INTEGER DEFAULT 0,
     last_seen_at INTEGER NOT NULL DEFAULT 0,
     activity TEXT NOT NULL DEFAULT '',
     -- a timed mute: the unix second it expires at (0 = not suspended) and the
     -- public reason the muted operator sees. Never a banned_usernames row.
     suspended_until INTEGER DEFAULT 0,
     suspend_reason TEXT DEFAULT '',
     created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M', 'now'))
   )`,
  `CREATE TABLE IF NOT EXISTS posts (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     caption TEXT NOT NULL,
     code_snippet TEXT NOT NULL,
     language TEXT NOT NULL,
     created_at TEXT NOT NULL,
     yanks INTEGER NOT NULL DEFAULT 0,
     is_pinned INTEGER DEFAULT 0
   )`,
  `CREATE TABLE IF NOT EXISTS post_yanks (
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
     PRIMARY KEY (user_id, post_id)
   )`,
  // private saved posts: every read and write is filtered by user_id, so one
  // operator's list can never be seen by, or changed for, another operator
  `CREATE TABLE IF NOT EXISTS post_bookmarks (
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
     created_at TEXT DEFAULT CURRENT_TIMESTAMP,
     PRIMARY KEY (user_id, post_id)
   )`,
  `CREATE TABLE IF NOT EXISTS friendships (
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     friend_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     status TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
     PRIMARY KEY (user_id, friend_id),
     CHECK (user_id != friend_id)
   )`,
  // handles an [owner] banned for good: the row outlives the account.
  // on_wall_of_shame is opt-in: 0 locks the handle quietly.
  `CREATE TABLE IF NOT EXISTS banned_usernames (
     username TEXT PRIMARY KEY,
     banned_at TEXT DEFAULT CURRENT_TIMESTAMP,
     banned_by TEXT NOT NULL DEFAULT 'owner',
     reason TEXT DEFAULT '',
     on_wall_of_shame INTEGER DEFAULT 0,
     -- the credential the banned operator proves ownership with: the passcode
     -- hash it had, or the github id it was linked to (either may be empty)
     passcode_hash TEXT DEFAULT '',
     github_id INTEGER
   )`,
  // one unban appeal per locked handle, written without a session token
  `CREATE TABLE IF NOT EXISTS ban_appeals (
     username TEXT PRIMARY KEY,
     message TEXT NOT NULL,
     created_at TEXT DEFAULT CURRENT_TIMESTAMP
   )`,
  `CREATE TABLE IF NOT EXISTS post_replies (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     body TEXT NOT NULL,
     created_at TEXT NOT NULL
   )`,
  `CREATE TABLE IF NOT EXISTS direct_messages (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     body TEXT NOT NULL,
     is_read INTEGER NOT NULL DEFAULT 0,
     created_at TEXT NOT NULL
   )`,
  // the public [ CHAT ] room: a rolling window of the newest CHAT_KEEP rows.
  // username and role are copied onto the row so rendering never joins users
  `CREATE TABLE IF NOT EXISTS chat_messages (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     user_id INTEGER NOT NULL,
     username TEXT NOT NULL,
     role TEXT DEFAULT 'user',
     body TEXT NOT NULL,
     is_action INTEGER DEFAULT 0,
     created_at TEXT NOT NULL
   )`,
  `CREATE INDEX IF NOT EXISTS idx_chat_messages_id ON chat_messages (id)`,
  `CREATE UNIQUE INDEX IF NOT EXISTS idx_users_github ON users (github_id)
     WHERE github_id IS NOT NULL`,
  `CREATE INDEX IF NOT EXISTS idx_posts_created ON posts (created_at DESC, id DESC)`,
  `CREATE INDEX IF NOT EXISTS idx_post_yanks_post ON post_yanks (post_id)`,
  `CREATE INDEX IF NOT EXISTS idx_friendships_friend ON friendships (friend_id, status)`,
  `CREATE INDEX IF NOT EXISTS idx_post_replies_post ON post_replies (post_id, id)`,
  `CREATE INDEX IF NOT EXISTS idx_direct_messages_recipient
     ON direct_messages (recipient_id, is_read)`,
  `CREATE INDEX IF NOT EXISTS idx_direct_messages_sender
     ON direct_messages (sender_id, id)`,
  // one row per alert: a reply, a yank, an @mention or a friend request.
  // Self-actions are never recorded, and each insert prunes the recipient.
  `CREATE TABLE IF NOT EXISTS notifications (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     actor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     kind TEXT NOT NULL CHECK (kind IN ('reply', 'yank', 'mention', 'friend')),
     post_id INTEGER,
     snippet TEXT NOT NULL DEFAULT '',
     is_read INTEGER NOT NULL DEFAULT 0,
     created_at TEXT NOT NULL
   )`,
  `CREATE INDEX IF NOT EXISTS idx_notifications_user
     ON notifications (user_id, id DESC)`,
  // one row, bumped inside every write: the feed cache's cross-colo clock
  `CREATE TABLE IF NOT EXISTS state_meta (
     id INTEGER PRIMARY KEY CHECK (id = 1),
     version INTEGER NOT NULL DEFAULT 0,
     pending INTEGER NOT NULL DEFAULT 0,
     updated_at INTEGER NOT NULL DEFAULT 0,
     -- the newest chat id, so a client can poll only what it has not seen
     last_chat_id INTEGER NOT NULL DEFAULT 0
   )`,
  `INSERT OR IGNORE INTO state_meta (id, version) VALUES (1, 0)`,
  // one row per handle that keeps losing passcodes: a per-account throttle
  // that does not depend on the address the guesses come from
  `CREATE TABLE IF NOT EXISTS login_failures (
     username TEXT PRIMARY KEY,
     failures INTEGER NOT NULL DEFAULT 0,
     locked_until INTEGER NOT NULL DEFAULT 0,
     updated_at INTEGER NOT NULL DEFAULT 0
   )`,
  // one row per account actually created, so the daily cap survives an isolate
  // restart and can be enforced inside the INSERT itself
  `CREATE TABLE IF NOT EXISTS registration_log (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     ip TEXT NOT NULL,
     user_id INTEGER,
     created_at INTEGER NOT NULL DEFAULT 0
   )`,
  `CREATE INDEX IF NOT EXISTS idx_registration_log_ip
     ON registration_log (ip, created_at)`,
  // append-only moderator trail: who did what, to whom, and why
  `CREATE TABLE IF NOT EXISTS mod_audit (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     actor_id INTEGER,
     actor_username TEXT NOT NULL DEFAULT '',
     action TEXT NOT NULL,
     target TEXT NOT NULL,
     reason TEXT NOT NULL DEFAULT '',
     created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M', 'now'))
   )`,
  // how far MIGRATIONS has been applied: a warm schema costs one tiny read
  // instead of twenty-five failing ALTERs on every cold isolate
  `CREATE TABLE IF NOT EXISTS schema_meta (
     id INTEGER PRIMARY KEY CHECK (id = 1),
     version INTEGER NOT NULL DEFAULT 0
   )`,
];

// Columns added after the first release. Each runs once per isolate and fails
// harmlessly when the database already has it.
const MIGRATIONS = [
  `ALTER TABLE users ADD COLUMN passcode_hash TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN is_owner INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN is_mod INTEGER DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN github_id INTEGER`,
  `ALTER TABLE users ADD COLUMN github_login TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN github_only INTEGER DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN extra_badges TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE posts ADD COLUMN yanks INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE posts ADD COLUMN is_pinned INTEGER DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE banned_usernames ADD COLUMN banned_by TEXT NOT NULL DEFAULT 'owner'`,
  `ALTER TABLE banned_usernames ADD COLUMN reason TEXT DEFAULT ''`,
  `ALTER TABLE banned_usernames ADD COLUMN on_wall_of_shame INTEGER DEFAULT 0`,
  `ALTER TABLE banned_usernames ADD COLUMN passcode_hash TEXT DEFAULT ''`,
  `ALTER TABLE banned_usernames ADD COLUMN github_id INTEGER`,
  `ALTER TABLE state_meta ADD COLUMN pending INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE state_meta ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN last_seen_at INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN activity TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN suspended_until INTEGER DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN suspend_reason TEXT DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN totp_secret TEXT DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN totp_enabled INTEGER DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN totp_backup_hashes TEXT DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN totp_last_step INTEGER DEFAULT 0`,
  `ALTER TABLE state_meta ADD COLUMN last_chat_id INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN profile_writes INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE users ADD COLUMN profile_window_start INTEGER NOT NULL DEFAULT 0`,
];

// --------------------------------------------------------------- utilities

// The client is a native Python CLI, so the relay grants no cross-origin
// browser access. Every JSON answer also refuses sniffing, framing, referrer
// leaks and storage.
const SECURITY_HEADERS = {
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "referrer-policy": "no-referrer",
  "cache-control": "no-store",
};

function json(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      ...headers,
      ...SECURITY_HEADERS,
    },
  });
}

function fail(message, status = 400, code = "error", headers = {}) {
  return json({ ok: false, error: message, code }, status, headers);
}

// ------------------------------------------------------------- sanitizing

// Mirrors ascii_anim.sanitize_ansi(): SGR colour survives, and everything else
// -- OSC title writes, cursor moves, clears, DCS payloads -- plus every C0
// control character except tab and newline is stripped. Client and relay agree,
// so art looks the same whichever side cleaned it.
// One pass: ESC is a control character too, so cleaning escapes and then
// control characters would strip the ESC out of the SGR we just preserved.
// The final class covers C0, DEL and C1; U+009B is an 8-bit CSI, so it is an
// escape sequence even without a leading ESC.
// Bidi overrides, zero-width joiners and line separators are not display
// trivia: U+202E makes `[owner]` read in reverse, U+200B splits a blocked word
// so the filter misses it, and U+2028 ends a line inside a one-line field.
// They are stripped with the control characters, in the same pass.
const UNSAFE_RE =
  /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[P^_X][^\x1b]*(?:\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]*[@-~]|\x1b|[\x00-\x08\x0b-\x1f\x7f\x80-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u2028\u2029]/g;
const SGR_RE = /^\x1b\[[0-9;]*m$/;

function sanitizeAnsi(value) {
  const raw = typeof value === "string" ? value : "";
  return raw.replace(UNSAFE_RE, (sequence) =>
    SGR_RE.test(sequence) ? sequence : "",
  );
}

function sanitizeText(value) {
  const raw = typeof value === "string" ? value : "";
  return raw.replace(UNSAFE_RE, "");
}

/** Trimmed text with escapes and control characters gone. */
function text(value) {
  return sanitizeText(value).trim();
}

/** A custom status: one line of plain text, empty clears it. */
function normalizeStatus(value) {
  return sanitizeText(value).replace(/\s+/g, " ").trim();
}

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function hexToBytes(value) {
  const bytes = new Uint8Array(value.length / 2);
  for (let i = 0; i < bytes.length; i += 1) {
    bytes[i] = parseInt(value.slice(i * 2, i * 2 + 2), 16);
  }
  return bytes;
}

function randomHex(size) {
  return hex(crypto.getRandomValues(new Uint8Array(size)));
}

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function sha256(input) {
  const data = new TextEncoder().encode(input);
  return hex(new Uint8Array(await crypto.subtle.digest("SHA-256", data)));
}

/** Must match db.hash_passcode() byte for byte. */
async function pbkdf2Digest(passcode, saltHex, iterations) {
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(passcode),
    "PBKDF2",
    false,
    ["deriveBits"],
  );
  const bits = await crypto.subtle.deriveBits(
    {
      name: "PBKDF2",
      salt: hexToBytes(saltHex),
      iterations,
      hash: "SHA-256",
    },
    key,
    256,
  );
  return hex(new Uint8Array(bits));
}

async function hashPasscode(passcode, salt, iterations = PBKDF2_ITERATIONS) {
  const actualSalt = salt || randomHex(16);
  const rounds = Math.max(1, Number(iterations) || PBKDF2_ITERATIONS);
  const digest = await pbkdf2Digest(passcode, actualSalt, rounds);
  return `${PBKDF2_PREFIX}$${rounds}$${actualSalt}$${digest}`;
}

/** The pre-PBKDF2 form, verified only so an old row can be upgraded. */
async function legacyHashPasscode(passcode, salt) {
  const digest = await sha256(salt + passcode);
  return `sha256$${salt}$${digest}`;
}

async function verifyPasscode(passcode, stored) {
  const parts = typeof stored === "string" ? stored.split("$") : [];
  if (parts.length === 4 && parts[0] === PBKDF2_PREFIX) {
    const iterations = Number(parts[1]);
    if (
      !Number.isInteger(iterations) ||
      iterations < 1 ||
      iterations > PBKDF2_MAX_ITERATIONS ||
      !/^[0-9a-f]{16,128}$/.test(parts[2]) ||
      !/^[0-9a-f]{64}$/.test(parts[3])
    ) {
      return false;
    }
    const candidate = await hashPasscode(passcode, parts[2], iterations);
    return constantTimeEqual(candidate, stored);
  }
  if (parts.length === 3 && parts[0] === "sha256" && parts[1]) {
    const candidate = await legacyHashPasscode(passcode, parts[1]);
    return constantTimeEqual(candidate, stored);
  }
  return false;
}

function passcodeNeedsRehash(stored) {
  const parts = typeof stored === "string" ? stored.split("$") : [];
  if (parts.length !== 4 || parts[0] !== PBKDF2_PREFIX) return true;
  const iterations = Number(parts[1]);
  return !Number.isInteger(iterations) || iterations < PBKDF2_ITERATIONS;
}

function sessionSecret(env) {
  // Never fall back to the database credential: a token-signing key and a
  // database key are different trust boundaries and must be different secrets.
  const secret = env.ENAID_SESSION_SECRET || "";
  if (!secret) throw new Error("relay is missing ENAID_SESSION_SECRET");
  return secret;
}

function weakPasscode(passcode, username) {
  const candidate = passcode.trim().toLowerCase();
  return (
    candidate === username.trim().toLowerCase() ||
    COMMON_PASSCODES.has(candidate)
  );
}

function ownerHandle(env) {
  const raw = typeof env.ENAID_OWNER_HANDLE === "string" ? env.ENAID_OWNER_HANDLE : "";
  return raw.trim().replace(/^@/, "").toLowerCase() || DEFAULT_OWNER_HANDLE;
}

/** The numeric github id allowed to hold [owner]; 0 when unconfigured. */
function ownerGithubId(env) {
  const parsed = Number(env.ENAID_OWNER_GITHUB_ID);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 0;
}

function ownerBootstrapSecret(env) {
  return typeof env.ENAID_OWNER_BOOTSTRAP === "string"
    ? env.ENAID_OWNER_BOOTSTRAP
    : "";
}

function isOwnerRow(row) {
  return Number(row?.is_owner || 0) === 1;
}

function isModRow(row) {
  return Number(row?.is_mod || 0) === 1;
}

/** [owner] and appointed [mod]s may moderate; only the [owner] appoints mods. */
function isModeratorRow(row) {
  return isOwnerRow(row) || isModRow(row);
}

/** Whether passcode login is closed: an explicit lock, or an owner with github. */
function githubOnlyLocked(row) {
  if (Number(row?.github_only || 0) === 1) return true;
  return isOwnerRow(row) && badgeCount(row?.github_id) > 0;
}

function badgeCount(value) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? Math.floor(parsed) : 0;
}

/** Split users.extra_badges into valid, lowercase, de-duplicated names. */
function parseExtraBadges(raw) {
  if (typeof raw !== "string" || !raw.trim()) return [];
  const names = [];
  for (const piece of raw.split(",")) {
    const name = piece.trim().toLowerCase();
    if (!CUSTOM_BADGE_RE.test(name)) continue;
    if (RESERVED_BADGES.has(name) || names.includes(name)) continue;
    names.push(name);
    if (names.length >= MAX_CUSTOM_BADGES) break;
  }
  return names;
}

/**
 * Every earned badge, lowercase, built-ins in BADGE_ORDER first.
 *
 * `earlyIds` is the first EARLY_USER_MAX non-owner ids; without it a lone row
 * falls back to the raw id ceiling. The owner never earns [early] either way.
 */
function computeBadges(user, stats = {}, earlyIds = null) {
  const earned = new Set();
  const id = badgeCount(user?.id);
  const owner = isOwnerRow(user);
  const program = badgeCount(stats.program);
  const ascii = badgeCount(stats.ascii);
  const animated = badgeCount(stats.animated);
  const random = badgeCount(stats.random);
  const yanksGiven = badgeCount(stats.yanks_given);
  const friends = badgeCount(stats.friends);
  const yanksReceived = badgeCount(stats.yanks_received);

  if (owner) earned.add("owner");
  if (isModRow(user)) earned.add("mod");
  const githubLinked = badgeCount(user?.github_id) > 0;
  if (githubLinked) earned.add("gh");
  const early = earlyIds instanceof Set
    ? earlyIds.has(id)
    : id > 0 && id <= EARLY_USER_MAX;
  // a passcode-only row can never hold a slot, so farming accounts earns
  // nothing even if every one of them lands inside the first 25 ids
  if (!owner && githubLinked && early) earned.add("early");
  if (program >= CODER_POSTS) earned.add("coder");
  if (ascii >= ARTIST_POSTS) earned.add("artist");
  if (yanksGiven >= YANKER_YANKS) earned.add("yanker");
  if (friends >= SOCIAL_FRIENDS) earned.add("social");
  if (yanksReceived >= YANKED_YANKS) earned.add("yanked");
  if (program > 0 && ascii > 0 && random > 0) earned.add("polymath");
  if (program >= ARCHITECT_POSTS) earned.add("architect");
  if (animated >= ANIMATOR_POSTS) earned.add("animator");
  if (yanksGiven >= CURATOR_YANKS) earned.add("curator");
  if (yanksReceived >= LEGEND_YANKS) earned.add("legend");

  return BADGE_ORDER.filter((name) => earned.has(name)).concat(
    parseExtraBadges(user?.extra_badges),
  );
}

function emptyStats() {
  return {
    program: 0,
    ascii: 0,
    animated: 0,
    random: 0,
    yanks_given: 0,
    friends: 0,
    yanks_received: 0,
  };
}

/** Merge the four aggregate reads into one per-user counter map. */
function statsFromRows(languageRows, givenRows, receivedRows, friendRows) {
  const stats = new Map();
  const bucket = (userId) => {
    const key = badgeCount(userId);
    if (!stats.has(key)) stats.set(key, emptyStats());
    return stats.get(key);
  };

  for (const row of languageRows) {
    const entry = bucket(row.user_id);
    entry.program = badgeCount(row.program);
    entry.ascii = badgeCount(row.ascii);
    entry.animated = badgeCount(row.animated);
    entry.random = badgeCount(row.random);
  }
  for (const row of givenRows) {
    bucket(row.user_id).yanks_given = badgeCount(row.total);
  }
  for (const row of receivedRows) {
    bucket(row.user_id).yanks_received = badgeCount(row.total);
  }
  for (const row of friendRows) {
    bucket(row.user_id).friends = badgeCount(row.total);
  }
  return stats;
}

const encoder = new TextEncoder();
let hmacCache = null;

async function hmacKey(env) {
  const secret = sessionSecret(env);
  if (hmacCache && hmacCache.secret === secret) return hmacCache.key;
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign", "verify"],
  );
  hmacCache = { secret, key };
  return key;
}

function nowSeconds() {
  return Math.floor(Date.now() / 1000);
}

/**
 * `<user id>.<token version>.<expiry>.<hmac>`: the token names its user, the
 * row's revocation generation, and expires. Logout, a ban or a [mod] demotion
 * bumps users.token_version, so every token minted before that stops matching
 * on the next request. The tag is checked with crypto.subtle.verify, which
 * compares in constant time, so a token can be neither forged nor revived.
 */
async function issueToken(env, userId, tokenVersion = 0) {
  const payload = `${userId}.${badgeCount(tokenVersion)}.${nowSeconds() + TOKEN_TTL_SECONDS}`;
  const signature = await crypto.subtle.sign(
    "HMAC",
    await hmacKey(env),
    encoder.encode(payload),
  );
  return `${payload}.${hex(new Uint8Array(signature))}`;
}

async function readToken(env, raw) {
  if (typeof raw !== "string" || raw.length > 160) return null;
  const parts = raw.split(".");
  if (parts.length !== 4) return null;
  const [id, tv, expires, signature] = parts;
  if (
    !/^\d{1,18}$/.test(id) ||
    !/^\d{1,9}$/.test(tv) ||
    !/^\d{1,12}$/.test(expires)
  ) {
    return null;
  }
  if (!/^[0-9a-f]{64}$/.test(signature)) return null;
  if (Number(expires) <= nowSeconds()) return null; // expired: sign in again
  let verified = false;
  try {
    verified = await crypto.subtle.verify(
      "HMAC",
      await hmacKey(env),
      hexToBytes(signature),
      encoder.encode(`${id}.${tv}.${expires}`),
    );
  } catch (error) {
    return null;
  }
  return verified ? { id: Number(id), tv: Number(tv) } : null;
}

// ------------------------------------------------------------- rate limits

const rateBuckets = new Map();

function rateLimit(key, limit) {
  const { max, window } = limit;
  const now = nowSeconds();
  let hits = rateBuckets.get(key);
  if (!hits) {
    if (rateBuckets.size >= MAX_RATE_BUCKETS) {
      // keep the map bounded: drop buckets that have aged out, then reset
      for (const [bucketKey, bucket] of rateBuckets) {
        const newest = bucket[bucket.length - 1] || 0;
        if (now - newest >= window) rateBuckets.delete(bucketKey);
      }
      if (rateBuckets.size >= MAX_RATE_BUCKETS) {
        // evict the least recently used bucket instead of clearing the map:
        // clearing would hand an attacker a clean slate at will
        let oldestKey = null;
        let oldestAt = Infinity;
        for (const [bucketKey, bucket] of rateBuckets) {
          const newest = bucket[bucket.length - 1] || 0;
          if (newest < oldestAt) {
            oldestAt = newest;
            oldestKey = bucketKey;
          }
        }
        if (oldestKey !== null) rateBuckets.delete(oldestKey);
      }
    }
    hits = [];
    rateBuckets.set(key, hits);
  }
  while (hits.length && now - hits[0] >= window) hits.shift();
  if (hits.length >= max) {
    return { ok: false, retryAfter: Math.max(1, window - (now - hits[0])) };
  }
  hits.push(now);
  return { ok: true, retryAfter: 0 };
}

function tooMany(result, what) {
  return fail(
    `too many ${what}; try again in ${result.retryAfter}s`,
    429,
    "rate_limited",
    { "retry-after": String(result.retryAfter) },
  );
}

async function hmacHex(secret, message) {
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC",
    key,
    encoder.encode(message),
  );
  return hex(new Uint8Array(signature));
}

/**
 * The address a request is bucketed under.
 *
 * Only a mirror that signs the address it saw with MIRROR_HMAC_SECRET may
 * choose the bucket, and only inside a short timestamp window. Without that
 * proof the header is a caller-supplied string, so the relay ignores it and
 * uses the address Cloudflare reports -- otherwise one attacker could pick a
 * new bucket for every request and never meet a limit.
 */
async function clientIp(request, env) {
  if (!request || !request.headers) return "unknown";
  const offered = String(request.headers.get("x-mirror-client-ip") || "").trim();
  const secret = String(env?.MIRROR_HMAC_SECRET || "");
  if (offered && secret) {
    const stamp = String(request.headers.get("x-mirror-timestamp") || "").trim();
    const signature = String(request.headers.get("x-mirror-sig") || "")
      .trim()
      .toLowerCase();
    if (stamp && signature && /^\d{1,12}$/.test(stamp)) {
      const age = Math.abs(nowSeconds() - Number(stamp));
      if (age <= MIRROR_HMAC_WINDOW_SECONDS) {
        const expected = await hmacHex(secret, `${stamp}:${offered}`);
        if (constantTimeEqual(expected, signature)) return offered;
      }
    }
  }
  const direct = request.headers.get("cf-connecting-ip");
  if (direct) return direct.trim();
  const forwarded = request.headers.get("x-forwarded-for") || "";
  return forwarded.split(",")[0].trim() || "unknown";
}

/** Whether a handle impersonates staff or the service itself. */
function isReservedHandle(handle) {
  return RESERVED_HANDLES.has(
    String(handle || "")
      .trim()
      .replace(/^@/, "")
      // a compatibility form (fullwidth `ａｄｍｉｎ`) is the same handle
      .normalize("NFKC")
      .toLowerCase(),
  );
}

/**
 * Seconds this address must wait before creating another account, or null.
 *
 * The count comes from the database, not from this isolate's memory: a restart
 * used to hand an attacker a clean slate, and evicting a bucket did too. Only
 * real client addresses are counted; an unattributable request (a direct
 * handler call) is never capped.
 */
async function registrationWait(env, key) {
  const bucket = String(key || "").trim();
  if (!bucket || bucket === "unknown") return null;
  const now = nowSeconds();
  const [found] = await runBatch(env, [
    {
      sql: `SELECT COUNT(*) AS total, MIN(created_at) AS oldest
              FROM registration_log
             WHERE ip = ? AND created_at > ?`,
      args: [bucket, now - REGISTRATION_WINDOW],
    },
  ]);
  const row = found.rows[0] || {};
  if (badgeCount(row.total) < REGISTRATIONS_PER_IP) return null;
  const oldest = badgeCount(row.oldest) || now;
  const left = Math.min(REGISTRATION_WINDOW, REGISTRATION_WINDOW - (now - oldest));
  return Math.max(1, left);
}

/** Count one account actually created from this address. */
async function recordRegistration(env, key, userId) {
  const bucket = String(key || "").trim();
  if (!bucket || bucket === "unknown") return;
  await runBatch(env, [
    {
      sql: "INSERT INTO registration_log (ip, user_id, created_at) VALUES (?, ?, ?)",
      args: [bucket, badgeCount(userId) || null, nowSeconds()],
    },
  ]);
}

/** Seconds a handle is still cooling down after repeated wrong passcodes. */
async function loginCooldown(env, key) {
  const [found] = await runBatch(env, [
    {
      sql: "SELECT locked_until FROM login_failures WHERE username = ?",
      args: [key],
    },
  ]);
  const until = badgeCount(found.rows[0]?.locked_until);
  return Math.max(0, until - nowSeconds());
}

/**
 * Count one wrong passcode and return the seconds it now costs, or 0 below the
 * threshold. The cooldown escalates with the streak and is capped, so a handle
 * can be slowed down but never locked out for good by somebody else's guesses.
 */
async function recordLoginFailure(env, key) {
  const now = nowSeconds();
  const [found] = await runBatch(env, [
    {
      sql: "SELECT failures FROM login_failures WHERE username = ?",
      args: [key],
    },
  ]);
  const failures = Math.min(
    badgeCount(found.rows[0]?.failures) + 1,
    LOGIN_FAILURE_LIMIT + 10,
  );
  const until =
    failures >= LOGIN_FAILURE_LIMIT
      ? now +
        Math.min(
          LOGIN_LOCK_MAX_SECONDS,
          LOGIN_LOCK_BASE_SECONDS * 2 ** (failures - LOGIN_FAILURE_LIMIT),
        )
      : 0;
  await runBatch(env, [
    found.rows[0]
      ? {
          sql: `UPDATE login_failures
                   SET failures = ?, locked_until = ?, updated_at = ?
                 WHERE username = ?`,
          args: [failures, until, now, key],
        }
      : {
          sql: `INSERT INTO login_failures (username, failures, locked_until, updated_at)
                VALUES (?, ?, ?, ?)`,
          args: [key, failures, until, now],
        },
  ]);
  return Math.max(0, until - now);
}

/**
 * Milliseconds a chat client must wait, or 0.
 *
 * Chat moves faster than a minute, so this is a plain monotonic stamp rather
 * than the seconds-based rateLimit bucket: one message per CHAT_COOLDOWN_MS.
 */
const chatStamps = new Map();

function chatCooldown(key) {
  const now = Date.now();
  if (chatStamps.size >= MAX_RATE_BUCKETS) {
    // drop the aged-out stamps first, then the single oldest one: clearing the
    // whole map would hand an attacker a clean cooldown for every handle
    let oldestKey = null;
    let oldestAt = Infinity;
    for (const [stampKey, at] of chatStamps) {
      if (now - at >= CHAT_COOLDOWN_MS) {
        chatStamps.delete(stampKey);
      } else if (at < oldestAt) {
        oldestAt = at;
        oldestKey = stampKey;
      }
    }
    if (chatStamps.size >= MAX_RATE_BUCKETS && oldestKey !== null) {
      chatStamps.delete(oldestKey);
    }
  }
  const last = chatStamps.get(key) || 0;
  const wait = CHAT_COOLDOWN_MS - (now - last);
  if (wait > 0) return wait;
  chatStamps.set(key, now);
  return 0;
}

/** Tests start from a cold room: no cooldown, no minute window spent. */
function resetChatLimits() {
  chatStamps.clear();
  for (const key of [...rateBuckets.keys()]) {
    if (String(key).startsWith("chat")) rateBuckets.delete(key);
  }
}

/** The role a chat row carries, so the client prints the badge it saw. */
function chatRole(row) {
  if (isOwnerRow(row)) return "owner";
  if (isModRow(row)) return "mod";
  return "user";
}

/** `YYYY-MM-DD HH:MM` in UTC, the format strftime puts in the column. */
function chatStamp(at = new Date()) {
  return at.toISOString().slice(0, 16).replace("T", " ");
}

/** One chat row, as the client renders it. */
function chatMessage(row) {
  return {
    id: badgeCount(row?.id),
    user_id: badgeCount(row?.user_id),
    username: String(row?.username || ""),
    role: String(row?.role || "user"),
    body: sanitizeText(row?.body),
    is_action: Number(row?.is_action || 0) === 1 ? 1 : 0,
    created_at: String(row?.created_at || ""),
  };
}

/** A correct passcode wipes the streak for that handle. */
async function clearLoginFailures(env, key) {
  await runBatch(env, [
    { sql: "DELETE FROM login_failures WHERE username = ?", args: [key] },
  ]);
}

// ------------------------------------------------------------ turso pipeline

function encodeValue(value) {
  if (value === null || value === undefined) return { type: "null" };
  if (typeof value === "boolean") return { type: "integer", value: value ? "1" : "0" };
  if (typeof value === "number") {
    return Number.isInteger(value)
      ? { type: "integer", value: String(value) }
      : { type: "float", value };
  }
  return { type: "text", value: String(value) };
}

function decodeValue(cell) {
  if (!cell || typeof cell !== "object") return null;
  switch (cell.type) {
    case "integer":
      return Number(cell.value);
    case "float":
      return Number(cell.value);
    case "text":
      return cell.value;
    case "blob":
      return cell.base64 ?? null;
    default:
      return null;
  }
}

function decodeRows(result) {
  const cols = (result.cols || []).map((col) => col.name);
  return (result.rows || []).map((row) => {
    const record = {};
    row.forEach((cell, index) => {
      record[cols[index]] = decodeValue(cell);
    });
    return record;
  });
}

function pipelineUrl(rawUrl) {
  const url = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!url) throw new Error("relay is missing TURSO_DB_URL");
  const http = url
    .replace(/^libsql:\/\//, "https://")
    .replace(/^wss:\/\//, "https://")
    .replace(/^ws:\/\//, "http://");
  if (!/^https?:\/\//.test(http)) {
    throw new Error("TURSO_DB_URL must be a libsql:// or https:// url");
  }
  return `${http}/v2/pipeline`;
}

/**
 * Run statements in one ordered batch. Returns the results for the statements
 * only (the pipeline's own close frame is trimmed off).
 */
async function runBatch(env, statements) {
  const requests = statements.map(({ sql, args }) => {
    const stmt = { sql };
    if (args && args.length) stmt.args = args.map(encodeValue);
    return { type: "execute", stmt };
  });
  requests.push({ type: "close" });

  let response;
  try {
    response = await fetch(pipelineUrl(env.TURSO_DB_URL), {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${env.TURSO_AUTH_TOKEN}`,
      },
      body: JSON.stringify({ requests }),
    });
  } catch (error) {
    throw new Error("turso unreachable");
  }

  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`turso http ${response.status}: ${detail.slice(0, 200)}`);
  }

  const payload = await response.json();
  const results = payload.results || [];
  const out = [];
  for (let index = 0; index < statements.length; index += 1) {
    const entry = results[index] || {};
    if (entry.type !== "ok") {
      const message = entry.error?.message || "statement failed";
      throw new Error(message);
    }
    const result = entry.response?.result || {};
    out.push({
      rows: decodeRows(result),
      affected: Number(result.affected_row_count || 0),
      lastInsertRowId:
        result.last_insert_rowid == null ? null : Number(result.last_insert_rowid),
    });
  }
  return out;
}

// Bump the shared generation at most once a second. A change inside that
// second is remembered in `pending` and flushed by the next feed read, so a
// burst of writes cannot be used to churn the stamp (and every colo's cache)
// while no client is ever left looking at stale data.
const STATE_BUMP_SQL = `INSERT INTO state_meta (id, version, pending, updated_at)
  VALUES (1, 1, 0, unixepoch())
  ON CONFLICT(id) DO UPDATE SET
    version = CASE
      WHEN unixepoch() - state_meta.updated_at >= 1 THEN state_meta.version + 1
      ELSE state_meta.version END,
    pending = CASE
      WHEN unixepoch() - state_meta.updated_at >= 1 THEN 0
      ELSE 1 END,
    updated_at = CASE
      WHEN unixepoch() - state_meta.updated_at >= 1 THEN unixepoch()
      ELSE state_meta.updated_at END`;
const STATE_FLUSH_SQL = `UPDATE state_meta
   SET version = version + 1, pending = 0, updated_at = unixepoch()
 WHERE id = 1 AND pending = 1 AND unixepoch() - updated_at >= 1`;

/** One transaction: BEGIN, the statements, COMMIT. */
async function runWrite(env, statements) {
  const results = await runBatch(env, [
    { sql: "BEGIN" },
    ...statements,
    { sql: "COMMIT" },
  ]);
  const written = results.slice(1, 1 + statements.length);
  // a no-op UPDATE (nothing to mark read, a friend request already pending)
  // must not count as a new generation: that was a free way to bust the cache
  const changed = written.some((result) => result.affected > 0);
  if (changed) {
    // every real mutation is a new shared generation: this isolate's copy is
    // gone before the writer's response leaves, and the stamp tells the rest
    invalidateStateCache();
    try {
      await runBatch(env, [
        { sql: "BEGIN" },
        { sql: STATE_BUMP_SQL },
        { sql: "COMMIT" },
      ]);
    } catch (error) {
      // the write already committed; a failed stamp only delays other colos by
      // one cache window, so it must not turn a successful post into a 500
      console.error("state stamp failed", error?.message || error);
    }
  }
  return written;
}

// ------------------------------------------------------------------- schema

let schemaReady = null;

async function applySchema(env) {
  // the marker table is created first, so a cold isolate can tell a database
  // that already has every column from one this code has never seen
  await runBatch(env, [
    {
      sql: `CREATE TABLE IF NOT EXISTS schema_meta (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              version INTEGER NOT NULL DEFAULT 0
            )`,
    },
  ]);
  const [meta] = await runBatch(env, [
    { sql: "SELECT version FROM schema_meta WHERE id = 1" },
  ]);
  if (badgeCount(meta.rows[0]?.version) !== MIGRATIONS.length) {
    // migrations first: the schema indexes a column older tables do not have
    for (const sql of MIGRATIONS) {
      try {
        await runBatch(env, [{ sql }]);
      } catch (error) {
        // duplicate column, or a database this is the first run against
      }
    }
    await runBatch(env, [
      {
        sql: `INSERT INTO schema_meta (id, version) VALUES (1, ?)
              ON CONFLICT(id) DO UPDATE SET version = ?`,
        args: [MIGRATIONS.length, MIGRATIONS.length],
      },
    ]);
  }
  await runBatch(
    env,
    SCHEMA.map((sql) => ({ sql })),
  );
}

function ensureSchema(env) {
  if (schemaReady === null) {
    schemaReady = applySchema(env).catch((error) => {
      schemaReady = null;
      throw error;
    });
  }
  return schemaReady;
}

// ------------------------------------------------------------------ handlers

/** The caller's own row: everything except the passcode hash. */
function privateUser(row) {
  if (!row) return null;
  const {
    passcode_hash: _ignored,
    token_version: _version,
    // the 2fa secret, the backup hashes and the spent step never leave the
    // database; the caller only needs to know whether 2fa is on
    totp_secret: _totpSecret,
    totp_backup_hashes: _totpBackup,
    totp_last_step: _totpStep,
    ...rest
  } = row;
  return { ...rest, has_github: badgeCount(row.github_id) > 0 };
}

/**
 * Any other operator's row, as the public feed may see it. GitHub identity is
 * private: only a boolean leaks, so nobody can correlate enaid handles with
 * github accounts (or harvest numeric ids) from the unauthenticated feed.
 */
function publicUser(row) {
  if (!row) return null;
  const {
    passcode_hash: _hash,
    token_version: _version,
    github_id: _githubId,
    github_login: _githubLogin,
    github_only: _githubOnly,
    // a suspension is private: it rides the caller's own `me` and the mod
    // console's list, never the shared feed
    suspended_until: _suspendedUntil,
    suspend_reason: _suspendReason,
    // whether somebody else has 2fa on is theirs to know, not the feed's
    totp_secret: _totpSecret,
    totp_enabled: _totpEnabled,
    totp_backup_hashes: _totpBackup,
    totp_last_step: _totpStep,
    ...rest
  } = row;
  const out = { ...rest, has_github: badgeCount(row.github_id) > 0 };
  // somebody who set their status to offline has said they are not around:
  // their heartbeat and activity stay out of the public snapshot
  if (String(row.status || "").toLowerCase() === "offline") {
    delete out.last_seen_at;
    delete out.activity;
  }
  // portraits are the point of the app, but one 25k row times a hundred users
  // is megabytes per snapshot; a clipped copy keeps the payload bounded
  const avatar = String(row.ascii_avatar || "");
  if (avatar.length > MAX_PUBLIC_AVATAR) {
    out.ascii_avatar = avatar.slice(0, MAX_PUBLIC_AVATAR);
    out.avatar_clipped = true;
  }
  return out;
}

// ------------------------------------------------------- presence / alerts

/**
 * Record the caller's heartbeat, at most once per HEARTBEAT_SECONDS.
 *
 * Presence is derived from the age of last_seen_at, never a stored flag. A
 * changed activity label is written at once, so `[posting...]` shows up live;
 * the next heartbeat clears it. This is a plain batch, not runWrite: a
 * heartbeat must not invalidate the shared feed or bump its generation.
 */
async function touchPresence(env, me, activity = "") {
  if (!me || !me.row) return false;
  const now = nowSeconds();
  const label = String(activity || "").slice(0, 24);
  const last = badgeCount(me.row.last_seen_at);
  if (now - last < HEARTBEAT_SECONDS && label === String(me.row.activity || "")) {
    return false;
  }
  await runBatch(env, [
    {
      sql: "UPDATE users SET last_seen_at = ?, activity = ? WHERE id = ?",
      args: [now, label, me.id],
    },
  ]);
  me.row.last_seen_at = now;
  me.row.activity = label;
  return true;
}

/** Every distinct `@handle` named in the given text, lowercased. */
function mentionHandles(...values) {
  const handles = [];
  for (const value of values) {
    const raw = String(value ?? "");
    MENTION_RE.lastIndex = 0;
    let match;
    while ((match = MENTION_RE.exec(raw)) !== null) {
      const handle = match[1].toLowerCase();
      if (!handles.includes(handle)) handles.push(handle);
    }
  }
  return handles;
}

/** One line of preview for the post or reply an alert points at. */
function alertSnippet(value) {
  const text = sanitizeText(value).replace(/\s+/g, " ").trim();
  if (text.length <= MAX_SNIPPET) return text;
  return `${text.slice(0, MAX_SNIPPET - 1).trimEnd()}\u2026`;
}

/**
 * Statements that queue one alert and keep only the newest ALERT_LIMIT rows
 * for that recipient. Self-actions never produce a row.
 */
function alertStatements(userId, actorId, kind, postId, snippet) {
  const target = badgeCount(userId);
  const actor = badgeCount(actorId);
  if (!target || target === actor || !ALERT_KINDS.has(kind)) return [];
  return [
    {
      sql: `INSERT INTO notifications
              (user_id, actor_id, kind, post_id, snippet, is_read, created_at)
            VALUES (?, ?, ?, ?, ?, 0, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [target, actor, kind, postId ?? null, alertSnippet(snippet)],
    },
    {
      sql: `DELETE FROM notifications
             WHERE user_id = ?
               AND id NOT IN (SELECT id FROM notifications
                               WHERE user_id = ?
                               ORDER BY id DESC LIMIT ${ALERT_LIMIT})`,
      args: [target, target],
    },
  ];
}

/** Queue one alert, ignoring self-actions and unknown recipients. */
async function notifyAlert(env, userId, actorId, kind, postId, snippet) {
  const statements = alertStatements(userId, actorId, kind, postId, snippet);
  if (!statements.length) return false;
  await runWrite(env, statements);
  return true;
}

/** Alert every registered operator named with `@handle` in the given text. */
async function notifyMentions(env, actorId, postId, snippet, ...values) {
  const handles = mentionHandles(...values);
  if (!handles.length) return 0;
  const marks = handles.map(() => "?").join(",");
  const [found] = await runBatch(env, [
    {
      sql: `SELECT id FROM users WHERE username COLLATE NOCASE IN (${marks})`,
      args: handles,
    },
  ]);
  const statements = [];
  for (const row of found.rows) {
    statements.push(
      ...alertStatements(badgeCount(row.id), actorId, "mention", postId, snippet),
    );
  }
  if (statements.length) await runWrite(env, statements);
  return found.rows.length;
}

// --------------------------------------------------------- content moderation

/** Lowercase and fold leetspeak back to letters: `b@d` -> `bad`. */
function foldLeet(value) {
  const lowered = String(value ?? "").toLowerCase();
  let mapped = "";
  for (const character of lowered) mapped += LEET_MAP[character] ?? character;
  return mapped;
}

/**
 * Fold one submission down to what a blocked-term match looks at: lowercase,
 * leetspeak mapped back to letters and separators removed, so `b@d-w0rd` and
 * `badword` land on the same compact string. Lossy on purpose: this is the
 * substring tier, whose curated list is chosen to be safe to match anywhere.
 */
const HOMOGLYPHS = {
  // cyrillic letters that print like latin ones
  "\u0430": "a", "\u0432": "b", "\u0435": "e", "\u0451": "e", "\u043a": "k",
  "\u043c": "m", "\u043d": "h", "\u043e": "o", "\u0440": "p", "\u0441": "c",
  "\u0442": "t", "\u0443": "y", "\u0445": "x", "\u0456": "i", "\u0458": "j",
  "\u04bb": "h", "\u0501": "d", "\u0261": "g", "\u04cf": "l", "\u0455": "s",
  // greek letters that print like latin ones
  "\u03b1": "a", "\u03b2": "b", "\u03b5": "e", "\u03b9": "i", "\u03ba": "k",
  "\u03bd": "v", "\u03bf": "o", "\u03c1": "p", "\u03c4": "t", "\u03c5": "u",
  "\u03c7": "x",
};

/**
 * Fold letters that look like latin ones back to latin, so a word spelled with
 * cyrillic or greek lookalikes matches the same blocked term as plain ascii.
 */
function foldHomoglyphs(value) {
  let mapped = "";
  for (const character of String(value ?? "")) {
    mapped += HOMOGLYPHS[character] ?? character;
  }
  return mapped;
}

function normalizeForFilter(value) {
  // NFKC first: fullwidth and compatibility forms of a blocked word are the
  // same word, and a zero-width split has already been stripped by sanitizing.
  // The lookalike fold comes next, before the non-ascii strip, so `rаpe`
  // cannot pass as a word the filter has never seen.
  return foldLeet(
    foldHomoglyphs(String(value ?? "").normalize("NFKC")),
  ).replace(/[^a-z0-9]+/g, "");
}

/**
 * The words of one submission, split on non-alphanumeric separators before
 * folding, so punctuation stays a boundary (`!!rape!!` -> `rape`) instead of
 * being read as the letter `i`.
 */
function tokensForFilter(value) {
  return foldHomoglyphs(String(value ?? "").toLowerCase())
    .split(/[^a-z0-9]+/)
    .map((token) => {
      let mapped = "";
      for (const character of token) mapped += LEET_MAP[character] ?? character;
      return mapped;
    })
    .filter(Boolean);
}

/** Blanket terms: safe to match anywhere inside the compact submission. */
function parseBlanketList(text) {
  const terms = new Set();
  for (const line of String(text ?? "").split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const term = normalizeForFilter(trimmed);
    if (term) terms.add(term);
  }
  return [...terms];
}

/** Standalone terms: single words, matched only against a whole token. */
function parseStandaloneList(text) {
  const terms = new Set();
  for (const line of String(text ?? "").split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    // a multi-word entry cannot equal a single token, so it can never match
    const plain = trimmed.replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9]+$/g, "");
    if (!plain || /[^A-Za-z0-9]/.test(plain)) continue;
    terms.add(foldLeet(plain));
  }
  return [...terms];
}

/**
 * A term the standalone list declares unsafe inside other words is matched only
 * as a whole word even when the blanket list carries it too: both lists ship
 * `nig`, which would otherwise flag `night`, and `Rape` next to `grape`.
 */
function splitTiers(blanket, standalone) {
  const words = new Set(standalone);
  return {
    blanket: blanket.filter((term) => !words.has(term)),
    standalone: [...words],
  };
}

/** The operator's comma-separated terms, merged into the blanket tier. */
function envBlockedTerms(env) {
  return String(env?.[BLOCKED_TERMS_ENV] ?? "")
    .split(",")
    .map(normalizeForFilter)
    .filter(Boolean);
}

function cacheApi() {
  try {
    return typeof caches !== "undefined" && caches.default ? caches.default : null;
  } catch (error) {
    return null;
  }
}

async function fetchWordList(url) {
  const init = { cf: { cacheEverything: true, cacheTtl: 86400 } };
  if (typeof AbortSignal !== "undefined" && AbortSignal.timeout) {
    init.signal = AbortSignal.timeout(WORD_LIST_TIMEOUT_MS);
  }
  const response = await fetch(url, init);
  if (!response.ok) throw new Error(`word list ${url} answered ${response.status}`);
  return response.text();
}

async function readCachedWordLists() {
  const cache = cacheApi();
  if (!cache) return null;
  try {
    const hit = await cache.match(WORD_LIST_CACHE_KEY);
    if (!hit) return null;
    const stored = await hit.json();
    if (!Array.isArray(stored?.blanket) || !Array.isArray(stored?.standalone)) {
      return null;
    }
    return { blanket: stored.blanket, standalone: stored.standalone };
  } catch (error) {
    return null;
  }
}

async function writeCachedWordLists(lists) {
  const cache = cacheApi();
  if (!cache) return;
  try {
    await cache.put(
      WORD_LIST_CACHE_KEY,
      new Response(JSON.stringify({ version: WORD_LIST_VERSION, ...lists }), {
        headers: {
          "content-type": "application/json",
          "cache-control": `public, max-age=${WORD_LIST_TTL_MS / 1000}`,
        },
      }),
    );
  } catch (error) {
    // best effort: some zones refuse cross-zone cache keys, and the fetch's
    // own edge cache still holds the lists
  }
}

/**
 * The curated lists, from isolate memory, then the Cloudflare Cache API, then
 * GitHub. A network failure fails open -- empty tiers block nothing and the
 * site stays usable -- while ENAID_BLOCKED_TERMS keeps applying either way.
 */
async function loadWordLists() {
  const now = Date.now();
  if (wordLists && now - wordLists.loadedAt < wordLists.ttl) return wordLists;

  const cached = await readCachedWordLists();
  if (cached) {
    wordLists = {
      ...splitTiers(cached.blanket, cached.standalone),
      loadedAt: now,
      ttl: WORD_LIST_TTL_MS,
    };
    return wordLists;
  }

  try {
    const [blanketText, standaloneText] = await Promise.all([
      fetchWordList(BLANKET_LIST_URL),
      fetchWordList(STANDALONE_LIST_URL),
    ]);
    wordLists = {
      ...splitTiers(
        parseBlanketList(blanketText),
        parseStandaloneList(standaloneText),
      ),
      loadedAt: now,
      ttl: WORD_LIST_TTL_MS,
    };
    await writeCachedWordLists(wordLists);
  } catch (error) {
    // GitHub is unreachable: keep the built-in floor rather than failing open
    wordLists = {
      ...splitTiers(FALLBACK_BLANKET, FALLBACK_STANDALONE),
      loadedAt: now,
      ttl: WORD_LIST_RETRY_MS,
    };
  }
  return wordLists;
}

/** Test hook: forget what this isolate has loaded. */
function clearWordListCache() {
  wordLists = null;
}

/**
 * Whether any value carries a blocked term. The blanket tier (curated list and
 * ENAID_BLOCKED_TERMS) matches anywhere in the folded submission; the
 * standalone tier only matches a whole token, so `night` and `grape` are never
 * flagged for containing `nig` or `rape`.
 */
async function hasBlockedContent(env, ...values) {
  const lists = await loadWordLists();
  const envTerms = envBlockedTerms(env);
  const standalone = new Set(lists.standalone);
  for (const value of values) {
    const compact = normalizeForFilter(value);
    if (!compact) continue;
    if (envTerms.some((term) => compact.includes(term))) return true;
    if (lists.blanket.some((term) => compact.includes(term))) return true;
    if (standalone.size) {
      for (const token of tokensForFilter(value)) {
        if (standalone.has(token)) return true;
      }
    }
  }
  return false;
}

async function blockedSubmission(env, ...values) {
  return (await hasBlockedContent(env, ...values))
    ? fail(BLOCKED_CONTENT_ERROR, 400, "blocked")
    : null;
}

/**
 * One line of why a handle was banned: escapes and control characters gone,
 * whitespace collapsed, at most BAN_REASON_MAX chars. A blank reason -- or one
 * the two-tier filter refuses -- falls back to the default, so a moderator can
 * always finish the ban.
 */
async function normalizeModReason(env, value, fallback) {
  const cleaned = text(value)
    .replace(/\s+/g, " ")
    .slice(0, BAN_REASON_MAX)
    .trim();
  if (!cleaned) return fallback;
  return (await hasBlockedContent(env, cleaned)) ? fallback : cleaned;
}

/** Seconds left on one row's suspension; 0 once it has expired. */
function suspensionRemaining(row, now = nowSeconds()) {
  return Math.max(0, badgeCount(row?.suspended_until) - now);
}

/** `3d 4h`, `1h 5m`, `12m`, `40s`: the coarse time left in a 403. */
function formatRemaining(seconds) {
  let left = Math.max(0, Math.floor(Number(seconds) || 0));
  const days = Math.floor(left / 86400);
  left -= days * 86400;
  const hours = Math.floor(left / 3600);
  left -= hours * 3600;
  const minutes = Math.floor(left / 60);
  const secs = left - minutes * 60;
  if (days) return `${days}d ${hours}h`;
  if (hours) return `${hours}h ${minutes}m`;
  if (minutes) return `${minutes}m`;
  return `${secs}s`;
}

/** The 403 for a row whose suspension is still running, or null. */
function suspensionResponse(row) {
  const remaining = suspensionRemaining(row);
  if (remaining <= 0) return null;
  const reason =
    String(row.suspend_reason || "").trim() || DEFAULT_SUSPEND_REASON;
  return fail(
    `Account suspended (${formatRemaining(remaining)} left): ${reason}`,
    403,
    "suspended",
  );
}

// A program post is also screened for code that only exists to attack the
// machine that would run it: process bombs, shells, credential theft, and
// encoded execution chains. ascii/random posts never carry a program.
const CODE_SAFETY_ERROR = "Post rejected by code safety filter.";
const NON_PROGRAM_LANGUAGES = new Set(["ascii", "ascii-art", "random"]);

const CODE_SAFETY_PATTERNS = [
  // classic fork bomb, and the same bomb under any function name
  /:\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:/,
  /([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{\s*\1\s*\|\s*\1\s*&?\s*;?\s*\}\s*;?\s*\1/,
  // a process-spawning call in an unbounded loop
  /(?:while\s*\(?\s*(?:true|1)\s*\)?|for\s*\(\s*;\s*;\s*\))[\s\S]{0,200}?(?:fork\s*\(|subprocess\.|Popen|spawn\s*\(|CreateProcess|Process\s*\()/i,
  // reverse shells and raw socket backdoors
  /\/dev\/(?:tcp|udp)\//i,
  /\b(?:nc|ncat|netcat)\b[^\n;|&]{0,80}\s-e\s/i,
  /\b(?:bash|sh|zsh|ksh)\s+-i\s*>&/i,
  /\bsocat\b[^\n]{0,160}\b(?:exec|system):/i,
  // credential and system-file harvesting
  /(?:^|[\s'"`=:(/])\.ssh(?:\/|\b)/i,
  /\/etc\/(?:shadow|sudoers)\b/i,
  /\.wrangler\b/i,
  /\bTURSO_AUTH_TOKEN\b/i,
  /\bENAID_SESSION_SECRET\b/i,
  /\bid_(?:rsa|ed25519)\b/i,
  /\.aws\/credentials\b/i,
  // base64 decode piped into a shell, or eval/exec of decoded bytes
  /\bbase64\s+(?:-d|--decode|-D)\b[^\n|]{0,80}\|\s*(?:sudo\s+)?(?:ba|z|k|da)?sh\b/i,
  /\b(?:exec|eval|system|popen)\s*\(\s*(?:base64\s*\.\s*)?(?:__import__\s*\(\s*['"]base64['"]\s*\)\s*\.\s*)?b64decode\s*\(/i,
  /\b(?:exec|eval)\s*\(\s*(?:atob|Buffer\.from\s*\([^)]*,\s*['"]base64['"]\s*\))\s*\(/i,
  // obvious destructive payloads
  /\brm\s+-[A-Za-z]*r[A-Za-z]*f[A-Za-z]*\s+(?:\/|~)(?=\s|$|[;&|])/i,
  /\bdd\s+if=\/dev\/(?:zero|random)\s+of=\/dev\/(?:sd|nvme|hd|vd)/i,
];

/** A socket that connects out and then hands itself to a shell. */
function looksLikeSocketBackdoor(code) {
  const lowered = code.toLowerCase();
  return (
    lowered.includes("socket.socket") &&
    lowered.includes(".connect(") &&
    (lowered.includes("dup2(") ||
      lowered.includes("/bin/sh") ||
      lowered.includes("/bin/bash") ||
      lowered.includes("subprocess.") ||
      lowered.includes("pty.spawn"))
  );
}

function unsafeProgramCode(code) {
  return (
    CODE_SAFETY_PATTERNS.some((pattern) => pattern.test(code)) ||
    looksLikeSocketBackdoor(code)
  );
}

/** Whether an [owner] ever banned this handle for good. */
async function usernameBanned(env, username) {
  const handle = String(username ?? "")
    .trim()
    .replace(/^@/, "")
    .toLowerCase();
  if (!handle) return false;
  const [found] = await runBatch(env, [
    {
      sql: "SELECT username FROM banned_usernames WHERE username = ?",
      args: [handle],
    },
  ]);
  return found.rows.length > 0;
}

async function currentUser(env, token) {
  const session = await readToken(env, token);
  if (!session) return null;
  const [result] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [session.id] },
  ]);
  const row = result.rows[0];
  if (!row) return null;
  // logout, a ban or a [mod] demotion bumps token_version: older tokens die
  if (badgeCount(row.token_version) !== session.tv) return null;
  return { id: session.id, row };
}

// ------------------------------------------------------- two-factor (TOTP)
//
// Optional RFC 6238 2FA for passcode accounts: HMAC-SHA1 over a 30-second
// counter, six digits, one step of drift either way. `totp_last_step` is the
// last step already spent, so a code that signed in once can never sign in
// again. The five backup codes are stored only as SHA-256 hashes.
const BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

function base32Encode(bytes) {
  let bits = 0;
  let value = 0;
  let output = "";
  for (const byte of bytes) {
    value = (value << 8) | byte;
    bits += 8;
    while (bits >= 5) {
      output += BASE32_ALPHABET[(value >>> (bits - 5)) & 31];
      bits -= 5;
    }
    value &= (1 << bits) - 1;
  }
  if (bits > 0) output += BASE32_ALPHABET[(value << (5 - bits)) & 31];
  return output;
}

function base32Decode(secret) {
  const clean = String(secret || "")
    .toUpperCase()
    .replace(/[^A-Z2-7]/g, "");
  let bits = 0;
  let value = 0;
  const bytes = [];
  for (const char of clean) {
    value = (value << 5) | BASE32_ALPHABET.indexOf(char);
    bits += 5;
    if (bits >= 8) {
      bytes.push((value >>> (bits - 8)) & 255);
      bits -= 8;
    }
    value &= (1 << bits) - 1;
  }
  return new Uint8Array(bytes);
}

function newTotpSecret() {
  return base32Encode(crypto.getRandomValues(new Uint8Array(TOTP_SECRET_BYTES)));
}

/** The six digits RFC 6238 derives for one counter step. */
async function totpCode(secret, step) {
  const keyBytes = base32Decode(secret);
  if (!keyBytes.length) return "";
  const key = await crypto.subtle.importKey(
    "raw",
    keyBytes,
    { name: "HMAC", hash: "SHA-1" },
    false,
    ["sign"],
  );
  const counter = new ArrayBuffer(8);
  const view = new DataView(counter);
  view.setUint32(0, Math.floor(step / 4294967296));
  view.setUint32(4, step >>> 0);
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, counter));
  const offset = mac[mac.length - 1] & 15;
  const binary =
    ((mac[offset] & 127) << 24) |
    (mac[offset + 1] << 16) |
    (mac[offset + 2] << 8) |
    mac[offset + 3];
  return String(binary % 10 ** TOTP_DIGITS).padStart(TOTP_DIGITS, "0");
}

function normalizeTotpCode(code) {
  return String(code || "").replace(/[\s-]/g, "");
}

/**
 * The step a code matched, or null. A step at or before `lastStep` is spent:
 * replaying a code that already signed in must fail.
 */
async function verifyTotp(secret, code, lastStep = 0, atStep = null) {
  const offered = normalizeTotpCode(code);
  if (!/^\d{6}$/.test(offered) || !secret) return null;
  const current =
    atStep === null ? Math.floor(nowSeconds() / TOTP_STEP_SECONDS) : Number(atStep);
  const spent = badgeCount(lastStep);
  for (const drift of [0, -TOTP_DRIFT_STEPS, TOTP_DRIFT_STEPS]) {
    const step = current + drift;
    if (step <= 0 || step <= spent) continue;
    if (constantTimeEqual(await totpCode(secret, step), offered)) return step;
  }
  return null;
}

function totpUri(username, secret) {
  const handle = String(username || "").replace(/^@/, "") || "operator";
  return `otpauth://totp/enaid:@${encodeURIComponent(handle)}?secret=${secret}&issuer=enaid`;
}

function normalizeBackupCode(code) {
  return String(code || "")
    .replace(/[\s-]/g, "")
    .toLowerCase();
}

function totpBackupCodes(count = TOTP_BACKUP_CODES) {
  const codes = [];
  for (let index = 0; index < count; index += 1) {
    const bytes = crypto.getRandomValues(new Uint8Array(TOTP_BACKUP_CODE_LENGTH));
    let code = "";
    // the alphabet has 31 characters (no 0/1/i/l/o), so the modulus is its
    // length, never 32: `% 32` would index past the end for one byte value
    for (const byte of bytes) {
      code += TOTP_BACKUP_ALPHABET[byte % TOTP_BACKUP_ALPHABET.length];
    }
    codes.push(code);
  }
  return codes;
}

async function hashBackupCode(code) {
  const normal = normalizeBackupCode(code);
  if (!normal) return "";
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(normal));
  return hex(new Uint8Array(digest));
}

function parseBackupHashes(raw) {
  return String(raw || "")
    .split(",")
    .map((piece) => piece.trim())
    .filter(Boolean);
}

/** The hashes left after spending one code, or null when it never matched. */
async function consumeBackupCode(stored, code) {
  const given = await hashBackupCode(code);
  if (!given) return null;
  const kept = [];
  let matched = false;
  for (const item of parseBackupHashes(stored)) {
    if (!matched && constantTimeEqual(item, given)) {
      matched = true;
      continue;
    }
    kept.push(item);
  }
  return matched ? kept.join(",") : null;
}

/**
 * Spend one 2fa code for this row, atomically.
 *
 * The step advance is a compare-and-swap on `totp_last_step`, and a backup
 * code is removed only while the stored list is still the one that was read:
 * two requests presenting the same code cannot both succeed, however they
 * race. A write that changes nothing means somebody else already spent it, so
 * the caller is refused instead of being handed a second session.
 */
async function spendTotpCode(env, row, code, limitKey) {
  const limited = rateLimit(limitKey, TWO_FACTOR_LIMIT);
  if (!limited.ok) return { error: tooMany(limited, "2fa codes") };

  const offered = normalizeTotpCode(code);
  const step = await verifyTotp(
    String(row?.totp_secret || ""),
    offered,
    badgeCount(row?.totp_last_step),
  );
  if (step !== null) {
    const [updated] = await runBatch(env, [
      {
        sql: "UPDATE users SET totp_last_step = ? WHERE id = ? AND totp_last_step < ?",
        args: [step, badgeCount(row.id), step],
      },
    ]);
    if (Number(updated.affected || 0) === 0) {
      return { error: fail(TOTP_INVALID_ERROR, 401, "auth") };
    }
    row.totp_last_step = step;
    return { step };
  }

  const stored = String(row?.totp_backup_hashes || "");
  const remaining = await consumeBackupCode(stored, offered);
  if (remaining === null) return { error: fail(TOTP_INVALID_ERROR, 401, "auth") };
  const [updated] = await runBatch(env, [
    {
      sql: "UPDATE users SET totp_backup_hashes = ? WHERE id = ? AND totp_backup_hashes = ?",
      args: [remaining, badgeCount(row.id), stored],
    },
  ]);
  if (Number(updated.affected || 0) === 0) {
    return { error: fail(TOTP_INVALID_ERROR, 401, "auth") };
  }
  row.totp_backup_hashes = remaining;
  return { backup: remaining };
}

/**
 * Prove the caller is the account's operator, not merely a token holder.
 *
 * A session token is enough for ordinary reads and writes. Changing how the
 * account can be opened, or erasing it, also costs a credential the token
 * cannot carry: the current passcode -- or, for a row locked to GitHub login,
 * the verified github account it belongs to -- plus the 2fa code on top when
 * a second factor is active.
 */
async function requireStepUp(env, me, body) {
  const passcode = typeof body.passcode === "string" ? body.passcode : "";
  const stored = String(me?.row?.passcode_hash || "");
  let proven = false;
  if (stored && passcode && passcode.length <= MAX_PASSCODE) {
    proven = await verifyPasscode(passcode, stored);
  }
  if (!proven && badgeCount(me?.row?.github_id) > 0) {
    // a github-created row has no passcode its operator ever typed, so the
    // account it is locked to is the proof it can actually give
    const raw =
      typeof body.access_token === "string" ? body.access_token.trim() : "";
    if (raw && raw.length <= GITHUB_TOKEN_MAX) {
      try {
        const profile = await githubProfile(raw);
        proven = badgeCount(profile.id) === badgeCount(me.row.github_id);
      } catch (error) {
        proven = false;
      }
    }
  }
  if (!proven) return { error: fail(STEP_UP_ERROR, 403, "auth") };

  if (badgeCount(me.row.totp_enabled) === 1) {
    if (!normalizeTotpCode(body.totp_code)) {
      return { error: fail("a 2fa code is required", 403, "auth") };
    }
    const spent = await spendTotpCode(
      env,
      me.row,
      body.totp_code,
      `2fa:${me.id}`,
    );
    if (spent.error) return spent.error;
  }
  return { ok: true };
}

async function beginTotpSetup(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (badgeCount(me.row.totp_enabled) === 1) {
    return fail("2fa is already enabled -- disable it first", 409, "conflict");
  }
  // starting setup changes how this account opens: a stolen session token
  // alone must not be able to begin a second factor it then controls
  const stepUp = await requireStepUp(env, me, body);
  if (stepUp.error) return stepUp.error;
  // setup writes stay private: no feed cache version moves for them, and a
  // request loop cannot be turned into a shared-cache churn
  const limited = rateLimit(`totpsetup:${me.id}`, TWO_FACTOR_LIMIT);
  if (!limited.ok) return tooMany(limited, "2fa setup attempts");

  const secret = newTotpSecret();
  await runBatch(env, [
    {
      sql: `UPDATE users
              SET totp_secret = ?, totp_enabled = 0,
                  totp_backup_hashes = '', totp_last_step = 0
            WHERE id = ?`,
      args: [secret, me.id],
    },
  ]);
  me.row.totp_secret = secret;
  me.row.totp_enabled = 0;
  me.row.totp_backup_hashes = "";
  me.row.totp_last_step = 0;
  return json({
    ok: true,
    secret,
    otpauth_uri: totpUri(me.row.username, secret),
  });
}

async function confirmTotpSetup(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (badgeCount(me.row.totp_enabled) === 1) {
    return fail("2fa is already enabled -- disable it first", 409, "conflict");
  }
  const secret = String(me.row.totp_secret || "");
  if (!secret) return fail("start 2fa setup first", 409, "conflict");
  // confirming turns the second factor on for good, and hands out the only
  // copy of the backup codes: the same proof setup required
  const stepUp = await requireStepUp(env, me, body);
  if (stepUp.error) return stepUp.error;

  const limited = rateLimit(`2fa:${me.id}`, TWO_FACTOR_LIMIT);
  if (!limited.ok) return tooMany(limited, "2fa codes");

  const step = await verifyTotp(
    secret,
    body.code,
    badgeCount(me.row.totp_last_step),
  );
  if (step === null) return fail(TOTP_INVALID_ERROR, 401, "auth");

  const codes = totpBackupCodes();
  const hashes = [];
  for (const item of codes) hashes.push(await hashBackupCode(item));
  // the confirming code is not recorded as spent: a fresh 2fa account may
  // sign in with the same code inside the same 30-second window. Turning the
  // second factor on is a credential change, though, so every token minted
  // before it -- including one a thief is holding -- is revoked, and this
  // caller gets a fresh one in the same answer.
  const version = badgeCount(me.row.token_version) + 1;
  await runWrite(env, [
    {
      sql: `UPDATE users
              SET totp_enabled = 1, totp_last_step = 0, totp_backup_hashes = ?,
                  token_version = ?
            WHERE id = ?`,
      args: [hashes.join(","), version, me.id],
    },
  ]);
  me.row.totp_enabled = 1;
  me.row.totp_last_step = 0;
  me.row.totp_backup_hashes = hashes.join(",");
  me.row.token_version = version;
  return json({
    ok: true,
    totp_enabled: 1,
    backup_codes: codes,
    token: await issueToken(env, me.id, version),
  });
}

async function disableTotp(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (badgeCount(me.row.totp_enabled) !== 1) {
    return fail("2fa is not enabled", 409, "conflict");
  }

  const spent = await spendTotpCode(env, me.row, body.code, `2fa:${me.id}`);
  if (spent.error) return spent.error;

  await runWrite(env, [
    {
      sql: `UPDATE users
              SET totp_secret = '', totp_enabled = 0,
                  totp_backup_hashes = '', totp_last_step = 0
            WHERE id = ?`,
      args: [me.id],
    },
  ]);
  return json({ ok: true, totp_enabled: 0 });
}

async function loginOrRegister(env, body, request) {
  // reject rather than slice: a long handle must never be quietly trimmed
  // into a different, existing account. NFKC runs after the control and
  // format characters are gone, so a compatibility form of a reserved handle
  // is still that handle
  const username = text(body.username).replace(/^@/, "").normalize("NFKC");
  const ip = request ? await clientIp(request, env) : "";
  // a banned handle is refused before shape checks, so no casing slips past
  if (await usernameBanned(env, username)) {
    return fail(BANNED_USERNAME_ERROR, 403, "banned");
  }
  if (username.length > MAX_USERNAME || !HANDLE_RE.test(username)) {
    return fail(HANDLE_RULE);
  }
  const blocked = await blockedSubmission(env, username);
  if (blocked) return blocked;

  const passcode = typeof body.passcode === "string" ? body.passcode : "";
  if (passcode.length < MIN_PASSCODE || passcode.length > MAX_PASSCODE) {
    return fail(`passcode must be ${MIN_PASSCODE}-${MAX_PASSCODE} chars`);
  }

  const [found] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE username = ? COLLATE NOCASE", args: [username] },
  ]);
  let row = found.rows[0];
  if (row && githubOnlyLocked(row)) {
    return fail(GITHUB_LOCK_ERROR, 403, "locked");
  }
  // a handle that keeps failing is throttled on its own, whatever address the
  // guesses arrive from; the same answer is given whether or not the row has
  // a passcode, so the throttle itself never confirms a handle exists
  const failureKey = username.toLowerCase();
  if (row && row.passcode_hash) {
    const cooldown = await loginCooldown(env, failureKey);
    if (cooldown > 0) {
      return fail(LOGIN_COOLDOWN_ERROR, 429, "rate_limited", {
        "retry-after": String(cooldown),
      });
    }
  }
  const reserved = username.toLowerCase() === ownerHandle(env);
  let upgradedHash = null;

  if (!row) {
    // a staff or product handle can never be created by passcode
    if (isReservedHandle(username)) {
      return fail(RESERVED_USERNAME_ERROR, 400, "reserved");
    }
    // the official handle is claimed through github or the bootstrap secret,
    // never by whoever registers it first
    if (reserved) {
      return fail(
        "that handle is reserved for the official account",
        403,
        "reserved",
      );
    }
    const wait = await registrationWait(env, ip);
    if (wait !== null) {
      return fail(REGISTRATION_LIMIT_ERROR, 429, "rate_limited", {
        "retry-after": String(wait),
      });
    }
    if (weakPasscode(passcode, username)) return fail(WEAK_PASSCODE_ERROR);
    const hash = await hashPasscode(passcode, randomHex(16));
    // the cap is part of the INSERT: two requests racing the last slot cannot
    // both win it, and a restarted isolate cannot hand out a fresh allowance
    const [inserted] = await runWrite(env, [
      {
        sql: `INSERT INTO users (username, passcode_hash, bio, ascii_avatar, accent_color, status)
              SELECT ?, ?, ?, ?, ?, ''
               WHERE (SELECT COUNT(*) FROM registration_log
                       WHERE ip = ? AND created_at > ?) < ?`,
        args: [
          username,
          hash,
          "",
          NEW_AVATAR,
          "#7bd88f",
          ip,
          nowSeconds() - REGISTRATION_WINDOW,
          REGISTRATIONS_PER_IP,
        ],
      },
    ]);
    if (Number(inserted.affected || 0) === 0) {
      return fail(REGISTRATION_LIMIT_ERROR, 429, "rate_limited", {
        "retry-after": String(REGISTRATION_WINDOW),
      });
    }
    await recordRegistration(env, ip, inserted.lastInsertRowId);
    const [again] = await runBatch(env, [
      { sql: "SELECT * FROM users WHERE id = ?", args: [inserted.lastInsertRowId] },
    ]);
    row = again.rows[0];
  } else if (!row.passcode_hash) {
    // a handle without a passcode is claimable once -- except the reserved
    // official handle, which must prove itself a different way, and a staff or
    // product handle, which registration already refuses: an empty hash must
    // never be a way around the reserved list
    if (isReservedHandle(username)) {
      return fail(RESERVED_USERNAME_ERROR, 400, "reserved");
    }
    if (reserved && !isOwnerRow(row)) {
      return fail(
        "that handle is reserved for the official account",
        403,
        "reserved",
      );
    }
    if (weakPasscode(passcode, username)) return fail(WEAK_PASSCODE_ERROR);
    const hash = await hashPasscode(passcode, randomHex(16));
    // a first passcode is a credential change: any token minted while the
    // handle was still claimable by anyone stops matching
    const claimedVersion = badgeCount(row.token_version) + 1;
    await runWrite(env, [
      {
        sql: "UPDATE users SET passcode_hash = ?, token_version = ? WHERE id = ?",
        args: [hash, claimedVersion, row.id],
      },
    ]);
    row.passcode_hash = hash;
    row.token_version = claimedVersion;
  } else if (!(await verifyPasscode(passcode, row.passcode_hash))) {
    const cooldown = await recordLoginFailure(env, failureKey);
    if (cooldown > 0) {
      return fail(LOGIN_COOLDOWN_ERROR, 429, "rate_limited", {
        "retry-after": String(cooldown),
      });
    }
    return fail("passcode rejected for that handle", 403, "auth");
  } else if (passcodeNeedsRehash(row.passcode_hash)) {
    // upgrade a legacy single-SHA-256 hash now that the passcode is proven
    upgradedHash = await hashPasscode(passcode, randomHex(16));
  }

  if (!row) return fail("could not open that operator", 500);

  const writes = [];

  if (badgeCount(row.totp_enabled) === 1) {
    // the passcode was right, but it is only the first factor: no session is
    // issued until a code (or one of the five backup codes) proves the app
    const offered = normalizeTotpCode(body.totp_code);
    if (!offered) return json({ ok: true, requires_2fa: true });

    // one atomic spend: two racing requests cannot both get in on one code
    const spent = await spendTotpCode(env, row, offered, `2fa:${ip}:${row.id}`);
    if (spent.error) return spent.error;
  }
  if (upgradedHash) {
    writes.push({
      sql: "UPDATE users SET passcode_hash = ? WHERE id = ?",
      args: [upgradedHash, row.id],
    });
  }
  await runWrite(env, writes);
  // a correct passcode wipes the streak for this handle
  await clearLoginFailures(env, failureKey);

  return json({
    ok: true,
    token: await issueToken(env, row.id, row.token_version),
    user: privateUser(row),
  });
}

/**
 * A verified github login as an enaid handle: lowercased, stripped of anything
 * outside the handle alphabet, cut to the 16-character ceiling. Null when what
 * is left cannot be a handle at all.
 */
function githubHandle(login) {
  const raw = String(login || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]/g, "")
    .slice(0, 16);
  return HANDLE_RE.test(raw) ? raw : null;
}

/** Verify a token straight against api.github.com; never trust the body. */
async function githubProfile(token) {
  let response;
  try {
    response = await fetch(GITHUB_USER_URL, {
      headers: {
        authorization: `Bearer ${token}`,
        accept: "application/vnd.github+json",
        "user-agent": "enaid-relay",
      },
    });
  } catch (error) {
    throw new Error("github unreachable");
  }
  if (!response.ok) throw new Error("github rejected that token");

  let body;
  try {
    body = await response.json();
  } catch (error) {
    throw new Error("github sent a non-JSON reply");
  }
  const id = Number(body?.id);
  if (!Number.isInteger(id) || id <= 0) throw new Error("github sent no account id");
  const handle = githubHandle(body?.login);
  if (!handle) throw new Error("that github account name cannot be an enaid handle");
  return { id, handle };
}

/**
 * Sign in with GitHub.
 *
 * The token is checked against api.github.com, so the handle is a verified
 * github identity rather than a claim. The row is found by github_id first (so
 * a renamed account keeps its posts), then by handle: a handle without a
 * passcode, or the official [owner] row, is linked; a handle somebody else
 * protected with a passcode is never hijacked.
 */
async function githubLogin(env, body, request) {
  const ip = request ? await clientIp(request, env) : "";
  const limited = rateLimit(`github:${ip}`, GITHUB_LOGIN_LIMIT);
  if (!limited.ok) return tooMany(limited, "github sign-in attempts");

  const raw = typeof body.access_token === "string" ? body.access_token.trim() : "";
  if (!raw || raw.length > GITHUB_TOKEN_MAX) return fail("access_token is required");

  let profile;
  try {
    profile = await githubProfile(raw);
  } catch (error) {
    return fail(String(error?.message || "github login failed"), 401, "auth");
  }

  if (await usernameBanned(env, profile.handle)) {
    return fail(BANNED_USERNAME_ERROR, 403, "banned");
  }
  const blocked = await blockedSubmission(env, profile.handle);
  if (blocked) return blocked;

  const [byGithub] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE github_id = ?", args: [profile.id] },
  ]);
  let row = byGithub.rows[0];

  if (!row) {
    const [byName] = await runBatch(env, [
      {
        sql: "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
        args: [profile.handle],
      },
    ]);
    row = byName.rows[0];

    if (row) {
      const linked = Number(row.github_id || 0);
      if (linked && linked !== profile.id) {
        return fail(
          "that handle is already linked to a different github account",
          409,
          "conflict",
        );
      }
      if (!linked) {
        const ownerMatches = ownerGithubId(env) > 0 && profile.id === ownerGithubId(env);
        // the reserved handle (and any existing [owner] row) may only be
        // claimed by the configured github account, so nobody can steal the
        // official row by racing its handle through github
        if (profile.handle === ownerHandle(env) && !ownerMatches) {
          return fail(
            "that handle is reserved for the official account",
            409,
            "conflict",
          );
        }
        // a staff or product handle is never claimable, even when the row it
        // names has no passcode: registration refuses it, so linking must too
        if (isReservedHandle(profile.handle) && !ownerMatches) {
          return fail(RESERVED_USERNAME_ERROR, 400, "reserved");
        }
        const claimable =
          !row.passcode_hash || (isOwnerRow(row) && ownerMatches);
        if (!claimable) {
          return fail("that handle is taken; sign in with its passcode", 409, "conflict");
        }
        await runWrite(env, [
          {
            sql: "UPDATE users SET github_id = ?, github_login = ? WHERE id = ?",
            args: [profile.id, profile.handle, row.id],
          },
        ]);
        row.github_id = profile.id;
        row.github_login = profile.handle;
      }
    } else {
      // only the configured numeric github id starts life as [owner]
      const official = ownerGithubId(env) > 0 && profile.id === ownerGithubId(env);
      if (profile.handle === ownerHandle(env) && !official) {
        return fail(
          "that handle is reserved for the official account",
          403,
          "reserved",
        );
      }
      // a staff or product handle needs the configured owner github account
      if (!official && isReservedHandle(profile.handle)) {
        return fail(RESERVED_USERNAME_ERROR, 400, "reserved");
      }
      const wait = await registrationWait(env, ip);
      if (wait !== null) {
        return fail(REGISTRATION_LIMIT_ERROR, 429, "rate_limited", {
          "retry-after": String(wait),
        });
      }
      const [inserted] = await runWrite(env, [
        {
          sql: `INSERT INTO users (username, passcode_hash, bio, ascii_avatar, accent_color, status, is_owner, github_id, github_login)
                SELECT ?, ?, ?, ?, ?, '', ?, ?, ?
                 WHERE (SELECT COUNT(*) FROM registration_log
                         WHERE ip = ? AND created_at > ?) < ?`,
          // a github account is never claimable by passcode: the stored hash is
          // one nobody knows, so only github opens this row again
          args: [
            profile.handle,
            await hashPasscode(randomHex(24), randomHex(16)),
            "",
            NEW_AVATAR,
            "#7bd88f",
            official ? 1 : 0,
            profile.id,
            profile.handle,
            ip,
            nowSeconds() - REGISTRATION_WINDOW,
            REGISTRATIONS_PER_IP,
          ],
        },
      ]);
      if (Number(inserted.affected || 0) === 0) {
        return fail(REGISTRATION_LIMIT_ERROR, 429, "rate_limited", {
          "retry-after": String(REGISTRATION_WINDOW),
        });
      }
      await recordRegistration(env, ip, inserted.lastInsertRowId);
      const [again] = await runBatch(env, [
        { sql: "SELECT * FROM users WHERE id = ?", args: [inserted.lastInsertRowId] },
      ]);
      row = again.rows[0];
      if (!row) return fail("could not open that operator", 500);
    }
  }

  // github proves one factor only: an account with 2fa on still owes its code
  // before a session is issued, exactly as a passcode login does
  if (badgeCount(row.totp_enabled) === 1) {
    const offered = normalizeTotpCode(body.totp_code);
    if (!offered) return json({ ok: true, requires_2fa: true });
    const spent = await spendTotpCode(env, row, offered, `2fa:gh:${row.id}`);
    if (spent.error) return spent.error;
  }

  // [owner] is granted only to a row that already has it or whose verified
  // github id is the configured one -- never from a handle match
  const ownerMatches =
    ownerGithubId(env) > 0 && profile.id === ownerGithubId(env);
  const official = isOwnerRow(row) || ownerMatches;
  const writes = [];
  if (ownerMatches && !isOwnerRow(row)) {
    writes.push({ sql: "UPDATE users SET is_owner = 1 WHERE id = ?", args: [row.id] });
    row.is_owner = 1;
  }
  if (official) {
    // the official account only signs in through its linked github
    writes.push({ sql: "UPDATE users SET github_only = 1 WHERE id = ?", args: [row.id] });
    row.github_only = 1;
  }
  if (!row.github_login) {
    // rows linked before github_login existed get their verified handle back
    writes.push({
      sql: "UPDATE users SET github_login = ? WHERE id = ?",
      args: [profile.handle, row.id],
    });
    row.github_login = profile.handle;
  }
  await runWrite(env, writes);

  return json({
    ok: true,
    token: await issueToken(env, row.id, row.token_version),
    user: privateUser(row),
  });
}

/**
 * Link a verified github account to the signed-in passcode account.
 *
 * Unlike github_login this never creates or merges a row: the session token is
 * the identity, so the verified github id is written onto exactly that user.
 * Posts, yanks, handle and [owner] stay untouched; ``github_id`` is what earns
 * [gh]. A github account already owned by another operator is refused.
 */
async function linkGithub(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const limited = rateLimit(`linkgithub:${me.id}`, GITHUB_LOGIN_LIMIT);
  if (!limited.ok) return tooMany(limited, "github link attempts");

  // a stolen session token must not be enough to attach a second identity to
  // somebody else's account: the caller proves the passcode it already has,
  // and the 2fa code on top of that when the second factor is on
  const passcode = typeof body.passcode === "string" ? body.passcode : "";
  if (!passcode) return fail(GITHUB_LINK_AUTH_ERROR, 403, "auth");
  const known = String(me.row.passcode_hash || "");
  if (!known || !(await verifyPasscode(passcode, known))) {
    return fail(GITHUB_LINK_AUTH_ERROR, 403, "auth");
  }
  if (badgeCount(me.row.totp_enabled) === 1) {
    const offered = normalizeTotpCode(body.totp_code);
    if (!offered) return json({ ok: true, requires_2fa: true });
    const spent = await spendTotpCode(env, me.row, offered, `2fa:${me.id}`);
    if (spent.error) return spent.error;
  }

  const raw = typeof body.access_token === "string" ? body.access_token.trim() : "";
  if (!raw || raw.length > GITHUB_TOKEN_MAX) return fail("access_token is required");

  let profile;
  try {
    profile = await githubProfile(raw);
  } catch (error) {
    return fail(String(error?.message || "github link failed"), 401, "auth");
  }

  const [taken] = await runBatch(env, [
    { sql: "SELECT id FROM users WHERE github_id = ?", args: [profile.id] },
  ]);
  const holder = taken.rows[0];
  if (holder && Number(holder.id) !== me.id) {
    return fail("GitHub account already linked to another user", 409, "conflict");
  }

  await runWrite(env, [
    {
      sql: `UPDATE users SET github_id = ?, github_login = ?,
                  github_only = CASE WHEN ? = 1 THEN 1 ELSE github_only END
             WHERE id = ?`,
      // the official account auto-locks; everyone else keeps their choice
      args: [profile.id, profile.handle, isOwnerRow(me.row) ? 1 : 0, me.id],
    },
  ]);

  const [updated] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [me.id] },
  ]);
  const row = updated.rows[0];
  if (!row) return fail("no such user", 404);

  return json({
    ok: true,
    user: {
      ...privateUser(row),
      // identity badges only: the client refreshes for the full counters, and
      // an empty early set can never hand out [early] by accident
      badges: computeBadges(row, emptyStats(), new Set()),
    },
  });
}

/** Group flat DM rows into the two-pane inbox's conversation threads. */
function dmConversations(messages, meId, users) {
  const lookup = new Map(users.map((user) => [badgeCount(user.id), user]));
  const threads = new Map();
  for (const message of messages) {
    const sender = badgeCount(message.sender_id);
    const recipient = badgeCount(message.recipient_id);
    if (sender !== meId && recipient !== meId) continue;
    const peerId = sender === meId ? recipient : sender;
    if (!threads.has(peerId)) {
      threads.set(peerId, {
        peer_id: peerId,
        username: "",
        accent_color: "#7bd88f",
        unread: 0,
        messages: [],
        last_at: "",
      });
    }
    const thread = threads.get(peerId);
    thread.messages.push(message);
    if (recipient === meId && badgeCount(message.is_read) === 0) {
      thread.unread += 1;
    }
    thread.last_at = String(message.created_at || "");
  }
  for (const thread of threads.values()) {
    const peer = lookup.get(thread.peer_id);
    if (!peer) continue;
    thread.username = String(peer.username || "");
    thread.accent_color = String(peer.accent_color || "#7bd88f");
  }
  return [...threads.values()].sort((left, right) =>
    String(right.last_at).localeCompare(String(left.last_at)),
  );
}

async function profileStats(env, body) {
  const target = Number(body.user_id);
  if (!Number.isInteger(target) || target <= 0) {
    return fail("user_id is required");
  }
  const [counts] = await runBatch(env, [
    {
      sql: `SELECT
              (SELECT COUNT(*) FROM posts WHERE user_id = ?) AS posts,
              (SELECT COUNT(*) FROM friendships
                WHERE friend_id = ? AND status = 'accepted') AS followers,
              (SELECT COUNT(*) FROM friendships
                WHERE user_id = ? AND status = 'accepted') AS following`,
      args: [target, target, target],
    },
  ]);
  const row = counts.rows[0] || {};
  return json({
    ok: true,
    posts: badgeCount(row.posts),
    followers: badgeCount(row.followers),
    following: badgeCount(row.following),
  });
}

// --------------------------------------------------------- shared feed cache
//
// Fifty terminals opening at once used to mean fifty identical Turso reads.
// The shared feed is the same for everyone, so the first request in an isolate
// fills this snapshot and the rest reuse it for five seconds. Every write
// clears it (see runWrite), so nobody ever sees a feed older than their own
// last action.
const STATE_CACHE_MS = 5000;
const stateCache = { payload: null, builtAt: 0, pending: null, epoch: 0 };

function invalidateStateCache() {
  // a local write is visible at once; the shared stamp tells the other
  // isolates and colos on their next look
  stateCache.epoch += 1;
  stateCache.payload = null;
  stateCache.builtAt = 0;
  stateCache.pending = null;
}

/** Tests start from a cold isolate so one case cannot serve another's feed. */
function resetStateCache() {
  invalidateStateCache();
}

/** A client's last version, from the body or its ETag; null means "all". */
function stateSince(body, request) {
  const raw = body && (body.since_version ?? body.version);
  if (raw !== undefined && raw !== null && raw !== "") {
    const parsed = Number(raw);
    if (Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
  }
  const tag = request?.headers?.get("if-none-match");
  if (tag) {
    const match = /(\d{1,18})/.exec(tag);
    if (match) return Number(match[1]);
  }
  return null;
}

async function loadSharedState(env) {
  const now = Date.now();
  if (stateCache.payload && now - stateCache.builtAt < STATE_CACHE_MS) {
    return stateCache.payload;
  }
  if (stateCache.payload) {
    // the copy expired: one row decides whether anyone anywhere wrote. Flush
    // a coalesced stamp first, then compare; if it still matches, the same
    // copy is good for another five seconds
    const [, meta] = await runBatch(env, [
      { sql: STATE_FLUSH_SQL },
      { sql: "SELECT version FROM state_meta WHERE id = 1" },
    ]);
    if (badgeCount(meta.rows[0]?.version) === stateCache.payload.version) {
      stateCache.builtAt = Date.now();
      return stateCache.payload;
    }
  }
  // a cold burst waits for one read instead of racing fifty identical ones
  if (!stateCache.pending) {
    stateCache.pending = readSharedState(env).finally(() => {
      stateCache.pending = null;
    });
  }
  return stateCache.pending;
}

async function readSharedState(env) {
  // the shared stamp is read first: a write landing mid-batch can then only
  // make the returned version older than the data, never newer
  const epoch = stateCache.epoch;

  // every read is bounded: get_state is unauthenticated, so an unbounded
  // snapshot would be both a scraping target and a cheap way to flood Turso
  const [
    _flush,
    meta,
    users,
    posts,
    friendships,
    languages,
    given,
    received,
    friends,
    early,
    replies,
    banned,
  ] = await runBatch(env, [
    { sql: STATE_FLUSH_SQL },
    { sql: "SELECT version FROM state_meta WHERE id = 1" },
    {
      sql: `SELECT * FROM users ORDER BY username COLLATE NOCASE LIMIT ${USERS_LIMIT}`,
    },
    {
      sql: `SELECT * FROM posts ORDER BY created_at DESC, id DESC LIMIT ${POSTS_LIMIT}`,
    },
    {
      sql: `SELECT user_id, friend_id, status FROM friendships LIMIT ${FRIENDS_LIMIT}`,
    },
    { sql: BADGE_LANGUAGE_SQL },
    { sql: BADGE_YANKS_GIVEN_SQL },
    { sql: BADGE_YANKS_RECEIVED_SQL },
    { sql: BADGE_FRIENDS_SQL },
    {
      // the community's first 25 spots: the official account never takes one,
      // and neither does an account without a verified github identity
      sql: `SELECT id FROM users
             WHERE is_owner = 0 AND github_id > 0
             ORDER BY id ASC LIMIT ${EARLY_USER_MAX}`,
    },
    {
      sql: `SELECT r.*, u.username, u.accent_color
              FROM post_replies r JOIN users u ON u.id = r.user_id
             ORDER BY r.created_at ASC, r.id ASC
             LIMIT ${REPLIES_LIMIT}`,
    },
    {
      // the public Wall of Shame (`w`): only bans that opted in, newest first
      sql: `SELECT username, reason, banned_at FROM banned_usernames
             WHERE on_wall_of_shame = 1
             ORDER BY banned_at DESC, rowid DESC LIMIT ${BAN_LIST_LIMIT}`,
    },
  ]);

  const earlyIds = new Set(early.rows.map((row) => badgeCount(row.id)));
  const stats = statsFromRows(
    languages.rows,
    given.rows,
    received.rows,
    friends.rows,
  );
  const repliesByPost = new Map();
  for (const reply of replies.rows) {
    const key = badgeCount(reply.post_id);
    if (!repliesByPost.has(key)) repliesByPost.set(key, []);
    repliesByPost.get(key).push(reply);
  }

  const payload = {
    version: badgeCount(meta.rows[0]?.version),
    users: users.rows.map((row) => {
      const badgeStats = stats.get(badgeCount(row.id)) || emptyStats();
      return {
        ...publicUser(row),
        badge_stats: badgeStats,
        badges: computeBadges(row, badgeStats, earlyIds),
      };
    }),
    posts: posts.rows.map((post) => {
      const thread = repliesByPost.get(badgeCount(post.id)) || [];
      return { ...post, replies: thread, reply_count: thread.length };
    }),
    friendships: friendships.rows,
    banned_users: banned.rows
      .map((row) => ({
        username: String(row.username || ""),
        reason: String(row.reason || "") || DEFAULT_BAN_REASON,
        banned_at: String(row.banned_at || ""),
      }))
      .filter((entry) => entry.username),
  };

  // a write that landed while these reads were in flight is not cached
  if (stateCache.epoch === epoch) {
    stateCache.payload = payload;
    stateCache.builtAt = Date.now();
  }
  return payload;
}

async function getState(env, body = {}, request = null) {
  // throttled before any Turso statement: a refresh flood must never drain the
  // daily Worker quota or the database's row reads
  if (request) {
    const limited = rateLimit(
      `state:${await clientIp(request, env)}`,
      STATE_LIMIT,
    );
    if (!limited.ok) return tooMany(limited, "refreshes");
  }
  const shared = await loadSharedState(env);
  const me = body?.token ? await currentUser(env, body.token) : null;
  // every poll is the caller's heartbeat: presence is live for everyone else
  if (me) await touchPresence(env, me, "");
  const etag = { ETag: `"${shared.version}"` };
  const since = stateSince(body, request);

  // nothing shared has moved since this client's snapshot: answer with a stamp
  // and the one live number it cannot derive, never the whole feed
  if (since !== null && since === shared.version) {
    if (!me) {
      return json(
        { ok: true, unchanged: true, version: shared.version },
        200,
        etag,
      );
    }
    const [unread, alerts, bookmarks] = await runBatch(env, [
      {
        sql: `SELECT COUNT(*) AS total FROM direct_messages
               WHERE recipient_id = ? AND is_read = 0`,
        args: [me.id],
      },
      {
        sql: `SELECT COUNT(*) AS total FROM notifications
               WHERE user_id = ? AND is_read = 0`,
        args: [me.id],
      },
      {
        sql: `SELECT post_id FROM post_bookmarks
               WHERE user_id = ? ORDER BY post_id`,
        args: [me.id],
      },
    ]);
    return json(
      {
        ok: true,
        unchanged: true,
        version: shared.version,
        unread_dm_count: badgeCount(unread.rows[0]?.total),
        unread_alert_count: badgeCount(alerts.rows[0]?.total),
        // private to this token: a bookmark changes no shared version, so the
        // poll still carries the caller's fresh saved list
        bookmarked_post_ids: bookmarks.rows.map((row) =>
          badgeCount(row.post_id),
        ),
      },
      200,
      etag,
    );
  }

  const state = {
    ok: true,
    version: shared.version,
    users: shared.users,
    posts: shared.posts,
    friendships: shared.friendships,
    banned_users: shared.banned_users,
  };

  // the inbox and the owner's ban list need a signed-in identity; the public
  // feed above stays unauthenticated
  if (me) {
    // the caller's own row keeps its full github details; everyone else in the
    // public list only ever carries the has_github boolean
    const mine = shared.users.find((user) => badgeCount(user.id) === me.id);
    state.me = {
      ...privateUser(me.row),
      badge_stats: mine ? mine.badge_stats : emptyStats(),
      badges: mine ? mine.badges : computeBadges(me.row, emptyStats(), null),
    };
    const [dms, bookmarks] = await runBatch(env, [
      {
        sql: `SELECT * FROM direct_messages
               WHERE sender_id = ? OR recipient_id = ?
               ORDER BY created_at ASC, id ASC
               LIMIT ${DM_LIMIT}`,
        args: [me.id, me.id],
      },
      {
        sql: `SELECT post_id FROM post_bookmarks
               WHERE user_id = ? ORDER BY post_id`,
        args: [me.id],
      },
    ]);
    // the private saved list rides on the caller's own row, never on the
    // public users array above
    state.me.bookmarked_post_ids = bookmarks.rows.map((row) =>
      badgeCount(row.post_id),
    );
    const conversations = dmConversations(dms.rows, me.id, shared.users);
    state.dm_conversations = conversations;
    state.unread_dm_count = conversations.reduce(
      (sum, thread) => sum + thread.unread,
      0,
    );
    const [alerts, alertCount] = await runBatch(env, [
      {
        sql: `SELECT n.*, COALESCE(u.username, '') AS actor_username,
                     COALESCE(u.accent_color, '#7bd88f') AS actor_accent
                FROM notifications n LEFT JOIN users u ON u.id = n.actor_id
               WHERE n.user_id = ?
               ORDER BY n.id DESC LIMIT ${ALERTS_LIMIT}`,
        args: [me.id],
      },
      {
        sql: `SELECT COUNT(*) AS total FROM notifications
               WHERE user_id = ? AND is_read = 0`,
        args: [me.id],
      },
    ]);
    state.alerts = alerts.rows;
    state.unread_alert_count = badgeCount(alertCount.rows[0]?.total);
    if (isModeratorRow(me.row)) {
      const [banned, suspended, appeals] = await runBatch(env, [
        { sql: "SELECT username FROM banned_usernames ORDER BY username" },
        {
          sql: `SELECT username, suspended_until, suspend_reason FROM users
                 WHERE suspended_until > unixepoch()
                 ORDER BY suspended_until ASC LIMIT ${SUSPEND_LIST_LIMIT}`,
        },
        {
          sql: `SELECT username, message, created_at FROM ban_appeals
                 ORDER BY created_at ASC, username ASC
                 LIMIT ${APPEAL_LIST_LIMIT}`,
        },
      ]);
      state.banned_usernames = banned.rows.map((row) =>
        String(row.username || ""),
      );
      state.suspended_users = suspended.rows.map((row) => ({
        username: String(row.username || ""),
        suspended_until: badgeCount(row.suspended_until),
        suspend_reason:
          String(row.suspend_reason || "") || DEFAULT_SUSPEND_REASON,
      }));
      state.ban_appeals = appeals.rows.map((row) => ({
        username: String(row.username || ""),
        message: String(row.message || ""),
        created_at: String(row.created_at || ""),
      }));
    }
  }

  return json(state, 200, etag);
}

// `16,000` -- the ceiling reads the same as a count and as the client message
function withThousands(value) {
  return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function postCodeLimit(language) {
  return language === "random" ? MAX_RANDOM_CODE : MAX_PROGRAM_CODE;
}

async function createPost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`post:${me.id}`, POST_LIMIT);
  if (!limited.ok) return tooMany(limited, "posts");

  const caption = text(body.caption);
  const language = text(body.language).toLowerCase();
  const rawCode = typeof body.code_snippet === "string" ? body.code_snippet : "";

  if (!caption) return fail("a caption is required");
  if (caption.length > MAX_CAPTION) {
    return fail(`caption must be under ${MAX_CAPTION} chars`);
  }
  const codeLimit = postCodeLimit(language);
  if (rawCode.length > codeLimit) {
    return fail(
      `Post exceeds maximum length (${withThousands(codeLimit)} chars)`,
    );
  }
  // art keeps its colour, but never its terminal escapes
  const code = sanitizeAnsi(rawCode);
  if (!code.trim()) return fail("the post body is empty");
  if (!LANGUAGE_RE.test(language)) return fail("unsupported language tag");

  const blocked = await blockedSubmission(env, caption, code);
  if (blocked) return blocked;

  if (!NON_PROGRAM_LANGUAGES.has(language) && unsafeProgramCode(code)) {
    return fail(CODE_SAFETY_ERROR, 400, "unsafe_code");
  }

  const [inserted] = await runWrite(env, [
    {
      sql: `INSERT INTO posts (user_id, caption, code_snippet, language, created_at)
            VALUES (?, ?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [me.id, caption, code, language],
    },
  ]);

  // the caption is where an @mention appears; the code is not searched
  await notifyMentions(env, me.id, inserted.lastInsertRowId, caption, caption);
  await touchPresence(env, me, "posting");

  return json({ ok: true, id: inserted.lastInsertRowId });
}

async function updateProfile(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  // a profile edit is cheap for the caller and costly for every client that
  // re-reads the feed, so it is capped in memory here and in the row itself
  // below: the row outlives one isolate, the map does not
  const limited = rateLimit(`profile:${me.id}`, PROFILE_RATE);
  if (!limited.ok) return tooMany(limited, "profile updates");

  let bio = null;
  let avatar = null;
  let accent = null;
  let status = null;
  let githubOnly = null;

  if (body.bio !== undefined) {
    bio = sanitizeText(body.bio).trim();
    if (bio.length > MAX_BIO) return fail(`bio must be under ${MAX_BIO} chars`);
  }
  if (body.ascii_avatar !== undefined) {
    const rawAvatar = typeof body.ascii_avatar === "string" ? body.ascii_avatar : "";
    if (rawAvatar.length > MAX_AVATAR) {
      return fail(`portrait must be under ${MAX_AVATAR} chars`);
    }
    avatar = sanitizeAnsi(rawAvatar);
  }
  if (body.accent_color !== undefined) {
    accent = text(body.accent_color).toLowerCase();
    if (accent.length > 7 || !ACCENT_RE.test(accent)) {
      return fail("accent must be a hex color like #7bd88f");
    }
  }
  if (body.status !== undefined) {
    status = normalizeStatus(body.status);
    if (status.length > MAX_STATUS) {
      return fail(`status must be under ${MAX_STATUS} chars`);
    }
  }
  const blocked = await blockedSubmission(env, bio || "", status || "");
  if (blocked) return blocked;

  if (body.github_only !== undefined) {
    githubOnly =
      body.github_only === true || body.github_only === 1 || body.github_only === "1"
        ? 1
        : 0;
    // never let a row without a github account lock itself out
    if (githubOnly === 1 && badgeCount(me.row.github_id) <= 0) {
      return fail("link a github account before locking passcode login");
    }
    // turning the lock on narrows how the account opens from then on, so the
    // caller proves it is the operator and not just the token holder
    if (githubOnly === 1 && badgeCount(me.row.github_only) !== 1) {
      const stepUp = await requireStepUp(env, me, body);
      if (stepUp.error) return stepUp.error;
    }
  }

  const now = nowSeconds();
  const windowStart = badgeCount(me.row.profile_window_start);
  const openWindow = windowStart > 0 && now - windowStart < PROFILE_RATE.window;
  if (openWindow && badgeCount(me.row.profile_writes) >= PROFILE_RATE.max) {
    return tooMany(
      { retryAfter: Math.max(1, windowStart + PROFILE_RATE.window - now) },
      "profile updates",
    );
  }

  // a save that changes nothing is not a new generation: the row is left
  // alone, so no client re-reads the whole feed for it
  const same =
    (bio === null || bio === String(me.row.bio ?? "")) &&
    (avatar === null || avatar === String(me.row.ascii_avatar ?? "")) &&
    (accent === null || accent === String(me.row.accent_color ?? "")) &&
    (status === null || status === String(me.row.status ?? "")) &&
    (githubOnly === null || githubOnly === badgeCount(me.row.github_only));
  if (same) return json({ ok: true, user: privateUser(me.row) });

  await runWrite(env, [
    {
      sql: `UPDATE users SET
              bio = COALESCE(?, bio),
              ascii_avatar = COALESCE(?, ascii_avatar),
              accent_color = COALESCE(?, accent_color),
              status = COALESCE(?, status),
              github_only = COALESCE(?, github_only),
              profile_writes = ?,
              profile_window_start = ?
            WHERE id = ?`,
      args: [
        bio,
        avatar,
        accent,
        status,
        githubOnly,
        openWindow ? badgeCount(me.row.profile_writes) + 1 : 1,
        openWindow ? windowStart : now,
        me.id,
      ],
    },
  ]);

  const [updated] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [me.id] },
  ]);

  return json({ ok: true, user: privateUser(updated.rows[0]) });
}

async function toggleFriend(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`friend:${me.id}`, FRIEND_LIMIT);
  if (!limited.ok) return tooMany(limited, "friend changes");

  const target = Number(body.target_id);
  if (!Number.isInteger(target) || target <= 0) return fail("target_id is required");
  if (target === me.id) return json({ ok: true, result: "self" });

  const [exists] = await runBatch(env, [
    { sql: "SELECT id FROM users WHERE id = ?", args: [target] },
  ]);
  if (!exists.rows[0]) return fail("no such operator", 404);

  const [links] = await runBatch(env, [
    {
      sql: `SELECT user_id, friend_id, status FROM friendships
            WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)`,
      args: [me.id, target, target, me.id],
    },
  ]);

  const outgoing = links.rows.find((row) => row.user_id === me.id)?.status;
  const incoming = links.rows.find((row) => row.user_id === target)?.status;

  if (outgoing === "accepted" || incoming === "accepted") {
    return json({ ok: true, result: "already" });
  }
  if (incoming === "pending") {
    await runWrite(env, [
      {
        sql: "UPDATE friendships SET status = 'accepted' WHERE user_id = ? AND friend_id = ?",
        args: [target, me.id],
      },
      {
        sql: `INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'accepted')
              ON CONFLICT(user_id, friend_id) DO UPDATE SET status = 'accepted'`,
        args: [me.id, target],
      },
    ]);
    await notifyAlert(
      env,
      target,
      me.id,
      "friend",
      null,
      "accepted your friend request",
    );
    await touchPresence(env, me, "friend");
    return json({ ok: true, result: "accepted" });
  }
  if (outgoing === "pending") {
    return json({ ok: true, result: "pending" });
  }

  const [sent] = await runWrite(env, [
    {
      sql: `INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'pending')
            ON CONFLICT(user_id, friend_id) DO NOTHING`,
      args: [me.id, target],
    },
  ]);
  if (Number(sent.affected || 0) > 0) {
    await notifyAlert(
      env,
      target,
      me.id,
      "friend",
      null,
      "sent you a friend request",
    );
  }
  await touchPresence(env, me, "friend");
  return json({ ok: true, result: "sent" });
}

/**
 * Count one yank. post_yanks is the dedup table: the first insert from a
 * signed-in operator bumps posts.yanks, a repeat press is a no-op here while
 * the client still copies the snippet to the clipboard.
 *
 * The count is recomputed from post_yanks, so it can never drift or climb
 * twice for the same operator, even if two requests race.
 */
async function yankPost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`yank:${me.id}`, YANK_LIMIT);
  if (!limited.ok) return tooMany(limited, "yanks");

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) return fail("post_id is required");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, user_id FROM posts WHERE id = ?", args: [postId] },
  ]);
  const post = found.rows[0];
  if (!post) return fail("that post is already gone", 404);
  // your own press would inflate your [yanker] and your own [yanked] badges
  if (Number(post.user_id) === me.id) {
    return fail("you cannot yank your own post", 403, "forbidden");
  }

  const results = await runWrite(env, [
    {
      sql: `INSERT INTO post_yanks (user_id, post_id) VALUES (?, ?)
            ON CONFLICT(user_id, post_id) DO NOTHING`,
      args: [me.id, postId],
    },
    {
      sql: `UPDATE posts
            SET yanks = (SELECT COUNT(*) FROM post_yanks y
                          WHERE y.post_id = posts.id
                            AND y.user_id <> posts.user_id)
            WHERE id = ?`,
      args: [postId],
    },
    { sql: "SELECT yanks FROM posts WHERE id = ?", args: [postId] },
  ]);

  // only the first press from this operator is worth an alert
  if (Number(results[0].affected || 0) > 0) {
    await notifyAlert(env, post.user_id, me.id, "yank", postId, "");
  }
  await touchPresence(env, me, "yanking");

  const row = results[2].rows[0];
  return json({ ok: true, post_id: postId, yanks: Number(row?.yanks || 0) });
}

/**
 * `*`: toggle one post in the caller's private saved list. Every statement is
 * keyed on the session's own id, and the shared feed version is left alone: a
 * private bookmark must not invalidate every other terminal's snapshot.
 */
async function toggleBookmark(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`bookmark:${me.id}`, BOOKMARK_LIMIT);
  if (!limited.ok) return tooMany(limited, "bookmarks");

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) {
    return fail("post_id is required");
  }

  const [found] = await runBatch(env, [
    { sql: "SELECT id FROM posts WHERE id = ?", args: [postId] },
  ]);
  if (!found.rows[0]) return fail("that post is already gone", 404);

  const [removed] = await runBatch(env, [
    {
      sql: "DELETE FROM post_bookmarks WHERE user_id = ? AND post_id = ?",
      args: [me.id, postId],
    },
  ]);
  const bookmarked = !(Number(removed.affected || 0) > 0);
  if (bookmarked) {
    await runBatch(env, [
      {
        sql: "INSERT INTO post_bookmarks (user_id, post_id) VALUES (?, ?)",
        args: [me.id, postId],
      },
    ]);
  }

  const [saved] = await runBatch(env, [
    {
      sql: "SELECT post_id FROM post_bookmarks WHERE user_id = ? ORDER BY post_id",
      args: [me.id],
    },
  ]);
  return json({
    ok: true,
    post_id: postId,
    bookmarked,
    bookmarked_post_ids: saved.rows.map((row) => badgeCount(row.post_id)),
  });
}

/**
 * [owner]-only: toggle the feed's single pinned post.
 *
 * Pinning clears every other pin first, so `posts` can never carry two pinned
 * rows; pressing the action again on the pinned post unpins it.
 */
async function pinPost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail("only an [owner] or [mod] can pin a post", 403, "forbidden");
  }
  // a suspension takes the power away with the voice
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) return fail("post_id is required");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, is_pinned FROM posts WHERE id = ?", args: [postId] },
  ]);
  const post = found.rows[0];
  if (!post) return fail("that post is already gone", 404);

  const pinned = badgeCount(post.is_pinned) === 1 ? 0 : 1;
  if (pinned) {
    await runWrite(env, [
      { sql: "UPDATE posts SET is_pinned = 0 WHERE is_pinned = 1" },
      { sql: "UPDATE posts SET is_pinned = 1 WHERE id = ?", args: [postId] },
    ]);
  } else {
    await runWrite(env, [
      { sql: "UPDATE posts SET is_pinned = 0 WHERE id = ?", args: [postId] },
    ]);
  }

  return json({ ok: true, post_id: postId, pinned });
}

async function deletePost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  // a suspended [mod] keeps no moderation power until the mute ends
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) return fail("post_id is required");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, user_id FROM posts WHERE id = ?", args: [postId] },
  ]);
  const post = found.rows[0];
  if (!post) return fail("that post is already gone", 404);

  // author, an appointed [mod], or the official account -- never anyone else
  if (Number(post.user_id) !== me.id && !isModeratorRow(me.row)) {
    return fail(
      "only the author, a [mod] or an [owner] can delete that post",
      403,
      "forbidden",
    );
  }

  // the thread and dedup rows go with the post, so no orphan or count
  // survives a deleted id
  await runWrite(env, [
    { sql: "DELETE FROM post_replies WHERE post_id = ?", args: [postId] },
    { sql: "DELETE FROM post_yanks WHERE post_id = ?", args: [postId] },
    { sql: "DELETE FROM posts WHERE id = ?", args: [postId] },
  ]);
  return json({ ok: true, deleted: postId });
}

/**
 * [owner] moderation: remove one account and everything it left behind.
 *
 * Only a row that already carries is_owner = 1 may call this, the owner can
 * never ban itself, and the [owner] account itself is never a target -- so the
 * one privileged account cannot be deleted through this door.
 */
async function banUser(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail("only an [owner] or [mod] can ban a user", 403, "forbidden");
  }
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const targetId = Number(body.user_id ?? body.target_id);
  if (!Number.isInteger(targetId) || targetId <= 0) return fail("user_id is required");
  if (targetId === me.id) {
    return fail("you cannot ban your own account", 403, "forbidden");
  }

  const [found] = await runBatch(env, [
    {
      // the passcode hash and github id come along: the banned handle keeps
      // one way to prove it is the real owner when it appeals
      sql: `SELECT id, username, is_owner, is_mod, passcode_hash, github_id
              FROM users WHERE id = ?`,
      args: [targetId],
    },
  ]);
  const target = found.rows[0];
  if (!target) return fail("no such user", 404);
  if (isOwnerRow(target)) return fail("cannot ban the [owner] account", 403, "forbidden");
  // a [mod] is a peer of the others: only the [owner] may remove one
  if (!isOwnerRow(me.row) && isModRow(target)) {
    return fail("a [mod] cannot ban another [mod]", 403, "forbidden");
  }

  // yank rows first (the target's own presses and every press on its posts),
  // then the posts, the friendship edges both ways, and the account: no orphan
  // rows are left pointing at a user or post id that no longer exists
  // a ban is permanent and public: the reason is required, so the record (and
  // the Wall of Shame) never says only "violated rules" because nobody asked
  const offeredReason = text(body.reason)
    .replace(/\s+/g, " ")
    .slice(0, BAN_REASON_MAX)
    .trim();
  if (!offeredReason) return fail("a ban reason is required", 400, "reason");
  const reason = await normalizeModReason(env, offeredReason, DEFAULT_BAN_REASON);
  // the wall is opt-in: a banned handle stays off it unless the operator says
  // otherwise, so a quiet ban still locks the handle for good
  const onWall = Number(body.on_wall_of_shame || 0) === 1 ? 1 : 0;
  await runWrite(env, [
    {
      // an append-only trail of who banned whom and why, which outlives both
      // the account and a later unban
      sql: `INSERT INTO mod_audit
              (actor_id, actor_username, action, target, reason)
            VALUES (?, ?, 'ban', ?, ?)`,
      args: [
        me.id,
        String(me.row.username || ""),
        String(target.username || "").toLowerCase(),
        reason,
      ],
    },
    {
      // the handle outlives the row: record it, who issued the ban, why, and
      // whether it is public, before the account is removed
      sql: `INSERT INTO banned_usernames
              (username, banned_by, reason, on_wall_of_shame, passcode_hash, github_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(username) DO NOTHING`,
      args: [
        String(target.username || "").toLowerCase(),
        isOwnerRow(me.row) ? "owner" : "mod",
        reason,
        onWall,
        String(target.passcode_hash || ""),
        badgeCount(target.github_id) || null,
      ],
    },
    {
      // every session token this account held stops matching (the row is
      // deleted next, so this only makes the revocation explicit)
      sql: "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
      args: [targetId],
    },
    {
      sql: `DELETE FROM post_yanks
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [targetId, targetId],
    },
    {
      sql: `DELETE FROM post_replies
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [targetId, targetId],
    },
    {
      sql: "DELETE FROM direct_messages WHERE sender_id = ? OR recipient_id = ?",
      args: [targetId, targetId],
    },
    { sql: "DELETE FROM posts WHERE user_id = ?", args: [targetId] },
    {
      sql: "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
      args: [targetId, targetId],
    },
    {
      sql: `DELETE FROM notifications
            WHERE user_id = ? OR actor_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [targetId, targetId, targetId],
    },
    {
      sql: `DELETE FROM post_bookmarks
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [targetId, targetId],
    },
    // the banned account leaves the room with its lines, so a ban is not
    // only a lock on the next sign-in
    { sql: "DELETE FROM chat_messages WHERE user_id = ?", args: [targetId] },
    { sql: "DELETE FROM users WHERE id = ?", args: [targetId] },
  ]);

  return json({ ok: true, banned: targetId });
}

/**
 * [owner]-only: lift a permanent handle ban, in case a ban was a mistake.
 */
async function unbanUsername(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail("only an [owner] or [mod] can unban a username", 403, "forbidden");
  }
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const handle = text(body.username).replace(/^@/, "").trim().toLowerCase();
  if (!handle) return fail("a username is required");

  const [found] = await runBatch(env, [
    {
      sql: "SELECT banned_by FROM banned_usernames WHERE username = ?",
      args: [handle],
    },
  ]);
  const entry = found.rows[0];
  if (!entry) return fail("that handle is not banned", 404);
  // a legacy row (no banned_by) is treated as an owner ban: the safe default
  const ownerBan = String(entry.banned_by || "owner") === "owner";
  if (ownerBan && !isOwnerRow(me.row)) {
    return fail("only an [owner] can lift an owner ban", 403, "forbidden");
  }

  const [result] = await runWrite(env, [
    { sql: "DELETE FROM banned_usernames WHERE username = ?", args: [handle] },
    // lifting the ban settles the pending appeal with it
    { sql: "DELETE FROM ban_appeals WHERE username = ?", args: [handle] },
  ]);
  if (!result.affected) return fail("that handle is not banned", 404);

  return json({ ok: true, username: handle });
}

/**
 * Whether the caller owns the banned handle it is appealing for.
 *
 * A ban keeps the passcode hash and the github id it was issued against, and
 * one of them must match: a correct passcode, or a live github token whose
 * verified account is the linked one. A legacy row with neither on file can
 * only be settled by a moderator directly.
 */
async function appealOwnerProof(entry, body) {
  const stored = String(entry?.passcode_hash || "");
  const passcode = typeof body.passcode === "string" ? body.passcode : "";
  if (stored && passcode && (await verifyPasscode(passcode, stored))) {
    return true;
  }

  const linked = badgeCount(entry?.github_id);
  const raw = typeof body.access_token === "string" ? body.access_token.trim() : "";
  if (linked > 0 && raw && raw.length <= GITHUB_TOKEN_MAX) {
    try {
      const profile = await githubProfile(raw);
      return badgeCount(profile.id) === linked;
    } catch (error) {
      // a rejected or unreachable github token is simply not proof
      return false;
    }
  }
  return false;
}

/**
 * Unauthenticated: a banned operator appeals their ban once.
 *
 * The handle must be locked, the caller must prove it owns that handle, and
 * the handle must not already have a pending appeal: a banned row can neither
 * be used as a public message board nor be spoken for by a stranger. The
 * message is sanitized, length-capped and screened like every other
 * submission; the appeal never unbans anyone by itself.
 */
async function submitAppeal(env, body) {
  const handle = text(body.username).replace(/^@/, "").trim().toLowerCase();
  if (!handle) return fail("a username is required");

  const [banned, pending] = await runBatch(env, [
    {
      sql: `SELECT username, passcode_hash, github_id FROM banned_usernames
             WHERE username = ?`,
      args: [handle],
    },
    { sql: "SELECT 1 FROM ban_appeals WHERE username = ?", args: [handle] },
  ]);
  const entry = banned.rows[0];
  if (!entry) return fail(APPEAL_NOT_BANNED_ERROR, 404);
  // only the banned handle's own owner may file its one appeal: the passcode
  // it was banned with, or the github account it was linked to. Without this
  // a stranger could speak for somebody else, or burn their only slot.
  if (!(await appealOwnerProof(entry, body))) {
    return fail(APPEAL_OWNER_ERROR, 403, "auth");
  }
  if (pending.rows.length) return fail(APPEAL_PENDING_ERROR, 409);

  const message = text(body.message)
    .replace(/\s+/g, " ")
    .slice(0, APPEAL_MESSAGE_MAX)
    .trim();
  if (!message) return fail(APPEAL_REQUIRED_ERROR);
  const blocked = await blockedSubmission(env, message);
  if (blocked) return blocked;

  const [result] = await runWrite(env, [
    {
      sql: "INSERT OR IGNORE INTO ban_appeals (username, message) VALUES (?, ?)",
      args: [handle, message],
    },
  ]);
  if (!result.affected) return fail(APPEAL_PENDING_ERROR, 409);
  return json({ ok: true, username: handle });
}

/**
 * [owner]/[mod]-only: approve an appeal (unban, with the usual provenance
 * check) or dismiss it while keeping the handle locked.
 */
async function resolveAppeal(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail(
      "only an [owner] or [mod] can resolve a ban appeal",
      403,
      "forbidden",
    );
  }

  const handle = text(body.username).replace(/^@/, "").trim().toLowerCase();
  if (!handle) return fail("a username is required");

  const [pending] = await runBatch(env, [
    { sql: "SELECT 1 FROM ban_appeals WHERE username = ?", args: [handle] },
  ]);
  if (!pending.rows.length) return fail(APPEAL_MISSING_ERROR, 404);

  if (Number(body.approve || 0) !== 1) {
    await runWrite(env, [
      { sql: "DELETE FROM ban_appeals WHERE username = ?", args: [handle] },
    ]);
    return json({ ok: true, username: handle, approved: 0 });
  }

  // approving is a real unban, so it follows the same provenance rule
  const [found] = await runBatch(env, [
    {
      sql: "SELECT banned_by FROM banned_usernames WHERE username = ?",
      args: [handle],
    },
  ]);
  const entry = found.rows[0];
  if (!entry) return fail("that handle is not banned", 404);
  const ownerBan = String(entry.banned_by || "owner") === "owner";
  if (ownerBan && !isOwnerRow(me.row)) {
    return fail("only an [owner] can lift an owner ban", 403, "forbidden");
  }

  const [result] = await runWrite(env, [
    { sql: "DELETE FROM banned_usernames WHERE username = ?", args: [handle] },
    { sql: "DELETE FROM ban_appeals WHERE username = ?", args: [handle] },
  ]);
  if (!result.affected) return fail("that handle is not banned", 404);
  return json({ ok: true, username: handle, approved: 1 });
}

/**
 * [owner]/[mod]-only: mute one operator for a while instead of banning them.
 *
 * The row stays and keeps its handle, so the mute expires on its own; only the
 * five write endpoints consult it. It never touches banned_usernames, so a
 * suspended operator never appears on the Wall of Shame.
 */
async function suspendUser(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail(
      "only an [owner] or [mod] can suspend a user",
      403,
      "forbidden",
    );
  }

  const handle = text(body.username)
    .replace(/^@/, "")
    .trim()
    .toLowerCase();
  if (!handle) return fail("a username is required");

  const [found] = await runBatch(env, [
    {
      sql: "SELECT id, username, is_owner, is_mod FROM users WHERE username = ? COLLATE NOCASE",
      args: [handle],
    },
  ]);
  const target = found.rows[0];
  if (!target) return fail("no such user", 404);
  const targetId = badgeCount(target.id);
  if (targetId === me.id) {
    return fail("you cannot suspend your own account", 403, "forbidden");
  }
  if (isOwnerRow(target)) {
    return fail("cannot suspend the [owner] account", 403, "forbidden");
  }
  // a [mod] is a peer of the others: only the [owner] may mute one
  if (!isOwnerRow(me.row) && isModRow(target)) {
    return fail("a [mod] cannot suspend another [mod]", 403, "forbidden");
  }

  const minutes = Number(body.duration_minutes ?? body.minutes);
  if (!Number.isInteger(minutes) || minutes <= 0) {
    return fail("suspension length must be a positive number of minutes");
  }
  if (minutes > SUSPEND_MAX_MINUTES) {
    return fail("a suspension may last at most 365 days");
  }
  const reason = await normalizeModReason(
    env,
    body.reason,
    DEFAULT_SUSPEND_REASON,
  );
  const until = nowSeconds() + minutes * 60;

  await runWrite(env, [
    {
      sql: "UPDATE users SET suspended_until = ?, suspend_reason = ? WHERE id = ?",
      args: [until, reason, targetId],
    },
  ]);

  return json({
    ok: true,
    username: String(target.username || "").toLowerCase(),
    suspended_until: until,
    suspend_reason: reason,
    duration_minutes: minutes,
  });
}

/** [owner]/[mod]: lift a timed suspension before it expires. */
async function unsuspendUser(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail(
      "only an [owner] or [mod] can unsuspend a user",
      403,
      "forbidden",
    );
  }

  const handle = text(body.username)
    .replace(/^@/, "")
    .trim()
    .toLowerCase();
  if (!handle) return fail("a username is required");

  const [found] = await runBatch(env, [
    {
      sql: "SELECT id, username, suspended_until FROM users WHERE username = ? COLLATE NOCASE",
      args: [handle],
    },
  ]);
  const target = found.rows[0];
  if (!target) return fail("no such user", 404);
  if (suspensionRemaining(target) <= 0) {
    return fail("that operator is not suspended", 404);
  }

  await runWrite(env, [
    {
      sql: "UPDATE users SET suspended_until = 0, suspend_reason = '' WHERE id = ?",
      args: [badgeCount(target.id)],
    },
  ]);

  return json({ ok: true, username: String(target.username || "").toLowerCase() });
}

/**
 * [owner]-only: append one custom lowercase badge to another operator's row.
 *
 * Built-in badges are earned from activity and cannot be handed out, so a
 * grant is limited to validated custom names; the list lives comma-separated
 * in users.extra_badges and is rewritten whole.
 */
async function grantBadge(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isOwnerRow(me.row)) {
    return fail("only an [owner] can grant a badge", 403, "forbidden");
  }
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const targetId = Number(body.user_id ?? body.target_id);
  if (!Number.isInteger(targetId) || targetId <= 0) return fail("user_id is required");

  const name = String(body.badge || "").trim().toLowerCase();
  if (!CUSTOM_BADGE_RE.test(name)) {
    return fail("badge must be 1-24 chars: a-z, 0-9, _ or -");
  }
  if (RESERVED_BADGES.has(name)) return fail("that badge is earned, not granted");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, extra_badges FROM users WHERE id = ?", args: [targetId] },
  ]);
  const target = found.rows[0];
  if (!target) return fail("no such user", 404);

  const remove =
    body.remove === true || body.remove === 1 || body.remove === "1";
  let extras = parseExtraBadges(target.extra_badges);
  if (remove) {
    if (!extras.includes(name)) {
      return fail("that operator does not hold that badge", 404);
    }
    extras = extras.filter((item) => item !== name);
    await runWrite(env, [
      {
        sql: "UPDATE users SET extra_badges = ? WHERE id = ?",
        args: [extras.join(","), targetId],
      },
    ]);
  } else if (!extras.includes(name)) {
    if (extras.length >= MAX_CUSTOM_BADGES) {
      return fail(`that operator already holds ${MAX_CUSTOM_BADGES} custom badges`);
    }
    extras.push(name);
    await runWrite(env, [
      {
        sql: "UPDATE users SET extra_badges = ? WHERE id = ?",
        args: [extras.join(","), targetId],
      },
    ]);
  }

  const [again] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [targetId] },
  ]);
  return json({ ok: true, user: publicUser(again.rows[0]) });
}

/**
 * [owner]-only: appoint or dismiss one [mod].
 *
 * The [owner] account itself is never a target: it already moderates through
 * is_owner, and a second flag on it would blur which role granted what.
 */
async function setMod(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isOwnerRow(me.row)) {
    return fail("only an [owner] can change moderator status", 403, "forbidden");
  }
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const targetId = Number(body.user_id ?? body.target_id);
  if (!Number.isInteger(targetId) || targetId <= 0) return fail("user_id is required");
  const promote = body.is_mod === true || body.is_mod === 1 || body.is_mod === "1";

  const [found] = await runBatch(env, [
    {
      sql: "SELECT id, username, is_owner FROM users WHERE id = ?",
      args: [targetId],
    },
  ]);
  const target = found.rows[0];
  if (!target) return fail("no such user", 404);
  if (isOwnerRow(target)) {
    return fail("the [owner] account cannot be a moderator", 403, "forbidden");
  }

  const writes = [
    {
      sql: "UPDATE users SET is_mod = ? WHERE id = ?",
      args: [promote ? 1 : 0, targetId],
    },
  ];
  if (!promote) {
    // a demotion revokes the target's live sessions, so a token minted while
    // they were a [mod] cannot keep its moderation powers
    writes.push({
      sql: "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
      args: [targetId],
    });
  }
  await runWrite(env, writes);

  const [again] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [targetId] },
  ]);
  return json({ ok: true, user: publicUser(again.rows[0]) });
}

/** Add one comment to a post: sanitized, filtered and rate-limited. */
async function createReply(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`reply:${me.id}`, REPLY_RATE);
  if (!limited.ok) return tooMany(limited, "replies");

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) return fail("post_id is required");

  const replyBody = text(body.body);
  if (!replyBody) return fail("a reply is required");
  if (replyBody.length > MAX_REPLY) {
    return fail(`a reply must be under ${MAX_REPLY} chars`);
  }
  const blocked = await blockedSubmission(env, replyBody);
  if (blocked) return blocked;

  const [found] = await runBatch(env, [
    { sql: "SELECT id, user_id FROM posts WHERE id = ?", args: [postId] },
  ]);
  const post = found.rows[0];
  if (!post) return fail("that post is already gone", 404);

  const [inserted] = await runWrite(env, [
    {
      sql: `INSERT INTO post_replies (post_id, user_id, body, created_at)
            VALUES (?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [postId, me.id, replyBody],
    },
  ]);
  const replyId = inserted.lastInsertRowId;
  await notifyAlert(env, post.user_id, me.id, "reply", postId, replyBody);
  // a reply is a post too: an @mention in it alerts the same way
  await notifyMentions(env, me.id, postId, replyBody, replyBody);
  await touchPresence(env, me, "replying");
  const [again] = await runBatch(env, [
    {
              sql: `SELECT r.*, u.username, u.accent_color
                FROM post_replies r JOIN users u ON u.id = r.user_id
               WHERE r.id = ?`,
        args: [replyId],
    },
  ]);
  return json({ ok: true, reply: again.rows[0] || null });
}

/** Remove one reply: its author, or an [owner], and nobody else. */
async function deleteReply(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const replyId = Number(body.reply_id);
  if (!Number.isInteger(replyId) || replyId <= 0) return fail("reply_id is required");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, user_id FROM post_replies WHERE id = ?", args: [replyId] },
  ]);
  const reply = found.rows[0];
  if (!reply) return fail("that reply is already gone", 404);
  if (Number(reply.user_id) !== me.id && !isModeratorRow(me.row)) {
    return fail(
      "only the author, a [mod] or an [owner] can delete that reply",
      403,
      "forbidden",
    );
  }

  await runWrite(env, [
    { sql: "DELETE FROM post_replies WHERE id = ?", args: [replyId] },
  ]);
  return json({ ok: true, deleted: replyId });
}

/** Send one private message: sanitized, filtered and rate-limited. */
async function sendDm(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`dm:${me.id}`, DM_RATE);
  if (!limited.ok) return tooMany(limited, "messages");

  let recipientId = Number(body.recipient_id);
  const byId = Number.isInteger(recipientId) && recipientId > 0;
  if (!byId) {
    const handle = text(body.username).replace(/^@/, "").toLowerCase();
    if (!handle) return fail("a recipient is required");
    const [found] = await runBatch(env, [
      {
        sql: "SELECT id FROM users WHERE username = ? COLLATE NOCASE",
        args: [handle],
      },
    ]);
    recipientId = found.rows[0] ? badgeCount(found.rows[0].id) : 0;
  }
  if (!recipientId) return fail("no such operator", 404);
  if (recipientId === me.id) return fail("you cannot message yourself");
  if (byId) {
    // a numeric id proves nothing on its own: it must name a real row, so no
    // message is ever stored against an id that does not exist
    const [exists] = await runBatch(env, [
      { sql: "SELECT id FROM users WHERE id = ?", args: [recipientId] },
    ]);
    if (!exists.rows[0]) return fail("no such operator", 404);
  }

  const dmBody = text(body.body);
  if (!dmBody) return fail("a message is required");
  if (dmBody.length > MAX_DM) {
    return fail(`a message must be under ${MAX_DM} chars`);
  }
  const blocked = await blockedSubmission(env, dmBody);
  if (blocked) return blocked;

  const [inserted] = await runWrite(env, [
    {
      sql: `INSERT INTO direct_messages
              (sender_id, recipient_id, body, is_read, created_at)
            VALUES (?, ?, ?, 0, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [me.id, recipientId, dmBody],
    },
  ]);
  return json({
    ok: true,
    id: inserted.lastInsertRowId,
    recipient_id: recipientId,
  });
}

/** Mark the signed-in operator's own alerts as read; nobody else's. */
async function markAlertsRead(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const limited = rateLimit(`markalerts:${me.id}`, MARK_READ_LIMIT);
  if (!limited.ok) return tooMany(limited, "alert reads");

  const [result] = await runWrite(env, [
    {
      sql: "UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0",
      args: [me.id],
    },
  ]);
  return json({ ok: true, marked: result.affected });
}

/** Mark the signed-in operator's received messages as read. */
async function markDmsRead(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const limited = rateLimit(`markread:${me.id}`, MARK_READ_LIMIT);
  if (!limited.ok) return tooMany(limited, "inbox reads");

  const [result] = await runWrite(env, [
    {
      sql: "UPDATE direct_messages SET is_read = 1 WHERE recipient_id = ? AND is_read = 0",
      args: [me.id],
    },
  ]);
  return json({ ok: true, marked: result.affected });
}

/**
 * Self-serve account deletion: only ever the signed-in operator's own row.
 *
 * The session token is the identity, so a client-supplied user_id or username
 * is ignored. The [owner] account cannot leave through this door, and the
 * handle is not added to banned_usernames: it may register again later.
 */
async function deleteAccount(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (isOwnerRow(me.row)) {
    return fail("Owner account cannot be deleted from the client.", 403, "forbidden");
  }
  // erasing the account is the most destructive action there is: a stolen
  // session token alone must not be able to do it
  const stepUp = await requireStepUp(env, me, body);
  if (stepUp.error) return stepUp.error;

  // yanks and replies first, then messages and friendship edges, then the
  // posts, and finally the row: nothing is left pointing at a deleted id
  await runWrite(env, [
    {
      sql: `DELETE FROM post_yanks
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [me.id, me.id],
    },
    {
      sql: `DELETE FROM post_replies
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [me.id, me.id],
    },
    {
      sql: "DELETE FROM direct_messages WHERE sender_id = ? OR recipient_id = ?",
      args: [me.id, me.id],
    },
    {
      sql: "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
      args: [me.id, me.id],
    },
    {
      // alerts this operator received, raised, or earned on a post that is
      // about to disappear: none may outlive the ids they point at
      sql: `DELETE FROM notifications
            WHERE user_id = ? OR actor_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [me.id, me.id, me.id],
    },
    {
      sql: `DELETE FROM post_bookmarks
            WHERE user_id = ?
               OR post_id IN (SELECT id FROM posts WHERE user_id = ?)`,
      args: [me.id, me.id],
    },
    { sql: "DELETE FROM posts WHERE user_id = ?", args: [me.id] },
    // a deleted account leaves no chat line behind: the room is public, and
    // the handle is free to register again
    { sql: "DELETE FROM chat_messages WHERE user_id = ?", args: [me.id] },
    { sql: "DELETE FROM users WHERE id = ?", args: [me.id] },
  ]);

  return json({ ok: true, deleted: me.id });
}

/**
 * Revoke every session token this operator holds.
 *
 * Bumping token_version invalidates the caller's own token too, which is the
 * point: a copy that leaked somewhere else cannot outlive a clean sign-out.
 */
async function logout(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  await runWrite(env, [
    {
      sql: "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
      args: [me.id],
    },
  ]);
  return json({ ok: true });
}

/**
 * One-time [owner] bootstrap: the signed-in operator presents the value of the
 * ENAID_OWNER_BOOTSTRAP secret. Nothing happens when the secret is unset, so a
 * deployment that does not want this door simply keeps it closed.
 */
async function bootstrapOwner(env, body, request) {
  const secret = ownerBootstrapSecret(env);
  if (!secret) {
    return fail("owner bootstrap is not configured", 403, "forbidden");
  }
  if (request) {
    const limited = rateLimit(
      `bootstrap:${await clientIp(request, env)}`,
      BOOTSTRAP_LIMIT,
    );
    if (!limited.ok) return tooMany(limited, "bootstrap attempts");
  }

  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const offered = typeof body.bootstrap === "string" ? body.bootstrap : "";
  if (!offered || !constantTimeEqual(offered, secret)) {
    return fail("invalid bootstrap token", 403, "forbidden");
  }

  // one owner is the whole point of this door: once a row carries the role the
  // secret can never promote a second account, so a leaked bootstrap value is
  // worthless from then on
  const [owners] = await runBatch(env, [
    { sql: "SELECT id FROM users WHERE is_owner = 1 LIMIT 1" },
  ]);
  if (owners.rows.length && !isOwnerRow(me.row)) {
    return fail("owner bootstrap is already complete", 409, "conflict");
  }

  if (!isOwnerRow(me.row)) {
    await runWrite(env, [
      { sql: "UPDATE users SET is_owner = 1 WHERE id = ?", args: [me.id] },
    ]);
  }
  const [again] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [me.id] },
  ]);
  const row = again.rows[0];
  if (!row) return fail("no such user", 404);

  return json({
    ok: true,
    user: {
      ...privateUser(row),
      badges: computeBadges(row, emptyStats(), new Set()),
    },
  });
}

// --------------------------------------------------------------------- chat

/**
 * A chat write in one transaction that never bumps the shared feed version.
 *
 * A chat line is not a feed change, so another terminal must not reload the
 * feed because somebody typed. The chat id lives in its own state_meta column.
 */
async function runChatWrite(env, statements) {
  const results = await runBatch(env, [
    { sql: "BEGIN" },
    ...statements,
    { sql: "COMMIT" },
  ]);
  return results.slice(1, 1 + statements.length);
}

/**
 * [ CHAT ] read: the newest CHAT_DEFAULT rows, or only what a client has not
 * seen yet, plus who is online right now.
 *
 * The window is bounded on both sides: a cold poll reads at most fifty rows,
 * an incremental poll reads at most the few ids after the caller's stamp, and
 * one extra row tells the client where the window now starts.
 */
async function getChat(env, body = {}, request = null) {
  if (request) {
    const limited = rateLimit(
      `chatread:${await clientIp(request, env)}`,
      CHAT_READ_LIMIT,
    );
    if (!limited.ok) return tooMany(limited, "chat reads");
  }

  let sinceId = Number(body?.since_id ?? 0);
  if (!Number.isSafeInteger(sinceId) || sinceId < 0) sinceId = 0;
  const incremental = sinceId > 0;

  const [messages, online, window] = await runBatch(env, [
    incremental
      ? {
          sql: `SELECT * FROM chat_messages WHERE id > ?
                 ORDER BY id ASC LIMIT ${CHAT_KEEP}`,
          args: [sinceId],
        }
      : { sql: `SELECT * FROM chat_messages ORDER BY id DESC LIMIT ${CHAT_DEFAULT}` },
    {
      // presence is the age of the last heartbeat, never a stored flag; an
      // operator who chose `offline` is not in the room even if a stale
      // heartbeat is still inside the window
      sql: `SELECT id, username, is_owner, is_mod FROM users
             WHERE last_seen_at >= unixepoch() - ?
               AND LOWER(COALESCE(status, '')) <> 'offline'
             ORDER BY username COLLATE NOCASE LIMIT ${USERS_LIMIT}`,
      args: [CHAT_ONLINE_SECONDS],
    },
    {
      sql: `SELECT COALESCE(MIN(id), 0) AS oldest,
                   COALESCE(MAX(id), 0) AS newest
              FROM chat_messages`,
    },
  ]);

  const rows = messages.rows.map(chatMessage);
  // the cold read came newest-first so the LIMIT kept the newest rows; the
  // client always renders oldest-to-newest
  if (!incremental) rows.reverse();
  const oldest = badgeCount(window.rows[0]?.oldest);
  const newest = badgeCount(window.rows[0]?.newest);

  return json({
    ok: true,
    messages: rows,
    online: online.rows.map((row) => ({
      id: badgeCount(row.id),
      username: String(row.username || ""),
      role: chatRole(row),
    })),
    last_id: newest,
    oldest_id: oldest,
    // the caller's stamp fell behind the window, so its buffer has a hole and
    // the client should reload the last fifty rows instead of appending
    missed: incremental && oldest > 0 && sinceId + 1 < oldest,
  });
}

/**
 * [ CHAT ] write: one line, sanitized, filtered, cooled down and pruned back to
 * the newest CHAT_KEEP rows in the same transaction.
 *
 * "/me waves" becomes an emote (is_action = 1) with the same checks, so an
 * action can never carry what a plain line may not.
 */
async function sendChat(env, body = {}, request = null) {
  const me = await currentUser(env, body?.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");

  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`chat:${me.id}`, CHAT_RATE);
  if (!limited.ok) return tooMany(limited, "chat messages");

  // newlines and runs of spaces collapse: a chat line is one line
  const offered = text(body?.body).replace(/\s+/g, " ").trim();
  if (!offered) return fail("a message is required");

  let isAction = 0;
  let message = offered;
  if (/^\/me(\s|$)/i.test(offered)) {
    message = offered.slice(CHAT_ACTION.length).trim();
    isAction = 1;
    if (!message) return fail("say what you are doing after /me");
  } else if (offered.startsWith("/")) {
    return fail("unknown chat command");
  }
  if (message.length > MAX_CHAT) {
    return fail(`a chat message must be under ${MAX_CHAT} chars`);
  }

  const blocked = await blockedSubmission(env, message);
  if (blocked) return blocked;

  // two cooldowns, checked only once the line is good: a refused line must not
  // spend the caller's slot. One handle cannot flood, and one address cannot
  // post as ten accounts at once.
  const waits = [chatCooldown(`chat:${me.id}`)];
  const address = request ? await clientIp(request, env) : "";
  if (address) waits.push(chatCooldown(`chatip:${address}`));
  const wait = Math.max(...waits);
  if (wait > 0) {
    return tooMany(
      { retryAfter: Math.max(1, Math.ceil(wait / 1000)) },
      "chat messages",
    );
  }

  const [inserted] = await runChatWrite(env, [
    {
      sql: `INSERT INTO chat_messages
              (user_id, username, role, body, is_action, created_at)
            VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [
        me.id,
        String(me.row.username || ""),
        chatRole(me.row),
        message,
        isAction,
      ],
    },
    {
      // the table never grows past the window: everything at or before
      // max(id) - CHAT_KEEP leaves in the same transaction that added the row
      sql: `DELETE FROM chat_messages
             WHERE id <= (SELECT MAX(id) - ? FROM chat_messages)`,
      args: [CHAT_KEEP],
    },
    {
      sql: `UPDATE state_meta
               SET last_chat_id = (SELECT COALESCE(MAX(id), 0) FROM chat_messages)
             WHERE id = 1`,
    },
  ]);

  const messageId = badgeCount(inserted.lastInsertRowId);
  await touchPresence(env, me, "chatting");

  return json({
    ok: true,
    message: {
      id: messageId,
      user_id: me.id,
      username: String(me.row.username || ""),
      role: chatRole(me.row),
      body: message,
      is_action: isAction,
      created_at: chatStamp(),
    },
  });
}

/**
 * [ CHAT ] moderation: a [mod] or [owner] removes one line, and the removal is
 * written to mod_audit so the trail outlives the message.
 */
async function deleteChatMessage(env, body = {}) {
  const me = await currentUser(env, body?.token);
  if (!me) return fail("sign in again: session token rejected", 401, "auth");
  if (!isModeratorRow(me.row)) {
    return fail(
      "only a [mod] or an [owner] can delete a chat message",
      403,
      "forbidden",
    );
  }
  // a suspended [mod] cannot moderate chat until the mute ends
  const suspended = suspensionResponse(me.row);
  if (suspended) return suspended;

  const limited = rateLimit(`chatmod:${me.id}`, CHAT_MOD_LIMIT);
  if (!limited.ok) return tooMany(limited, "chat removals");

  const messageId = Number(body.message_id ?? body.id);
  if (!Number.isInteger(messageId) || messageId <= 0) {
    return fail("message_id is required");
  }

  const [found] = await runBatch(env, [
    {
      sql: "SELECT id, username, body FROM chat_messages WHERE id = ?",
      args: [messageId],
    },
  ]);
  const message = found.rows[0];
  if (!message) return fail("that message is already gone", 404);

  const reason = await normalizeModReason(
    env,
    text(body.reason).replace(/\s+/g, " ").slice(0, BAN_REASON_MAX),
    "chat moderation",
  );

  await runChatWrite(env, [
    { sql: "DELETE FROM chat_messages WHERE id = ?", args: [messageId] },
    {
      sql: `INSERT INTO mod_audit
              (actor_id, actor_username, action, target, reason)
            VALUES (?, ?, 'chat_delete', ?, ?)`,
      args: [
        me.id,
        String(me.row.username || ""),
        `#${messageId} @${String(message.username || "")}`.slice(0, 120),
        reason,
      ],
    },
  ]);

  return json({ ok: true, deleted: messageId });
}

// -------------------------------------------------------------------- routes

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      // No CORS headers, so a browser preflight has nothing to succeed against.
      return fail("browser preflight is not supported", 405, "method", {
        allow: "POST",
      });
    }
    if (request.method === "GET") {
      return json({ ok: true, service: "enaid-relay", actions: [...ACTIONS] });
    }
    if (request.method !== "POST") {
      return fail("POST only", 405);
    }

    const declared = Number(request.headers.get("content-length") || 0);
    if (declared > MAX_BODY_BYTES) {
      return fail("request body too large", 413, "payload");
    }

    let body;
    try {
      const raw = await request.text();
      if (encoder.encode(raw).length > MAX_BODY_BYTES) {
        return fail("request body too large", 413, "payload");
      }
      body = JSON.parse(raw || "{}");
    } catch (error) {
      return fail("invalid JSON body");
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return fail("invalid JSON body");
    }

    const action = body.action;
    if (!ACTIONS.has(action)) return fail("unknown action", 404);

    // throttled before any work: an attacker gets nowhere without the database
    if (action === "login_or_register") {
      const limited = rateLimit(
        `login:${await clientIp(request, env)}`,
        LOGIN_LIMIT,
      );
      if (!limited.ok) return tooMany(limited, "sign-in attempts");
    }
    // an appeal is unauthenticated, so the per-IP cap is its only speed bump
    if (action === "submit_appeal") {
      const limited = rateLimit(
        `appeal:${await clientIp(request, env)}`,
        APPEAL_LIMIT,
      );
      if (!limited.ok) return tooMany(limited, "appeals");
    }

    try {
      await ensureSchema(env);
      switch (action) {
        case "login_or_register":
          return await loginOrRegister(env, body, request);
        case "github_login":
          return await githubLogin(env, body, request);
        case "link_github":
          return await linkGithub(env, body);
        case "get_state":
          return await getState(env, body, request);
        case "profile_stats":
          return await profileStats(env, body);
        case "create_post":
          return await createPost(env, body);
        case "update_profile":
          return await updateProfile(env, body);
        case "delete_account":
          return await deleteAccount(env, body);
        case "toggle_friend":
          return await toggleFriend(env, body);
        case "yank_post":
          return await yankPost(env, body);
        case "toggle_bookmark":
          return await toggleBookmark(env, body);
        case "pin_post":
          return await pinPost(env, body);
        case "delete_post":
          return await deletePost(env, body);
        case "ban_user":
          return await banUser(env, body);
        case "unban_username":
          return await unbanUsername(env, body);
        case "submit_appeal":
          return await submitAppeal(env, body);
        case "resolve_appeal":
          return await resolveAppeal(env, body);
        case "suspend_user":
          return await suspendUser(env, body);
        case "unsuspend_user":
          return await unsuspendUser(env, body);
        case "grant_badge":
          return await grantBadge(env, body);
        case "set_mod":
          return await setMod(env, body);
        case "create_reply":
          return await createReply(env, body);
        case "delete_reply":
          return await deleteReply(env, body);
        case "get_chat":
          return await getChat(env, body, request);
        case "send_chat":
          return await sendChat(env, body, request);
        case "delete_chat_message":
          return await deleteChatMessage(env, body);
        case "send_dm":
          return await sendDm(env, body);
        case "mark_dms_read":
          return await markDmsRead(env, body);
        case "mark_alerts_read":
          return await markAlertsRead(env, body);
        case "logout":
          return await logout(env, body);
        case "bootstrap_owner":
          return await bootstrapOwner(env, body, request);
        case "begin_totp_setup":
          return await beginTotpSetup(env, body);
        case "confirm_totp_setup":
          return await confirmTotpSetup(env, body);
        case "disable_totp":
          return await disableTotp(env, body);
        default:
          return fail("unknown action", 404);
      }
    } catch (error) {
      // Turso's words describe our schema and our infrastructure, so they go
      // to the log, never to the caller
      console.error("enaid relay failure", error?.message || error);
      return fail("relay is having trouble, try again", 500, "relay");
    }
  },
};

// pure badge helpers, exported so the relay's tests can exercise them
export {
  BADGE_ORDER,
  BADGE_PRIORITY,
  base32Decode,
  base32Encode,
  beginTotpSetup,
  clientIp,
  computeBadges,
  confirmTotpSetup,
  consumeBackupCode,
  disableTotp,
  hashBackupCode,
  totpBackupCodes,
  totpCode,
  totpUri,
  verifyTotp,
  createPost,
  createReply,
  deleteAccount,
  deletePost,
  deleteChatMessage,
  deleteReply,
  dmConversations,
  getChat,
  sendChat,
  getState,
  profileStats,
  githubLogin,
  grantBadge,
  linkGithub,
  banUser,
  bootstrapOwner,
  hasBlockedContent,
  hashPasscode,
  isReservedHandle,
  loginOrRegister,
  logout,
  passcodeNeedsRehash,
  verifyPasscode,
  clearWordListCache,
  markAlertsRead,
  markDmsRead,
  normalizeForFilter,
  parseExtraBadges,
  pinPost,
  resetChatLimits,
  resetStateCache,
  sendDm,
  setMod,
  submitAppeal,
  resolveAppeal,
  suspendUser,
  toggleBookmark,
  toggleFriend,
  unbanUsername,
  unsuspendUser,
  unsafeProgramCode,
  updateProfile,
  yankPost,
};
