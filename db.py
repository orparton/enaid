# Copyright (C) 2026 Pronotra Entertainment
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Persistence for enaid: public relay, direct Turso, or offline SQLite.

Three modes behind one async API:

* **relay**  -- ``ENAID_API_URL`` points at the Cloudflare Worker in ``relay/``.
  The worker holds the Turso credentials, so the public repo holds none. With
  nothing configured at all, this is what a fresh clone uses: ``DEFAULT_API_URL``
  is the public relay, so ``python main.py`` joins the shared network out of
  the box.
* **turso**  -- ``TURSO_DB_URL`` + ``TURSO_AUTH_TOKEN`` speak to Turso's HTTP
  ``/v2/pipeline`` endpoint directly. Pure HTTP: no libsql, no C compiler.
* **sqlite** -- ``ENAID_OFFLINE=1``: a local ``enaid.db``, exactly as before.

Every method the UI calls is a coroutine. The offline backend finishes without
awaiting anything, and the networked ones await ``httpx``, so a slow round trip
never freezes Textual's event loop.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import sqlite3
import ssl
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote, urlsplit

try:  # the offline backend works even without httpx installed
    import httpx
except ImportError:  # pragma: no cover - exercised only on bare installs
    httpx = None  # type: ignore[assignment]

try:  # managed Windows/macOS networks install their own root CA in the OS store
    import truststore
except ImportError:  # pragma: no cover - truststore is optional
    truststore = None  # type: ignore[assignment]


def ssl_verify() -> Any:
    """The OS certificate store when truststore is installed, else httpx's own.

    Corporate and school machines on Windows and macOS put their TLS-inspecting
    root CA in the operating system store, which the bundled certifi list does
    not carry. Falling back to True keeps a bare install working.
    """
    if truststore is None:  # pragma: no cover - depends on the install
        return True
    try:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # pragma: no cover - a store truststore cannot open
        return True


def _httpx_client(timeout: float, connect: float | None = None) -> Any:
    """One outbound client: the OS trust store, and HTTP/1.1 only.

    HTTP/2 stays off on purpose: some managed proxies drop the h2 upgrade, and
    the relay gains nothing from multiplexing one request at a time.

    ``connect`` caps only the TCP/TLS handshake, so a blocked host is given up
    on quickly while a relay that did answer still gets the full ``timeout`` to
    finish the request.
    """
    limits = httpx.Timeout(timeout, connect=timeout if connect is None else connect)
    return httpx.AsyncClient(timeout=limits, verify=ssl_verify(), http2=False)


# The only failures that mean "this host never got the request". Anything else
# -- a read timeout above all -- may have been delivered and acted on.
if httpx is not None:  # pragma: no branch - relay mode needs httpx
    RETRYABLE_CONNECT_ERRORS: tuple[type[BaseException], ...] = (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ProxyError,
    )
else:  # pragma: no cover - relay mode refuses to start without httpx
    RETRYABLE_CONNECT_ERRORS = ()

PACKAGE_DIR = Path(__file__).resolve().parent
DB_PATH = PACKAGE_DIR / "enaid.db"
SCHEMA_PATH = PACKAGE_DIR / "schema.sql"

HANDLE_RE = re.compile(r"^[a-z0-9_-]{3,16}$")
HANDLE_RULE = "handle must be 3-16 chars: a-z, 0-9, _ or -"
ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# A custom status is free text, one line. Empty clears it.
MAX_STATUS = 80
# Live presence is derived from the heartbeat above, never stored as a flag: a
# row is online for 45s after last_seen_at, idle until five minutes, offline
# after that. The client refreshes last_seen_at at most once per 30s, so a
# five-second poll still costs one write every half minute.
PRESENCE_ONLINE_SECONDS = 45
PRESENCE_IDLE_SECONDS = 300
HEARTBEAT_SECONDS = 30
# Newest alerts kept per operator; the oldest rows are pruned on every insert.
ALERT_LIMIT = 50
ALERT_KINDS = ("reply", "yank", "mention", "friend")
SNIPPET_MAX = 80
PASSCODE_MIN = 6
PASSCODE_MAX = 128
# 30,000 rounds keeps PBKDF2 inside the Workers free-tier CPU budget; workerd
# accepts up to 100,000, so hashes made with a higher count still verify.
PBKDF2_ITERATIONS = 30_000
PBKDF2_PREFIX = "pbkdf2_sha256"
COMMON_PASSCODES = frozenset(
    {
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
    }
)
WEAK_PASSCODE_ERROR = (
    "Choose a stronger passcode (cannot match username or common passwords)."
)
_PBKDF2_MAX_ITERATIONS = 1_000_000
FEED_LIMIT = 60
MAX_REPLY = 500
MAX_DM = 1000
# A post's payload ceiling: a program or an art file can be a whole file, a
# random note stays short. The relay enforces the same two numbers, and the
# message is worded identically on both sides.
MAX_PROGRAM_POST = 16_000
MAX_RANDOM_POST = 2_000
# Optional RFC 6238 two-factor for passcode accounts: HMAC-SHA1 over a
# 30-second counter, six digits, one step of drift either way. The `users`
# columns hold the base32 secret, whether setup was confirmed, the SHA-256 of
# five single-use backup codes (comma separated), and the last counter step a
# code was accepted for, which is what blocks a replayed code.
TOTP_STEP_SECONDS = 30
TOTP_DIGITS = 6
TOTP_DRIFT_STEPS = 1
TOTP_SECRET_BYTES = 20
TOTP_BACKUP_CODES = 5
TOTP_BACKUP_CODE_LENGTH = 8
# no 0/1/i/l/o: a backup code is read off a screen and typed by hand
TOTP_BACKUP_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
TOTP_ISSUER = "enaid"
TOTP_REQUIRED_ERROR = (
    "2fa is enabled for that handle: enter the code from your authenticator"
)
TOTP_INVALID_ERROR = "invalid 2fa code"
TOTP_ALREADY_ON_ERROR = "2fa is already enabled -- disable it first"
TOTP_SETUP_FIRST_ERROR = "start 2fa setup first"
TOTP_NOT_ON_ERROR = "2fa is not enabled"
# A wrong code is an online guess at six digits, so the local backend keeps a
# speed bump close to the relay's: a few misses, then a wait.
TWO_FACTOR_ATTEMPT_LIMIT = 5
TWO_FACTOR_ATTEMPT_WINDOW = 60
_TOTP_RE = re.compile(r"^\d{6}$")
_two_factor_attempts: dict[str, list[float]] = {}
REPLY_LIMIT = 2000
DM_LIMIT = 500
# [ CHAT ] is one rolling window, not a history: the newest CHAT_KEEP rows
# survive and every send deletes the rest, so the table cannot grow into a
# Turso read bill. A cold read takes CHAT_DEFAULT rows, a poll only the ids it
# has not seen yet, and presence is two minutes wide.
MAX_CHAT = 280
CHAT_KEEP = 100
CHAT_DEFAULT = 50
CHAT_ONLINE_SECONDS = 120
CHAT_ONLINE_LIMIT = 100
# one line every 1.5s and twenty a minute: the numbers the relay enforces
CHAT_COOLDOWN_SECONDS = 1.5
CHAT_RATE_MAX = 20
CHAT_RATE_WINDOW = 60

TIME_FORMAT = "%Y-%m-%d %H:%M"
DEFAULT_ACCENT = "#7bd88f"
# New operators start with no bio at all; /e is where they write one.
NEW_OPERATOR_BIO = ""

# The public relay a fresh clone talks to when nothing is configured: the
# Cloudflare Worker in relay/, served on the orparton.com custom domain.
DEFAULT_API_URL = "https://enaid.orparton.com"
# Mirrors for networks that block orparton.com or *.workers.dev (many school
# filters do), tried in this order: the Vercel proxy in mirror/vercel/, the
# Netlify proxy in mirror/netlify/, then the Render service in mirror/render/.
# A client on the default relay stays on the primary until a connection or TLS
# error, then sends the rest of the session to the first mirror that answers.
# ENAID_RELAY_FALLBACK_URL replaces this list (comma-separated) when set.
DEFAULT_FALLBACK_URLS = (
    "https://enaid-vercel.vercel.app",
    "https://enaid-bbs.netlify.app/api/relay",
    "https://enaid.onrender.com/api/relay",
)
RELAY_FALLBACK_ENV = "ENAID_RELAY_FALLBACK_URL"
# A blocked host fails at the connect, so the handshake is capped short and the
# rest of the timeout is left for a relay that actually answered.
RELAY_CONNECT_TIMEOUT = 3.0
# A free Render instance sleeps when idle and needs longer than three seconds
# just to accept a socket, so that host alone gets a longer handshake. The
# primary keeps the short cap, which is what finds a blocked orparton.com fast
# instead of hanging the login on a filter that swallows packets.
RELAY_WAKE_CONNECT_TIMEOUT = 10.0
RELAY_COLD_START_HOSTS = ("onrender.com",)
# The reserved official handle. Matching it never grants [owner]: the amber
# badge comes from an existing is_owner row, ENAID_OWNER_GITHUB_ID, or the
# relay's ENAID_OWNER_BOOTSTRAP. A fresh registration of it is refused.
DEFAULT_OWNER_HANDLE = "orparton"
OWNER_BADGE = "[owner]"

# Handles that read as staff or as the service itself are reserved, so a new
# account can never pass itself off as moderation or as enaid. Only
# registration is refused: an existing row with one of these names still signs
# in, and the configured owner handle is checked separately.
RESERVED_HANDLES = frozenset(
    {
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
    }
)
RESERVED_USERNAME_ERROR = "That username is reserved."

# New accounts per network address: enough for a household, too few to farm
# the first [early] slots. The relay applies this to real client IPs; a direct
# database caller may pass one in, and an unattributable call is never capped.
REGISTRATIONS_PER_IP = 3
REGISTRATION_WINDOW_SECONDS = 24 * 60 * 60
REGISTRATION_LIMIT_ERROR = (
    "Too many accounts created from this network. Try again tomorrow."
)

# GitHub login runs the standard OAuth device flow, which needs only a public
# client id (no secret ever ships): the operator types a short code on github
# and the relay/sidecar verifies the token straight against api.github.com.
DEFAULT_GITHUB_CLIENT_ID = "Ov23li5FFUm5csIGl72A"
GITHUB_SCOPE = "read:user"
GITHUB_DEVICE_URL = "https://github.com/login/device/code"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_VERIFY_URL = "https://github.com/login/device"
GITHUB_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
GITHUB_BADGE = "[gh]"
GITHUB_TOKEN_MAX = 255
GITHUB_LOCK_ERROR = (
    "Account is locked to GitHub login. Use [ login with github ]."
)

# Moderation. Handles an [owner] banned are locked forever; submissions are
# checked against ENAID_BLOCKED_TERMS, a comma-separated list the operator
# controls. No word list is stored in this repository: the relay layers the
# curated BurntRouter/filtered-word-lists tier on top, and talking to the
# database directly uses the operator's own terms here.
BANNED_USERNAME_ERROR = "This username has been permanently banned."
OWNER_DELETE_ERROR = "Owner account cannot be deleted from the client."
BLOCKED_CONTENT_ERROR = "Submission blocked by content filter."
# The Wall of Shame: one public line per banned handle. A reason longer than
# BAN_REASON_LIMIT is cut, a blank one falls back to the default, and only the
# newest BAN_LIST_LIMIT rows are published.
BAN_REASON_LIMIT = 80
BAN_LIST_LIMIT = 50
DEFAULT_BAN_REASON = "violated rules"
# An unban appeal: one short message per locked handle, submitted without
# signing in. A handle may appeal once while its appeal is pending.
APPEAL_MESSAGE_LIMIT = 280
APPEAL_LIST_LIMIT = 100
APPEAL_REQUIRED_ERROR = "an appeal message is required"
APPEAL_NOT_BANNED_ERROR = "that handle is not banned"
APPEAL_PENDING_ERROR = "An appeal for this handle is already pending."
APPEAL_MISSING_ERROR = "no pending appeal for that handle"
# An appeal must come from the banned handle's real owner: its stored passcode
# hash, or the github account it was linked to. A stranger can neither speak
# for somebody else nor burn their one appeal slot.
APPEAL_OWNER_ERROR = (
    "prove this handle is yours: its passcode, or its linked github account"
)
# Linking a second identity changes how an account can be opened, so it costs
# the current passcode (and the 2fa code when one is set).
GITHUB_LINK_AUTH_ERROR = "enter your current passcode to link a github account"
TWO_FACTOR_REQUIRED_ERROR = "a 2fa code is required"
# A suspension is a timed mute, not a ban: it expires on its own, it never
# locks a handle, and it never appears on the Wall of Shame.
SUSPEND_REASON_LIMIT = BAN_REASON_LIMIT
SUSPEND_LIST_LIMIT = 50
DEFAULT_SUSPEND_REASON = "violated rules"
SUSPEND_MAX_MINUTES = 365 * 24 * 60
CODE_SAFETY_ERROR = "Post rejected by code safety filter."
NON_PROGRAM_LANGUAGES = frozenset({"ascii", "ascii-art", "random"})
BLOCKED_TERMS_ENV = "ENAID_BLOCKED_TERMS"
_LEET_TABLE = str.maketrans(
    {
        "@": "a",
        "4": "a",
        "3": "e",
        "1": "i",
        "!": "i",
        "0": "o",
        "$": "s",
        "5": "s",
        "7": "t",
    }
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
# `@handle` as an operator writes it: never mid-word, never part of an email.
_MENTION_RE = re.compile(r"(?<![\w@-])@([a-z0-9_-]{3,16})", re.IGNORECASE)

# Terminal escapes and control characters never belong in a reply or a DM.
# Mirrors ascii_anim.sanitize_text: SGR colour is not wanted here either, so
# every escape sequence goes, leaving plain, single-font text.
_UNSAFE_BODY = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[P^_X][^\x1b]*(?:\x1b\\)?"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[@-~]"
    r"|\x1b"
    # C0, DEL and the C1 range: U+009B is an 8-bit CSI, so it is an escape too
    # Bidi overrides, zero-width joiners and separators, and line separators
    # ride along: U+202E reverses how `[owner]` reads, U+200B splits a filtered
    # word so the list misses it, and U+2028 ends a line in a one-line field.
    r"|[\x00-\x08\x0b-\x1f\x7f\x80-\x9f"
    r"\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069"
    r"\ufeff\u2028\u2029]"
)

# ------------------------------------------------------------------- badges
#
# A badge is earned from live activity, never stored as a flag: the lists in
# this section are derived whenever a user row leaves the backend. Custom
# badges an [owner] hands out live in users.extra_badges, comma-separated.
BADGE_ORDER = (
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
)

# Compact rows (feed headers, [ USERS ]) show the first three of these.
BADGE_PRIORITY = (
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
)

EARLY_USER_MAX = 25
CODER_POSTS = 3
ARTIST_POSTS = 2
YANKER_YANKS = 10
SOCIAL_FRIENDS = 3
YANKED_YANKS = 5
ARCHITECT_POSTS = 15
ANIMATOR_POSTS = 5
CURATOR_YANKS = 30
LEGEND_YANKS = 1000
# an animated ascii post carries one of these markers in its body
MAX_CUSTOM_BADGES = 8
CUSTOM_BADGE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED_BADGES = frozenset(BADGE_ORDER)

# Aggregate post activity per operator, shared by SQLite and Turso.
BADGE_LANGUAGE_SQL = """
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
     GROUP BY user_id
"""
# Yanks on your own post are refused by every writer, and these counts also
# ignore any such row written before that guard, so [yanker]/[yanked]/[legend]
# only ever measure other operators' presses.
BADGE_YANKS_GIVEN_SQL = """
    SELECT y.user_id AS user_id, COUNT(*) AS total
      FROM post_yanks y JOIN posts p ON p.id = y.post_id
     WHERE y.user_id <> p.user_id
     GROUP BY y.user_id
"""
BADGE_YANKS_RECEIVED_SQL = """
    SELECT p.user_id AS user_id, COUNT(*) AS total
      FROM post_yanks y JOIN posts p ON p.id = y.post_id
     WHERE y.user_id <> p.user_id
     GROUP BY p.user_id
"""
BADGE_FRIENDS_SQL = """
    SELECT user_id, COUNT(*) AS total
      FROM friendships
     WHERE status = 'accepted'
     GROUP BY user_id
"""

# Set by configure() so an explicit env mapping works as well as .env.
_OWNER_HANDLE: str | None = None
_OWNER_GITHUB_ID: int | None = None


class EnaidError(RuntimeError):
    """Anything the UI can show to the operator."""


class AuthError(EnaidError):
    """The handle exists and the passcode did not match."""


# --------------------------------------------------------------------- helpers


def _fmt(moment: datetime) -> str:
    return moment.strftime(TIME_FORMAT)


def hash_passcode(
    passcode: str,
    salt: str | None = None,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """PBKDF2-HMAC-SHA256 in ``pbkdf2_sha256$<iterations>$<salt>$<digest>``.

    ``relay/worker.js`` derives the same bytes with WebCrypto, so a hash made
    offline verifies over the relay and vice versa. The iteration count lives
    in the string, which lets an old hash be verified and then upgraded.
    """
    salt = salt or os.urandom(16).hex()
    iterations = max(1, int(iterations))
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        passcode.encode("utf-8"),
        bytes.fromhex(salt),
        iterations,
    ).hex()
    return f"{PBKDF2_PREFIX}${iterations}${salt}${digest}"


def _legacy_hash_passcode(passcode: str, salt: str) -> str:
    """The pre-PBKDF2 ``sha256$<salt>$<digest>`` form, for old rows only."""
    digest = hashlib.sha256((salt + passcode).encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_passcode(passcode: str, stored: str) -> bool:
    parts = (stored or "").split("$")
    if len(parts) == 4 and parts[0] == PBKDF2_PREFIX:
        try:
            iterations = int(parts[1])
            bytes.fromhex(parts[2])
        except (TypeError, ValueError):
            return False
        if not 1 <= iterations <= _PBKDF2_MAX_ITERATIONS:
            return False
        candidate = hash_passcode(passcode, parts[2], iterations)
        return hmac.compare_digest(candidate, stored)
    if len(parts) == 3 and parts[0] == "sha256" and parts[1]:
        return hmac.compare_digest(_legacy_hash_passcode(passcode, parts[1]), stored)
    return False


def passcode_needs_rehash(stored: str) -> bool:
    """Whether a stored hash is legacy or weaker than today's work factor."""
    parts = (stored or "").split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return True
    try:
        return int(parts[1]) < PBKDF2_ITERATIONS
    except (TypeError, ValueError):
        return True


def normalize_totp_code(code: Any) -> str:
    """Digits only: an authenticator may show ``123 456`` or ``123-456``."""
    return re.sub(r"[\s-]", "", str(code or ""))


def normalize_backup_code(code: Any) -> str:
    """Backup codes are stored and compared lowercase, without separators."""
    return re.sub(r"[\s-]", "", str(code or "")).lower()


def totp_now_step() -> int:
    """The counter step the wall clock is in right now."""
    return int(time.time()) // TOTP_STEP_SECONDS


def generate_totp_secret() -> str:
    """A fresh 20-byte secret, base32 without padding (what authenticators want)."""
    return base64.b32encode(os.urandom(TOTP_SECRET_BYTES)).decode("ascii").rstrip("=")


def _totp_key(secret: str) -> bytes:
    raw = re.sub(r"[\s-]", "", str(secret or "")).upper()
    if not raw:
        return b""
    try:
        return base64.b32decode(raw + "=" * (-len(raw) % 8))
    except ValueError:
        return b""


def totp_code_at(secret: str, step: int) -> str:
    """The six digits RFC 6238 derives for one counter step."""
    key = _totp_key(secret)
    if not key:
        return ""
    digest = hmac.new(key, int(step).to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(binary % (10**TOTP_DIGITS)).zfill(TOTP_DIGITS)


def verify_totp(
    secret: str,
    code: Any,
    *,
    last_step: int = 0,
    step: int | None = None,
) -> int | None:
    """The step a code matched, or None.

    ``last_step`` is the last step already spent: a code is only accepted from
    a later step, so replaying one that already signed in fails. The window is
    the current step plus one either side, for clock drift.
    """
    offered = normalize_totp_code(code)
    if not _TOTP_RE.fullmatch(offered) or not str(secret or ""):
        return None
    current = totp_now_step() if step is None else int(step)
    spent = int(last_step or 0)
    for drift in (0, -TOTP_DRIFT_STEPS, TOTP_DRIFT_STEPS):
        at = current + drift
        if at <= 0 or at <= spent:
            continue
        if hmac.compare_digest(totp_code_at(secret, at), offered):
            return at
    return None


def totp_otpauth_uri(username: str, secret: str) -> str:
    """The provisioning URI an authenticator imports, for the setup card."""
    handle = str(username or "").strip().lstrip("@") or "operator"
    label = quote(f"{TOTP_ISSUER}:@{handle}", safe=":@")
    return (
        f"otpauth://totp/{label}?secret={secret}"
        f"&issuer={TOTP_ISSUER}&algorithm=SHA1"
        f"&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"
    )


def generate_backup_codes(count: int = TOTP_BACKUP_CODES) -> list[str]:
    """Single-use recovery codes, uniformly drawn from an unambiguous alphabet."""
    alphabet = TOTP_BACKUP_ALPHABET
    codes: list[str] = []
    for _ in range(max(1, int(count))):
        raw = os.urandom(TOTP_BACKUP_CODE_LENGTH)
        codes.append(
            "".join(alphabet[byte % len(alphabet)] for byte in raw)
        )
    return codes


def hash_backup_code(code: Any) -> str:
    """Only the hash is stored, so a database leak hands over no live codes."""
    normal = normalize_backup_code(code)
    if not normal:
        return ""
    return hashlib.sha256(normal.encode("utf-8")).hexdigest()


def parse_backup_hashes(stored: Any) -> list[str]:
    return [piece.strip() for piece in str(stored or "").split(",") if piece.strip()]


def consume_backup_code(stored: Any, code: Any) -> str | None:
    """The hashes left after spending one code, or None when it never matched."""
    given = hash_backup_code(code)
    if not given:
        return None
    kept: list[str] = []
    matched = False
    for item in parse_backup_hashes(stored):
        if not matched and hmac.compare_digest(item, given):
            matched = True
            continue
        kept.append(item)
    return ",".join(kept) if matched else None


async def verify_appeal_owner(
    entry: Any,
    *,
    passcode: str | None = None,
    access_token: str | None = None,
) -> bool:
    """Whether a caller proves it owns the banned handle it is appealing for.

    A ban records the passcode hash and the github id it was issued against;
    one of them must match. A legacy ban with neither on file cannot be
    appealed from the login card -- a moderator settles it directly.
    """
    data = dict(entry)
    stored = str(data.get("passcode_hash") or "")
    offered = passcode if isinstance(passcode, str) else ""
    if stored and offered and verify_passcode(offered, stored):
        return True

    linked = 0
    try:
        linked = int(data.get("github_id") or 0)
    except (TypeError, ValueError):
        linked = 0
    token = access_token.strip() if isinstance(access_token, str) else ""
    if linked > 0 and token:
        try:
            github_id, _handle = await github_profile(token)
        except Exception:  # a rejected or unreachable token is not proof
            return False
        return int(github_id) == linked
    return False


def _two_factor_throttle(key: str) -> None:
    """Count one attempt, refusing once a short window is used up."""
    now = time.monotonic()
    hits = [
        at
        for at in _two_factor_attempts.get(key, [])
        if now - at < TWO_FACTOR_ATTEMPT_WINDOW
    ]
    if len(hits) >= TWO_FACTOR_ATTEMPT_LIMIT:
        wait = int(TWO_FACTOR_ATTEMPT_WINDOW - (now - hits[0])) + 1
        raise EnaidError(f"too many 2fa attempts: try again in {wait}s")
    _two_factor_attempts[key] = hits + [now]


def validate_new_user(username: str, passcode: str) -> None:
    if not HANDLE_RE.fullmatch(username):
        raise EnaidError(HANDLE_RULE)
    if not PASSCODE_MIN <= len(passcode) <= PASSCODE_MAX:
        raise EnaidError(f"passcode must be {PASSCODE_MIN}-{PASSCODE_MAX} chars")


def is_weak_passcode(passcode: str, username: str) -> bool:
    """Whether a passcode is too common or simply repeats the handle."""
    candidate = passcode.strip().casefold()
    return (
        candidate == username.strip().casefold()
        or candidate in COMMON_PASSCODES
    )


def validate_passcode_strength(username: str, passcode: str) -> None:
    """Applied only when an account first gets a passcode."""
    if is_weak_passcode(passcode, username):
        raise EnaidError(WEAK_PASSCODE_ERROR)


def _public_user(row: Any) -> dict[str, Any]:
    """A user row as the UI sees it: no password hash, no token generation.

    A suspension is private too: it rides the caller's own ``me`` object and
    the moderator's list, never the shared user snapshot. Whether *another*
    operator has 2fa on is theirs to know, so the flag is dropped here and put
    back only for the caller's own row, through ``_private_user``.
    """
    data = dict(row)
    data.pop("passcode_hash", None)
    data.pop("token_version", None)
    data.pop("suspended_until", None)
    data.pop("suspend_reason", None)
    # the secret, the backup hashes and the spent step never leave the
    # database at all
    data.pop("totp_secret", None)
    data.pop("totp_enabled", None)
    data.pop("totp_backup_hashes", None)
    data.pop("totp_last_step", None)
    return data


def _private_user(row: Any) -> dict[str, Any]:
    """The caller's own row: the public shape plus its own 2fa state."""
    data = _public_user(row)
    data["totp_enabled"] = 1 if _count(dict(row), "totp_enabled") == 1 else 0
    return data


def _empty_stats() -> dict[str, int]:
    return {
        "program": 0,
        "ascii": 0,
        "animated": 0,
        "random": 0,
        "yanks_given": 0,
        "friends": 0,
        "yanks_received": 0,
    }


def _count(stats: dict[str, Any], key: str) -> int:
    try:
        return max(0, int(stats.get(key) or 0))
    except (TypeError, ValueError):
        return 0


# Keys stored in users.extra_badges, lowercased and validated on the way in.
def parse_extra_badges(raw: Any) -> list[str]:
    """Split ``extra_badges`` into valid, lowercase, de-duplicated names."""
    if not isinstance(raw, str) or not raw.strip():
        return []
    names: list[str] = []
    for piece in raw.split(","):
        name = piece.strip().lower()
        if not CUSTOM_BADGE_RE.fullmatch(name):
            continue
        if name in RESERVED_BADGES or name in names:
            continue
        names.append(name)
        if len(names) >= MAX_CUSTOM_BADGES:
            break
    return names


def normalize_granted_badge(badge: Any) -> str:
    """Validate one custom badge name an [owner] wants to award."""
    name = str(badge or "").strip().lower()
    if not CUSTOM_BADGE_RE.fullmatch(name):
        raise EnaidError("badge must be 1-24 chars: a-z, 0-9, _ or -")
    if name in RESERVED_BADGES:
        raise EnaidError("that badge is earned, not granted")
    return name


def early_member_ids(users: Sequence[dict[str, Any]]) -> set[int]:
    """Ids of the first EARLY_USER_MAX github-linked non-owner accounts.

    The official account never takes one of the community's early spots, and
    neither does a passcode-only row: [early] is meant to be hard to farm, so
    a slot needs a verified github identity behind it.
    """
    ids: list[int] = []
    for user in users:
        try:
            user_id = int(user.get("id") or 0)
        except (TypeError, ValueError):
            user_id = 0
        if (
            user_id > 0
            and int(user.get("is_owner") or 0) != 1
            and int(user.get("github_id") or 0) > 0
        ):
            ids.append(user_id)
    return set(sorted(ids)[:EARLY_USER_MAX])


def _early_member(user_id: int, early_ids: set[int] | None) -> bool:
    """Whether a non-owner id holds one of the first 25 community spots.

    Without the account list, a lone row falls back to the raw id ceiling; the
    owner exclusion is applied by the callers.
    """
    if early_ids is not None:
        return user_id in early_ids
    return 0 < user_id <= EARLY_USER_MAX


def compute_badges(
    user: dict[str, Any] | None,
    stats: dict[str, Any] | None = None,
    early_ids: set[int] | None = None,
) -> list[str]:
    """Every badge one operator has earned, lowercase, built-ins first.

    ``stats`` carries the live counters the backend aggregated for that user;
    a missing counter reads as zero, so an unenriched row still gets only the
    identity badges it can prove.
    """
    user = user or {}
    stats = stats or {}
    try:
        user_id = int(user.get("id") or 0)
    except (TypeError, ValueError):
        user_id = 0

    program = _count(stats, "program")
    ascii_posts = _count(stats, "ascii")
    animated = _count(stats, "animated")
    random_posts = _count(stats, "random")
    yanks_given = _count(stats, "yanks_given")
    friends = _count(stats, "friends")
    yanks_received = _count(stats, "yanks_received")

    earned = set()
    owner = int(user.get("is_owner") or 0) == 1
    github_linked = int(user.get("github_id") or 0) > 0
    if owner:
        earned.add("owner")
    if int(user.get("is_mod") or 0) == 1:
        earned.add("mod")
    if github_linked:
        earned.add("gh")
    # a passcode-only row can never hold a slot, so farming accounts earns
    # nothing even if every one of them lands inside the first 25 ids
    if not owner and github_linked and _early_member(user_id, early_ids):
        earned.add("early")
    if program >= CODER_POSTS:
        earned.add("coder")
    if ascii_posts >= ARTIST_POSTS:
        earned.add("artist")
    if yanks_given >= YANKER_YANKS:
        earned.add("yanker")
    if friends >= SOCIAL_FRIENDS:
        earned.add("social")
    if yanks_received >= YANKED_YANKS:
        earned.add("yanked")
    if program and ascii_posts and random_posts:
        earned.add("polymath")
    if program >= ARCHITECT_POSTS:
        earned.add("architect")
    if animated >= ANIMATOR_POSTS:
        earned.add("animator")
    if yanks_given >= CURATOR_YANKS:
        earned.add("curator")
    if yanks_received >= LEGEND_YANKS:
        earned.add("legend")

    return [name for name in BADGE_ORDER if name in earned] + parse_extra_badges(
        user.get("extra_badges")
    )


def badge_progress(
    user: dict[str, Any] | None, stats: dict[str, Any] | None = None
) -> dict[str, tuple[int, int, str]]:
    """``badge -> (current, target, unit)`` for the [ BADGES ] progress modal."""
    user = user or {}
    stats = stats or {}
    try:
        user_id = int(user.get("id") or 0)
    except (TypeError, ValueError):
        user_id = 0

    kinds = sum(
        1
        for key in ("program", "ascii", "random")
        if _count(stats, key) > 0
    )
    progress: dict[str, tuple[int, int, str]] = {
        "owner": (1 if int(user.get("is_owner") or 0) == 1 else 0, 1, "official account"),
        "mod": (
            1 if int(user.get("is_mod") or 0) == 1 else 0,
            1,
            "community moderator (appointed by owner)",
        ),
        "gh": (
            1 if int(user.get("github_id") or 0) > 0 else 0,
            1,
            "github linked",
        ),
        "early": (
            1
            if not is_owner(user)
            and int(user.get("github_id") or 0) > 0
            and _early_member(user_id, None)
            else 0,
            1,
            "first 25 github-linked users (excludes owner)",
        ),
        "polymath": (kinds, 3, "post types (program, ascii, random)"),
    }
    for name, key, target, label in (
        ("coder", "program", CODER_POSTS, "program posts"),
        ("artist", "ascii", ARTIST_POSTS, "ascii posts"),
        ("yanker", "yanks_given", YANKER_YANKS, "yanks given"),
        ("social", "friends", SOCIAL_FRIENDS, "accepted friends"),
        ("yanked", "yanks_received", YANKED_YANKS, "yanks received"),
        ("architect", "program", ARCHITECT_POSTS, "program posts"),
        ("animator", "animated", ANIMATOR_POSTS, "animated ascii posts"),
        ("curator", "yanks_given", CURATOR_YANKS, "yanks given"),
        ("legend", "yanks_received", LEGEND_YANKS, "yanks received"),
    ):
        progress[name] = (_count(stats, key), target, label)
    return progress


def build_badge_stats(
    language_rows: Sequence[dict[str, Any]],
    given_rows: Sequence[dict[str, Any]],
    received_rows: Sequence[dict[str, Any]],
    friend_rows: Sequence[dict[str, Any]],
) -> dict[int, dict[str, int]]:
    """Merge the four aggregate queries into one per-user counter map."""
    stats: dict[int, dict[str, int]] = {}

    def bucket(user_id: Any) -> dict[str, int]:
        return stats.setdefault(int(user_id or 0), _empty_stats())

    for row in language_rows:
        entry = bucket(row.get("user_id"))
        for key in ("program", "ascii", "animated", "random"):
            entry[key] = _count(row, key)
    for row in given_rows:
        bucket(row.get("user_id"))["yanks_given"] = _count(row, "total")
    for row in received_rows:
        bucket(row.get("user_id"))["yanks_received"] = _count(row, "total")
    for row in friend_rows:
        bucket(row.get("user_id"))["friends"] = _count(row, "total")
    return stats


def decorate_user(
    user: dict[str, Any],
    stats: dict[str, dict[str, int]],
    early_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Attach the derived ``badges`` list and the counters behind it."""
    row = dict(user)
    try:
        user_id = int(row.get("id") or 0)
    except (TypeError, ValueError):
        user_id = 0
    row_stats = dict(stats.get(user_id) or _empty_stats())
    row["badge_stats"] = row_stats
    row["badges"] = compute_badges(row, row_stats, early_ids)
    return row


def owner_handle() -> str:
    """The reserved official handle; ``ENAID_OWNER_HANDLE`` overrides it.

    Matching this handle no longer grants [owner]. It only reserves the name: a
    fresh registration of it is refused, and an existing row keeps whatever
    ``is_owner`` it already stored.
    """
    configured = _OWNER_HANDLE or os.environ.get("ENAID_OWNER_HANDLE") or ""
    return configured.strip().lstrip("@").lower() or DEFAULT_OWNER_HANDLE


def owner_github_id() -> int:
    """The numeric github id allowed to hold [owner]; 0 when unconfigured."""
    if _OWNER_GITHUB_ID is not None:
        return int(_OWNER_GITHUB_ID)
    try:
        value = int((os.environ.get("ENAID_OWNER_GITHUB_ID") or "").strip())
    except ValueError:
        return 0
    return value if value > 0 else 0


def is_owner(user: dict[str, Any] | None) -> bool:
    """True for the official account, which may moderate the shared feed."""
    return int((user or {}).get("is_owner") or 0) == 1


def is_moderator(user: dict[str, Any] | None) -> bool:
    """True for the [owner] and for any operator the owner appointed as [mod]."""
    row = user or {}
    return is_owner(row) or int(row.get("is_mod") or 0) == 1


# --------------------------------------------------------------- github auth


def github_client_id() -> str:
    """The public device-flow app id; ``GITHUB_CLIENT_ID`` overrides it."""
    return (os.environ.get("GITHUB_CLIENT_ID") or "").strip() or DEFAULT_GITHUB_CLIENT_ID


def github_handle(login: str) -> str | None:
    """A verified github login as an enaid handle, or None if unusable.

    Lowercased, stripped of anything outside the handle alphabet, then cut to
    the 16-character ceiling, so ``Some-Long-GitHub-Name`` still lands on a
    handle the rest of the app already accepts.
    """
    raw = re.sub(r"[^a-z0-9_-]", "", (login or "").strip().lower())[:16]
    return raw if HANDLE_RE.fullmatch(raw) else None


def github_link_error(row: dict[str, Any], github_id: int) -> str | None:
    """Why an existing handle may not be linked to this github id, if at all.

    A github account may re-open its own row, and may take over a row that has
    no passcode (seeded, or created by github) or the official `[owner]` row.
    A handle somebody else protected with a passcode is never hijacked.
    """
    linked = int(row.get("github_id") or 0)
    if linked == int(github_id):
        return None
    if linked:
        return "that handle is already linked to a different github account"
    if int(row.get("is_owner") or 0) == 1:
        return None
    if not str(row.get("passcode_hash") or ""):
        return None
    return "that handle is taken; sign in with its passcode"


def github_only_locked(row: dict[str, Any] | None) -> bool:
    """Whether passcode login is closed for this row.

    ``github_only`` is the explicit lock; an [owner] row carrying a github id is
    locked even when the flag was never set (a row from before it existed).
    """
    row = row or {}
    if int(row.get("github_only") or 0) == 1:
        return True
    return int(row.get("is_owner") or 0) == 1 and int(row.get("github_id") or 0) > 0


# -------------------------------------------------------- content moderation


def normalize_for_filter(value: Any) -> str:
    """Fold one input down to what a blocked-term match looks at.

    Lowercase, common leetspeak mapped back to letters and separators removed,
    so ``b@d-w0rd``, ``b4dw0rd`` and ``badword`` all land on the same compact
    string. Deliberately lossy: a filter wants recall, not spelling. NFKC runs
    first, so a fullwidth or compatibility spelling of a term folds with it.
    """
    folded = unicodedata.normalize("NFKC", str(value or "")).lower()
    return _NON_ALNUM.sub("", folded.translate(_LEET_TABLE))


def blocked_terms(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """The operator's blocked terms, from ``ENAID_BLOCKED_TERMS``."""
    source = os.environ if env is None else env
    raw = str(source.get(BLOCKED_TERMS_ENV) or "")
    return tuple(
        term
        for term in (normalize_for_filter(piece) for piece in raw.split(","))
        if term
    )


def has_blocked_content(
    values: Sequence[Any], env: dict[str, str] | None = None
) -> bool:
    """Whether any value carries a blocked term in plain or disguised form."""
    terms = blocked_terms(env)
    if not terms:
        return False
    for value in values:
        haystack = normalize_for_filter(value)
        if haystack and any(term in haystack for term in terms):
            return True
    return False


def check_blocked(*values: Any, env: dict[str, str] | None = None) -> None:
    """Raise the clean, retryable error when a submission is filtered."""
    if has_blocked_content(values, env):
        raise EnaidError(BLOCKED_CONTENT_ERROR)


# Static malware screen for program posts. Deliberately blunt: a code feed has
# no reason to carry a fork bomb, a shell, or a key-harvesting path. The relay
# runs the same list, and these local checks keep offline/Turso modes honest.
_UNSAFE_CODE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # fork bombs: `:(){ :|:& };:` and the same bomb under any name
        r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{\s*\1\s*\|\s*\1\s*&?\s*;?\s*\}\s*;?\s*\1",
        # a process-spawning call in an unbounded loop
        r"(?:while\s*\(?\s*(?:true|1)\s*\)?|for\s*\(\s*;\s*;\s*\))"
        r"[\s\S]{0,200}?(?:fork\s*\(|subprocess\.|Popen|spawn\s*\("
        r"|CreateProcess|Process\s*\()",
        # reverse shells and raw socket backdoors
        r"/dev/(?:tcp|udp)/",
        r"\b(?:nc|ncat|netcat)\b[^\n;|&]{0,80}\s-e\s",
        r"\b(?:bash|sh|zsh|ksh)\s+-i\s*>&",
        r"\bsocat\b[^\n]{0,160}\b(?:exec|system):",
        # credential and system-file harvesting
        r"(?:^|[\s'\"`=:(/])\.ssh(?:/|\b)",
        r"/etc/(?:shadow|sudoers)\b",
        r"\.wrangler\b",
        r"\bTURSO_AUTH_TOKEN\b",
        r"\bENAID_SESSION_SECRET\b",
        r"\bid_(?:rsa|ed25519)\b",
        r"\.aws/credentials\b",
        # base64 decode piped to a shell, or eval/exec of decoded bytes
        r"\bbase64\s+(?:-d|--decode|-D)\b[^\n|]{0,80}\|\s*(?:sudo\s+)?(?:ba|z|k|da)?sh\b",
        r"\b(?:exec|eval|system|popen)\s*\(\s*(?:base64\s*\.\s*)?"
        r"(?:__import__\s*\(\s*['\"]base64['\"]\s*\)\s*\.\s*)?b64decode\s*\(",
        r"\b(?:exec|eval)\s*\(\s*(?:atob|Buffer\.from\s*\([^)]*,\s*['\"]base64['\"]\s*\))\s*\(",
        # obvious destructive payloads
        r"\brm\s+-[A-Za-z]*r[A-Za-z]*f[A-Za-z]*\s+(?:/|~)(?=\s|$|[;&|])",
        r"\bdd\s+if=/dev/(?:zero|random)\s+of=/dev/(?:sd|nvme|hd|vd)",
    )
)


def unsafe_program_code(language: str, code: str) -> bool:
    """Whether a program post carries an obvious attack tool."""
    if str(language or "").strip().lower() in NON_PROGRAM_LANGUAGES:
        return False
    if any(pattern.search(code or "") for pattern in _UNSAFE_CODE_PATTERNS):
        return True
    lowered = str(code or "").lower()
    return (
        "socket.socket" in lowered
        and ".connect(" in lowered
        and any(
            marker in lowered
            for marker in (
                "dup2(",
                "/bin/sh",
                "/bin/bash",
                "subprocess.",
                "pty.spawn",
            )
        )
    )


def check_code_safety(language: str, code: str) -> None:
    """Raise the clean error for a destructive or obfuscated program."""
    if unsafe_program_code(language, code):
        raise EnaidError(CODE_SAFETY_ERROR)


def post_length_limit(language: Any) -> int:
    """The payload ceiling for one post kind: 16k code/art, 2k random."""
    if str(language or "").strip().lower() == "random":
        return MAX_RANDOM_POST
    return MAX_PROGRAM_POST


def post_too_long_error(limit: int = MAX_PROGRAM_POST) -> str:
    """`Post exceeds maximum length (16,000 chars)`, as the relay words it."""
    return f"Post exceeds maximum length ({limit:,} chars)"


def check_post_length(language: Any, code: str) -> None:
    """Refuse an oversized paste before it can bloat a row or the feed."""
    limit = post_length_limit(language)
    if len(str(code or "")) > limit:
        raise EnaidError(post_too_long_error(limit))


def sanitize_body(value: Any) -> str:
    """Strip terminal escapes and control characters from a reply or DM."""
    return _UNSAFE_BODY.sub("", str(value or "")).strip()


def normalize_status(value: Any) -> str:
    """One line of plain text: escapes, control characters and newlines gone."""
    return " ".join(sanitize_body(value).split())


def validate_status(value: Any) -> str:
    """A custom status: free text up to MAX_STATUS chars, or '' to clear."""
    status = normalize_status(value)
    if len(status) > MAX_STATUS:
        raise EnaidError(f"status must be under {MAX_STATUS} chars")
    return status


def clean_body(value: Any, limit: int, label: str) -> str:
    """Sanitize one reply/message body and enforce its length ceiling."""
    body = sanitize_body(value)
    if not body:
        raise EnaidError(f"a {label} is required")
    if len(body) > limit:
        raise EnaidError(f"a {label} must be under {limit} chars")
    return body


# --------------------------------------------------------------------- chat

_chat_cooldown: dict[int, float] = {}
_chat_hits: dict[int, list[float]] = {}


def reset_chat_limits() -> None:
    """Tests start with no cooldown and no minute window spent."""
    _chat_cooldown.clear()
    _chat_hits.clear()


def chat_rate_wait(user_id: int, now: float | None = None) -> float:
    """Seconds this operator must wait: 1.5s between lines, 20 a minute."""
    moment = time.monotonic() if now is None else float(now)
    hits = _chat_hits.setdefault(int(user_id), [])
    while hits and moment - hits[0] >= CHAT_RATE_WINDOW:
        hits.pop(0)
    if len(hits) >= CHAT_RATE_MAX:
        return max(0.0, CHAT_RATE_WINDOW - (moment - hits[0]))
    struck = _chat_cooldown.get(int(user_id))
    if struck is not None and moment - struck < CHAT_COOLDOWN_SECONDS:
        return CHAT_COOLDOWN_SECONDS - (moment - struck)
    return 0.0


def note_chat_send(user_id: int, now: float | None = None) -> None:
    """Record one accepted line against the cooldown and the minute window."""
    moment = time.monotonic() if now is None else float(now)
    _chat_cooldown[int(user_id)] = moment
    _chat_hits.setdefault(int(user_id), []).append(moment)


def chat_role(user: dict[str, Any] | None) -> str:
    """The `[owner]`/`[mod]` badge a chat line carries, or `user`."""
    if is_owner(user):
        return "owner"
    if user is not None and int(user.get("is_mod") or 0) == 1:
        return "mod"
    return "user"


def chat_entry(row: Any) -> dict[str, Any]:
    """One chat row as the client renders it, whatever backend returned it."""
    if row is None:
        return {}
    entry = dict(row)
    return {
        "id": int(entry.get("id") or 0),
        "user_id": int(entry.get("user_id") or 0),
        "username": sanitize_body(entry.get("username") or ""),
        "role": str(entry.get("role") or "user"),
        "body": sanitize_body(entry.get("body") or ""),
        "is_action": 1 if int(entry.get("is_action") or 0) == 1 else 0,
        "created_at": str(entry.get("created_at") or ""),
    }


def chat_online_entries(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """The `●` list: handles whose heartbeat is inside the window."""
    online: list[dict[str, Any]] = []
    for row in rows:
        entry = dict(row)
        username = sanitize_body(entry.get("username") or "")
        if not username:
            continue
        online.append(
            {
                "id": int(entry.get("id") or 0),
                "username": username,
                "role": chat_role(entry),
            }
        )
    online.sort(key=lambda item: str(item["username"]).lower())
    return online


def parse_chat_body(value: Any) -> tuple[str, int]:
    """One chat line: whitespace collapsed, `/me ...` turned into an emote.

    Returns the text and whether it is an action. A leading slash that is not
    `/me` is a client command, never a message, so it is refused here too.
    """
    raw = " ".join(sanitize_body(value).split()).strip()
    if not raw:
        raise EnaidError("a message is required")
    is_action = 0
    message = raw
    if raw.lower().startswith("/me "):
        message = raw[4:].strip()
        is_action = 1
        if not message:
            raise EnaidError("say what you are doing after /me")
    elif raw.startswith("/"):
        raise EnaidError("unknown chat command")
    if len(message) > MAX_CHAT:
        raise EnaidError(f"a chat message must be under {MAX_CHAT} chars")
    return message, is_action


def _one_line_reason(value: Any, default: str, limit: int = BAN_REASON_LIMIT) -> str:
    """Escapes gone, whitespace collapsed, cut to ``limit``, filter-checked.

    A blank reason, or one the two-tier content filter refuses, falls back to
    ``default`` so a moderator can always finish the action.
    """
    reason = " ".join(sanitize_body(value).split())[:limit].strip()
    if not reason or has_blocked_content([reason]):
        return default
    return reason


def normalize_ban_reason(value: Any) -> str:
    """One line of why a handle was banned: no escapes, 80 chars at most."""
    return _one_line_reason(value, DEFAULT_BAN_REASON)


def normalize_suspend_reason(value: Any) -> str:
    """One line of why a handle was suspended; blank falls back to the default."""
    return _one_line_reason(value, DEFAULT_SUSPEND_REASON)


def normalize_suspend_minutes(value: Any) -> int:
    """A positive whole number of minutes, no longer than a year."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        raise EnaidError("suspension length must be a whole number of minutes")
    if minutes <= 0:
        raise EnaidError("suspension length must be a positive number of minutes")
    if minutes > SUSPEND_MAX_MINUTES:
        raise EnaidError("a suspension may last at most 365 days")
    return minutes


def suspension_remaining(row: Any, now: int | None = None) -> int:
    """Seconds left on one row's suspension; 0 once it has expired."""
    until = int((row or {}).get("suspended_until") or 0)
    current = int(time.time()) if now is None else int(now)
    return max(0, until - current)


def format_remaining(seconds: int) -> str:
    """`3d 4h`, `1h 5m`, `12m`, `40s`: the coarse time left in a 403."""
    left = max(0, int(seconds))
    days, rest = divmod(left, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def suspension_error(row: Any, now: int | None = None) -> str | None:
    """The refusal for a suspended row, or None when it may write again."""
    remaining = suspension_remaining(row, now)
    if remaining <= 0:
        return None
    reason = str((row or {}).get("suspend_reason") or "") or DEFAULT_SUSPEND_REASON
    return f"Account suspended ({format_remaining(remaining)} left): {reason}"


def suspension_entry(row: Any) -> dict[str, Any]:
    """One still-running suspension, as the mod console lists it."""
    return {
        "username": str(row.get("username") or ""),
        "suspended_until": int(row.get("suspended_until") or 0),
        "suspend_reason": str(row.get("suspend_reason") or "")
        or DEFAULT_SUSPEND_REASON,
    }


def shame_entry(row: Any) -> dict[str, str]:
    """One Wall of Shame row, with a legacy blank reason filled in."""
    return {
        "username": str(row.get("username") or ""),
        "reason": str(row.get("reason") or "") or DEFAULT_BAN_REASON,
        "banned_at": str(row.get("banned_at") or ""),
    }


def normalize_appeal_message(value: Any) -> str:
    """One line of why a banned handle should come back, filter-checked."""
    message = " ".join(sanitize_body(value).split())[:APPEAL_MESSAGE_LIMIT].strip()
    if not message:
        raise EnaidError(APPEAL_REQUIRED_ERROR)
    check_blocked(message)
    return message


def appeal_entry(row: Any) -> dict[str, str]:
    """One pending unban appeal, as the mod console lists it."""
    return {
        "username": str(row.get("username") or ""),
        "message": str(row.get("message") or ""),
        "created_at": str(row.get("created_at") or ""),
    }


def build_dm_conversations(
    messages: Sequence[dict[str, Any]],
    me_id: int,
    users: Any,
) -> list[dict[str, Any]]:
    """Group flat DM rows into the two-pane inbox's conversation threads."""
    me = int(me_id)
    if isinstance(users, dict):
        lookup = {int(key): value for key, value in users.items()}
    else:
        lookup = {int(user.get("id") or 0): user for user in users}

    threads: dict[int, dict[str, Any]] = {}
    for message in messages:
        sender = int(message.get("sender_id") or 0)
        recipient = int(message.get("recipient_id") or 0)
        if me not in (sender, recipient):
            continue
        peer_id = recipient if sender == me else sender
        thread = threads.setdefault(
            peer_id,
            {
                "peer_id": peer_id,
                "username": "",
                "accent_color": DEFAULT_ACCENT,
                "unread": 0,
                "messages": [],
                "last_at": "",
            },
        )
        thread["messages"].append(dict(message))
        if recipient == me and int(message.get("is_read") or 0) == 0:
            thread["unread"] += 1
        thread["last_at"] = str(message.get("created_at") or "")

    for peer_id, thread in threads.items():
        peer = lookup.get(peer_id) or {}
        if peer:
            thread["username"] = str(peer.get("username") or "")
            thread["accent_color"] = str(
                peer.get("accent_color") or DEFAULT_ACCENT
            )
        thread["messages"].sort(
            key=lambda message: (
                str(message.get("created_at") or ""),
                int(message.get("id") or 0),
            )
        )

    return sorted(
        threads.values(),
        key=lambda thread: (thread["last_at"], thread["peer_id"]),
        reverse=True,
    )


def _normalized_handle(username: Any) -> str:
    """The form a handle is stored and looked up in ``banned_usernames``.

    NFKC folds compatibility spellings (fullwidth ``ａｄｍｉｎ``) onto their plain
    letters, so a reserved or banned handle cannot be re-spelled past the list.
    """
    raw = str(username or "").strip().lstrip("@")
    return unicodedata.normalize("NFKC", raw).lower()


def is_reserved_handle(username: Any) -> bool:
    """Whether a handle impersonates staff or the service itself."""
    return _normalized_handle(username) in RESERVED_HANDLES


def check_reserved_handle(username: Any) -> None:
    """Refuse a reserved handle before a new row is written."""
    if is_reserved_handle(username):
        raise EnaidError(RESERVED_USERNAME_ERROR)


# one rolling window of creation timestamps per network address
_REGISTRATION_HITS: dict[str, list[float]] = {}


def registration_wait(client_ip: Any, now: float | None = None) -> float | None:
    """Seconds until this address may create another account, or None.

    An empty address cannot be attributed to a network, so it stays unlimited:
    the relay always passes the real client IP and is the layer that enforces
    the cap in shared mode.
    """
    key = str(client_ip or "").strip()
    if not key:
        return None
    moment = time.time() if now is None else float(now)
    hits = _REGISTRATION_HITS.get(key)
    if not hits:
        return None
    hits[:] = [
        hit for hit in hits if moment - hit < REGISTRATION_WINDOW_SECONDS
    ]
    if not hits:
        _REGISTRATION_HITS.pop(key, None)
        return None
    if len(hits) < REGISTRATIONS_PER_IP:
        return None
    return max(1.0, REGISTRATION_WINDOW_SECONDS - (moment - hits[0]))


def check_registration_limit(client_ip: Any) -> None:
    """Refuse a new account once this address has made its daily quota."""
    if registration_wait(client_ip) is not None:
        raise EnaidError(REGISTRATION_LIMIT_ERROR)


def record_registration(client_ip: Any, now: float | None = None) -> None:
    """Count one account actually created from this address."""
    key = str(client_ip or "").strip()
    if not key:
        return
    moment = time.time() if now is None else float(now)
    _REGISTRATION_HITS.setdefault(key, []).append(moment)


def reset_registration_limits() -> None:
    """Forget every window; tests use this, the app never needs to."""
    _REGISTRATION_HITS.clear()


# ----------------------------------------------------------------- presence


def presence_state(last_seen_at: Any, now: float | None = None) -> str:
    """online / idle / offline, from the age of one heartbeat.

    ``last_seen_at`` is a unix second; a row that never beat (0) is offline.
    """
    moment = time.time() if now is None else float(now)
    try:
        seen = int(last_seen_at or 0)
    except (TypeError, ValueError):
        seen = 0
    if seen <= 0:
        return "offline"
    age = moment - seen
    if age < PRESENCE_ONLINE_SECONDS:
        return "online"
    if age < PRESENCE_IDLE_SECONDS:
        return "idle"
    return "offline"


def presence_glyph(state: str) -> str:
    """Green dot, half-lit dot, hollow dot."""
    return {"online": "\u25cf", "idle": "\u25d0"}.get(str(state), "\u25cb")


def mention_handles(*values: Any) -> list[str]:
    """Every ``@handle`` named in the given text, lowercased and unique."""
    found: list[str] = []
    for value in values:
        for match in _MENTION_RE.finditer(str(value or "")):
            handle = match.group(1).lower()
            if handle not in found:
                found.append(handle)
    return found


def alert_snippet(value: Any) -> str:
    """One-line preview of the post or reply an alert points at."""
    text = " ".join(sanitize_body(value).split())
    if len(text) <= SNIPPET_MAX:
        return text
    return text[: SNIPPET_MAX - 1].rstrip() + "\u2026"


def _github_token(access_token: Any) -> str:
    token = access_token.strip() if isinstance(access_token, str) else ""
    if not token or len(token) > GITHUB_TOKEN_MAX:
        raise EnaidError("a github access token is required")
    return token


def _seconds(value: Any, default: int, floor: int, ceiling: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(floor, min(number, ceiling))


async def _github_post(url: str, payload: dict[str, str]) -> dict[str, Any]:
    """One JSON POST to github; tests replace this to stay off the network."""
    if httpx is None:  # pragma: no cover - only on bare installs
        raise EnaidError("httpx is required for github login: pip install httpx")
    try:
        async with _httpx_client(15.0) as client:
            response = await client.post(
                url, data=payload, headers={"accept": "application/json"}
            )
    except Exception as exc:
        raise EnaidError(f"github unreachable ({type(exc).__name__})") from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise EnaidError("github sent a non-JSON reply") from exc
    if not isinstance(data, dict):
        raise EnaidError("github sent an unexpected reply")
    return data


async def _github_sleep(seconds: float) -> None:
    """One device-flow poll pause; tests patch this to keep the loop instant."""
    await asyncio.sleep(seconds)


async def github_device_start(client_id: str | None = None) -> dict[str, Any]:
    """Ask github for a device code and the code the operator must type."""
    data = await _github_post(
        GITHUB_DEVICE_URL,
        {"client_id": client_id or github_client_id(), "scope": GITHUB_SCOPE},
    )
    user_code = str(data.get("user_code") or "").strip()
    device_code = str(data.get("device_code") or "").strip()
    if data.get("error") or not user_code or not device_code:
        reason = data.get("error_description") or data.get("error") or "no device code"
        raise EnaidError(f"github login unavailable ({reason})")
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": str(data.get("verification_uri") or GITHUB_VERIFY_URL),
        "expires_in": _seconds(data.get("expires_in"), 900, 60, 900),
        "interval": _seconds(data.get("interval"), 5, 1, 30),
    }


async def github_device_wait(
    device_code: str,
    *,
    client_id: str | None = None,
    interval: int = 5,
    expires_in: int = 900,
) -> str:
    """Poll github until the operator approves, then return the access token."""
    delay = _seconds(interval, 5, 1, 30)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _seconds(expires_in, 900, 60, 900)
    while True:
        await _github_sleep(delay)
        data = await _github_post(
            GITHUB_TOKEN_URL,
            {
                "client_id": client_id or github_client_id(),
                "device_code": device_code,
                "grant_type": GITHUB_DEVICE_GRANT,
            },
        )
        token = data.get("access_token")
        if isinstance(token, str) and token.strip():
            return token.strip()

        error = str(data.get("error") or "")
        if error == "authorization_pending":
            pass  # nobody has typed the code yet
        elif error == "slow_down":
            delay = min(30, delay + 5)
        elif error in ("expired_token", "access_denied"):
            raise EnaidError("the github code expired; start the login again")
        elif error:
            raise EnaidError(f"github login failed ({error})")
        else:
            raise EnaidError("github returned no access token")

        if loop.time() >= deadline:
            raise EnaidError("the github code expired; start the login again")


async def github_profile(access_token: str) -> tuple[int, str]:
    """Verify a token against api.github.com; returns (github id, handle)."""
    token = _github_token(access_token)
    if httpx is None:  # pragma: no cover - only on bare installs
        raise EnaidError("httpx is required for github login: pip install httpx")
    try:
        async with _httpx_client(15.0) as client:
            response = await client.get(
                GITHUB_USER_URL,
                headers={
                    "authorization": f"Bearer {token}",
                    "accept": "application/vnd.github+json",
                    "user-agent": "enaid",
                },
            )
    except Exception as exc:
        raise EnaidError(f"github unreachable ({type(exc).__name__})") from exc

    if getattr(response, "status_code", 200) != 200:
        raise EnaidError("github rejected that token; sign in with github again")
    try:
        data = response.json()
    except ValueError as exc:
        raise EnaidError("github sent a non-JSON reply") from exc
    if not isinstance(data, dict):
        raise EnaidError("github sent an unexpected reply")

    try:
        github_id = int(data.get("id"))
    except (TypeError, ValueError):
        raise EnaidError("github sent no account id") from None
    handle = github_handle(str(data.get("login") or ""))
    if handle is None:
        raise EnaidError("that github account name cannot be an enaid handle")
    return github_id, handle


def schema_statements() -> list[str]:
    """schema.sql split into statements Turso's pipeline can run one by one."""
    if not SCHEMA_PATH.exists():
        raise EnaidError(f"schema.sql is missing from {PACKAGE_DIR}")
    text = "\n".join(
        line for line in SCHEMA_PATH.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("--")
    )
    return [chunk.strip() for chunk in text.split(";") if chunk.strip()]


def tag_peers(
    users: Sequence[dict[str, Any]],
    links: dict[tuple[int, int], str],
    me_id: int,
) -> list[dict[str, Any]]:
    """Every other operator, ordered online-first, tagged [+] [~] [=]."""
    peers: list[dict[str, Any]] = []
    for user in users:
        if int(user["id"]) == me_id:
            continue
        peer = dict(user)
        outgoing = links.get((me_id, int(peer["id"])))
        incoming = links.get((int(peer["id"]), me_id))
        if "accepted" in (outgoing, incoming):
            peer["tag"] = "[=]"
        elif "pending" in (outgoing, incoming):
            peer["tag"] = "[~]"
        else:
            peer["tag"] = "[+]"
        peers.append(peer)
    peers.sort(key=lambda p: (p["status"] != "online", p["username"].lower()))
    return peers


# ----------------------------------------------------------------- sqlite mode


class SQLiteBackend:
    """Offline mode: one connection against ``enaid.db``."""

    mode = "offline"
    label = "offline sqlite"

    def __init__(self, path: str | Path = DB_PATH) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._restrict_file_permissions()

    def _restrict_file_permissions(self) -> None:
        """Keep the local feed, DMs and hashes readable only by this user.

        SQLite creates the database with the process umask, which is commonly
        world-readable (0644). A shared machine must not let another local
        account open enaid.db and read private messages.
        """
        if os.name != "posix":
            return
        for suffix in ("", "-journal", "-wal", "-shm"):
            candidate = Path(f"{self.path}{suffix}")
            try:
                if candidate.exists():
                    os.chmod(candidate, 0o600)
            except OSError:
                pass  # best effort: a filesystem may not support modes

    async def initialize(self) -> None:
        await self.connect()
        # Columns added after the first release. The ALTERs run before the
        # schema so an index over a new column also works on an old file.
        columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(users)")
        }
        if columns and "passcode_hash" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN passcode_hash TEXT NOT NULL DEFAULT ''"
            )
        if columns and "created_at" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN created_at TEXT NOT NULL DEFAULT ''"
            )
        if columns and "is_owner" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN is_owner INTEGER NOT NULL DEFAULT 0"
            )
        if columns and "is_mod" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN is_mod INTEGER DEFAULT 0"
            )
        if columns and "github_id" not in columns:
            self.conn.execute("ALTER TABLE users ADD COLUMN github_id INTEGER")
        if columns and "github_login" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN github_login TEXT NOT NULL DEFAULT ''"
            )
        if columns and "github_only" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN github_only INTEGER DEFAULT 0"
            )
        if columns and "extra_badges" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN extra_badges TEXT NOT NULL DEFAULT ''"
            )
        if columns and "token_version" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
            )
        if columns and "last_seen_at" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN last_seen_at INTEGER NOT NULL DEFAULT 0"
            )
        if columns and "activity" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN activity TEXT NOT NULL DEFAULT ''"
            )
        if columns and "suspended_until" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN suspended_until INTEGER DEFAULT 0"
            )
        if columns and "suspend_reason" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN suspend_reason TEXT DEFAULT ''"
            )
        # the optional two-factor columns, added to a feed written before them
        if columns and "totp_secret" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN totp_secret TEXT DEFAULT ''"
            )
        if columns and "totp_enabled" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN totp_enabled INTEGER DEFAULT 0"
            )
        if columns and "totp_backup_hashes" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN totp_backup_hashes TEXT DEFAULT ''"
            )
        if columns and "totp_last_step" not in columns:
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN totp_last_step INTEGER DEFAULT 0"
            )
        # upgrade feeds written before posts carried a yank count
        post_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(posts)")
        }
        if post_columns and "yanks" not in post_columns:
            self.conn.execute(
                "ALTER TABLE posts ADD COLUMN yanks INTEGER NOT NULL DEFAULT 0"
            )
        if post_columns and "is_pinned" not in post_columns:
            self.conn.execute(
                "ALTER TABLE posts ADD COLUMN is_pinned INTEGER DEFAULT 0"
            )
        for statement in schema_statements():
            self.conn.execute(statement)
        banned_columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(banned_usernames)")
        }
        if banned_columns and "banned_by" not in banned_columns:
            self.conn.execute(
                "ALTER TABLE banned_usernames"
                " ADD COLUMN banned_by TEXT NOT NULL DEFAULT 'owner'"
            )
        if banned_columns and "reason" not in banned_columns:
            self.conn.execute(
                "ALTER TABLE banned_usernames ADD COLUMN reason TEXT DEFAULT ''"
            )
        if banned_columns and "on_wall_of_shame" not in banned_columns:
            self.conn.execute(
                "ALTER TABLE banned_usernames"
                " ADD COLUMN on_wall_of_shame INTEGER DEFAULT 0"
            )
        # a ban records the credential its owner may appeal with; bans from
        # before these columns simply have neither and stay moderator-only
        if banned_columns and "passcode_hash" not in banned_columns:
            self.conn.execute(
                "ALTER TABLE banned_usernames"
                " ADD COLUMN passcode_hash TEXT DEFAULT ''"
            )
        if banned_columns and "github_id" not in banned_columns:
            self.conn.execute(
                "ALTER TABLE banned_usernames ADD COLUMN github_id INTEGER"
            )
        count = self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count == 0:
            self._seed()
        self.conn.commit()

    async def refresh(self) -> None:
        """Local file: nothing to poll."""
        return None

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ---------------------------------------------------------------- seeding

    def _seed(self) -> None:
        ids: dict[str, int] = {}
        # seeded rows carry a heartbeat too, so a fresh offline database shows
        # all three presence states: online now, idle 90s ago, and never seen
        seen_now = int(time.time())
        for user in SEED_USERS:
            status = str(user["status"])
            last_seen = 0 if status == "offline" else seen_now - (90 if status == "away" else 0)
            cursor = self.conn.execute(
                """INSERT INTO users
                     (username, bio, ascii_avatar, accent_color, status, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    user["username"],
                    user["bio"],
                    user["ascii_avatar"],
                    user["accent_color"],
                    status,
                    last_seen,
                ),
            )
            ids[user["username"]] = int(cursor.lastrowid)

        now = datetime.now().replace(second=0, microsecond=0)
        for post in SEED_POSTS:
            self.conn.execute(
                """INSERT INTO posts (user_id, caption, code_snippet, language, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    ids[post["author"]],
                    post["caption"],
                    post["code_snippet"],
                    post["language"],
                    _fmt(now - timedelta(minutes=post["minutes_ago"])),
                ),
            )

        # hexwitch and crt_kid are already friends (stored in both directions).
        self.conn.executemany(
            "INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'accepted')",
            [
                (ids["hexwitch"], ids["crt_kid"]),
                (ids["crt_kid"], ids["hexwitch"]),
            ],
        )
        # tty_wizard has an incoming request waiting for hexwitch.
        self.conn.execute(
            "INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'pending')",
            (ids["tty_wizard"], ids["hexwitch"]),
        )

    # ------------------------------------------------------------------ users

    def _badge_stats(self) -> dict[int, dict[str, int]]:
        """Live counters every user's badge list is derived from."""
        return build_badge_stats(
            [dict(row) for row in self.conn.execute(BADGE_LANGUAGE_SQL)],
            [dict(row) for row in self.conn.execute(BADGE_YANKS_GIVEN_SQL)],
            [dict(row) for row in self.conn.execute(BADGE_YANKS_RECEIVED_SQL)],
            [dict(row) for row in self.conn.execute(BADGE_FRIENDS_SQL)],
        )

    def _early_ids(self) -> set[int]:
        """The community's first 25 spots, read from the table itself.

        Asked separately so a single-row lookup still knows the real ranking,
        not just the ids in the batch it is decorating.
        """
        rows = self.conn.execute(
            """SELECT id FROM users
                WHERE is_owner = 0 AND github_id > 0
                ORDER BY id ASC LIMIT ?""",
            (EARLY_USER_MAX,),
        ).fetchall()
        return {int(row["id"]) for row in rows}

    def _decorate(
        self, users: Sequence[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Attach lowercase badges to a batch of public user rows."""
        stats = self._badge_stats()
        return [
            decorate_user(user, stats, early_ids=self._early_ids())
            for user in users
        ]

    def _bookmarked_ids(self, user_id: int) -> list[int]:
        """The post ids one operator saved; never another operator's list."""
        rows = self.conn.execute(
            "SELECT post_id FROM post_bookmarks WHERE user_id = ? ORDER BY post_id",
            (int(user_id),),
        ).fetchall()
        return [int(row["post_id"]) for row in rows]

    async def get_user(
        self, username: str, *, private: bool = False
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
            (username.strip().lstrip("@"),),
        ).fetchone()
        if row is None:
            return None
        shape = _private_user if private else _public_user
        return self._decorate([shape(row)])[0]

    async def get_user_by_id(
        self, user_id: int, *, private: bool = False
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            return None
        shape = _private_user if private else _public_user
        user = self._decorate([shape(row)])[0]
        # bookmarks belong to the row they were saved under, so asking for one
        # operator can only ever return that operator's own list
        user["bookmarked_post_ids"] = self._bookmarked_ids(int(user_id))
        return user

    async def all_users(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM users ORDER BY username COLLATE NOCASE"
        ).fetchall()
        return self._decorate([_public_user(row) for row in rows])

    async def grant_badge(
        self, actor_id: int, user_id: int, badge: str, remove: bool = False
    ) -> dict[str, Any]:
        """[owner]-only: grant or remove one custom lowercase badge."""
        actor = self.conn.execute(
            "SELECT is_owner FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or int(actor["is_owner"] or 0) != 1:
            raise EnaidError("only an [owner] can grant a badge")

        name = normalize_granted_badge(badge)
        target = self.conn.execute(
            "SELECT extra_badges FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")

        extras = parse_extra_badges(target["extra_badges"])
        if remove:
            if name not in extras:
                raise EnaidError("that operator does not hold that badge")
            extras = [item for item in extras if item != name]
            with self.conn:
                self.conn.execute(
                    "UPDATE users SET extra_badges = ? WHERE id = ?",
                    (",".join(extras), int(user_id)),
                )
        elif name not in extras:
            if len(extras) >= MAX_CUSTOM_BADGES:
                raise EnaidError(
                    f"that operator already holds {MAX_CUSTOM_BADGES} custom badges"
                )
            extras.append(name)
            with self.conn:
                self.conn.execute(
                    "UPDATE users SET extra_badges = ? WHERE id = ?",
                    (",".join(extras), int(user_id)),
                )

        user = await self.get_user_by_id(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return user

    async def set_mod(
        self, actor_id: int, user_id: int, is_mod: bool = True
    ) -> dict[str, Any]:
        """[owner]-only: appoint or dismiss one [mod]."""
        actor = self.conn.execute(
            "SELECT is_owner FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or int(actor["is_owner"] or 0) != 1:
            raise EnaidError("only an [owner] can change moderator status")

        target = self.conn.execute(
            "SELECT username, is_owner FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        if int(target["is_owner"] or 0) == 1:
            raise EnaidError("the [owner] account cannot be a moderator")

        with self.conn:
            self.conn.execute(
                "UPDATE users SET is_mod = ? WHERE id = ?",
                (1 if is_mod else 0, int(user_id)),
            )
        user = await self.get_user_by_id(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return user

    def _username_banned(self, username: str) -> bool:
        """Whether an [owner] ever banned this handle for good."""
        row = self.conn.execute(
            "SELECT 1 FROM banned_usernames WHERE username = ?",
            (_normalized_handle(username),),
        ).fetchone()
        return row is not None

    async def login_or_register(
        self,
        username: str,
        passcode: str,
        *,
        totp_code: str | None = None,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        """Verify an existing handle, or register an unknown one.

        When the row has 2fa on, the passcode alone is not a session: without
        ``totp_code`` this returns ``{"requires_2fa": True}``, and a wrong
        code raises ``AuthError`` without touching ``totp_last_step``.
        """
        username = username.strip().lstrip("@")
        # a banned handle is refused before shape checks, so casing never slips
        if self._username_banned(username):
            raise EnaidError(BANNED_USERNAME_ERROR)
        validate_new_user(username, passcode)
        check_blocked(username)

        row = self.conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()

        if row is not None and github_only_locked(dict(row)):
            raise EnaidError(GITHUB_LOCK_ERROR)

        if row is None:
            # the official handle is claimed through github (with
            # ENAID_OWNER_GITHUB_ID) or create_user, never by first registration
            check_reserved_handle(username)
            if owner_handle() == username.casefold():
                raise EnaidError("that handle is reserved for the official account")
            check_registration_limit(client_ip)
            validate_passcode_strength(username, passcode)
            with self.conn:
                self.conn.execute(
                    """INSERT INTO users
                         (username, passcode_hash, bio, ascii_avatar, accent_color,
                          status)
                       VALUES (?, ?, ?, ?, ?, '')""",
                    (
                        username,
                        hash_passcode(passcode),
                        NEW_OPERATOR_BIO,
                        DEFAULT_AVATAR,
                        DEFAULT_ACCENT,
                    ),
                )
            record_registration(client_ip)
        elif not row["passcode_hash"]:
            # a seeded handle with no passcode may be claimed once -- except the
            # reserved official handle, which must already carry is_owner
            if owner_handle() == username.casefold() and not is_owner(dict(row)):
                raise EnaidError("that handle is reserved for the official account")
            validate_passcode_strength(username, passcode)
            # a first passcode is a credential change: any session minted while
            # the handle was still claimable by anyone stops matching
            with self.conn:
                self.conn.execute(
                    "UPDATE users SET passcode_hash = ?,"
                    " token_version = token_version + 1 WHERE id = ?",
                    (hash_passcode(passcode), row["id"]),
                )
        elif not verify_passcode(passcode, row["passcode_hash"]):
            raise AuthError("passcode rejected for that handle")
        elif passcode_needs_rehash(row["passcode_hash"]):
            # transparently upgrade a legacy SHA-256 hash on a correct login
            with self.conn:
                self.conn.execute(
                    "UPDATE users SET passcode_hash = ? WHERE id = ?",
                    (hash_passcode(passcode), row["id"]),
                )

        if row is not None and int(row["totp_enabled"] or 0) == 1:
            # the passcode was right, but it is only the first factor
            if self._second_factor(dict(row), totp_code) is None:
                return {"requires_2fa": True}

        # matching the official handle never grants is_owner: the role is only
        # kept by a row that already stored it, or granted by github id/bootstrap
        user = await self.get_user(username, private=True)
        if user is None:
            raise EnaidError("could not open that operator")
        return user

    def _second_factor(self, row: dict[str, Any], code: str | None) -> str | None:
        """Gate a 2fa login: None means the code is still owed.

        Every spend is a compare-and-swap: the step only advances while the
        stored step is still older, and a backup code is only removed while
        the stored list is still the one that was read. Two requests racing on
        one code therefore cannot both be let in.
        """
        offered = normalize_totp_code(code or "")
        if not offered:
            return None
        user_id = int(row["id"])
        _two_factor_throttle(f"login:{user_id}")
        step = verify_totp(
            str(row.get("totp_secret") or ""),
            offered,
            last_step=int(row.get("totp_last_step") or 0),
        )
        if step is not None:
            with self.conn:
                cursor = self.conn.execute(
                    "UPDATE users SET totp_last_step = ?"
                    " WHERE id = ? AND totp_last_step < ?",
                    (step, user_id, step),
                )
            if cursor.rowcount == 0:
                raise AuthError(TOTP_INVALID_ERROR)
            return "totp"

        stored = str(row.get("totp_backup_hashes") or "")
        remaining = consume_backup_code(stored, offered)
        if remaining is None:
            raise AuthError(TOTP_INVALID_ERROR)
        with self.conn:
            cursor = self.conn.execute(
                "UPDATE users SET totp_backup_hashes = ?"
                " WHERE id = ? AND totp_backup_hashes = ?",
                (remaining, user_id, stored),
            )
        if cursor.rowcount == 0:
            raise AuthError(TOTP_INVALID_ERROR)
        return "backup"

    def _confirm_identity(
        self, row: dict[str, Any], passcode: str | None, totp_code: str | None
    ) -> None:
        """Require the current passcode, plus the 2fa code when one is set."""
        stored = str(row.get("passcode_hash") or "")
        offered = passcode if isinstance(passcode, str) else ""
        if not stored or not offered or not verify_passcode(offered, stored):
            raise AuthError(GITHUB_LINK_AUTH_ERROR)
        if _count(row, "totp_enabled") == 1:
            if not normalize_totp_code(totp_code or ""):
                raise AuthError(TWO_FACTOR_REQUIRED_ERROR)
            if self._second_factor(row, totp_code) is None:
                raise AuthError(TOTP_INVALID_ERROR)

    def _optional_step_up(
        self, user_id: int, passcode: str | None, totp_code: str | None
    ) -> None:
        """Check a supplied credential before a security-relevant change.

        The relay requires this proof on every call; offline mode accepts a
        missing one because the database file itself is the credential there,
        but a client that does present a passcode has it verified rather than
        ignored, so one code path cannot silently skip the check.
        """
        if not passcode and not totp_code:
            return
        row = self.conn.execute(
            """SELECT id, passcode_hash, totp_enabled, totp_secret,
                      totp_last_step, totp_backup_hashes
               FROM users WHERE id = ?""",
            (int(user_id),),
        ).fetchone()
        if row is None:
            raise EnaidError("no such user")
        self._confirm_identity(dict(row), passcode, totp_code)

    async def begin_totp_setup(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Mint a fresh secret; 2fa stays off until a code proves the app."""
        self._optional_step_up(user_id, passcode, totp_code)
        _two_factor_throttle(f"setup:{int(user_id)}")
        row = self.conn.execute(
            "SELECT username, totp_enabled FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if row is None:
            raise EnaidError("no such user")
        if int(row["totp_enabled"] or 0) == 1:
            raise EnaidError(TOTP_ALREADY_ON_ERROR)

        secret = generate_totp_secret()
        with self.conn:
            self.conn.execute(
                """UPDATE users
                   SET totp_secret = ?, totp_enabled = 0,
                       totp_backup_hashes = '', totp_last_step = 0
                   WHERE id = ?""",
                (secret, int(user_id)),
            )
        return {
            "secret": secret,
            "otpauth_uri": totp_otpauth_uri(str(row["username"]), secret),
        }

    async def confirm_totp_setup(
        self,
        user_id: int,
        code: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Prove the secret with one code, then hand over the backup codes once."""
        self._optional_step_up(user_id, passcode, totp_code)
        row = self.conn.execute(
            """SELECT totp_secret, totp_enabled, totp_last_step
               FROM users WHERE id = ?""",
            (int(user_id),),
        ).fetchone()
        if row is None:
            raise EnaidError("no such user")
        if int(row["totp_enabled"] or 0) == 1:
            raise EnaidError(TOTP_ALREADY_ON_ERROR)
        secret = str(row["totp_secret"] or "")
        if not secret:
            raise EnaidError(TOTP_SETUP_FIRST_ERROR)

        _two_factor_throttle(f"setup:{int(user_id)}")
        step = verify_totp(
            secret, code, last_step=int(row["totp_last_step"] or 0)
        )
        if step is None:
            raise AuthError(TOTP_INVALID_ERROR)

        codes = generate_backup_codes()
        hashes = ",".join(hash_backup_code(item) for item in codes)
        # the confirming code is not recorded as spent: a fresh 2fa account may
        # sign in with the same code inside the same 30-second window. Turning
        # the second factor on is a credential change, so every older session
        # generation is retired with it.
        with self.conn:
            self.conn.execute(
                """UPDATE users
                   SET totp_enabled = 1, totp_last_step = 0,
                       totp_backup_hashes = ?,
                       token_version = token_version + 1
                   WHERE id = ?""",
                (hashes, int(user_id)),
            )
        return {"totp_enabled": 1, "backup_codes": codes}

    async def disable_totp(self, user_id: int, code: str) -> dict[str, Any]:
        """One current code (or one backup code) turns the second factor off."""
        row = self.conn.execute(
            """SELECT totp_secret, totp_enabled, totp_last_step, totp_backup_hashes
               FROM users WHERE id = ?""",
            (int(user_id),),
        ).fetchone()
        if row is None:
            raise EnaidError("no such user")
        if int(row["totp_enabled"] or 0) != 1:
            raise EnaidError(TOTP_NOT_ON_ERROR)

        _two_factor_throttle(f"disable:{int(user_id)}")
        step = verify_totp(
            str(row["totp_secret"] or ""),
            code,
            last_step=int(row["totp_last_step"] or 0),
        )
        if step is None:
            if consume_backup_code(row["totp_backup_hashes"], code) is None:
                raise AuthError(TOTP_INVALID_ERROR)

        with self.conn:
            self.conn.execute(
                """UPDATE users
                   SET totp_secret = '', totp_enabled = 0,
                       totp_backup_hashes = '', totp_last_step = 0
                   WHERE id = ?""",
                (int(user_id),),
            )
        return {"totp_enabled": 0}

    async def github_login(
        self,
        access_token: str,
        *,
        totp_code: str | None = None,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        """Open (or create) the operator a verified github account belongs to.

        A verified github account is one factor only: when the row it opens has
        2fa on, ``totp_code`` must prove the second one before any session is
        handed out, exactly like a passcode login.
        """
        github_id, handle = await github_profile(access_token)
        if self._username_banned(handle):
            raise EnaidError(BANNED_USERNAME_ERROR)
        check_blocked(handle)

        row = self.conn.execute(
            "SELECT * FROM users WHERE github_id = ?", (github_id,)
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (handle,)
            ).fetchone()
            if row is not None:
                # the reserved handle belongs to the configured github account;
                # a random github user must not be able to claim it
                if handle == owner_handle() and github_id != owner_github_id():
                    raise EnaidError(
                        "that handle is reserved for the official account"
                    )
                problem = github_link_error(dict(row), github_id)
                if problem:
                    raise EnaidError(problem)
                with self.conn:
                    self.conn.execute(
                        "UPDATE users SET github_id = ? WHERE id = ?",
                        (github_id, row["id"]),
                    )
            else:
                official = 1 if github_id == owner_github_id() else 0
                if handle == owner_handle() and not official:
                    raise EnaidError(
                        "that handle is reserved for the official account"
                    )
                # the configured owner github account is the only identity
                # allowed to hold a reserved name
                if not official:
                    check_reserved_handle(handle)
                check_registration_limit(client_ip)
                with self.conn:
                    self.conn.execute(
                        """INSERT INTO users
                             (username, passcode_hash, bio, ascii_avatar,
                              accent_color, status, is_owner, github_id,
                              github_login)
                           VALUES (?, ?, ?, ?, ?, '', ?, ?, ?)""",
                        (
                            handle,
                            # a github account is never claimable by passcode
                            hash_passcode(os.urandom(24).hex()),
                            NEW_OPERATOR_BIO,
                            DEFAULT_AVATAR,
                            DEFAULT_ACCENT,
                            official,
                            github_id,
                            handle,
                        ),
                    )
                record_registration(client_ip)
                row = self.conn.execute(
                    "SELECT * FROM users WHERE github_id = ?", (github_id,)
                ).fetchone()

        if row is None:
            raise EnaidError("could not open that operator")

        if int(row["totp_enabled"] or 0) == 1:
            # github proved one factor; the app has to prove the other
            if self._second_factor(dict(row), totp_code) is None:
                return {"requires_2fa": True}

        user_id = int(row["id"])
        owner_matches = owner_github_id() > 0 and int(github_id) == owner_github_id()
        official = is_owner(dict(row)) or owner_matches
        with self.conn:
            if owner_matches and not is_owner(dict(row)):
                self.conn.execute(
                    "UPDATE users SET is_owner = 1 WHERE id = ?", (user_id,)
                )
            if official:
                self.conn.execute(
                    "UPDATE users SET github_only = 1 WHERE id = ?", (user_id,)
                )

        # the caller's own row: it needs to know whether its 2fa is on
        user = await self.get_user_by_id(user_id, private=True)
        if user is None:
            raise EnaidError("could not open that operator")
        return user

    async def link_github(
        self,
        user_id: int,
        access_token: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Attach a verified github account to an existing passcode account.

        Linking a second identity is a credential change, so the caller has to
        prove the credential it already has first: the current passcode, and
        the 2fa code on top of it when the second factor is on. A stolen
        session token on its own cannot attach an attacker's github account.
        The handle, posts, yanks and [owner] flag are untouched: only
        ``github_id``/``github_login`` change, which is what awards [gh].
        """
        target = self.conn.execute(
            """SELECT id, is_owner, passcode_hash, totp_enabled, totp_secret,
                      totp_last_step, totp_backup_hashes
               FROM users WHERE id = ?""",
            (int(user_id),),
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        self._confirm_identity(dict(target), passcode, totp_code)

        github_id, handle = await github_profile(access_token)

        taken = self.conn.execute(
            "SELECT id FROM users WHERE github_id = ?", (github_id,)
        ).fetchone()
        if taken is not None and int(taken["id"]) != int(user_id):
            raise EnaidError("GitHub account already linked to another user")

        # the official account auto-locks; everyone else keeps their choice
        official = 1 if int(target["is_owner"] or 0) == 1 else 0
        with self.conn:
            self.conn.execute(
                """UPDATE users SET github_id = ?, github_login = ?,
                          github_only = CASE WHEN ? = 1 THEN 1 ELSE github_only END
                   WHERE id = ?""",
                (github_id, handle, official, int(user_id)),
            )
        user = await self.get_user_by_id(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return user

    async def create_user(
        self,
        username: str,
        *,
        bio: str,
        ascii_avatar: str,
        accent_color: str,
        status: str = "",
        passcode: str | None = None,
    ) -> dict[str, Any]:
        handle = username.strip().lstrip("@")
        status = validate_status(status)
        with self.conn:
            self.conn.execute(
                """INSERT INTO users
                     (username, passcode_hash, bio, ascii_avatar, accent_color,
                      status, is_owner)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    handle,
                    hash_passcode(passcode) if passcode else "",
                    bio,
                    ascii_avatar,
                    accent_color,
                    status,
                    1 if owner_handle() == handle.casefold() else 0,
                ),
            )
        user = await self.get_user(username)
        if user is None:
            raise EnaidError("user insert failed")
        return user

    async def update_profile(
        self,
        user_id: int,
        *,
        bio: str,
        ascii_avatar: str,
        accent_color: str,
        status: str,
        github_only: int | None = None,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        self._suspend_lock(int(user_id))
        status = validate_status(status)
        check_blocked(bio, status)
        accent_color = sanitize_body(accent_color).strip().lower()
        if not ACCENT_RE.fullmatch(accent_color):
            raise EnaidError("accent must be a hex color like #7bd88f")
        if github_only is not None and int(github_only):
            self._optional_step_up(user_id, passcode, totp_code)
            target = self.conn.execute(
                "SELECT github_id FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
            if target is None:
                raise EnaidError("no such user")
            if int(target["github_id"] or 0) <= 0:
                raise EnaidError(
                    "link a github account before locking passcode login"
                )
        with self.conn:
            self.conn.execute(
                """UPDATE users
                   SET bio = ?, ascii_avatar = ?, accent_color = ?, status = ?,
                       github_only = COALESCE(?, github_only)
                   WHERE id = ?""",
                (
                    bio,
                    ascii_avatar,
                    accent_color,
                    status,
                    None if github_only is None else int(bool(github_only)),
                    user_id,
                ),
            )

    async def set_status(self, user_id: int, status: str) -> None:
        status = validate_status(status)
        with self.conn:
            self.conn.execute(
                "UPDATE users SET status = ? WHERE id = ?", (status, user_id)
            )

    async def delete_account(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        """Self-serve deletion: one account and everything it left behind.

        The [owner] row is never deleted through this door, and the handle is
        deliberately left out of ``banned_usernames``: a deleted operator may
        register again later.
        """
        self._optional_step_up(user_id, passcode, totp_code)
        target = self.conn.execute(
            "SELECT id, is_owner FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        if int(target["is_owner"] or 0) == 1:
            raise EnaidError(OWNER_DELETE_ERROR)

        with self.conn:
            self.conn.execute(
                """DELETE FROM post_yanks
                   WHERE user_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                """DELETE FROM post_replies
                   WHERE user_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                "DELETE FROM direct_messages WHERE sender_id = ? OR recipient_id = ?",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
                (int(user_id), int(user_id)),
            )
            # alerts and saved posts point at ids too: neither may outlive the
            # account or the posts that disappear below
            self.conn.execute(
                """DELETE FROM notifications
                   WHERE user_id = ? OR actor_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id), int(user_id)),
            )
            self.conn.execute(
                """DELETE FROM post_bookmarks
                   WHERE user_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                "DELETE FROM posts WHERE user_id = ?", (int(user_id),)
            )
            self.conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))

    # ------------------------------------------------------- presence / alerts

    async def touch_presence(self, user_id: int, activity: str = "") -> bool:
        """Record one heartbeat, at most once per HEARTBEAT_SECONDS.

        The write is skipped inside the window unless the activity label
        changed, so a five-second poll never floods the database.
        """
        now = int(time.time())
        label = str(activity or "")[:24]
        row = self.conn.execute(
            "SELECT last_seen_at, activity FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if row is None:
            return False
        if (
            now - int(row["last_seen_at"] or 0) < HEARTBEAT_SECONDS
            and label == str(row["activity"] or "")
        ):
            return False
        with self.conn:
            self.conn.execute(
                "UPDATE users SET last_seen_at = ?, activity = ? WHERE id = ?",
                (now, label, int(user_id)),
            )
        return True

    def _notify(
        self,
        user_id: int,
        actor_id: int,
        kind: str,
        post_id: int | None = None,
        snippet: str = "",
    ) -> bool:
        """Record one alert, ignoring self-actions and unknown recipients."""
        target = int(user_id or 0)
        actor = int(actor_id or 0)
        if not target or target == actor or kind not in ALERT_KINDS:
            return False
        with self.conn:
            self.conn.execute(
                """INSERT INTO notifications
                     (user_id, actor_id, kind, post_id, snippet, is_read, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (
                    target,
                    actor,
                    kind,
                    None if post_id is None else int(post_id),
                    alert_snippet(snippet),
                    _fmt(datetime.now()),
                ),
            )
            self.conn.execute(
                """DELETE FROM notifications
                   WHERE user_id = ?
                     AND id NOT IN (SELECT id FROM notifications
                                     WHERE user_id = ?
                                     ORDER BY id DESC LIMIT ?)""",
                (target, target, ALERT_LIMIT),
            )
        return True

    def _notify_mentions(
        self, actor_id: int, post_id: int | None, *bodies: Any
    ) -> int:
        """Alert every registered operator named with ``@handle``."""
        handles = mention_handles(*bodies)
        if not handles:
            return 0
        marks = ",".join("?" for _ in handles)
        rows = self.conn.execute(
            f"SELECT id FROM users WHERE username COLLATE NOCASE IN ({marks})",
            handles,
        ).fetchall()
        snippet = alert_snippet(bodies[0] if bodies else "")
        sent = 0
        for row in rows:
            if self._notify(int(row["id"]), int(actor_id), "mention", post_id, snippet):
                sent += 1
        return sent

    async def list_alerts(
        self, user_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        """The caller's newest alerts, with the actor's handle and accent."""
        rows = self.conn.execute(
            """SELECT n.*, COALESCE(u.username, '') AS actor_username,
                      COALESCE(u.accent_color, ?) AS actor_accent
               FROM notifications n LEFT JOIN users u ON u.id = n.actor_id
               WHERE n.user_id = ?
               ORDER BY n.id DESC LIMIT ?""",
            (DEFAULT_ACCENT, int(user_id), max(1, min(int(limit), ALERT_LIMIT))),
        ).fetchall()
        return [dict(row) for row in rows]

    async def unread_alert_count(self, user_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (int(user_id),),
        ).fetchone()
        return int(row[0] if row else 0)

    async def mark_alerts_read(self, user_id: int) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "UPDATE notifications SET is_read = 1"
                " WHERE user_id = ? AND is_read = 0",
                (int(user_id),),
            )
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------ posts

    def _replies_by_post(self) -> dict[int, list[dict[str, Any]]]:
        """Every reply in the feed snapshot, grouped by post, oldest first."""
        rows = self.conn.execute(
            """SELECT r.*, u.username, u.accent_color, u.is_owner AS author_owner
               FROM post_replies r
               JOIN users u ON u.id = r.user_id
               ORDER BY r.created_at ASC, r.id ASC
               LIMIT ?""",
            (REPLY_LIMIT,),
        ).fetchall()
        grouped: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(int(row["post_id"]), []).append(dict(row))
        return grouped

    async def list_posts(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT p.*, u.username, u.accent_color, u.is_owner AS author_owner,
                      u.status AS author_status,
                      (SELECT COUNT(*) FROM post_replies r
                        WHERE r.post_id = p.id) AS reply_count
               FROM posts p
               JOIN users u ON u.id = p.user_id
               ORDER BY p.created_at DESC, p.id DESC"""
        ).fetchall()
        authors = {int(user["id"]): user for user in await self.all_users()}
        replies = self._replies_by_post()
        posts: list[dict[str, Any]] = []
        for row in rows:
            post = dict(row)
            author = authors.get(int(post["user_id"]), {})
            post["author_badges"] = list(author.get("badges") or [])
            post["replies"] = replies.get(int(post["id"]), [])
            post["reply_count"] = max(
                len(post["replies"]), int(post.get("reply_count") or 0)
            )
            posts.append(post)
        return posts

    async def list_replies(self, post_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT r.*, u.username, u.accent_color, u.is_owner AS author_owner
               FROM post_replies r
               JOIN users u ON u.id = r.user_id
               WHERE r.post_id = ?
               ORDER BY r.created_at ASC, r.id ASC
               LIMIT ?""",
            (int(post_id), REPLY_LIMIT),
        ).fetchall()
        return [dict(row) for row in rows]

    async def create_reply(
        self, user_id: int, post_id: int, body: str
    ) -> dict[str, Any]:
        """Add one comment to a post after sanitizing and filtering it."""
        self._suspend_lock(int(user_id))
        body = clean_body(body, MAX_REPLY, "reply")
        check_blocked(body)
        found = self.conn.execute(
            "SELECT id FROM posts WHERE id = ?", (int(post_id),)
        ).fetchone()
        if found is None:
            raise EnaidError("that post is already gone")

        with self.conn:
            cursor = self.conn.execute(
                """INSERT INTO post_replies (post_id, user_id, body, created_at)
                   VALUES (?, ?, ?, ?)""",
                (int(post_id), int(user_id), body, _fmt(datetime.now())),
            )
        reply_id = int(cursor.lastrowid or 0)
        author = self.conn.execute(
            "SELECT user_id FROM posts WHERE id = ?", (int(post_id),)
        ).fetchone()
        if author is not None:
            self._notify(
                int(author["user_id"]), int(user_id), "reply", int(post_id), body
            )
        self._notify_mentions(int(user_id), int(post_id), body)
        await self.touch_presence(int(user_id), "replying")
        for reply in await self.list_replies(int(post_id)):
            if int(reply["id"]) == reply_id:
                return reply
        raise EnaidError("could not save that reply")

    async def delete_reply(self, actor_id: int, reply_id: int) -> None:
        """Remove a reply: its author, a [mod] or an [owner]."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        moderator_flag = (
            1 if actor is not None and is_moderator(dict(actor)) else 0
        )
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM post_replies WHERE id = ? AND (user_id = ? OR ? = 1)",
                (int(reply_id), int(actor_id), moderator_flag),
            )
        if cursor.rowcount == 0:
            raise EnaidError(
                "that reply is gone, or only its author or a moderator can delete it"
            )

    # -------------------------------------------------------- direct messages

    async def send_dm(
        self, sender_id: int, recipient_id: int, body: str
    ) -> int:
        """Send one private message after sanitizing and filtering it."""
        self._suspend_lock(int(sender_id))
        body = clean_body(body, MAX_DM, "message")
        check_blocked(body)
        if int(sender_id) == int(recipient_id):
            raise EnaidError("you cannot message yourself")
        target = self.conn.execute(
            "SELECT id FROM users WHERE id = ?", (int(recipient_id),)
        ).fetchone()
        if target is None:
            raise EnaidError("no such operator")
        with self.conn:
            cursor = self.conn.execute(
                """INSERT INTO direct_messages
                     (sender_id, recipient_id, body, is_read, created_at)
                   VALUES (?, ?, ?, 0, ?)""",
                (int(sender_id), int(recipient_id), body, _fmt(datetime.now())),
            )
        return int(cursor.lastrowid or 0)

    async def mark_dms_read(self, user_id: int) -> int:
        """Mark every message addressed to this operator as read."""
        with self.conn:
            cursor = self.conn.execute(
                """UPDATE direct_messages SET is_read = 1
                   WHERE recipient_id = ? AND is_read = 0""",
                (int(user_id),),
            )
        return max(0, int(cursor.rowcount or 0))

    def _dm_messages(self, user_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM direct_messages
               WHERE sender_id = ? OR recipient_id = ?
               ORDER BY created_at ASC, id ASC
               LIMIT ?""",
            (int(user_id), int(user_id), DM_LIMIT),
        ).fetchall()
        return [dict(row) for row in rows]

    async def dm_conversations(
        self, user_id: int
    ) -> list[dict[str, Any]]:
        users = await self.all_users()
        return build_dm_conversations(
            self._dm_messages(int(user_id)), int(user_id), users
        )

    async def unread_dm_count(self, user_id: int) -> int:
        row = self.conn.execute(
            """SELECT COUNT(*) FROM direct_messages
               WHERE recipient_id = ? AND is_read = 0""",
            (int(user_id),),
        ).fetchone()
        return int(row[0] if row else 0)

    # ------------------------------------------------------------------ chat

    async def chat_snapshot(
        self, since_id: int | None = None
    ) -> dict[str, Any]:
        """The newest chat lines, or only what is newer, plus who is online."""
        if since_id and int(since_id) > 0:
            rows = self.conn.execute(
                """SELECT * FROM chat_messages WHERE id > ?
                   ORDER BY id ASC LIMIT ?""",
                (int(since_id), CHAT_KEEP),
            ).fetchall()
        else:
            rows = list(
                self.conn.execute(
                    "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?",
                    (CHAT_DEFAULT,),
                ).fetchall()
            )
            rows.reverse()
        messages = [chat_entry(row) for row in rows]
        return {
            "messages": messages,
            "online": self._chat_online(),
            "last_id": max((entry["id"] for entry in messages), default=0),
        }

    def _chat_online(self) -> list[dict[str, Any]]:
        """Presence is the age of the last heartbeat, never a stored flag."""
        rows = self.conn.execute(
            """SELECT id, username, is_owner, is_mod FROM users
               WHERE last_seen_at >= ?
                 AND LOWER(COALESCE(status, '')) <> 'offline'
               ORDER BY username COLLATE NOCASE LIMIT ?""",
            (int(time.time()) - CHAT_ONLINE_SECONDS, CHAT_ONLINE_LIMIT),
        ).fetchall()
        return chat_online_entries(rows)

    async def send_chat(self, user_id: int, body: str) -> dict[str, Any]:
        """Post one line to [ CHAT ] after the same checks the relay runs."""
        self._suspend_lock(int(user_id))
        if chat_rate_wait(int(user_id)) > 0:
            raise EnaidError(
                "slow down: one chat message every 1.5s, twenty a minute"
            )
        message, is_action = parse_chat_body(body)
        check_blocked(message)
        user = self.conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if user is None:
            raise EnaidError("sign in again")
        author = dict(user)
        with self.conn:
            cursor = self.conn.execute(
                """INSERT INTO chat_messages
                     (user_id, username, role, body, is_action, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    int(user_id),
                    str(author.get("username") or ""),
                    chat_role(author),
                    message,
                    is_action,
                    _fmt(datetime.now()),
                ),
            )
            # the window is the whole storage policy: one hundred rows survive
            self.conn.execute(
                """DELETE FROM chat_messages
                   WHERE id <= (SELECT MAX(id) - ? FROM chat_messages)""",
                (CHAT_KEEP,),
            )
        note_chat_send(int(user_id))
        # talking is a heartbeat: the room shows who has said something lately
        await self.touch_presence(int(user_id), "chatting")
        saved = self.conn.execute(
            "SELECT * FROM chat_messages WHERE id = ?",
            (int(cursor.lastrowid or 0),),
        ).fetchone()
        return chat_entry(saved)

    async def delete_chat_message(
        self, actor_id: int, message_id: int, reason: str = ""
    ) -> None:
        """Remove one chat line: a [mod] or [owner], recorded in mod_audit."""
        actor = self.conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None:
            raise EnaidError("sign in again")
        if not is_moderator(dict(actor)):
            raise EnaidError(
                "only a [mod] or an [owner] can delete a chat message"
            )
        found = self.conn.execute(
            "SELECT username FROM chat_messages WHERE id = ?",
            (int(message_id),),
        ).fetchone()
        if found is None:
            raise EnaidError("that message is already gone")
        with self.conn:
            self.conn.execute(
                "DELETE FROM chat_messages WHERE id = ?", (int(message_id),)
            )
            self.conn.execute(
                """INSERT INTO mod_audit
                     (actor_id, actor_username, action, target, reason)
                   VALUES (?, ?, 'chat_delete', ?, ?)""",
                (
                    int(actor_id),
                    str(dict(actor).get("username") or ""),
                    f"#{int(message_id)} @{found['username']}"[:120],
                    _one_line_reason(reason, "chat moderation"),
                ),
            )

    async def add_post(
        self, user_id: int, caption: str, code_snippet: str, language: str
    ) -> int | None:
        self._suspend_lock(int(user_id))
        check_blocked(caption, code_snippet)
        check_code_safety(language, code_snippet)
        check_post_length(language, code_snippet)
        with self.conn:
            cursor = self.conn.execute(
                """INSERT INTO posts (user_id, caption, code_snippet, language, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, caption, code_snippet, language, _fmt(datetime.now())),
            )
        post_id = int(cursor.lastrowid or 0)
        self._notify_mentions(int(user_id), post_id, caption)
        await self.touch_presence(int(user_id), "posting")
        return post_id

    async def delete_post(self, user_id: int, post_id: int) -> None:
        """Remove a post: its author, a [mod] or an [owner]."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        moderator_flag = (
            1 if actor is not None and is_moderator(dict(actor)) else 0
        )
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM posts WHERE id = ? AND (user_id = ? OR ? = 1)",
                (int(post_id), int(user_id), moderator_flag),
            )
            if cursor.rowcount:
                self.conn.execute(
                    "DELETE FROM post_yanks WHERE post_id = ?", (int(post_id),)
                )
        if cursor.rowcount == 0:
            raise EnaidError(
                "that post is gone, or only its author or a moderator can delete it"
            )

    async def pin_post(self, actor_id: int, post_id: int) -> bool:
        """[owner]/[mod]: toggle one post as the feed's single pinned post.

        Pinning always clears the previous pin first, so at most one post is
        ever pinned; pressing again on the pinned post unpins it.
        """
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can pin a post")

        post_id = int(post_id)
        found = self.conn.execute(
            "SELECT is_pinned FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if found is None:
            raise EnaidError("that post is already gone")

        pinned = 0 if int(found["is_pinned"] or 0) == 1 else 1
        with self.conn:
            if pinned:
                self.conn.execute("UPDATE posts SET is_pinned = 0 WHERE is_pinned = 1")
                self.conn.execute(
                    "UPDATE posts SET is_pinned = 1 WHERE id = ?", (post_id,)
                )
            else:
                self.conn.execute(
                    "UPDATE posts SET is_pinned = 0 WHERE id = ?", (post_id,)
                )
        return bool(pinned)

    async def yank_post(self, user_id: int, post_id: int) -> int:
        """Count one yank per operator, then return the post's total.

        ``post_yanks`` is the source of truth: the insert is deduped, and the
        count is recomputed from it, so pressing ``y`` twice copies twice but
        only ever counts once. A suspended account cannot press at all.
        """
        self._suspend_lock(int(user_id))
        post_id = int(post_id)
        found = self.conn.execute(
            "SELECT id, user_id FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if found is None:
            raise EnaidError("that post is already gone")
        if int(found["user_id"]) == int(user_id):
            raise EnaidError("you cannot yank your own post")

        with self.conn:
            inserted = self.conn.execute(
                """INSERT INTO post_yanks (user_id, post_id) VALUES (?, ?)
                   ON CONFLICT(user_id, post_id) DO NOTHING""",
                (int(user_id), post_id),
            )
            self.conn.execute(
                """UPDATE posts
                   SET yanks = (SELECT COUNT(*) FROM post_yanks y
                                 WHERE y.post_id = posts.id
                                   AND y.user_id <> posts.user_id)
                   WHERE id = ?""",
                (post_id,),
            )
        if int(inserted.rowcount or 0) > 0:
            # only the first press from this operator is worth an alert
            self._notify(
                int(found["user_id"]), int(user_id), "yank", post_id, ""
            )
        await self.touch_presence(int(user_id), "yanking")
        row = self.conn.execute(
            "SELECT yanks FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        return int((row["yanks"] if row else 0) or 0)

    async def toggle_bookmark(self, user_id: int, post_id: int) -> bool:
        """Toggle one private bookmark, scoped to this operator's own row."""
        self._suspend_lock(int(user_id))
        post_id = int(post_id)
        found = self.conn.execute(
            "SELECT id FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if found is None:
            raise EnaidError("that post is already gone")

        with self.conn:
            removed = self.conn.execute(
                "DELETE FROM post_bookmarks WHERE user_id = ? AND post_id = ?",
                (int(user_id), post_id),
            )
            if int(removed.rowcount or 0) > 0:
                return False
            self.conn.execute(
                "INSERT INTO post_bookmarks (user_id, post_id) VALUES (?, ?)",
                (int(user_id), post_id),
            )
        return True

    async def ban_user(
        self,
        actor_id: int,
        user_id: int,
        reason: str = "",
        on_wall_of_shame: bool = False,
    ) -> None:
        """[owner]/[mod] moderation: drop one account and everything it wrote."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can ban a user")
        if int(actor_id) == int(user_id):
            raise EnaidError("you cannot ban your own account")

        target = self.conn.execute(
            """SELECT username, is_owner, is_mod, passcode_hash, github_id
               FROM users WHERE id = ?""",
            (int(user_id),),
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        if int(target["is_owner"] or 0) == 1:
            raise EnaidError("cannot ban the [owner] account")
        if not is_owner(dict(actor)) and int(target["is_mod"] or 0) == 1:
            raise EnaidError("a [mod] cannot ban another [mod]")

        with self.conn:
            # the handle outlives the row: record it, and who issued the ban,
            # before the account goes
            self.conn.execute(
                """INSERT INTO banned_usernames
                     (username, banned_by, reason, on_wall_of_shame,
                      passcode_hash, github_id)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(username) DO NOTHING""",
                (
                    _normalized_handle(target["username"]),
                    "owner" if is_owner(dict(actor)) else "mod",
                    normalize_ban_reason(reason),
                    1 if on_wall_of_shame else 0,
                    str(target["passcode_hash"] or ""),
                    int(target["github_id"] or 0) or None,
                ),
            )
            self.conn.execute(
                """DELETE FROM post_yanks
                   WHERE user_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                """DELETE FROM post_replies
                   WHERE user_id = ?
                      OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute(
                """DELETE FROM direct_messages
                   WHERE sender_id = ? OR recipient_id = ?""",
                (int(user_id), int(user_id)),
            )
            self.conn.execute("DELETE FROM posts WHERE user_id = ?", (int(user_id),))
            self.conn.execute(
                "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
                (int(user_id), int(user_id)),
            )
            self.conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))

    async def unban_username(self, actor_id: int, username: str) -> str:
        """[owner]/[mod]: lift a permanent handle ban."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can unban a username")

        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        entry = self.conn.execute(
            "SELECT banned_by FROM banned_usernames WHERE username = ?", (handle,)
        ).fetchone()
        if entry is None:
            raise EnaidError("that handle is not banned")
        # a legacy row has no provenance and is treated as an owner ban
        if str(entry["banned_by"] or "owner") == "owner" and not is_owner(dict(actor)):
            raise EnaidError("only an [owner] can lift an owner ban")
        with self.conn:
            self.conn.execute(
                "DELETE FROM banned_usernames WHERE username = ?", (handle,)
            )
            # lifting the ban settles the pending appeal with it
            self.conn.execute("DELETE FROM ban_appeals WHERE username = ?", (handle,))
        return handle

    async def banned_usernames(self, actor_id: int) -> list[str]:
        """[owner]/[mod]: every permanently locked handle, sorted."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can list banned usernames")
        rows = self.conn.execute(
            "SELECT username FROM banned_usernames ORDER BY username"
        ).fetchall()
        return [str(row["username"]) for row in rows]

    async def banned_users(self) -> list[dict[str, str]]:
        """The public Wall of Shame: newest bans first, capped at 50."""
        rows = self.conn.execute(
            """SELECT username, reason, banned_at FROM banned_usernames
               WHERE on_wall_of_shame = 1
               ORDER BY banned_at DESC, rowid DESC LIMIT ?""",
            (BAN_LIST_LIMIT,),
        ).fetchall()
        return [shame_entry(dict(row)) for row in rows]

    async def submit_appeal(
        self,
        username: str,
        message: str,
        *,
        passcode: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Unauthenticated: one appeal for one locked handle, by its owner.

        The caller proves it holds the banned handle -- with the passcode it
        was banned under, or the github account it was linked to -- before the
        appeal is accepted, so a stranger can neither speak for somebody else
        nor occupy their only appeal slot.
        """
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        entry = self.conn.execute(
            """SELECT username, passcode_hash, github_id FROM banned_usernames
               WHERE username = ?""",
            (handle,),
        ).fetchone()
        if entry is None:
            raise EnaidError(APPEAL_NOT_BANNED_ERROR)
        if not await verify_appeal_owner(
            dict(entry), passcode=passcode, access_token=access_token
        ):
            raise AuthError(APPEAL_OWNER_ERROR)
        body = normalize_appeal_message(message)
        pending = self.conn.execute(
            "SELECT 1 FROM ban_appeals WHERE username = ?", (handle,)
        ).fetchone()
        if pending is not None:
            raise EnaidError(APPEAL_PENDING_ERROR)
        with self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO ban_appeals (username, message) VALUES (?, ?)",
                (handle, body),
            )
        if cursor.rowcount == 0:
            raise EnaidError(APPEAL_PENDING_ERROR)
        return handle

    async def ban_appeals(self, actor_id: int) -> list[dict[str, str]]:
        """[owner]/[mod]: every pending unban appeal, oldest first."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can read ban appeals")
        rows = self.conn.execute(
            """SELECT username, message, created_at FROM ban_appeals
               ORDER BY created_at ASC, username ASC LIMIT ?""",
            (APPEAL_LIST_LIMIT,),
        ).fetchall()
        return [appeal_entry(dict(row)) for row in rows]

    async def resolve_appeal(
        self, actor_id: int, username: str, approve: bool = False
    ) -> str:
        """[owner]/[mod]: approve an appeal (unban) or dismiss it."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can resolve a ban appeal")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        pending = self.conn.execute(
            "SELECT 1 FROM ban_appeals WHERE username = ?", (handle,)
        ).fetchone()
        if pending is None:
            raise EnaidError(APPEAL_MISSING_ERROR)
        if approve:
            # unban_username re-checks provenance and clears the appeal with it
            return await self.unban_username(actor_id, handle)
        with self.conn:
            self.conn.execute("DELETE FROM ban_appeals WHERE username = ?", (handle,))
        return handle

    def _suspend_lock(self, user_id: int) -> None:
        """Refuse a write while this operator's suspension is still running."""
        row = self.conn.execute(
            "SELECT suspended_until, suspend_reason FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        message = suspension_error(dict(row)) if row is not None else None
        if message:
            raise EnaidError(message)

    async def suspend_user(
        self, actor_id: int, username: str, minutes: int, reason: str = ""
    ) -> dict[str, Any]:
        """[owner]/[mod]: mute one operator for a while, never a permanent ban."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can suspend a user")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        target = self.conn.execute(
            """SELECT id, username, is_owner, is_mod FROM users
               WHERE username = ? COLLATE NOCASE""",
            (handle,),
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        if int(target["id"]) == int(actor_id):
            raise EnaidError("you cannot suspend your own account")
        if int(target["is_owner"] or 0) == 1:
            raise EnaidError("cannot suspend the [owner] account")
        if not is_owner(dict(actor)) and int(target["is_mod"] or 0) == 1:
            raise EnaidError("a [mod] cannot suspend another [mod]")

        length = normalize_suspend_minutes(minutes)
        clean = normalize_suspend_reason(reason)
        until = int(time.time()) + length * 60
        with self.conn:
            self.conn.execute(
                """UPDATE users SET suspended_until = ?, suspend_reason = ?
                   WHERE id = ?""",
                (until, clean, int(target["id"])),
            )
        return {
            "username": _normalized_handle(target["username"]),
            "suspended_until": until,
            "suspend_reason": clean,
        }

    async def unsuspend_user(self, actor_id: int, username: str) -> str:
        """[owner]/[mod]: lift a timed suspension early."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can unsuspend a user")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        target = self.conn.execute(
            "SELECT id, suspended_until FROM users WHERE username = ? COLLATE NOCASE",
            (handle,),
        ).fetchone()
        if target is None:
            raise EnaidError("no such user")
        if int(target["suspended_until"] or 0) <= int(time.time()):
            raise EnaidError("that operator is not suspended")
        with self.conn:
            self.conn.execute(
                """UPDATE users SET suspended_until = 0, suspend_reason = ''
                   WHERE id = ?""",
                (int(target["id"]),),
            )
        return handle

    async def suspended_users(self, actor_id: int) -> list[dict[str, Any]]:
        """[owner]/[mod]: the suspensions still running, soonest expiry first."""
        actor = self.conn.execute(
            "SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),)
        ).fetchone()
        if actor is None or not is_moderator(dict(actor)):
            raise EnaidError("only an [owner] or [mod] can list suspensions")
        rows = self.conn.execute(
            """SELECT username, suspended_until, suspend_reason FROM users
               WHERE suspended_until > ?
               ORDER BY suspended_until ASC LIMIT ?""",
            (int(time.time()), SUSPEND_LIST_LIMIT),
        ).fetchall()
        return [suspension_entry(dict(row)) for row in rows]

    # ------------------------------------------------------------- friendships

    def _link(self, user_id: int, friend_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM friendships WHERE user_id = ? AND friend_id = ?",
            (user_id, friend_id),
        ).fetchone()
        return str(row["status"]) if row else None

    async def friend_count(self, user_id: int) -> int:
        row = self.conn.execute(
            """SELECT COUNT(*) FROM friendships
               WHERE user_id = ? AND status = 'accepted'""",
            (user_id,),
        ).fetchone()
        return int(row[0])

    async def profile_stats(self, user_id: int) -> dict[str, int]:
        """The public POSTS / FOLLOWERS / FOLLOWING counters for one profile."""
        uid = int(user_id)
        posts = self.conn.execute(
            "SELECT COUNT(*) FROM posts WHERE user_id = ?", (uid,)
        ).fetchone()
        followers = self.conn.execute(
            """SELECT COUNT(*) FROM friendships
               WHERE friend_id = ? AND status = 'accepted'""",
            (uid,),
        ).fetchone()
        following = self.conn.execute(
            """SELECT COUNT(*) FROM friendships
               WHERE user_id = ? AND status = 'accepted'""",
            (uid,),
        ).fetchone()
        return {
            "posts": int(posts[0] or 0),
            "followers": int(followers[0] or 0),
            "following": int(following[0] or 0),
        }

    async def list_users(self, me_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT u.*,
                      (SELECT f.status FROM friendships f
                        WHERE f.user_id = :me AND f.friend_id = u.id) AS outgoing,
                      (SELECT f.status FROM friendships f
                        WHERE f.user_id = u.id AND f.friend_id = :me) AS incoming
               FROM users u
               WHERE u.id != :me
               ORDER BY (u.status = 'online') DESC, u.username COLLATE NOCASE""",
            {"me": me_id},
        ).fetchall()

        peers: list[dict[str, Any]] = []
        for row in rows:
            peer = dict(row)
            # a suspension is private: peers never see the mute columns
            peer.pop("suspended_until", None)
            peer.pop("suspend_reason", None)
            if "accepted" in (peer["outgoing"], peer["incoming"]):
                peer["tag"] = "[=]"
            elif "pending" in (peer["outgoing"], peer["incoming"]):
                peer["tag"] = "[~]"
            else:
                peer["tag"] = "[+]"
            peers.append(peer)
        return self._decorate(peers)

    async def friend_action(self, me_id: int, other_id: int) -> str:
        """Send or accept a request. Returns sent/accepted/pending/already/self."""
        if me_id == other_id:
            return "self"
        self._suspend_lock(int(me_id))

        outgoing = self._link(me_id, other_id)
        incoming = self._link(other_id, me_id)

        if outgoing == "accepted" or incoming == "accepted":
            return "already"
        if incoming == "pending":
            with self.conn:
                self.conn.execute(
                    """UPDATE friendships SET status = 'accepted'
                       WHERE user_id = ? AND friend_id = ?""",
                    (other_id, me_id),
                )
                self.conn.execute(
                    """INSERT INTO friendships (user_id, friend_id, status)
                       VALUES (?, ?, 'accepted')
                       ON CONFLICT(user_id, friend_id) DO UPDATE SET status = 'accepted'""",
                    (me_id, other_id),
                )
            self._notify(
                int(other_id), int(me_id), "friend", None, "accepted your friend request"
            )
            await self.touch_presence(int(me_id), "friend")
            return "accepted"
        if outgoing == "pending":
            return "pending"

        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'pending')",
                (me_id, other_id),
            )
        if int(cursor.rowcount or 0) > 0:
            self._notify(
                int(other_id), int(me_id), "friend", None, "sent you a friend request"
            )
        await self.touch_presence(int(me_id), "friend")
        return "sent"


# --------------------------------------------------------------------------
# Shared read layer for the two networked modes: both pull one snapshot of
# users/posts/friendships and derive the feed, the peer list and the friend
# counts locally, so the wire format stays tiny and identical.
# --------------------------------------------------------------------------


class StateBackend:
    mode = "remote"
    label = "remote"

    def __init__(self) -> None:
        self._users: dict[int, dict[str, Any]] = {}
        self._posts: list[dict[str, Any]] = []
        self._links: dict[tuple[int, int], str] = {}
        self._replies: dict[int, list[dict[str, Any]]] = {}
        self._dms: list[dict[str, Any]] = []
        self._unread: int | None = None
        self._alerts: list[dict[str, Any]] = []
        self._alerts_unread: int | None = None
        self._banned_users: list[dict[str, Any]] = []
        self._loaded = False
        self._me_id: int | None = None
        self._token: str | None = None

    # --------------------------------------------------------------- plumbing

    async def initialize(self) -> None:
        await self.refresh()

    async def connect(self) -> None:
        return None

    async def refresh(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def logout(self, user_id: int) -> None:
        """Local modes hold no bearer token: just drop the session snapshot."""
        self._me_id = None
        self._loaded = False

    def _install(
        self,
        users: Sequence[dict[str, Any]],
        posts: Sequence[dict[str, Any]],
        links: Sequence[dict[str, Any]],
        dms: Sequence[dict[str, Any]] | None = None,
        unread: int | None = None,
        alerts: Sequence[dict[str, Any]] | None = None,
        unread_alerts: int | None = None,
        banned_users: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        early_ids = early_member_ids(users)
        self._users = {}
        for user in users:
            raw = dict(user)
            row = _public_user(raw)
            # the caller's own row keeps its 2fa state; nobody else's does
            if self._me_id is not None and int(raw.get("id") or 0) == int(self._me_id):
                row["totp_enabled"] = 1 if _count(raw, "totp_enabled") == 1 else 0
            stats = row.get("badge_stats")
            if not isinstance(stats, dict):
                stats = _empty_stats()
            row["badge_stats"] = {
                key: _count(stats, key) for key in _empty_stats()
            }
            badges = row.get("badges")
            if not isinstance(badges, list):
                # an older relay sends no badges: derive the provable ones here
                badges = compute_badges(row, row["badge_stats"], early_ids)
            row["badges"] = [
                name.strip().lower()
                for name in badges
                if isinstance(name, str) and name.strip()
            ]
            self._users[int(row["id"])] = row
        ordered = sorted(
            posts,
            key=lambda post: (str(post["created_at"]), int(post["id"])),
            reverse=True,
        )
        # the pinned post stays in the snapshot even when it is old enough to
        # fall past the newest-N window on a busy feed
        window = ordered[:FEED_LIMIT] + [
            post
            for post in ordered[FEED_LIMIT:]
            if int(post.get("is_pinned") or 0) == 1
        ]
        self._posts = []
        self._replies = {}
        for post in window:
            row = dict(post)
            # a relay from before yank counts existed sends no column at all
            row["yanks"] = max(0, int(row.get("yanks") or 0))
            row["is_pinned"] = 1 if int(row.get("is_pinned") or 0) else 0
            replies = row.get("replies")
            row["replies"] = (
                [dict(reply) for reply in replies if isinstance(reply, dict)]
                if isinstance(replies, list)
                else []
            )
            row["reply_count"] = max(
                len(row["replies"]), int(row.get("reply_count") or 0)
            )
            self._replies[int(row["id"])] = row["replies"]
            self._posts.append(row)
        self._links = {
            (int(link["user_id"]), int(link["friend_id"])): str(link["status"])
            for link in links
        }
        self._dms = [dict(message) for message in (dms or [])]
        self._unread = None if unread is None else max(0, int(unread))
        self._alerts = [dict(alert) for alert in (alerts or [])]
        self._alerts_unread = (
            None if unread_alerts is None else max(0, int(unread_alerts))
        )
        if banned_users is not None:
            self._banned_users = [
                dict(entry) for entry in banned_users if isinstance(entry, dict)
            ]
        self._loaded = True

    async def _ensure(self) -> None:
        if not self._loaded:
            await self.refresh()

    async def _invalidate(self) -> None:
        self._loaded = False

    # ------------------------------------------------------------------ reads

    async def get_user(self, username: str) -> dict[str, Any] | None:
        await self._ensure()
        handle = username.strip().lstrip("@").casefold()
        for user in self._users.values():
            if str(user.get("username", "")).casefold() == handle:
                found = dict(user)
                found.pop("suspended_until", None)
                found.pop("suspend_reason", None)
                return found
        return None

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        await self._ensure()
        user = self._users.get(int(user_id))
        return dict(user) if user else None

    async def all_users(self) -> list[dict[str, Any]]:
        await self._ensure()
        return sorted(
            (dict(user) for user in self._users.values()),
            key=lambda user: str(user.get("username", "")).lower(),
        )

    async def list_posts(self) -> list[dict[str, Any]]:
        await self._ensure()
        rows: list[dict[str, Any]] = []
        for post in self._posts:
            row = dict(post)
            author = self._users.get(int(row["user_id"]), {})
            row["username"] = author.get("username", "unknown")
            row["accent_color"] = author.get("accent_color", DEFAULT_ACCENT)
            row["author_owner"] = author.get("is_owner", 0)
            row["author_status"] = author.get("status", "offline")
            row["author_badges"] = list(author.get("badges") or [])
            rows.append(row)
        return rows

    async def list_replies(self, post_id: int) -> list[dict[str, Any]]:
        await self._ensure()
        return [dict(reply) for reply in self._replies.get(int(post_id), [])]

    async def dm_conversations(
        self, user_id: int
    ) -> list[dict[str, Any]]:
        await self._ensure()
        return build_dm_conversations(self._dms, int(user_id), self._users)

    async def unread_dm_count(self, user_id: int) -> int:
        await self._ensure()
        me = int(user_id)
        if self._unread is not None and me == int(self._me_id or 0):
            return self._unread
        return sum(
            1
            for message in self._dms
            if int(message.get("recipient_id") or 0) == me
            and int(message.get("is_read") or 0) == 0
        )

    async def touch_presence(self, user_id: int, activity: str = "") -> bool:
        """Remote backends record the heartbeat on the server side."""
        return False

    async def list_alerts(
        self, user_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        await self._ensure()
        return [dict(alert) for alert in self._alerts[: max(1, int(limit))]]

    async def unread_alert_count(self, user_id: int) -> int:
        await self._ensure()
        if self._alerts_unread is not None:
            return self._alerts_unread
        return sum(1 for alert in self._alerts if not int(alert.get("is_read") or 0))

    async def mark_alerts_read(self, user_id: int) -> int:
        raise NotImplementedError

    async def friend_count(self, user_id: int) -> int:
        await self._ensure()
        return sum(
            1
            for (owner, _friend), status in self._links.items()
            if owner == int(user_id) and status == "accepted"
        )

    async def profile_stats(self, user_id: int) -> dict[str, int]:
        await self._ensure()
        uid = int(user_id)
        followers = 0
        following = 0
        for (owner, friend), status in self._links.items():
            if status != "accepted":
                continue
            if friend == uid:
                followers += 1
            if owner == uid:
                following += 1
        posts = sum(
            1
            for post in self._posts
            if int(post.get("user_id") or 0) == uid
        )
        return {"posts": posts, "followers": followers, "following": following}

    async def list_users(self, me_id: int) -> list[dict[str, Any]]:
        await self._ensure()
        peers = []
        for user in self._users.values():
            peer = dict(user)
            peer.pop("suspended_until", None)
            peer.pop("suspend_reason", None)
            peers.append(peer)
        return tag_peers(peers, self._links, int(me_id))

    def _set_yanks(self, post_id: int, count: int) -> None:
        """Keep the local snapshot honest without rebuilding the whole feed."""
        for post in self._posts:
            if int(post["id"]) == int(post_id):
                post["yanks"] = max(0, int(count))
                return

    async def delete_post(self, user_id: int, post_id: int) -> None:
        raise NotImplementedError

    async def yank_post(self, user_id: int, post_id: int) -> int:
        raise NotImplementedError

    async def toggle_bookmark(self, user_id: int, post_id: int) -> bool:
        """Add this post to the caller's private saved list, or remove it.

        Returns whether the post is bookmarked afterwards. Implementations
        key every statement on ``user_id``, so the list is private per row.
        """
        raise NotImplementedError

    async def pin_post(self, actor_id: int, post_id: int) -> bool:
        raise NotImplementedError

    async def create_reply(
        self, user_id: int, post_id: int, body: str
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def delete_reply(self, actor_id: int, reply_id: int) -> None:
        raise NotImplementedError

    async def send_dm(
        self, sender_id: int, recipient_id: int, body: str
    ) -> int:
        raise NotImplementedError

    async def mark_dms_read(self, user_id: int) -> int:
        raise NotImplementedError

    async def chat_snapshot(
        self, since_id: int | None = None
    ) -> dict[str, Any]:
        """The chat window, or only what is newer, plus who is online."""
        raise NotImplementedError

    async def send_chat(self, user_id: int, body: str) -> dict[str, Any]:
        raise NotImplementedError

    async def delete_chat_message(
        self, actor_id: int, message_id: int, reason: str = ""
    ) -> None:
        raise NotImplementedError

    async def delete_account(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        raise NotImplementedError

    async def banned_usernames(self, actor_id: int) -> list[str]:
        raise NotImplementedError

    async def banned_users(self) -> list[dict[str, str]]:
        """The public Wall of Shame, straight from the shared snapshot."""
        await self._ensure()
        return [shame_entry(entry) for entry in self._banned_users]

    async def suspend_user(
        self, actor_id: int, username: str, minutes: int, reason: str = ""
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def unsuspend_user(self, actor_id: int, username: str) -> str:
        raise NotImplementedError

    async def suspended_users(self, actor_id: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def submit_appeal(
        self,
        username: str,
        message: str,
        *,
        passcode: str | None = None,
        access_token: str | None = None,
    ) -> str:
        raise NotImplementedError

    async def ban_appeals(self, actor_id: int) -> list[dict[str, str]]:
        raise NotImplementedError

    async def resolve_appeal(
        self, actor_id: int, username: str, approve: bool = False
    ) -> str:
        raise NotImplementedError

    async def unban_username(self, actor_id: int, username: str) -> str:
        raise NotImplementedError

    async def github_login(
        self, access_token: str, *, totp_code: str | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def link_github(
        self,
        user_id: int,
        access_token: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def grant_badge(
        self, actor_id: int, user_id: int, badge: str, remove: bool = False
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def set_mod(
        self, actor_id: int, user_id: int, is_mod: bool = True
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def friend_action(self, me_id: int, other_id: int) -> str:
        if int(me_id) == int(other_id):
            return "self"
        await self._ensure()
        me_id, other_id = int(me_id), int(other_id)

        outgoing = self._links.get((me_id, other_id))
        incoming = self._links.get((other_id, me_id))

        if outgoing == "accepted" or incoming == "accepted":
            return "already"
        if incoming == "pending":
            await self._accept_friend(me_id, other_id)
            return "accepted"
        if outgoing == "pending":
            return "pending"
        await self._request_friend(me_id, other_id)
        return "sent"

    async def _accept_friend(self, me_id: int, other_id: int) -> None:
        raise NotImplementedError

    async def _request_friend(self, me_id: int, other_id: int) -> None:
        raise NotImplementedError


# ------------------------------------------------------------------ turso mode


class TursoBackend(StateBackend):
    """Direct mode: Turso's /v2/pipeline over plain HTTP."""

    mode = "turso"
    label = "turso direct"

    def __init__(self, db_url: str, auth_token: str, timeout: float = 15.0) -> None:
        super().__init__()
        if httpx is None:  # pragma: no cover
            raise EnaidError("httpx is required for turso mode: pip install httpx")
        self.pipeline_url = _pipeline_url(db_url)
        self._auth_token = auth_token
        self._client = _httpx_client(timeout)

    async def close(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------- presence / alerts

    async def touch_presence(self, user_id: int, activity: str = "") -> bool:
        """Record one heartbeat, at most once per HEARTBEAT_SECONDS."""
        now = int(time.time())
        label = str(activity or "")[:24]
        found = await self._batch(
            [
                (
                    "SELECT last_seen_at, activity FROM users WHERE id = ?",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            return False
        row = rows[0]
        if (
            now - int(row.get("last_seen_at") or 0) < HEARTBEAT_SECONDS
            and label == str(row.get("activity") or "")
        ):
            return False
        await self._write(
            [
                (
                    "UPDATE users SET last_seen_at = ?, activity = ? WHERE id = ?",
                    (now, label, int(user_id)),
                )
            ]
        )
        return True

    async def _notify(
        self,
        user_id: int,
        actor_id: int,
        kind: str,
        post_id: int | None = None,
        snippet: str = "",
    ) -> bool:
        """Record one alert, ignoring self-actions and unknown recipients."""
        target = int(user_id or 0)
        actor = int(actor_id or 0)
        if not target or target == actor or kind not in ALERT_KINDS:
            return False
        await self._write(
            [
                (
                    """INSERT INTO notifications
                         (user_id, actor_id, kind, post_id, snippet, is_read, created_at)
                       VALUES (?, ?, ?, ?, ?, 0,
                               strftime('%Y-%m-%d %H:%M', 'now'))""",
                    (
                        target,
                        actor,
                        kind,
                        None if post_id is None else int(post_id),
                        alert_snippet(snippet),
                    ),
                ),
                (
                    """DELETE FROM notifications
                       WHERE user_id = ?
                         AND id NOT IN (SELECT id FROM notifications
                                         WHERE user_id = ?
                                         ORDER BY id DESC LIMIT ?)""",
                    (target, target, ALERT_LIMIT),
                ),
            ]
        )
        return True

    async def _notify_mentions(
        self, actor_id: int, post_id: int | None, *bodies: Any
    ) -> int:
        """Alert every registered operator named with ``@handle``."""
        handles = mention_handles(*bodies)
        if not handles:
            return 0
        marks = ",".join("?" for _ in handles)
        found = await self._batch(
            [
                (
                    f"SELECT id FROM users WHERE username COLLATE NOCASE IN ({marks})",
                    handles,
                )
            ]
        )
        snippet = alert_snippet(bodies[0] if bodies else "")
        sent = 0
        for row in found[0]["rows"]:
            if await self._notify(row.get("id"), int(actor_id), "mention", post_id, snippet):
                sent += 1
        return sent

    async def list_alerts(
        self, user_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        found = await self._batch(
            [
                (
                    """SELECT n.*, COALESCE(u.username, '') AS actor_username,
                              COALESCE(u.accent_color, ?) AS actor_accent
                       FROM notifications n LEFT JOIN users u ON u.id = n.actor_id
                       WHERE n.user_id = ?
                       ORDER BY n.id DESC LIMIT ?""",
                    (
                        DEFAULT_ACCENT,
                        int(user_id),
                        max(1, min(int(limit), ALERT_LIMIT)),
                    ),
                )
            ]
        )
        return [dict(row) for row in found[0]["rows"]]

    async def unread_alert_count(self, user_id: int) -> int:
        found = await self._batch(
            [
                (
                    "SELECT COUNT(*) AS total FROM notifications"
                    " WHERE user_id = ? AND is_read = 0",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        return int((rows[0].get("total") if rows else 0) or 0)

    async def mark_alerts_read(self, user_id: int) -> int:
        result = await self._write(
            [
                (
                    "UPDATE notifications SET is_read = 1"
                    " WHERE user_id = ? AND is_read = 0",
                    (int(user_id),),
                )
            ]
        )
        return int(result[0]["affected"] or 0)

    # -------------------------------------------------------------- transport

    async def _batch(
        self, statements: Sequence[tuple[str, Sequence[Any]]]
    ) -> list[dict[str, Any]]:
        requests: list[dict[str, Any]] = []
        for sql, args in statements:
            stmt: dict[str, Any] = {"sql": sql}
            if args:
                stmt["args"] = [_encode_value(arg) for arg in args]
            requests.append({"type": "execute", "stmt": stmt})
        requests.append({"type": "close"})

        try:
            response = await self._client.post(
                self.pipeline_url,
                json={"requests": requests},
                headers={"Authorization": f"Bearer {self._auth_token}"},
            )
        except Exception as exc:  # httpx raises a family of transport errors
            raise EnaidError(f"turso unreachable ({type(exc).__name__})") from exc

        if response.status_code != 200:
            raise EnaidError(
                f"turso http {response.status_code}: {response.text[:180]}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise EnaidError("turso sent a non-JSON reply") from exc

        results = payload.get("results") or []
        decoded: list[dict[str, Any]] = []
        for index, _statement in enumerate(statements):
            entry = results[index] if index < len(results) else {}
            if entry.get("type") != "ok":
                message = (entry.get("error") or {}).get("message", "statement failed")
                raise EnaidError(f"turso: {message}")
            result = (entry.get("response") or {}).get("result") or {}
            columns = [col.get("name") for col in result.get("cols") or []]
            rows = [
                {columns[i]: _decode_value(cell) for i, cell in enumerate(row)}
                for row in result.get("rows") or []
            ]
            raw_id = result.get("last_insert_rowid")
            decoded.append(
                {
                    "rows": rows,
                    "affected": int(result.get("affected_row_count") or 0),
                    "last_insert_rowid": int(raw_id) if raw_id is not None else None,
                }
            )
        return decoded

    async def _write(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> list[dict[str, Any]]:
        """Multi-statement mutation, wrapped so Turso applies it atomically."""
        results = await self._batch([("BEGIN", ())] + list(statements) + [("COMMIT", ())])
        return results[1:-1]

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        """Read one operator straight from the database, never from a snapshot.

        ``is_owner`` and ``is_mod`` decide every privileged action, so they are
        always the stored values: a [mod] dismissed on another machine loses
        its powers on the very next request instead of keeping them until this
        client's next ``refresh()``.
        """
        found = await self._batch(
            [
                ("SELECT * FROM users WHERE id = ?", (int(user_id),)),
                (
                    "SELECT post_id FROM post_bookmarks"
                    " WHERE user_id = ? ORDER BY post_id",
                    (int(user_id),),
                ),
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            return None
        user = dict(rows[0])
        # private to this row: the query is filtered by the requested user id
        user["bookmarked_post_ids"] = [
            int(row["post_id"]) for row in found[1]["rows"]
        ]
        return user

    # ----------------------------------------------------------------- schema

    async def initialize(self) -> None:
        # migrations first: the schema indexes a column older tables lack
        await self._migrate()
        await self._batch([(statement, ()) for statement in schema_statements()])
        await self.refresh()

    async def _migrate(self) -> None:
        """Add columns that pre-date this client; existing tables are untouched."""
        for ddl in (
            "ALTER TABLE users ADD COLUMN passcode_hash TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE users ADD COLUMN is_owner INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN is_mod INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN github_id INTEGER",
            "ALTER TABLE users ADD COLUMN github_login TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE users ADD COLUMN github_only INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN extra_badges TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE posts ADD COLUMN yanks INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE posts ADD COLUMN is_pinned INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE banned_usernames ADD COLUMN banned_by TEXT NOT NULL DEFAULT 'owner'",
            "ALTER TABLE banned_usernames ADD COLUMN reason TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN suspended_until INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN suspend_reason TEXT DEFAULT ''",
            "ALTER TABLE banned_usernames"
            " ADD COLUMN on_wall_of_shame INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN totp_secret TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN totp_enabled INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN totp_backup_hashes TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN totp_last_step INTEGER DEFAULT 0",
            "ALTER TABLE banned_usernames"
            " ADD COLUMN passcode_hash TEXT DEFAULT ''",
            "ALTER TABLE banned_usernames ADD COLUMN github_id INTEGER",
        ):
            try:
                await self._batch([(ddl, ())])
            except EnaidError:
                pass  # duplicate column: the database already has it

    async def refresh(self) -> None:
        me = int(self._me_id or 0)
        (
            users,
            posts,
            links,
            languages,
            given,
            received,
            friends,
            replies,
            dms,
        ) = await self._batch(
            [
                ("SELECT * FROM users", ()),
                (
                    f"SELECT * FROM posts ORDER BY created_at DESC, id DESC LIMIT {FEED_LIMIT}",
                    (),
                ),
                ("SELECT user_id, friend_id, status FROM friendships", ()),
                (BADGE_LANGUAGE_SQL, ()),
                (BADGE_YANKS_GIVEN_SQL, ()),
                (BADGE_YANKS_RECEIVED_SQL, ()),
                (BADGE_FRIENDS_SQL, ()),
                (
                    """SELECT r.*, u.username, u.accent_color,
                              u.is_owner AS author_owner
                       FROM post_replies r
                       JOIN users u ON u.id = r.user_id
                       ORDER BY r.created_at ASC, r.id ASC
                       LIMIT ?""",
                    (REPLY_LIMIT,),
                ),
                (
                    """SELECT * FROM direct_messages
                       WHERE sender_id = ? OR recipient_id = ?
                       ORDER BY created_at ASC, id ASC
                       LIMIT ?""",
                    (me, me, DM_LIMIT),
                ),
            ]
        )
        stats = build_badge_stats(
            languages["rows"],
            given["rows"],
            received["rows"],
            friends["rows"],
        )
        grouped: dict[int, list[dict[str, Any]]] = {}
        for reply in replies["rows"]:
            grouped.setdefault(int(reply.get("post_id") or 0), []).append(reply)
        for post in posts["rows"]:
            post_replies = grouped.get(int(post.get("id") or 0), [])
            post["replies"] = post_replies
            post["reply_count"] = len(post_replies)

        early_ids = early_member_ids(users["rows"])
        decorated = [
            decorate_user(user, stats, early_ids=early_ids) for user in users["rows"]
        ]
        self._install(
            decorated,
            posts["rows"],
            links["rows"],
            dms=dms["rows"],
        )

    # ------------------------------------------------------------------ users

    async def _username_banned(self, username: str) -> bool:
        """Whether an [owner] ever banned this handle for good."""
        found = await self._batch(
            [
                (
                    "SELECT username FROM banned_usernames WHERE username = ?",
                    (_normalized_handle(username),),
                )
            ]
        )
        return bool(found[0]["rows"])

    async def login_or_register(
        self,
        username: str,
        passcode: str,
        *,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        username = username.strip().lstrip("@")
        # a banned handle is refused before shape checks, so casing never slips
        if await self._username_banned(username):
            raise EnaidError(BANNED_USERNAME_ERROR)
        validate_new_user(username, passcode)
        check_blocked(username)

        found = await self._batch(
            [("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,))]
        )
        row = found[0]["rows"][0] if found[0]["rows"] else None
        if row is not None and github_only_locked(row):
            raise EnaidError(GITHUB_LOCK_ERROR)

        if row is None:
            # the official handle is claimed through github (with
            # ENAID_OWNER_GITHUB_ID) or create_user, never by first registration
            check_reserved_handle(username)
            if owner_handle() == username.casefold():
                raise EnaidError("that handle is reserved for the official account")
            validate_passcode_strength(username, passcode)
            inserted = await self._write(
                [
                    (
                        """INSERT INTO users
                             (username, passcode_hash, bio, ascii_avatar, accent_color,
                              status)
                           VALUES (?, ?, ?, ?, ?, '')""",
                        (
                            username,
                            hash_passcode(passcode),
                            NEW_OPERATOR_BIO,
                            DEFAULT_AVATAR,
                            DEFAULT_ACCENT,
                        ),
                    )
                ]
            )
            user_id = inserted[0]["last_insert_rowid"]
        elif not row.get("passcode_hash"):
            # a seeded handle may be claimed once -- except the reserved handle
            if owner_handle() == username.casefold() and not is_owner(dict(row)):
                raise EnaidError("that handle is reserved for the official account")
            validate_passcode_strength(username, passcode)
            await self._write(
                [
                    (
                        "UPDATE users SET passcode_hash = ? WHERE id = ?",
                        (hash_passcode(passcode), row["id"]),
                    )
                ]
            )
            user_id = int(row["id"])
        elif not verify_passcode(passcode, str(row["passcode_hash"])):
            raise AuthError("passcode rejected for that handle")
        else:
            user_id = int(row["id"])
            if passcode_needs_rehash(str(row["passcode_hash"])):
                # transparently upgrade a legacy SHA-256 hash on a correct login
                await self._write(
                    [
                        (
                            "UPDATE users SET passcode_hash = ? WHERE id = ?",
                            (hash_passcode(passcode), user_id),
                        )
                    ]
                )

        if not user_id:
            raise EnaidError("could not open that operator")

        if row is not None and int(row.get("totp_enabled") or 0) == 1:
            # the passcode was right, but 2fa still owes a second factor
            offered = normalize_totp_code(totp_code or "")
            if not offered:
                return {"requires_2fa": True}
            await self._spend_second_factor(dict(row), offered)

        # matching the official handle never grants is_owner: the role is only
        # kept by a row that already stored it, or granted by github id/bootstrap
        updates: list[tuple[str, Sequence[Any]]] = []
        await self._write(updates)
        self._me_id = int(user_id)
        await self.refresh()

        user = self._users.get(int(user_id))
        if user is None:
            raise EnaidError("could not open that operator")
        return dict(user)

    async def _spend_second_factor(self, row: dict[str, Any], code: str) -> None:
        """Spend one 2fa code atomically, or raise when it is already spent.

        The step only advances while the stored step is still older, and a
        backup code is only removed while the stored list is still the one
        that was read, so two requests racing on one code cannot both pass.
        """
        user_id = int(row["id"])
        _two_factor_throttle(f"login:{user_id}")
        step = verify_totp(
            str(row.get("totp_secret") or ""),
            code,
            last_step=int(row.get("totp_last_step") or 0),
        )
        if step is not None:
            result = await self._write(
                [
                    (
                        "UPDATE users SET totp_last_step = ?"
                        " WHERE id = ? AND totp_last_step < ?",
                        (step, user_id, step),
                    )
                ]
            )
            if not result[0].get("affected"):
                raise AuthError(TOTP_INVALID_ERROR)
            return

        stored = str(row.get("totp_backup_hashes") or "")
        remaining = consume_backup_code(stored, code)
        if remaining is None:
            raise AuthError(TOTP_INVALID_ERROR)
        result = await self._write(
            [
                (
                    "UPDATE users SET totp_backup_hashes = ?"
                    " WHERE id = ? AND totp_backup_hashes = ?",
                    (remaining, user_id, stored),
                )
            ]
        )
        if not result[0].get("affected"):
            raise AuthError(TOTP_INVALID_ERROR)

    async def _confirm_identity(
        self, row: dict[str, Any], passcode: str | None, totp_code: str | None
    ) -> None:
        """Require the current passcode, plus the 2fa code when one is set."""
        stored = str(row.get("passcode_hash") or "")
        offered = passcode if isinstance(passcode, str) else ""
        if not stored or not offered or not verify_passcode(offered, stored):
            raise AuthError(GITHUB_LINK_AUTH_ERROR)
        if _count(row, "totp_enabled") == 1:
            if not normalize_totp_code(totp_code or ""):
                raise AuthError(TWO_FACTOR_REQUIRED_ERROR)
            await self._spend_second_factor(row, totp_code or "")

    def _own_row(self, user_id: int) -> None:
        """2fa lives on the caller's own row and is never edited for another."""
        if self._me_id is None or int(user_id) != int(self._me_id):
            raise EnaidError("sign in again: session token rejected")

    async def _optional_step_up(
        self, user_id: int, passcode: str | None, totp_code: str | None
    ) -> None:
        """Check a supplied credential before a security-relevant change."""
        if not passcode and not totp_code:
            return
        found = await self._batch(
            [
                (
                    """SELECT id, passcode_hash, totp_enabled, totp_secret,
                              totp_last_step, totp_backup_hashes
                       FROM users WHERE id = ?""",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        await self._confirm_identity(dict(rows[0]), passcode, totp_code)

    async def begin_totp_setup(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Mint a fresh secret; 2fa stays off until a code proves the app."""
        self._own_row(user_id)
        await self._optional_step_up(user_id, passcode, totp_code)
        _two_factor_throttle(f"setup:{int(user_id)}")
        found = await self._batch(
            [
                (
                    "SELECT username, totp_enabled FROM users WHERE id = ?",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        if int(rows[0].get("totp_enabled") or 0) == 1:
            raise EnaidError(TOTP_ALREADY_ON_ERROR)

        secret = generate_totp_secret()
        await self._write(
            [
                (
                    """UPDATE users
                       SET totp_secret = ?, totp_enabled = 0,
                           totp_backup_hashes = '', totp_last_step = 0
                       WHERE id = ?""",
                    (secret, int(user_id)),
                )
            ]
        )
        return {
            "secret": secret,
            "otpauth_uri": totp_otpauth_uri(str(rows[0].get("username") or ""), secret),
        }

    async def confirm_totp_setup(
        self,
        user_id: int,
        code: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Prove the secret with one code, then hand over the backup codes once."""
        self._own_row(user_id)
        await self._optional_step_up(user_id, passcode, totp_code)
        found = await self._batch(
            [
                (
                    """SELECT totp_secret, totp_enabled, totp_last_step
                       FROM users WHERE id = ?""",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        row = dict(rows[0])
        if int(row.get("totp_enabled") or 0) == 1:
            raise EnaidError(TOTP_ALREADY_ON_ERROR)
        secret = str(row.get("totp_secret") or "")
        if not secret:
            raise EnaidError(TOTP_SETUP_FIRST_ERROR)

        _two_factor_throttle(f"setup:{int(user_id)}")
        step = verify_totp(
            secret, code, last_step=int(row.get("totp_last_step") or 0)
        )
        if step is None:
            raise AuthError(TOTP_INVALID_ERROR)

        codes = generate_backup_codes()
        hashes = ",".join(hash_backup_code(item) for item in codes)
        # the confirming code is not recorded as spent: a fresh 2fa account may
        # sign in with the same code inside the same 30-second window
        # turning the second factor on is a credential change: every session
        # generation older than it is retired with it
        await self._write(
            [
                (
                    """UPDATE users
                       SET totp_enabled = 1, totp_last_step = 0,
                           totp_backup_hashes = ?,
                           token_version = token_version + 1
                       WHERE id = ?""",
                    (hashes, int(user_id)),
                )
            ]
        )
        return {"totp_enabled": 1, "backup_codes": codes}

    async def disable_totp(self, user_id: int, code: str) -> dict[str, Any]:
        """One current code (or one backup code) turns the second factor off."""
        self._own_row(user_id)
        found = await self._batch(
            [
                (
                    """SELECT totp_secret, totp_enabled, totp_last_step,
                              totp_backup_hashes
                       FROM users WHERE id = ?""",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        row = dict(rows[0])
        if int(row.get("totp_enabled") or 0) != 1:
            raise EnaidError(TOTP_NOT_ON_ERROR)

        _two_factor_throttle(f"disable:{int(user_id)}")
        step = verify_totp(
            str(row.get("totp_secret") or ""),
            code,
            last_step=int(row.get("totp_last_step") or 0),
        )
        if step is None:
            if consume_backup_code(row.get("totp_backup_hashes"), code) is None:
                raise AuthError(TOTP_INVALID_ERROR)

        await self._write(
            [
                (
                    """UPDATE users
                       SET totp_secret = '', totp_enabled = 0,
                           totp_backup_hashes = '', totp_last_step = 0
                       WHERE id = ?""",
                    (int(user_id),),
                )
            ]
        )
        return {"totp_enabled": 0}

    async def github_login(
        self, access_token: str, *, totp_code: str | None = None
    ) -> dict[str, Any]:
        """Verify the github token here, then link or create the row in Turso.

        An account with 2fa on still owes its code: github proves one factor
        only, exactly like a passcode does.
        """
        github_id, handle = await github_profile(access_token)
        if await self._username_banned(handle):
            raise EnaidError(BANNED_USERNAME_ERROR)
        check_blocked(handle)

        found = await self._batch(
            [("SELECT * FROM users WHERE github_id = ?", (github_id,))]
        )
        row = found[0]["rows"][0] if found[0]["rows"] else None

        if row is None:
            looked = await self._batch(
                [
                    (
                        "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                        (handle,),
                    )
                ]
            )
            row = looked[0]["rows"][0] if looked[0]["rows"] else None
            if row is not None:
                if handle == owner_handle() and github_id != owner_github_id():
                    raise EnaidError(
                        "that handle is reserved for the official account"
                    )
                problem = github_link_error(row, github_id)
                if problem:
                    raise EnaidError(problem)
                await self._write(
                    [
                        (
                            "UPDATE users SET github_id = ? WHERE id = ?",
                            (github_id, int(row["id"])),
                        )
                    ]
                )
                row = dict(row, github_id=github_id)
            else:
                official = 1 if github_id == owner_github_id() else 0
                if handle == owner_handle() and not official:
                    raise EnaidError(
                        "that handle is reserved for the official account"
                    )
                if not official:
                    check_reserved_handle(handle)
                inserted = await self._write(
                    [
                        (
                            """INSERT INTO users
                                 (username, passcode_hash, bio, ascii_avatar,
                                  accent_color, status, is_owner, github_id,
                                  github_login)
                               VALUES (?, ?, ?, ?, ?, '', ?, ?, ?)""",
                            (
                                handle,
                                # a github account is never claimable by passcode
                                hash_passcode(os.urandom(24).hex()),
                                NEW_OPERATOR_BIO,
                                DEFAULT_AVATAR,
                                DEFAULT_ACCENT,
                                official,
                                github_id,
                                handle,
                            ),
                        )
                    ]
                )
                row = {
                    "id": int(inserted[0]["last_insert_rowid"] or 0),
                    "username": handle,
                }

        user_id = int(row["id"])
        if not user_id:
            raise EnaidError("could not open that operator")

        if int(row.get("totp_enabled") or 0) == 1:
            offered = normalize_totp_code(totp_code or "")
            if not offered:
                return {"requires_2fa": True}
            await self._spend_second_factor(dict(row), offered)

        owner_matches = owner_github_id() > 0 and int(github_id) == owner_github_id()
        official = is_owner(dict(row)) or owner_matches
        updates: list[tuple[str, Sequence[Any]]] = []
        if owner_matches and not is_owner(dict(row)):
            updates.append(
                ("UPDATE users SET is_owner = 1 WHERE id = ?", (user_id,))
            )
        if official:
            updates.append(
                ("UPDATE users SET github_only = 1 WHERE id = ?", (user_id,))
            )
        await self._write(updates)

        self._me_id = user_id
        await self.refresh()
        user = self._users.get(user_id)
        if user is None:
            raise EnaidError("could not open that operator")
        return dict(user)

    async def link_github(
        self,
        user_id: int,
        access_token: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Attach a verified github account to an existing passcode account.

        The current passcode (and the 2fa code when one is set) proves the
        caller really owns the row it is about to attach an identity to, so a
        stolen session token cannot bind an attacker's github account.
        """
        target = await self._batch(
            [
                (
                    """SELECT id, is_owner, passcode_hash, totp_enabled,
                              totp_secret, totp_last_step, totp_backup_hashes
                       FROM users WHERE id = ?""",
                    (int(user_id),),
                )
            ]
        )
        if not target[0]["rows"]:
            raise EnaidError("no such user")
        await self._confirm_identity(
            dict(target[0]["rows"][0]), passcode, totp_code
        )

        github_id, handle = await github_profile(access_token)

        taken = await self._batch(
            [("SELECT id FROM users WHERE github_id = ?", (github_id,))]
        )
        row = taken[0]["rows"][0] if taken[0]["rows"] else None
        if row is not None and int(row["id"]) != int(user_id):
            raise EnaidError("GitHub account already linked to another user")

        # the official account auto-locks; everyone else keeps their choice
        official = 1 if int(target[0]["rows"][0].get("is_owner") or 0) == 1 else 0
        await self._write(
            [
                (
                    """UPDATE users SET github_id = ?, github_login = ?,
                              github_only = CASE WHEN ? = 1 THEN 1 ELSE github_only END
                       WHERE id = ?""",
                    (github_id, handle, official, int(user_id)),
                )
            ]
        )
        await self.refresh()
        user = self._users.get(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return dict(user)

    async def grant_badge(
        self, actor_id: int, user_id: int, badge: str, remove: bool = False
    ) -> dict[str, Any]:
        """[owner]-only: grant or remove one custom lowercase badge."""
        actor = await self.get_user_by_id(actor_id)
        if not is_owner(actor):
            raise EnaidError("only an [owner] can grant a badge")

        name = normalize_granted_badge(badge)
        target = await self.get_user_by_id(user_id)
        if target is None:
            raise EnaidError("no such user")

        extras = parse_extra_badges(target.get("extra_badges"))
        if remove:
            if name not in extras:
                raise EnaidError("that operator does not hold that badge")
            extras = [item for item in extras if item != name]
            await self._write(
                [
                    (
                        "UPDATE users SET extra_badges = ? WHERE id = ?",
                        (",".join(extras), int(user_id)),
                    )
                ]
            )
            await self.refresh()
        elif name not in extras:
            if len(extras) >= MAX_CUSTOM_BADGES:
                raise EnaidError(
                    f"that operator already holds {MAX_CUSTOM_BADGES} custom badges"
                )
            extras.append(name)
            await self._write(
                [
                    (
                        "UPDATE users SET extra_badges = ? WHERE id = ?",
                        (",".join(extras), int(user_id)),
                    )
                ]
            )
            await self.refresh()

        updated = await self.get_user_by_id(int(user_id))
        if updated is None:
            raise EnaidError("no such user")
        return updated

    async def set_mod(
        self, actor_id: int, user_id: int, is_mod: bool = True
    ) -> dict[str, Any]:
        """[owner]-only: appoint or dismiss one [mod]."""
        actor = await self.get_user_by_id(actor_id)
        if not is_owner(actor):
            raise EnaidError("only an [owner] can change moderator status")

        target = await self.get_user_by_id(user_id)
        if target is None:
            raise EnaidError("no such user")
        if is_owner(target):
            raise EnaidError("the [owner] account cannot be a moderator")

        await self._write(
            [
                (
                    "UPDATE users SET is_mod = ? WHERE id = ?",
                    (1 if is_mod else 0, int(user_id)),
                )
            ]
        )
        await self.refresh()
        updated = await self.get_user_by_id(int(user_id))
        if updated is None:
            raise EnaidError("no such user")
        return updated

    async def update_profile(
        self,
        user_id: int,
        *,
        bio: str,
        ascii_avatar: str,
        accent_color: str,
        status: str,
        github_only: int | None = None,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        await self._suspend_lock(int(user_id))
        status = validate_status(status)
        check_blocked(bio, status)
        accent_color = sanitize_body(accent_color).strip().lower()
        if not ACCENT_RE.fullmatch(accent_color):
            raise EnaidError("accent must be a hex color like #7bd88f")
        if github_only is not None and int(github_only):
            await self._optional_step_up(user_id, passcode, totp_code)
            target = await self._batch(
                [("SELECT github_id FROM users WHERE id = ?", (int(user_id),))]
            )
            if not target[0]["rows"]:
                raise EnaidError("no such user")
            if int(target[0]["rows"][0].get("github_id") or 0) <= 0:
                raise EnaidError(
                    "link a github account before locking passcode login"
                )
        await self._write(
            [
                (
                    """UPDATE users
                       SET bio = ?, ascii_avatar = ?, accent_color = ?, status = ?,
                           github_only = COALESCE(?, github_only)
                       WHERE id = ?""",
                    (
                        bio,
                        ascii_avatar,
                        accent_color,
                        status,
                        None if github_only is None else int(bool(github_only)),
                        int(user_id),
                    ),
                )
            ]
        )
        await self.refresh()

    async def set_status(self, user_id: int, status: str) -> None:
        status = validate_status(status)
        await self._write(
            [("UPDATE users SET status = ? WHERE id = ?", (status, int(user_id)))]
        )
        await self.refresh()

    async def delete_account(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        """Self-serve deletion: one account and everything it left behind."""
        await self._optional_step_up(user_id, passcode, totp_code)
        target = await self.get_user_by_id(int(user_id))
        if target is None:
            raise EnaidError("no such user")
        if is_owner(target):
            raise EnaidError(OWNER_DELETE_ERROR)

        await self._write(
            [
                (
                    """DELETE FROM post_yanks
                       WHERE user_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM post_replies
                       WHERE user_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM direct_messages
                       WHERE sender_id = ? OR recipient_id = ?""",
                    (int(user_id), int(user_id)),
                ),
                (
                    "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
                    (int(user_id), int(user_id)),
                ),
                ("DELETE FROM posts WHERE user_id = ?", (int(user_id),)),
                ("DELETE FROM users WHERE id = ?", (int(user_id),)),
            ]
        )
        await self.refresh()

    # ------------------------------------------------------------------ posts

    async def add_post(
        self, user_id: int, caption: str, code_snippet: str, language: str
    ) -> int | None:
        await self._suspend_lock(int(user_id))
        check_blocked(caption, code_snippet)
        check_code_safety(language, code_snippet)
        check_post_length(language, code_snippet)
        inserted = await self._write(
            [
                (
                    """INSERT INTO posts (user_id, caption, code_snippet, language, created_at)
                       VALUES (?, ?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))""",
                    (int(user_id), caption, code_snippet, language),
                )
            ]
        )
        post_id = int(inserted[0]["last_insert_rowid"] or 0)
        await self._notify_mentions(int(user_id), post_id, caption)
        await self.touch_presence(int(user_id), "posting")
        await self.refresh()
        return post_id

    async def delete_post(self, user_id: int, post_id: int) -> None:
        actor = await self.get_user_by_id(user_id)
        result = await self._write(
            [
                (
                    "DELETE FROM posts WHERE id = ? AND (user_id = ? OR ? = 1)",
                    (
                        int(post_id),
                        int(user_id),
                        1 if is_moderator(actor) else 0,
                    ),
                ),
                (
                    """DELETE FROM post_replies
                       WHERE post_id = ?
                         AND NOT EXISTS (SELECT 1 FROM posts WHERE id = ?)""",
                    (int(post_id), int(post_id)),
                ),
                (
                    """DELETE FROM post_yanks
                       WHERE post_id = ?
                         AND NOT EXISTS (SELECT 1 FROM posts WHERE id = ?)""",
                    (int(post_id), int(post_id)),
                ),
            ]
        )
        if result[0]["affected"] == 0:
            raise EnaidError(
                "that post is gone, or only its author or a moderator can delete it"
            )
        await self.refresh()

    async def yank_post(self, user_id: int, post_id: int) -> int:
        """Count one yank per operator, then return the post's total."""
        await self._suspend_lock(int(user_id))
        post_id = int(post_id)
        found = await self._batch(
            [("SELECT id, user_id FROM posts WHERE id = ?", (post_id,))]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("that post is already gone")
        author_id = int(rows[0].get("user_id") or 0)
        if author_id == int(user_id):
            raise EnaidError("you cannot yank your own post")

        results = await self._write(
            [
                (
                    """INSERT INTO post_yanks (user_id, post_id) VALUES (?, ?)
                       ON CONFLICT(user_id, post_id) DO NOTHING""",
                    (int(user_id), post_id),
                ),
                (
                    """UPDATE posts
                       SET yanks = (SELECT COUNT(*) FROM post_yanks y
                                     WHERE y.post_id = posts.id
                                       AND y.user_id <> posts.user_id)
                       WHERE id = ?""",
                    (post_id,),
                ),
                ("SELECT yanks FROM posts WHERE id = ?", (post_id,)),
            ]
        )
        rows = results[2]["rows"]
        count = int((rows[0].get("yanks") if rows else 0) or 0)
        if int(results[0]["affected"] or 0) > 0:
            # only the first press from this operator is worth an alert
            await self._notify(author_id, int(user_id), "yank", post_id, "")
        await self.touch_presence(int(user_id), "yanking")
        self._set_yanks(post_id, count)
        return count

    async def toggle_bookmark(self, user_id: int, post_id: int) -> bool:
        """Toggle one private bookmark, keyed on the caller's own user id."""
        await self._suspend_lock(int(user_id))
        post_id = int(post_id)
        found = await self._batch(
            [("SELECT id FROM posts WHERE id = ?", (post_id,))]
        )
        if not found[0]["rows"]:
            raise EnaidError("that post is already gone")

        removed = await self._write(
            [
                (
                    "DELETE FROM post_bookmarks"
                    " WHERE user_id = ? AND post_id = ?",
                    (int(user_id), post_id),
                )
            ]
        )
        if int(removed[0]["affected"] or 0) > 0:
            return False
        await self._write(
            [
                (
                    "INSERT INTO post_bookmarks (user_id, post_id)"
                    " VALUES (?, ?)",
                    (int(user_id), post_id),
                )
            ]
        )
        return True

    async def pin_post(self, actor_id: int, post_id: int) -> bool:
        """[owner]/[mod]: toggle one post as the feed's single pinned post."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can pin a post")

        post_id = int(post_id)
        found = await self._batch(
            [("SELECT id, is_pinned FROM posts WHERE id = ?", (post_id,))]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("that post is already gone")

        pinned = 0 if int(rows[0].get("is_pinned") or 0) == 1 else 1
        if pinned:
            statements = [
                ("UPDATE posts SET is_pinned = 0 WHERE is_pinned = 1", ()),
                ("UPDATE posts SET is_pinned = 1 WHERE id = ?", (post_id,)),
            ]
        else:
            statements = [
                ("UPDATE posts SET is_pinned = 0 WHERE id = ?", (post_id,)),
            ]
        await self._write(statements)
        await self.refresh()
        return bool(pinned)

    async def create_reply(
        self, user_id: int, post_id: int, body: str
    ) -> dict[str, Any]:
        """Add one comment to a post after sanitizing and filtering it."""
        await self._suspend_lock(int(user_id))
        body = clean_body(body, MAX_REPLY, "reply")
        check_blocked(body)
        found = await self._batch(
            [("SELECT id, user_id FROM posts WHERE id = ?", (int(post_id),))]
        )
        posts = found[0]["rows"]
        if not posts:
            raise EnaidError("that post is already gone")

        inserted = await self._write(
            [
                (
                    """INSERT INTO post_replies (post_id, user_id, body, created_at)
                       VALUES (?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))""",
                    (int(post_id), int(user_id), body),
                )
            ]
        )
        reply_id = int(inserted[0]["last_insert_rowid"] or 0)
        await self._notify(
            int(posts[0].get("user_id") or 0), int(user_id), "reply", int(post_id), body
        )
        await self._notify_mentions(int(user_id), int(post_id), body)
        await self.touch_presence(int(user_id), "replying")
        await self.refresh()
        for reply in self._replies.get(int(post_id), []):
            if int(reply.get("id") or 0) == reply_id:
                return dict(reply)
        return {
            "id": reply_id,
            "post_id": int(post_id),
            "user_id": int(user_id),
            "body": body,
        }

    async def delete_reply(self, actor_id: int, reply_id: int) -> None:
        """Remove a reply: its author, a [mod] or an [owner]."""
        actor = await self.get_user_by_id(actor_id)
        moderator_flag = 1 if is_moderator(actor) else 0
        result = await self._write(
            [
                (
                    "DELETE FROM post_replies WHERE id = ? AND (user_id = ? OR ? = 1)",
                    (int(reply_id), int(actor_id), moderator_flag),
                )
            ]
        )
        if result[0]["affected"] == 0:
            raise EnaidError(
                "that reply is gone, or only its author or a moderator can delete it"
            )
        await self.refresh()

    async def send_dm(
        self, sender_id: int, recipient_id: int, body: str
    ) -> int:
        """Send one private message after sanitizing and filtering it."""
        await self._suspend_lock(int(sender_id))
        body = clean_body(body, MAX_DM, "message")
        check_blocked(body)
        if int(sender_id) == int(recipient_id):
            raise EnaidError("you cannot message yourself")
        target = await self._batch(
            [("SELECT id FROM users WHERE id = ?", (int(recipient_id),))]
        )
        if not target[0]["rows"]:
            raise EnaidError("no such operator")
        inserted = await self._write(
            [
                (
                    """INSERT INTO direct_messages
                         (sender_id, recipient_id, body, is_read, created_at)
                       VALUES (?, ?, ?, 0, strftime('%Y-%m-%d %H:%M', 'now'))""",
                    (int(sender_id), int(recipient_id), body),
                )
            ]
        )
        await self.refresh()
        return int(inserted[0]["last_insert_rowid"] or 0)

    async def mark_dms_read(self, user_id: int) -> int:
        """Mark every message addressed to this operator as read."""
        result = await self._write(
            [
                (
                    """UPDATE direct_messages SET is_read = 1
                       WHERE recipient_id = ? AND is_read = 0""",
                    (int(user_id),),
                )
            ]
        )
        await self.refresh()
        return max(0, int(result[0]["affected"] or 0))

    # ------------------------------------------------------------------ chat

    async def chat_snapshot(
        self, since_id: int | None = None
    ) -> dict[str, Any]:
        """The newest chat lines, or only what is newer, plus who is online."""
        incremental = bool(since_id and int(since_id) > 0)
        window = (
            (
                """SELECT * FROM chat_messages WHERE id > ?
                   ORDER BY id ASC LIMIT ?""",
                (int(since_id), CHAT_KEEP),
            )
            if incremental
            else (
                "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?",
                (CHAT_DEFAULT,),
            )
        )
        results = await self._batch(
            [
                window,
                (
                    """SELECT id, username, is_owner, is_mod FROM users
                       WHERE last_seen_at >= ?
                         AND LOWER(COALESCE(status, '')) <> 'offline'
                       ORDER BY username COLLATE NOCASE LIMIT ?""",
                    (int(time.time()) - CHAT_ONLINE_SECONDS, CHAT_ONLINE_LIMIT),
                ),
            ]
        )
        rows = list(results[0]["rows"])
        if not incremental:
            rows.reverse()
        messages = [chat_entry(row) for row in rows]
        return {
            "messages": messages,
            "online": chat_online_entries(results[1]["rows"]),
            "last_id": max((entry["id"] for entry in messages), default=0),
        }

    async def send_chat(self, user_id: int, body: str) -> dict[str, Any]:
        """Post one line to [ CHAT ] after the same checks the relay runs."""
        await self._suspend_lock(int(user_id))
        if chat_rate_wait(int(user_id)) > 0:
            raise EnaidError(
                "slow down: one chat message every 1.5s, twenty a minute"
            )
        message, is_action = parse_chat_body(body)
        check_blocked(message)
        author = await self.get_user_by_id(int(user_id))
        if author is None:
            raise EnaidError("sign in again")
        inserted = await self._write(
            [
                (
                    """INSERT INTO chat_messages
                         (user_id, username, role, body, is_action, created_at)
                       VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))""",
                    (
                        int(user_id),
                        str(author.get("username") or ""),
                        chat_role(author),
                        message,
                        is_action,
                    ),
                ),
                (
                    """DELETE FROM chat_messages
                       WHERE id <= (SELECT MAX(id) - ? FROM chat_messages)""",
                    (CHAT_KEEP,),
                ),
            ]
        )
        note_chat_send(int(user_id))
        await self.touch_presence(int(user_id), "chatting")
        message_id = int(inserted[0].get("last_insert_rowid") or 0)
        return chat_entry(
            {
                "id": message_id,
                "user_id": int(user_id),
                "username": str(author.get("username") or ""),
                "role": chat_role(author),
                "body": message,
                "is_action": is_action,
                "created_at": _fmt(datetime.now()),
            }
        )

    async def delete_chat_message(
        self, actor_id: int, message_id: int, reason: str = ""
    ) -> None:
        """Remove one chat line: a [mod] or [owner], recorded in mod_audit."""
        actor = await self.get_user_by_id(int(actor_id))
        if actor is None:
            raise EnaidError("sign in again")
        if not is_moderator(actor):
            raise EnaidError(
                "only a [mod] or an [owner] can delete a chat message"
            )
        found = await self._batch(
            [
                (
                    "SELECT username FROM chat_messages WHERE id = ?",
                    (int(message_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        if not rows:
            raise EnaidError("that message is already gone")
        await self._write(
            [
                (
                    "DELETE FROM chat_messages WHERE id = ?",
                    (int(message_id),),
                ),
                (
                    """INSERT INTO mod_audit
                         (actor_id, actor_username, action, target, reason)
                       VALUES (?, ?, 'chat_delete', ?, ?)""",
                    (
                        int(actor_id),
                        str(actor.get("username") or ""),
                        f"#{int(message_id)} @{rows[0].get('username') or ''}"[:120],
                        _one_line_reason(reason, "chat moderation"),
                    ),
                ),
            ]
        )
        await self.refresh()

    async def ban_user(
        self,
        actor_id: int,
        user_id: int,
        reason: str = "",
        on_wall_of_shame: bool = False,
    ) -> None:
        """[owner]/[mod] moderation: drop one account and everything it wrote."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can ban a user")
        if int(actor_id) == int(user_id):
            raise EnaidError("you cannot ban your own account")
        target = await self.get_user_by_id(user_id)
        if target is None:
            raise EnaidError("no such user")
        if is_owner(target):
            raise EnaidError("cannot ban the [owner] account")
        if not is_owner(actor) and int(target.get("is_mod") or 0) == 1:
            raise EnaidError("a [mod] cannot ban another [mod]")

        await self._write(
            [
                # the handle outlives the row: record it, and who issued the
                # ban, before the account goes
                (
                    """INSERT INTO banned_usernames
                         (username, banned_by, reason, on_wall_of_shame,
                          passcode_hash, github_id)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(username) DO NOTHING""",
                    (
                        _normalized_handle(target.get("username")),
                        "owner" if is_owner(actor) else "mod",
                        normalize_ban_reason(reason),
                        1 if on_wall_of_shame else 0,
                        str(target.get("passcode_hash") or ""),
                        int(target.get("github_id") or 0) or None,
                    ),
                ),
                (
                    """DELETE FROM post_yanks
                       WHERE user_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM post_replies
                       WHERE user_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM direct_messages
                       WHERE sender_id = ? OR recipient_id = ?""",
                    (int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM notifications
                       WHERE user_id = ? OR actor_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id), int(user_id)),
                ),
                (
                    """DELETE FROM post_bookmarks
                       WHERE user_id = ?
                          OR post_id IN (SELECT id FROM posts WHERE user_id = ?)""",
                    (int(user_id), int(user_id)),
                ),
                ("DELETE FROM posts WHERE user_id = ?", (int(user_id),)),
                (
                    "DELETE FROM friendships WHERE user_id = ? OR friend_id = ?",
                    (int(user_id), int(user_id)),
                ),
                ("DELETE FROM users WHERE id = ?", (int(user_id),)),
            ]
        )
        await self.refresh()

    async def unban_username(self, actor_id: int, username: str) -> str:
        """[owner]/[mod]: lift a permanent handle ban."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can unban a username")

        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        found = await self._batch(
            [
                (
                    "SELECT banned_by FROM banned_usernames WHERE username = ?",
                    (handle,),
                )
            ]
        )
        entry = found[0]["rows"][0] if found[0]["rows"] else None
        if entry is None:
            raise EnaidError("that handle is not banned")
        # a legacy row has no provenance and is treated as an owner ban
        if str(entry.get("banned_by") or "owner") == "owner" and not is_owner(actor):
            raise EnaidError("only an [owner] can lift an owner ban")
        result = await self._write(
            [
                ("DELETE FROM banned_usernames WHERE username = ?", (handle,)),
                # lifting the ban settles the pending appeal with it
                ("DELETE FROM ban_appeals WHERE username = ?", (handle,)),
            ]
        )
        if result[0]["affected"] == 0:
            raise EnaidError("that handle is not banned")
        return handle

    async def banned_usernames(self, actor_id: int) -> list[str]:
        """[owner]/[mod]: every permanently locked handle, sorted."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can list banned usernames")
        found = await self._batch(
            [("SELECT username FROM banned_usernames ORDER BY username", ())]
        )
        return [str(row.get("username") or "") for row in found[0]["rows"]]

    async def banned_users(self) -> list[dict[str, str]]:
        """The public Wall of Shame: newest bans first, capped at 50."""
        found = await self._batch(
            [
                (
                    """SELECT username, reason, banned_at FROM banned_usernames
                       WHERE on_wall_of_shame = 1
                       ORDER BY banned_at DESC, rowid DESC LIMIT ?""",
                    (BAN_LIST_LIMIT,),
                )
            ]
        )
        return [shame_entry(row) for row in found[0]["rows"]]

    async def submit_appeal(
        self,
        username: str,
        message: str,
        *,
        passcode: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Unauthenticated: one appeal for one locked handle, by its owner."""
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        found = await self._batch(
            [
                (
                    """SELECT username, passcode_hash, github_id
                         FROM banned_usernames WHERE username = ?""",
                    (handle,),
                )
            ]
        )
        entry = found[0]["rows"][0] if found[0]["rows"] else None
        if entry is None:
            raise EnaidError(APPEAL_NOT_BANNED_ERROR)
        if not await verify_appeal_owner(
            dict(entry), passcode=passcode, access_token=access_token
        ):
            raise AuthError(APPEAL_OWNER_ERROR)
        body = normalize_appeal_message(message)
        pending = await self._batch(
            [("SELECT 1 FROM ban_appeals WHERE username = ?", (handle,))]
        )
        if pending[0]["rows"]:
            raise EnaidError(APPEAL_PENDING_ERROR)
        result = await self._write(
            [
                (
                    "INSERT OR IGNORE INTO ban_appeals (username, message)"
                    " VALUES (?, ?)",
                    (handle, body),
                )
            ]
        )
        if not result[0].get("affected"):
            raise EnaidError(APPEAL_PENDING_ERROR)
        return handle

    async def ban_appeals(self, actor_id: int) -> list[dict[str, str]]:
        """[owner]/[mod]: every pending unban appeal, oldest first."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can read ban appeals")
        found = await self._batch(
            [
                (
                    """SELECT username, message, created_at FROM ban_appeals
                       ORDER BY created_at ASC, username ASC LIMIT ?""",
                    (APPEAL_LIST_LIMIT,),
                )
            ]
        )
        return [appeal_entry(row) for row in found[0]["rows"]]

    async def resolve_appeal(
        self, actor_id: int, username: str, approve: bool = False
    ) -> str:
        """[owner]/[mod]: approve an appeal (unban) or dismiss it."""
        actor = await self.get_user_by_id(actor_id)
        if not is_moderator(actor):
            raise EnaidError("only an [owner] or [mod] can resolve a ban appeal")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        pending = await self._batch(
            [("SELECT 1 FROM ban_appeals WHERE username = ?", (handle,))]
        )
        if not pending[0]["rows"]:
            raise EnaidError(APPEAL_MISSING_ERROR)
        if approve:
            # unban_username re-checks provenance and clears the appeal with it
            return await self.unban_username(actor_id, handle)
        await self._write(
            [("DELETE FROM ban_appeals WHERE username = ?", (handle,))]
        )
        return handle

    async def _suspend_lock(self, user_id: int) -> None:
        """Refuse a write while this operator's suspension is still running."""
        found = await self._batch(
            [
                (
                    "SELECT suspended_until, suspend_reason FROM users WHERE id = ?",
                    (int(user_id),),
                )
            ]
        )
        rows = found[0]["rows"]
        message = suspension_error(rows[0]) if rows else None
        if message:
            raise EnaidError(message)

    async def suspend_user(
        self, actor_id: int, username: str, minutes: int, reason: str = ""
    ) -> dict[str, Any]:
        """[owner]/[mod]: mute one operator for a while, never a permanent ban."""
        actor = await self._batch(
            [("SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),))]
        )
        actor_rows = actor[0]["rows"]
        if not actor_rows or not is_moderator(actor_rows[0]):
            raise EnaidError("only an [owner] or [mod] can suspend a user")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        target = await self._batch(
            [
                (
                    """SELECT id, username, is_owner, is_mod FROM users
                       WHERE username = ? COLLATE NOCASE""",
                    (handle,),
                )
            ]
        )
        rows = target[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        row = rows[0]
        target_id = int(row.get("id") or 0)
        if target_id == int(actor_id):
            raise EnaidError("you cannot suspend your own account")
        if is_owner(row):
            raise EnaidError("cannot suspend the [owner] account")
        if not is_owner(actor_rows[0]) and int(row.get("is_mod") or 0) == 1:
            raise EnaidError("a [mod] cannot suspend another [mod]")

        length = normalize_suspend_minutes(minutes)
        clean = normalize_suspend_reason(reason)
        until = int(time.time()) + length * 60
        await self._write(
            [
                (
                    """UPDATE users SET suspended_until = ?, suspend_reason = ?
                       WHERE id = ?""",
                    (until, clean, target_id),
                )
            ]
        )
        await self.refresh()
        return {
            "username": _normalized_handle(row.get("username")),
            "suspended_until": until,
            "suspend_reason": clean,
        }

    async def unsuspend_user(self, actor_id: int, username: str) -> str:
        """[owner]/[mod]: lift a timed suspension early."""
        actor = await self._batch(
            [("SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),))]
        )
        actor_rows = actor[0]["rows"]
        if not actor_rows or not is_moderator(actor_rows[0]):
            raise EnaidError("only an [owner] or [mod] can unsuspend a user")
        handle = _normalized_handle(username)
        if not handle:
            raise EnaidError("a username is required")
        target = await self._batch(
            [
                (
                    "SELECT id, suspended_until FROM users"
                    " WHERE username = ? COLLATE NOCASE",
                    (handle,),
                )
            ]
        )
        rows = target[0]["rows"]
        if not rows:
            raise EnaidError("no such user")
        if int(rows[0].get("suspended_until") or 0) <= int(time.time()):
            raise EnaidError("that operator is not suspended")
        await self._write(
            [
                (
                    """UPDATE users SET suspended_until = 0, suspend_reason = ''
                       WHERE id = ?""",
                    (int(rows[0].get("id") or 0),),
                )
            ]
        )
        await self.refresh()
        return handle

    async def suspended_users(self, actor_id: int) -> list[dict[str, Any]]:
        """[owner]/[mod]: the suspensions still running, soonest expiry first."""
        actor = await self._batch(
            [("SELECT is_owner, is_mod FROM users WHERE id = ?", (int(actor_id),))]
        )
        actor_rows = actor[0]["rows"]
        if not actor_rows or not is_moderator(actor_rows[0]):
            raise EnaidError("only an [owner] or [mod] can list suspensions")
        found = await self._batch(
            [
                (
                    """SELECT username, suspended_until, suspend_reason FROM users
                       WHERE suspended_until > ?
                       ORDER BY suspended_until ASC LIMIT ?""",
                    (int(time.time()), SUSPEND_LIST_LIMIT),
                )
            ]
        )
        return [suspension_entry(row) for row in found[0]["rows"]]

    # ------------------------------------------------------------- friendships

    async def _accept_friend(self, me_id: int, other_id: int) -> None:
        await self._suspend_lock(int(me_id))
        await self._write(
            [
                (
                    "UPDATE friendships SET status = 'accepted' WHERE user_id = ? AND friend_id = ?",
                    (other_id, me_id),
                ),
                (
                    """INSERT INTO friendships (user_id, friend_id, status)
                       VALUES (?, ?, 'accepted')
                       ON CONFLICT(user_id, friend_id) DO UPDATE SET status = 'accepted'""",
                    (me_id, other_id),
                ),
            ]
        )
        await self._notify(
            int(other_id), int(me_id), "friend", None, "accepted your friend request"
        )
        await self.touch_presence(int(me_id), "friend")
        await self.refresh()

    async def _request_friend(self, me_id: int, other_id: int) -> None:
        await self._suspend_lock(int(me_id))
        await self._write(
            [
                (
                    """INSERT INTO friendships (user_id, friend_id, status)
                       VALUES (?, ?, 'pending')
                       ON CONFLICT(user_id, friend_id) DO NOTHING""",
                    (me_id, other_id),
                ),
            ]
        )
        await self._notify(
            int(other_id), int(me_id), "friend", None, "sent you a friend request"
        )
        await self.touch_presence(int(me_id), "friend")
        await self.refresh()


# ------------------------------------------------------------------ relay mode


class RelayBackend(StateBackend):
    """Public mode: talk only to the Cloudflare Worker, never to Turso."""

    mode = "relay"

    def __init__(
        self,
        api_url: str,
        timeout: float = 12.0,
        fallback_url: str | Sequence[str] | None = None,
    ) -> None:
        super().__init__()
        if httpx is None:  # pragma: no cover
            raise EnaidError("httpx is required for relay mode: pip install httpx")
        self.api_url = _remote_url(
            api_url.rstrip("/"), "relay url", ("https", "http")
        )
        # Mirrors reached only after the one before cannot be connected to:
        # the built-in Vercel and Netlify proxies, or a list supplied through
        # `ENAID_RELAY_FALLBACK_URL`. Duplicates and the primary itself are
        # dropped so a failed POST is never retried against the same host.
        # Every mirror must be TLS: a plain HTTP relay would expose passcodes
        # and session tokens to anyone on the network.
        if isinstance(fallback_url, str):
            candidates: Sequence[str] = (fallback_url,)
        else:
            candidates = fallback_url or ()
        self.fallback_urls: list[str] = []
        for candidate in candidates:
            raw_url = (candidate or "").strip().rstrip("/")
            if not raw_url:
                continue
            url = _remote_url(raw_url, "mirror url", ("https", "http"))
            if url != self.api_url and url not in self.fallback_urls:
                self.fallback_urls.append(url)
        self._active_url = self.api_url
        self._request_timeout = timeout
        self._state_version: int | None = None
        self._client = _httpx_client(timeout, connect=RELAY_CONNECT_TIMEOUT)

    @property
    def using_fallback(self) -> bool:
        """Whether this session has moved to the mirror after a failed connect."""
        return self._active_url != self.api_url

    @property
    def label(self) -> str:
        """The login screen shows exactly which relay is receiving the login."""
        host = urlsplit(self._active_url).hostname or self._active_url
        suffix = " (mirror)" if self.using_fallback else ""
        return f"relay {host}{suffix}"

    def _connect_budget(self, url: str) -> Any:
        """How long one host gets for its TCP/TLS handshake.

        A filtered host fails at the connect, so most mirrors keep the short
        cap. The free Render instance sleeps when idle and may need several
        seconds just to accept the socket, so it alone is given the longer one.
        """
        host = (urlsplit(url).hostname or "").lower()
        for suffix in RELAY_COLD_START_HOSTS:
            if host == suffix or host.endswith("." + suffix):
                return httpx.Timeout(
                    self._request_timeout, connect=RELAY_WAKE_CONNECT_TIMEOUT
                )
        return httpx.Timeout(self._request_timeout, connect=RELAY_CONNECT_TIMEOUT)

    async def _post(self, body: dict[str, Any]) -> Any:
        """POST one action, moving down the mirror list only when blocked.

        Only a failure that happens before the request reaches the relay moves
        down the list: a blocked host fails at the connect, DNS, TLS or proxy
        stage, which is what ``RETRYABLE_CONNECT_ERRORS`` covers. A read
        timeout, or a connection dropped mid-answer, means the relay may
        already have applied the action -- replaying the body on another mirror
        would duplicate a post, a ban or an account creation -- so those are
        raised instead. An error *status* still means the relay answered, so it
        is handed back untouched and never diverts traffic to a mirror. The
        first URL that answers becomes the active one for the rest of the
        session; if it later stops answering, the next call walks the list
        again from the top.
        """
        targets = [self._active_url, self.api_url, *self.fallback_urls]
        ordered: list[str] = []
        for url in targets:
            if url and url not in ordered:
                ordered.append(url)
        last_error: Exception | None = None
        for url in ordered:
            try:
                response = await self._client.post(
                    url, json=body, timeout=self._connect_budget(url)
                )
            except RETRYABLE_CONNECT_ERRORS as exc:
                # nothing was delivered: the next mirror may still answer
                last_error = exc
                continue
            except Exception as exc:
                # the request may already have been applied: never replay it
                raise EnaidError(
                    f"relay did not answer ({type(exc).__name__}); "
                    "the request may already have been applied"
                ) from exc
            self._active_url = url
            return response
        raise EnaidError(f"relay unreachable ({type(last_error).__name__})")

    async def close(self) -> None:
        await self._client.aclose()

    def _require_self(self, user_id: int | None) -> None:
        """A relay session can only ever write as its own operator."""
        if self._me_id is not None and user_id is not None and int(user_id) != self._me_id:
            raise EnaidError("relay sessions can only act as the signed-in operator")

    async def _call(self, action: str, **payload: Any) -> dict[str, Any]:
        body: dict[str, Any] = {"action": action}
        if self._token:
            body["token"] = self._token
        body.update(payload)

        response = await self._post(body)

        try:
            data = response.json()
        except ValueError as exc:
            raise EnaidError(
                f"relay http {response.status_code}: not an enaid relay"
            ) from exc

        if not isinstance(data, dict) or not data.get("ok"):
            message = (data or {}).get("error") if isinstance(data, dict) else None
            if isinstance(data, dict) and data.get("code") == "auth":
                raise AuthError(message or "passcode rejected for that handle")
            raise EnaidError(message or f"relay http {response.status_code}")
        return data

    # ------------------------------------------------------------------ state

    async def initialize(self) -> None:
        await self.refresh()

    async def refresh(self) -> None:
        """Pull the shared snapshot, or skip it when the relay says untouched.

        ``since_version`` lets the worker answer a routine poll with a stamp
        instead of the whole feed; only the unread counter can differ per
        operator in that case, and the worker sends that one live.
        """
        payload: dict[str, Any] = {}
        if self._state_version is not None:
            payload["since_version"] = self._state_version
        data = await self._call("get_state", **payload)

        version = data.get("version")
        if isinstance(version, (int, str)) and str(version).isdigit():
            self._state_version = int(version)

        if data.get("unchanged"):
            self._unread = max(0, int(data.get("unread_dm_count") or 0))
            self._alerts_unread = max(
                0, int(data.get("unread_alert_count") or 0)
            )
            # bookmarks are private, so they move without bumping the shared
            # feed version; adopt the caller's fresh list from this poll
            saved = data.get("bookmarked_post_ids")
            if isinstance(saved, list) and self._me_id is not None:
                mine = self._users.get(int(self._me_id))
                if mine is not None:
                    mine["bookmarked_post_ids"] = [
                        int(post_id)
                        for post_id in saved
                        if str(post_id).lstrip("-").isdigit()
                    ]
            return

        messages: list[dict[str, Any]] = []
        for conversation in data.get("dm_conversations") or []:
            if not isinstance(conversation, dict):
                continue
            peer_id = int(conversation.get("peer_id") or 0)
            for message in conversation.get("messages") or []:
                if not isinstance(message, dict):
                    continue
                row = dict(message)
                row.setdefault("peer_id", peer_id)
                messages.append(row)
        users = list(data.get("users") or [])
        # the public list strips github identity; the caller's own row arrives
        # separately with the details its profile editor needs
        me_row = data.get("me")
        if isinstance(me_row, dict):
            mine = _private_user(me_row)
            me_id = int(mine.get("id") or 0)
            replaced = False
            for index, user in enumerate(users):
                if isinstance(user, dict) and int(user.get("id") or 0) == me_id:
                    users[index] = mine
                    replaced = True
                    break
            if not replaced and me_id:
                users.append(mine)
        self._install(
            users,
            data.get("posts") or [],
            data.get("friendships") or [],
            dms=messages,
            unread=int(data.get("unread_dm_count") or 0),
            alerts=data.get("alerts") or [],
            unread_alerts=int(data.get("unread_alert_count") or 0),
            banned_users=data.get("banned_users") or [],
        )

    async def profile_stats(self, user_id: int) -> dict[str, int]:
        """Ask the relay for exact counters; fall back to the local snapshot."""
        uid = int(user_id)
        data: dict[str, Any] = {}
        try:
            data = await self._call("profile_stats", user_id=uid)
        except EnaidError:
            data = {}
        local: dict[str, int] | None = None
        out: dict[str, int] = {}
        for key in ("posts", "followers", "following"):
            raw = data.get(key) if isinstance(data, dict) else None
            if raw is None or isinstance(raw, bool):
                if local is None:
                    local = await super().profile_stats(uid)
                out[key] = local[key]
                continue
            try:
                out[key] = max(0, int(raw))
            except (TypeError, ValueError):
                if local is None:
                    local = await super().profile_stats(uid)
                out[key] = local[key]
        return out

    async def login_or_register(
        self,
        username: str,
        passcode: str,
        *,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        username = username.strip().lstrip("@")
        validate_new_user(username, passcode)

        payload: dict[str, Any] = {"username": username, "passcode": passcode}
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        data = await self._call("login_or_register", **payload)
        if data.get("requires_2fa"):
            # the passcode was right, but no session is issued until a code
            return {"requires_2fa": True}
        return await self._adopt_session(data)

    async def begin_totp_setup(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """The worker mints the secret and returns the provisioning URI once.

        Starting setup changes how the account can be opened, so the worker
        wants the current passcode (or the linked github account) as proof that
        the caller is the operator, not merely a token holder.
        """
        self._require_self(user_id)
        payload: dict[str, Any] = {"passcode": passcode or ""}
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        data = await self._call("begin_totp_setup", **payload)
        return {
            "secret": str(data.get("secret") or ""),
            "otpauth_uri": str(data.get("otpauth_uri") or ""),
        }

    async def confirm_totp_setup(
        self,
        user_id: int,
        code: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Confirm the secret; the backup codes come back exactly once."""
        self._require_self(user_id)
        payload: dict[str, Any] = {
            "code": normalize_totp_code(code),
            "passcode": passcode or "",
        }
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        data = await self._call("confirm_totp_setup", **payload)
        codes = [str(item) for item in (data.get("backup_codes") or [])]
        # turning 2fa on revokes every older session token, so this caller has
        # to keep the fresh one the worker minted in the same answer
        token = data.get("token")
        if isinstance(token, str) and token:
            self._token = token
        await self.refresh()
        return {"totp_enabled": 1, "backup_codes": codes}

    async def disable_totp(self, user_id: int, code: str) -> dict[str, Any]:
        """One current code (or one backup code) turns the second factor off."""
        self._require_self(user_id)
        await self._call("disable_totp", code=normalize_totp_code(code))
        await self.refresh()
        return {"totp_enabled": 0}

    async def github_login(
        self, access_token: str, *, totp_code: str | None = None
    ) -> dict[str, Any]:
        """The worker verifies the github token and issues the usual session.

        An account with 2fa on answers ``requires_2fa`` first: github proves
        one factor only, and the code has to follow.
        """
        if not isinstance(access_token, str) or not access_token.strip():
            raise EnaidError("a github access token is required")
        payload: dict[str, Any] = {"access_token": access_token.strip()}
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        data = await self._call("github_login", **payload)
        if data.get("requires_2fa"):
            return {"requires_2fa": True}
        return await self._adopt_session(data)

    async def link_github(
        self,
        user_id: int,
        access_token: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """The worker verifies the token, then links it to the signed-in row."""
        self._require_self(user_id)
        if not isinstance(access_token, str) or not access_token.strip():
            raise EnaidError("a github access token is required")
        payload: dict[str, Any] = {
            "access_token": access_token.strip(),
            "passcode": passcode or "",
        }
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        data = await self._call("link_github", **payload)
        if data.get("requires_2fa"):
            raise AuthError(TWO_FACTOR_REQUIRED_ERROR)
        await self.refresh()
        user = self._users.get(int(user_id))
        if user is None:
            raise EnaidError("could not open that operator")
        return dict(user)

    async def _adopt_session(self, data: dict[str, Any]) -> dict[str, Any]:
        """Store a relay-issued token and reload the snapshot it unlocks."""
        token = data.get("token")
        user = data.get("user")
        if not isinstance(token, str) or not token or not isinstance(user, dict):
            raise EnaidError("relay returned an incomplete session")

        self._token = token
        self._me_id = int(user["id"])
        # a new session must never inherit another snapshot's stamp
        self._state_version = None
        self._users[self._me_id] = _public_user(user)
        self._loaded = False
        await self.refresh()

        stored = self._users.get(self._me_id)
        if stored is None:
            raise EnaidError("could not open that operator")
        return dict(stored)

    async def add_post(
        self, user_id: int, caption: str, code_snippet: str, language: str
    ) -> int | None:
        self._require_self(user_id)
        check_code_safety(language, code_snippet)
        check_post_length(language, code_snippet)
        data = await self._call(
            "create_post",
            caption=caption,
            code_snippet=code_snippet,
            language=language,
        )
        await self.refresh()
        post_id = data.get("id")
        return int(post_id) if isinstance(post_id, (int, str)) and str(post_id).isdigit() else None

    async def update_profile(
        self,
        user_id: int,
        *,
        bio: str,
        ascii_avatar: str,
        accent_color: str,
        status: str,
        github_only: int | None = None,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        # The worker scopes this to the token owner; check it on this side too.
        self._require_self(user_id)
        status = validate_status(status)
        payload: dict[str, Any] = {
            "bio": bio,
            "ascii_avatar": ascii_avatar,
            "accent_color": accent_color,
            "status": status,
        }
        if github_only is not None:
            payload["github_only"] = int(bool(github_only))
            # turning the lock on needs the credential the worker asks for
            if payload["github_only"] == 1:
                payload["passcode"] = passcode or ""
                offered = normalize_totp_code(totp_code or "")
                if offered:
                    payload["totp_code"] = offered
        await self._call("update_profile", **payload)
        await self.refresh()

    async def set_status(self, user_id: int, status: str) -> None:
        self._require_self(user_id)
        await self._call("update_profile", status=status)
        await self.refresh()

    async def logout(self, user_id: int) -> None:
        """Revoke this session on the relay, then forget it locally.

        The worker bumps users.token_version, so every token minted before the
        sign-out stops working -- including a copy that leaked elsewhere.
        """
        self._require_self(user_id)
        try:
            await self._call("logout")
        finally:
            self._token = None
            self._me_id = None
            self._state_version = None
            self._users = {}
            self._posts = []
            self._links = {}
            self._replies = {}
            self._dms = []
            self._unread = None
            self._loaded = False

    async def bootstrap_owner(
        self, user_id: int, bootstrap: str
    ) -> dict[str, Any]:
        """Present the relay's ENAID_OWNER_BOOTSTRAP secret to earn [owner]."""
        self._require_self(user_id)
        data = await self._call("bootstrap_owner", bootstrap=bootstrap)
        user = data.get("user")
        if not isinstance(user, dict):
            raise EnaidError("relay returned no operator")
        stored = _public_user(user)
        self._users[int(stored["id"])] = stored
        await self.refresh()
        return dict(self._users.get(int(stored["id"])) or stored)

    async def delete_account(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        """The worker deletes the token owner's row, then this session ends.

        No user_id or username is sent: the relay derives the target strictly
        from the verified session token. The passcode (and the 2fa code when
        one is set) is the proof the worker requires, because erasing an
        account is exactly what a stolen token would be used for.
        """
        self._require_self(user_id)
        payload: dict[str, Any] = {"passcode": passcode or ""}
        offered = normalize_totp_code(totp_code or "")
        if offered:
            payload["totp_code"] = offered
        await self._call("delete_account", **payload)
        self._token = None
        self._me_id = None
        self._state_version = None
        self._users = {}
        self._posts = []
        self._links = {}
        self._replies = {}
        self._dms = []
        self._unread = None
        self._loaded = False

    async def delete_post(self, user_id: int, post_id: int) -> None:
        """The worker re-checks author-or-[owner] against the signed token."""
        self._require_self(user_id)
        await self._call("delete_post", post_id=int(post_id))
        await self.refresh()

    async def yank_post(self, user_id: int, post_id: int) -> int:
        """The worker dedups per operator and returns the authoritative count."""
        self._require_self(user_id)
        data = await self._call("yank_post", post_id=int(post_id))
        try:
            count = max(0, int(data.get("yanks")))
        except (TypeError, ValueError):
            raise EnaidError("relay returned no yank count") from None
        self._set_yanks(int(post_id), count)
        return count

    async def toggle_bookmark(self, user_id: int, post_id: int) -> bool:
        """The worker keys the private saved list on the signed-in token."""
        self._require_self(user_id)
        data = await self._call("toggle_bookmark", post_id=int(post_id))
        saved = data.get("bookmarked_post_ids")
        mine = self._users.get(int(user_id))
        if mine is not None and isinstance(saved, list):
            mine["bookmarked_post_ids"] = [
                int(post_id)
                for post_id in saved
                if str(post_id).lstrip("-").isdigit()
            ]
        return bool(int(data.get("bookmarked") or 0))

    async def pin_post(self, actor_id: int, post_id: int) -> bool:
        """The worker re-checks is_owner, then toggles the single pinned post."""
        self._require_self(actor_id)
        data = await self._call("pin_post", post_id=int(post_id))
        await self.refresh()
        return bool(int(data.get("pinned") or 0))

    async def ban_user(
        self,
        actor_id: int,
        user_id: int,
        reason: str = "",
        on_wall_of_shame: bool = False,
    ) -> None:
        """The worker re-checks the moderator role against the signed token."""
        self._require_self(actor_id)
        await self._call(
            "ban_user",
            user_id=int(user_id),
            reason=reason,
            on_wall_of_shame=1 if on_wall_of_shame else 0,
        )
        await self.refresh()

    async def unban_username(self, actor_id: int, username: str) -> str:
        """The worker re-checks is_owner, then lifts one handle ban."""
        self._require_self(actor_id)
        data = await self._call("unban_username", username=_normalized_handle(username))
        await self.refresh()
        return str(data.get("username") or _normalized_handle(username))

    async def grant_badge(
        self, actor_id: int, user_id: int, badge: str, remove: bool = False
    ) -> dict[str, Any]:
        """The worker re-checks is_owner, then grants or removes one badge."""
        self._require_self(actor_id)
        await self._call(
            "grant_badge",
            user_id=int(user_id),
            badge=normalize_granted_badge(badge),
            remove=1 if remove else 0,
        )
        await self.refresh()
        user = self._users.get(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return dict(user)

    async def set_mod(
        self, actor_id: int, user_id: int, is_mod: bool = True
    ) -> dict[str, Any]:
        """The worker re-checks is_owner, then promotes or demotes one [mod]."""
        self._require_self(actor_id)
        await self._call(
            "set_mod", user_id=int(user_id), is_mod=1 if is_mod else 0
        )
        await self.refresh()
        user = self._users.get(int(user_id))
        if user is None:
            raise EnaidError("no such user")
        return dict(user)

    async def create_reply(
        self, user_id: int, post_id: int, body: str
    ) -> dict[str, Any]:
        """The worker sanitizes, filters and rate-limits the reply."""
        self._require_self(user_id)
        data = await self._call("create_reply", post_id=int(post_id), body=body)
        await self.refresh()
        reply = data.get("reply")
        return dict(reply) if isinstance(reply, dict) else {}

    async def delete_reply(self, actor_id: int, reply_id: int) -> None:
        """The worker re-checks author-or-[owner] against the signed token."""
        self._require_self(actor_id)
        await self._call("delete_reply", reply_id=int(reply_id))
        await self.refresh()

    async def send_dm(
        self, sender_id: int, recipient_id: int, body: str
    ) -> int:
        """The worker sanitizes, filters and rate-limits the message."""
        self._require_self(sender_id)
        data = await self._call(
            "send_dm", recipient_id=int(recipient_id), body=body
        )
        await self.refresh()
        try:
            return int(data.get("id") or 0)
        except (TypeError, ValueError):
            return 0

    async def mark_dms_read(self, user_id: int) -> int:
        """The worker only ever marks the signed-in operator's inbox."""
        self._require_self(user_id)
        data = await self._call("mark_dms_read")
        await self.refresh()
        try:
            return max(0, int(data.get("marked") or 0))
        except (TypeError, ValueError):
            return 0

    async def chat_snapshot(
        self, since_id: int | None = None
    ) -> dict[str, Any]:
        """The worker answers only the lines newer than ``since_id``."""
        payload: dict[str, Any] = {}
        if since_id and int(since_id) > 0:
            payload["since_id"] = int(since_id)
        data = await self._call("get_chat", **payload)
        messages = [
            chat_entry(row)
            for row in data.get("messages") or []
            if isinstance(row, dict)
        ]
        online = [
            {
                "id": int(entry.get("id") or 0),
                "username": sanitize_body(entry.get("username") or ""),
                "role": str(entry.get("role") or "user"),
            }
            for entry in data.get("online") or []
            if isinstance(entry, dict)
        ]
        return {
            "messages": messages,
            "online": online,
            "last_id": int(data.get("last_id") or 0),
        }

    async def send_chat(self, user_id: int, body: str) -> dict[str, Any]:
        """The worker sanitizes, filters, rate-limits and prunes the line."""
        self._require_self(user_id)
        data = await self._call("send_chat", body=body)
        return chat_entry(data.get("message") or {})

    async def delete_chat_message(
        self, actor_id: int, message_id: int, reason: str = ""
    ) -> None:
        """A [mod] or [owner] removal; the worker writes the audit row."""
        self._require_self(actor_id)
        await self._call(
            "delete_chat_message", message_id=int(message_id), reason=reason
        )

    async def mark_alerts_read(self, user_id: int) -> int:
        """The worker marks only the signed-in operator's own alerts."""
        self._require_self(user_id)
        data = await self._call("mark_alerts_read")
        for alert in self._alerts:
            alert["is_read"] = 1
        self._alerts_unread = 0
        await self.refresh()
        try:
            return max(0, int(data.get("marked") or 0))
        except (TypeError, ValueError):
            return 0

    async def banned_usernames(self, actor_id: int) -> list[str]:
        """The worker includes the locked handles in an owner's get_state."""
        self._require_self(actor_id)
        data = await self._call("get_state")
        handles = data.get("banned_usernames")
        return [str(handle) for handle in handles] if isinstance(handles, list) else []

    async def submit_appeal(
        self,
        username: str,
        message: str,
        *,
        passcode: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Unauthenticated: the worker checks the handle and its owner first."""
        handle = _normalized_handle(username)
        payload: dict[str, Any] = {"username": handle, "message": message}
        if passcode:
            payload["passcode"] = passcode
        if access_token:
            payload["access_token"] = access_token
        data = await self._call("submit_appeal", **payload)
        return str(data.get("username") or handle)

    async def ban_appeals(self, actor_id: int) -> list[dict[str, str]]:
        """The worker includes pending appeals in a moderator's get_state."""
        self._require_self(actor_id)
        data = await self._call("get_state")
        entries = data.get("ban_appeals")
        if not isinstance(entries, list):
            return []
        return [appeal_entry(entry) for entry in entries if isinstance(entry, dict)]

    async def resolve_appeal(
        self, actor_id: int, username: str, approve: bool = False
    ) -> str:
        """The worker re-checks the moderator role, then settles the appeal."""
        self._require_self(actor_id)
        handle = _normalized_handle(username)
        await self._call(
            "resolve_appeal",
            username=handle,
            approve=1 if approve else 0,
        )
        await self.refresh()
        return handle

    async def suspend_user(
        self, actor_id: int, username: str, minutes: int, reason: str = ""
    ) -> dict[str, Any]:
        """The worker re-checks the moderator role against the live row."""
        self._require_self(actor_id)
        data = await self._call(
            "suspend_user",
            username=_normalized_handle(username),
            duration_minutes=int(minutes),
            reason=reason,
        )
        await self.refresh()
        return {
            "username": str(data.get("username") or _normalized_handle(username)),
            "suspended_until": int(data.get("suspended_until") or 0),
            "suspend_reason": str(data.get("suspend_reason") or ""),
        }

    async def unsuspend_user(self, actor_id: int, username: str) -> str:
        """The worker lifts the suspension; the client adopts the new snapshot."""
        self._require_self(actor_id)
        data = await self._call(
            "unsuspend_user", username=_normalized_handle(username)
        )
        await self.refresh()
        return str(data.get("username") or _normalized_handle(username))

    async def suspended_users(self, actor_id: int) -> list[dict[str, Any]]:
        """The worker includes active suspensions in a moderator's get_state."""
        self._require_self(actor_id)
        data = await self._call("get_state")
        rows = data.get("suspended_users")
        if not isinstance(rows, list):
            return []
        return [suspension_entry(row) for row in rows if isinstance(row, dict)]

    async def _accept_friend(self, me_id: int, other_id: int) -> None:
        self._require_self(me_id)
        await self._call("toggle_friend", target_id=int(other_id))
        await self.refresh()

    async def _request_friend(self, me_id: int, other_id: int) -> None:
        self._require_self(me_id)
        await self._call("toggle_friend", target_id=int(other_id))
        await self.refresh()


# --------------------------------------------------------------------- facade


class Database:
    """One stable API over whichever backend the environment selected."""

    def __init__(self, backend: Any | None = None) -> None:
        self.backend: Any = backend or SQLiteBackend(DB_PATH)

    @property
    def mode(self) -> str:
        return str(getattr(self.backend, "mode", "offline"))

    @property
    def label(self) -> str:
        return str(getattr(self.backend, "label", self.mode))

    # lifecycle
    async def connect(self) -> None:
        await self.backend.connect()

    async def initialize(self) -> None:
        await self.backend.initialize()

    async def refresh(self) -> None:
        await self.backend.refresh()

    async def close(self) -> None:
        await self.backend.close()

    # users
    async def login_or_register(
        self,
        username: str,
        passcode: str,
        *,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        return await self.backend.login_or_register(
            username, passcode, totp_code=totp_code
        )

    async def begin_totp_setup(self, user_id: int) -> dict[str, Any]:
        return await self.backend.begin_totp_setup(user_id)

    async def confirm_totp_setup(self, user_id: int, code: str) -> dict[str, Any]:
        return await self.backend.confirm_totp_setup(user_id, code)

    async def disable_totp(self, user_id: int, code: str) -> dict[str, Any]:
        return await self.backend.disable_totp(user_id, code)

    async def github_login(
        self, access_token: str, *, totp_code: str | None = None
    ) -> dict[str, Any]:
        return await self.backend.github_login(access_token, totp_code=totp_code)

    async def link_github(
        self,
        user_id: int,
        access_token: str,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        return await self.backend.link_github(
            user_id, access_token, passcode=passcode, totp_code=totp_code
        )

    async def get_user(self, username: str) -> dict[str, Any] | None:
        return await self.backend.get_user(username)

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        return await self.backend.get_user_by_id(user_id)

    async def all_users(self) -> list[dict[str, Any]]:
        return await self.backend.all_users()

    async def create_user(self, username: str, **fields: Any) -> dict[str, Any]:
        return await self.backend.create_user(username, **fields)

    async def update_profile(self, user_id: int, **fields: Any) -> None:
        await self.backend.update_profile(user_id, **fields)

    async def set_status(self, user_id: int, status: str) -> None:
        await self.backend.set_status(user_id, status)

    async def delete_account(
        self,
        user_id: int,
        *,
        passcode: str | None = None,
        totp_code: str | None = None,
    ) -> None:
        await self.backend.delete_account(user_id)

    async def logout(self, user_id: int) -> None:
        await self.backend.logout(user_id)

    async def bootstrap_owner(
        self, user_id: int, bootstrap: str
    ) -> dict[str, Any]:
        method = getattr(self.backend, "bootstrap_owner", None)
        if method is None:
            raise EnaidError("owner bootstrap is only available over the relay")
        return await method(user_id, bootstrap)

    # posts
    async def list_posts(self) -> list[dict[str, Any]]:
        return await self.backend.list_posts()

    async def add_post(
        self, user_id: int, caption: str, code_snippet: str, language: str
    ) -> int | None:
        return await self.backend.add_post(user_id, caption, code_snippet, language)

    async def delete_post(self, user_id: int, post_id: int) -> None:
        await self.backend.delete_post(user_id, post_id)

    async def yank_post(self, user_id: int, post_id: int) -> int:
        return await self.backend.yank_post(user_id, post_id)

    async def toggle_bookmark(self, user_id: int, post_id: int) -> bool:
        return await self.backend.toggle_bookmark(user_id, post_id)

    async def pin_post(self, actor_id: int, post_id: int) -> bool:
        return await self.backend.pin_post(actor_id, post_id)

    async def ban_user(
        self,
        actor_id: int,
        user_id: int,
        reason: str = "",
        on_wall_of_shame: bool = False,
    ) -> None:
        await self.backend.ban_user(
            actor_id, user_id, reason, on_wall_of_shame=on_wall_of_shame
        )

    async def unban_username(self, actor_id: int, username: str) -> str:
        return await self.backend.unban_username(actor_id, username)

    async def submit_appeal(
        self,
        username: str,
        message: str,
        *,
        passcode: str | None = None,
        access_token: str | None = None,
    ) -> str:
        return await self.backend.submit_appeal(
            username,
            message,
            passcode=passcode,
            access_token=access_token,
        )

    async def ban_appeals(self, actor_id: int) -> list[dict[str, str]]:
        return await self.backend.ban_appeals(actor_id)

    async def resolve_appeal(
        self, actor_id: int, username: str, approve: bool = False
    ) -> str:
        return await self.backend.resolve_appeal(actor_id, username, approve=approve)

    async def grant_badge(
        self, actor_id: int, user_id: int, badge: str, remove: bool = False
    ) -> dict[str, Any]:
        return await self.backend.grant_badge(
            actor_id, user_id, badge, remove=remove
        )

    async def set_mod(
        self, actor_id: int, user_id: int, is_mod: bool = True
    ) -> dict[str, Any]:
        return await self.backend.set_mod(actor_id, user_id, is_mod=is_mod)

    async def banned_usernames(self, actor_id: int) -> list[str]:
        return await self.backend.banned_usernames(actor_id)

    async def banned_users(self) -> list[dict[str, str]]:
        return await self.backend.banned_users()

    async def suspend_user(
        self, actor_id: int, username: str, minutes: int, reason: str = ""
    ) -> dict[str, Any]:
        return await self.backend.suspend_user(actor_id, username, minutes, reason)

    async def unsuspend_user(self, actor_id: int, username: str) -> str:
        return await self.backend.unsuspend_user(actor_id, username)

    async def suspended_users(self, actor_id: int) -> list[dict[str, Any]]:
        return await self.backend.suspended_users(actor_id)

    # replies
    async def list_replies(self, post_id: int) -> list[dict[str, Any]]:
        return await self.backend.list_replies(post_id)

    async def create_reply(
        self, user_id: int, post_id: int, body: str
    ) -> dict[str, Any]:
        return await self.backend.create_reply(user_id, post_id, body)

    async def delete_reply(self, actor_id: int, reply_id: int) -> None:
        await self.backend.delete_reply(actor_id, reply_id)

    # direct messages
    async def send_dm(
        self, sender_id: int, recipient_id: int, body: str
    ) -> int:
        return await self.backend.send_dm(sender_id, recipient_id, body)

    async def mark_dms_read(self, user_id: int) -> int:
        return await self.backend.mark_dms_read(user_id)

    async def dm_conversations(
        self, user_id: int
    ) -> list[dict[str, Any]]:
        return await self.backend.dm_conversations(user_id)

    async def unread_dm_count(self, user_id: int) -> int:
        return await self.backend.unread_dm_count(user_id)

    # chat
    async def chat_snapshot(
        self, since_id: int | None = None
    ) -> dict[str, Any]:
        return await self.backend.chat_snapshot(since_id)

    async def send_chat(self, user_id: int, body: str) -> dict[str, Any]:
        return await self.backend.send_chat(user_id, body)

    async def delete_chat_message(
        self, actor_id: int, message_id: int, reason: str = ""
    ) -> None:
        await self.backend.delete_chat_message(actor_id, message_id, reason)

    # presence and alerts
    async def touch_presence(self, user_id: int, activity: str = "") -> bool:
        return await self.backend.touch_presence(user_id, activity)

    async def list_alerts(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        return await self.backend.list_alerts(user_id, limit)

    async def unread_alert_count(self, user_id: int) -> int:
        return await self.backend.unread_alert_count(user_id)

    async def mark_alerts_read(self, user_id: int) -> int:
        return await self.backend.mark_alerts_read(user_id)

    # friendships
    async def friend_count(self, user_id: int) -> int:
        return await self.backend.friend_count(user_id)

    async def profile_stats(self, user_id: int) -> dict[str, int]:
        method = getattr(self.backend, "profile_stats", None)
        if method is None:
            return {"posts": 0, "followers": 0, "following": 0}
        return await method(user_id)

    async def list_users(self, me_id: int) -> list[dict[str, Any]]:
        return await self.backend.list_users(me_id)

    async def friend_action(self, me_id: int, other_id: int) -> str:
        return await self.backend.friend_action(me_id, other_id)


def _pipeline_url(db_url: str) -> str:
    """``libsql://db-org.turso.io`` -> ``https://db-org.turso.io/v2/pipeline``."""
    url = (db_url or "").strip().rstrip("/")
    if not url:
        raise EnaidError("TURSO_DB_URL is empty")
    url = (
        url.replace("libsql://", "https://", 1)
        .replace("wss://", "https://", 1)
        .replace("ws://", "http://", 1)
    )
    if not url.startswith(("http://", "https://")):
        raise EnaidError("TURSO_DB_URL must be a libsql:// or https:// url")
    if url.startswith("http://"):
        host = urlsplit(url).hostname
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise EnaidError(
                "TURSO_DB_URL must use https:// (http:// is only for localhost)"
            )
    return f"{url}/v2/pipeline"


def _encode_value(value: Any) -> dict[str, Any]:
    """Hrana value encoding: integers travel as strings."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        return {
            "type": "blob",
            "base64": base64.b64encode(bytes(value)).decode("ascii"),
        }
    return {"type": "text", "value": str(value)}


def _decode_value(cell: Any) -> Any:
    if not isinstance(cell, dict):
        return None
    kind = cell.get("type")
    if kind == "integer":
        return int(cell.get("value") or 0)
    if kind == "float":
        return float(cell.get("value") or 0.0)
    if kind == "blob":
        return base64.b64decode(cell.get("base64") or "")
    if kind == "null" or kind is None:
        return None
    return cell.get("value")


def _remote_url(raw: str, name: str, schemes: Sequence[str]) -> str:
    """Validate a credentialed endpoint, refusing plain HTTP off this machine.

    A relay URL decides where a passcode and session token are sent, and a
    Turso URL carries a database token; both must be TLS unless they point at
    loopback for local testing.
    """
    parsed = urlsplit(raw)
    if parsed.scheme not in schemes:
        allowed = " or ".join(f"{scheme}://" for scheme in schemes)
        raise EnaidError(f"{name} must use {allowed}")
    if not parsed.hostname:
        raise EnaidError(f"{name} has no hostname")
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme in {"http", "ws"} and not local:
        raise EnaidError(
            f"{name} must use https:// (http:// is only allowed for localhost)"
        )
    return raw


def configure(
    env: dict[str, str] | None = None,
    env_file: str | Path | None = None,
) -> Database:
    """Pick a backend from the environment, in the documented order.

    A ``.env`` is read only from the installed package, or from the explicit
    ``env_file`` (``--env-file``). The current working directory is never
    searched: cloning an untrusted repository must not be able to redirect
    ``ENAID_API_URL`` or ``GITHUB_CLIENT_ID``.
    """
    if env is None:
        try:
            from dotenv import load_dotenv
        except ImportError:  # dotenv is optional; real env vars still work
            pass
        else:
            if env_file is not None:
                path = Path(env_file)
                if not path.is_file():
                    raise EnaidError(f"env file not found: {path}")
                load_dotenv(path, override=False)
            else:
                load_dotenv(PACKAGE_DIR / ".env", override=False)

    global _OWNER_HANDLE, _OWNER_GITHUB_ID

    env = os.environ if env is None else env
    _OWNER_HANDLE = (env.get("ENAID_OWNER_HANDLE") or "").strip().lstrip("@").lower()
    _OWNER_GITHUB_ID = None
    raw_owner_id = (env.get("ENAID_OWNER_GITHUB_ID") or "").strip()
    if raw_owner_id:
        try:
            parsed_owner_id = int(raw_owner_id)
        except ValueError:
            raise EnaidError(
                "ENAID_OWNER_GITHUB_ID must be a numeric github account id"
            ) from None
        if parsed_owner_id <= 0:
            raise EnaidError(
                "ENAID_OWNER_GITHUB_ID must be a numeric github account id"
            )
        _OWNER_GITHUB_ID = parsed_owner_id

    api_url = (env.get("ENAID_API_URL") or "").strip()
    fallback_raw = (env.get(RELAY_FALLBACK_ENV) or "").strip()
    db_url = (env.get("TURSO_DB_URL") or "").strip()
    token = (env.get("TURSO_AUTH_TOKEN") or "").strip()
    if api_url:
        api_url = _remote_url(api_url, "ENAID_API_URL", ("https", "http"))
    fallback_urls = [
        _remote_url(piece.strip(), RELAY_FALLBACK_ENV, ("https", "http"))
        for piece in fallback_raw.split(",")
        if piece.strip()
    ]
    if not fallback_urls and not api_url:
        # Nothing configured: the shared public relay comes with its mirrors,
        # so a filtered orparton.com does not strand a fresh clone. A relay
        # named by ENAID_API_URL is never rerouted unless its operator asks.
        fallback_urls = list(DEFAULT_FALLBACK_URLS)
    if db_url:
        db_url = _remote_url(
            db_url, "TURSO_DB_URL", ("libsql", "https", "wss", "http", "ws")
        )
    offline = (env.get("ENAID_OFFLINE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    if offline:
        return Database(SQLiteBackend(DB_PATH))
    if api_url:
        return Database(RelayBackend(api_url, fallback_url=fallback_urls))
    if db_url and token:
        return Database(TursoBackend(db_url, token))
    if db_url or token:
        raise EnaidError("set both TURSO_DB_URL and TURSO_AUTH_TOKEN, or neither")

    # Nothing configured: a fresh clone joins the shared public network.
    return Database(RelayBackend(DEFAULT_API_URL, fallback_url=fallback_urls))


# -------------------------------------------------------------------- avatars

DEFAULT_AVATAR = r"""
      .----------------------.
     /                        \
    /  .------------------.    \
   /  /  enaid@new ~ $     \    \
  /  /   > whoami           \    \
 /  /    > _                \    \
/  /________________________\    \
|                                |
|   [ ]                    [ ]   |
|                                |
|  ############################  |
|  #      NEW OPERATOR        #  |
|  ############################  |
 \______________________________/
""".strip("\n")

CRT_AVATAR = r"""
      ______________________
     /                      \
    /  .------------------.  \
   /  /  enaid@crt ~ $     \  \
  /  /   > cat /dev/tape    \  \
 /  /    > _                 \  \
/  /_________________________\  \
|                              |
|   [o]                  [o]   |
|                              |
|  ##########################  |
|  #    60HZ // PHOSPHOR    #  |
|  ##########################  |
 \____________________________/
""".strip("\n")

SKULL_AVATAR = r"""
        .--------------------.
       /                      \
      /   .----------------.   \
     /   /  .------------.  \   \
    |   |  /  ##########  \  |   |
    |   | |  ##  ####  ## |  |   |
    |   | |  ##########  |  |   |
    |   |  \  ##########  /  |   |
    |   |   '------------'   |   |
    |   |     |_|    |_|     |   |
     \   \   /|        |\   /   /
      \   '--' '------' '--'  /
       \    VISOR // 2077    /
        '--------------------'
""".strip("\n")

WIZARD_AVATAR = r"""
             /\
            /  \
           /    \
          /  /\  \
         /  /  \  \
        /  /    \  \
       /  /  /\  \  \
      /  /  /  \  \  \
     /  '--'    '--'  \
    /    ~ ENAID ~     \
   |   .-----------------.   |
   |  / > _               \  |
   |  |___________________| |
    \_______________________/
""".strip("\n")

SEED_USERS = [
    {
        "username": "hexwitch",
        "bio": "systems gremlin. rust, sockets, and bad ideas at 3am.",
        "ascii_avatar": "@3d:skull",
        "accent_color": "#ff5f5f",
        "status": "online",
    },
    {
        "username": "tty_wizard",
        "bio": "lives in tmux. c and posix until the heat death of the universe.",
        "ascii_avatar": WIZARD_AVATAR,
        "accent_color": "#7bd88f",
        "status": "online",
    },
    {
        "username": "crt_kid",
        "bio": "crt collector. low-level python, retro hardware, no clouds.",
        "ascii_avatar": "@3d:knot",
        "accent_color": "#5fafff",
        "status": "away",
    },
]

SEED_POSTS = [
    {
        "author": "tty_wizard",
        "caption": "trefoil knot, 96 frames, 70-glyph ramp, 24-bit phosphor. pure stdlib math.",
        "language": "ascii",
        "minutes_ago": 3,
        "code_snippet": "@3d:knot:speed=2",
    },
    {
        "author": "hexwitch",
        "caption": "token bucket in thirty lines. no async runtime, no deps.",
        "language": "rust",
        "minutes_ago": 12,
        "code_snippet": """use std::time::{Duration, Instant};

/// Fixed-capacity token bucket. One token per `refill` interval.
pub struct Bucket {
    capacity: f64,
    tokens: f64,
    refill: Duration,
    last: Instant,
}

impl Bucket {
    pub fn new(capacity: u32, refill: Duration) -> Self {
        Self {
            capacity: capacity as f64,
            tokens: capacity as f64,
            refill,
            last: Instant::now(),
        }
    }

    pub fn take(&mut self, n: f64) -> bool {
        let elapsed = self.last.elapsed().as_secs_f64();
        let rate = 1.0 / self.refill.as_secs_f64();
        self.tokens = (self.tokens + elapsed * rate).min(self.capacity);
        self.last = Instant::now();
        if self.tokens >= n {
            self.tokens -= n;
            true
        } else {
            false
        }
    }
}""",
    },
    {
        "author": "tty_wizard",
        "caption": "read(2) can return less than you asked for. this loop is the fix.",
        "language": "c",
        "minutes_ago": 61,
        "code_snippet": """#include <errno.h>
#include <unistd.h>

/* Read exactly n bytes, retrying on EINTR and short reads.
 * Returns bytes read, or -1 on a real error. */
ssize_t read_full(int fd, void *buf, size_t n) {
    size_t got = 0;

    while (got < n) {
        ssize_t rc = read(fd, (char *)buf + got, n - got);
        if (rc == 0)
            break;              /* clean EOF */
        if (rc < 0) {
            if (errno == EINTR)
                continue;       /* signal, not failure */
            return -1;
        }
        got += (size_t)rc;
    }
    return (ssize_t)got;
}""",
    },
    {
        "author": "crt_kid",
        "caption": "bounded retry with full jitter. stops hammering dead endpoints.",
        "language": "python",
        "minutes_ago": 184,
        "code_snippet": """import functools
import random
import time


def backoff(attempts=5, base=0.25, cap=8.0):
    \"\"\"Retry a callable with exponential backoff and full jitter.\"\"\"
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            for attempt in range(attempts):
                try:
                    return fn(*args, **kwargs)
                except Exception:
                    if attempt == attempts - 1:
                        raise
                    delay = min(cap, base * 2 ** attempt)
                    time.sleep(random.uniform(0, delay))
        return wrapper
    return decorate""",
    },
]
