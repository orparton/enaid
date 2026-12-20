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

"""Widgets and modal screens for enaid: profile, peers, feed and editors."""

from __future__ import annotations

import re
import sqlite3
import webbrowser
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable

import httpx
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Input, Static, TextArea
from textual.widgets.text_area import TextAreaTheme

from db import (
    BADGE_ORDER,
    BADGE_PRIORITY,
    DEFAULT_BAN_REASON,
    GITHUB_VERIFY_URL,
    MAX_DM,
    MAX_REPLY,
    EnaidError,
    badge_progress,
    github_device_start,
    github_device_wait,
    is_owner,
    presence_glyph,
    presence_state,
    ssl_verify,
)

from ascii_anim import (
    ANIMATION_FPS,
    PRESET_PREFIX,
    PRESETS,
    AsciiAnimation,
    frames_source,
    normalize_spec,
    parse_animation,
    read_frames,
    sanitize_ansi,
    sanitize_text,
    spec_error,
)

BG = "#000000"
SURFACE = "#141414"
TEXT = "#d4d4d4"
MUTED = "#4a4a4a"
PRIMARY = "#ffb000"
ACCENT = "#ffd166"
# `AMBER` was the pre-0.5 name for the primary phosphor; it stays an alias so
# older imports keep pointing at the colour that is live now.
AMBER = PRIMARY
DANGER = "#ff5f5f"
# The Wall of Shame keeps one colour whatever the theme: a ban is not chrome.
CRIMSON = "#ff3b5c"
# Timed suspensions the mod console offers, in minutes and as a short label.
SUSPEND_PRESETS = ((60, "1h"), (1440, "24h"), (10080, "7d"), (43200, "30d"))
SUSPEND_LABELS = {minutes: label for minutes, label in SUSPEND_PRESETS}


def _until_text(until: Any) -> str:
    """`2026-12-06 21:40`: when a suspension lifts, in local time."""
    try:
        return datetime.fromtimestamp(int(until)).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, TypeError, ValueError):
        return "unknown"
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# Every badge has its own hue, so a feed of tiered operators reads at a glance.
BADGE_COLORS = {
    "owner": "#ffb000",
    "mod": "#10b981",
    "gh": "#c9d1d9",
    "early": "#ff8c69",
    "coder": "#38bdf8",
    "architect": "#00e5ff",
    "artist": "#e879f9",
    "animator": "#c084fc",
    "yanker": "#4ade80",
    "curator": "#22c55e",
    "social": "#2dd4bf",
    "yanked": "#facc15",
    "polymath": "#a3e635",
    "legend": "#ff4d6d",
}
CUSTOM_BADGE_COLOR = "#a78bfa"
BOLD_BADGES = frozenset({"owner", "legend", "polymath"})
# Compact rows keep this many; [ PROFILE ] and [ BADGES ] show them all.
COMPACT_BADGES = 3
# Presence keeps one semantic colour across every theme: green means live.
PRESENCE_GREEN = "#4ade80"

# The one shared build string: `main` prints it in the topbar, `modals` in the
# [ SETTINGS ] card, and `pyproject.toml` carries the matching PEP 440 version.
APP_VERSION = "0.5.0-beta"

# ASCII animation is a local preference (`animate_ascii`). With it off, frame 0
# is painted once and no animation timer runs at all -- cheap on slow devices.
ANIMATION_ENABLED = True


def set_animation_enabled(enabled: bool) -> bool:
    """Turn ASCII animation timers on or off for the whole app."""
    global ANIMATION_ENABLED
    ANIMATION_ENABLED = bool(enabled)
    return ANIMATION_ENABLED


def build_editor_theme() -> TextAreaTheme:
    """The TextArea palette for whichever phosphor is active right now.

    Built from the same globals as the rest of the chrome, so the [ NEW POST ]
    and [ EDIT PROFILE ] editors never fall back to an amber/blue default.
    """
    return TextAreaTheme(
        name="enaid",
        base_style=Style(color=TEXT, bgcolor=BG),
        gutter_style=Style(color=MUTED, bgcolor=BG),
        cursor_style=Style(color=BG, bgcolor=PRIMARY),
        cursor_line_style=Style(bgcolor=SURFACE),
        cursor_line_gutter_style=Style(color=TEXT, bgcolor=SURFACE),
        selection_style=Style(color=BG, bgcolor=TEXT),
        bracket_matching_style=Style(color=PRIMARY, underline=True),
        syntax_styles={
            "keyword": Style(color=ACCENT),
            "string": Style(color=PRIMARY),
            "comment": Style(color=MUTED, italic=True),
            "function": Style(color=PRIMARY),
            "type": Style(color=ACCENT),
            "number": Style(color=ACCENT),
            "operator": Style(color=TEXT),
            "variable": Style(color=TEXT),
        },
    )


ENAID_EDITOR_THEME = build_editor_theme()


FRAMES_PLACEHOLDER = "./frames.js  //  enter to load window.frames"

# Every animation tick needs the same downsampled frame again and again, so a
# frame is parsed and scaled once per (spec, frame, viewport, accent) and the
# finished Text is reused. The cache is bounded and evicts the oldest entry.
FRAME_CACHE_MAX = 512
_FRAME_CACHE: "OrderedDict[tuple[Any, ...], tuple[tuple[str, ...], Text]]" = OrderedDict()

# Accounts created before the placeholder was retired still carry this bio in
# their row; it must never be shown as if the operator had written it.
LEGACY_BIO = "new operator. press e to make this profile yours."

# A directory row is one line wide, so a custom status gets a small budget and
# the renderer elides whatever still does not fit.
PEER_STATUS_MAX = 12


def status_tag(status: str) -> str:
    return "[*]" if status == "online" else "[ ]"


def presence_color(state: str) -> str:
    """Green dot, amber half dot, dim hollow dot."""
    return {"online": PRESENCE_GREEN, "idle": PRIMARY}.get(str(state), MUTED)


def presence_state_of(
    user: dict[str, Any] | None, now: float | None = None
) -> str:
    """The live presence of one row, from the age of its heartbeat."""
    return presence_state((user or {}).get("last_seen_at"), now)


def presence_text(
    user: dict[str, Any] | None, now: float | None = None
) -> Text:
    """The presence dot alone: `●` live, `◐` idle, `○` offline.

    The glyph carries the state, so no bracketed word is printed beside it.
    """
    state = presence_state_of(user, now)
    return Text(presence_glyph(state), style=presence_color(state))


def activity_label(
    user: dict[str, Any] | None, now: float | None = None
) -> str:
    """`[posting...]` while the heartbeat is fresh, otherwise nothing.

    A stale row keeps its last label in the database, but showing it next to
    an offline glyph would be a lie, so it is only rendered while the row is
    online or idle.
    """
    if presence_state_of(user, now) == "offline":
        return ""
    activity = " ".join(
        sanitize_text((user or {}).get("activity") or "").split()
    )
    return f"[{activity}...]" if activity else ""


def apply_palette(palette: dict[str, str]) -> None:
    """Re-point every Rich colour at the live terminal theme.

    Widgets read these module globals when they render, so switching a theme
    repaints everything built afterwards without threading a palette object
    through fifty call sites.
    """
    global BG, SURFACE, TEXT, MUTED, PRIMARY, ACCENT, AMBER, ENAID_EDITOR_THEME
    BG = palette.get("background", BG)
    SURFACE = palette.get("surface", SURFACE)
    TEXT = palette.get("text", TEXT)
    MUTED = palette.get("muted", MUTED)
    PRIMARY = palette.get("primary", palette.get("accent", PRIMARY))
    ACCENT = palette.get("accent", PRIMARY)
    AMBER = PRIMARY
    ENAID_EDITOR_THEME = build_editor_theme()


def display_bio(bio: str | None) -> str:
    """The bio as the UI shows it: the retired signup placeholder reads blank."""
    text = sanitize_text(bio).strip()
    return "" if text == LEGACY_BIO else text


# The stored status column once held a presence flag; those words are not
# custom statuses and must never be printed beside a handle.
PRESENCE_WORDS = frozenset({"online", "idle", "offline", "away"})


def display_status(status: Any) -> str:
    """A custom status as the UI shows it: presence words read as blank."""
    text = " ".join(sanitize_text(str(status or "")).split())
    return "" if text.casefold() in PRESENCE_WORDS else text


def short_status(status: str, limit: int = PEER_STATUS_MAX) -> str:
    """Collapse a status to one line, elided if it exceeds the row budget."""
    text = display_status(status)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"


def badge_color(name: str) -> str:
    """The badge's own colour; custom grants share one soft lavender."""
    return BADGE_COLORS.get(str(name).lower(), CUSTOM_BADGE_COLOR)


def badge_style(name: str) -> str:
    """Rich style string for one lowercase badge."""
    colour = badge_color(name)
    return f"bold {colour}" if str(name).lower() in BOLD_BADGES else colour


def badge_text(name: str) -> Text:
    """One badge rendered strictly lowercase and in its tier colour."""
    clean = str(name or "").strip().lower()
    if not clean:
        return Text()
    return Text(f"[{clean}]", style=badge_style(clean))


def badge_names(user: dict[str, Any] | None) -> list[str]:
    """A user's badges, lowercase and ordered by compact-display priority."""
    raw = (user or {}).get("badges") or []
    names: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return names
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip().lower()
        if name and name not in names:
            names.append(name)
    priority = {name: index for index, name in enumerate(BADGE_PRIORITY)}
    return sorted(names, key=lambda name: (priority.get(name, len(priority)), name))


def badges_text(user: dict[str, Any] | None, limit: int | None = None) -> Text:
    """Space-prefixed colored badges; ``limit`` keeps a row compact."""
    names = badge_names(user)
    if limit is not None:
        names = names[: max(0, int(limit))]
    out = Text()
    for name in names:
        out.append(" ")
        out.append_text(badge_text(name))
    return out


def github_status_text(user: dict[str, Any]) -> Text:
    """`github linked (@login) [gh]` for the [ EDIT PROFILE ] card."""
    login = sanitize_text(user.get("github_login") or "").strip().lstrip("@")
    body = Text()
    body.append("github linked", style=TEXT)
    if login:
        body.append(f"  @{login}", style=MUTED)
    body.append("  ")
    body.append_text(badge_text("gh"))
    return body


def two_factor_status_text(user: dict[str, Any]) -> Text:
    """The concise `2fa on/off` label beside the [ EDIT PROFILE ] button."""
    on = int(user.get("totp_enabled") or 0) == 1
    body = Text()
    body.append("2fa ", style=MUTED)
    body.append("on" if on else "off", style=ACCENT if on else TEXT)
    return body


def two_factor_button_label(enabled: bool) -> str:
    return "[ disable 2fa ]" if enabled else "[ enable 2fa ]"


def _progress_line(badge: str, user: dict[str, Any], stats: dict[str, Any]) -> str:
    """Plain-text progress behind one badge, e.g. ``12/1000 yanks received``."""
    current, target, label = badge_progress(user, stats).get(badge, (0, 1, ""))
    if badge == "early":
        # the rule itself is the description: the owner is not in the running
        return label
    if badge == "mod":
        # the appointment rule is the whole description, at every state
        return label
    if badge in ("owner", "gh"):
        return "unlocked" if current >= target else label
    return f"{current}/{target} {label}"


def badges_body(user: dict[str, Any], friend_count: int = 0) -> Text:
    """The full [ BADGES ] card: unlocked [x], locked [ ], and live progress."""
    stats = dict((user or {}).get("badge_stats") or {})
    # the backend's friend counter wins; a bare row still gets the live count
    if not stats.get("friends"):
        stats["friends"] = max(0, int(friend_count or 0))

    earned = set(badge_names(user))
    extras = [name for name in badge_names(user) if name not in BADGE_ORDER]
    body = Text()
    body.append(f"@{sanitize_text(user.get('username') or '')}", style=f"bold {TEXT}")
    body.append(
        f"  {len(earned)}/{len(BADGE_ORDER) + len(extras)} unlocked", style=MUTED
    )

    for badge in BADGE_ORDER:
        unlocked = badge in earned
        body.append("\n ")
        body.append(
            "[x]" if unlocked else "[ ]",
            style=badge_style(badge) if unlocked else MUTED,
        )
        body.append(" ")
        body.append(
            f"[{badge}]", style=badge_style(badge) if unlocked else MUTED
        )
        body.append(f"  {_progress_line(badge, user, stats)}", style=MUTED)

    if extras:
        body.append("\n\n granted", style=MUTED)
        for badge in extras:
            body.append("\n ")
            body.append("[x]", style=badge_style(badge))
            body.append(" ")
            body.append(f"[{badge}]", style=badge_style(badge))
            body.append("  custom", style=MUTED)
    return body


# The two non-program post types are stored in `language`, so a post is one
# column either way. `ascii-art` is the historical spelling of the ascii type:
# rows written before the three-type picker still render as art.
ASCII_LANGUAGES = ("ascii", "ascii-art")
RANDOM_LANGUAGE = "random"


def post_tag(post: dict[str, Any]) -> str:
    """The bracketed tag in a feed header: [python], [ascii], or [random]."""
    language = sanitize_text(post["language"])
    return "ascii" if language in ASCII_LANGUAGES else language


def yank_badge(post: dict[str, Any]) -> str:
    """[yanks: N] in a feed header; a missing or malformed count reads as 0."""
    try:
        count = int(post.get("yanks") or 0)
    except (TypeError, ValueError):
        count = 0
    return f"[yanks: {max(0, count)}]"


def reply_badge(post: dict[str, Any]) -> str:
    """[replies: N] in a feed header, from the count or the attached list."""
    try:
        count = int(post.get("reply_count") or 0)
    except (TypeError, ValueError):
        count = 0
    if not count:
        replies = post.get("replies")
        count = len(replies) if isinstance(replies, list) else 0
    return f"[replies: {max(0, count)}]"


# The feed's filter tabs, in the order `tab` cycles through them.
FILTERS = ("all", "program", "ascii", "random", "friends", "top", "saved")

# A feed card previews a long body; `enter` opens the whole post in the
# [ POST VIEWER ]. Both caps are generous -- most posts fit on a card -- and
# they keep one card to about a screen, so a 16k paste cannot push the rest of
# the feed out of sight. The stored post is never modified: `y`, `s`, `v` and
# the viewer all read the full `code_snippet`.
FEED_PREVIEW_LINES = 12
FEED_PREVIEW_CHARS = 700
FEED_PREVIEW_HINT = "... (+{count} more lines \u2014 press Enter to inspect full post)"


def preview_post_code(code: Any) -> tuple[str, int]:
    """The head of one post body for a feed card: (text, hidden line count).

    A body is cut only when it runs past ``FEED_PREVIEW_LINES`` lines or
    ``FEED_PREVIEW_CHARS`` characters. A hidden count of ``0`` means the card
    already shows everything and no hint line is drawn.
    """
    text = str(code or "")
    lines = text.splitlines()
    if len(lines) <= FEED_PREVIEW_LINES and len(text) <= FEED_PREVIEW_CHARS:
        return text, 0

    kept: list[str] = []
    width = 0
    for line in lines[:FEED_PREVIEW_LINES]:
        grown = width + len(line) + (1 if kept else 0)
        if grown > FEED_PREVIEW_CHARS:
            break
        kept.append(line)
        width = grown
    if not kept:
        # one enormous line: show its head rather than an empty card
        return lines[0][:FEED_PREVIEW_CHARS], max(1, len(lines))
    return "\n".join(kept), max(1, len(lines) - len(kept))


def preview_hint(hidden: int) -> Text:
    """The amber line under a collapsed card that points at `enter`."""
    return Text(
        FEED_PREVIEW_HINT.format(count=max(0, int(hidden))),
        style=f"bold {PRIMARY}",
    )

# ------------------------------------------------------------- sandbox runner
# The snippet goes to a remote, network-isolated Piston container. This module
# never runs post code: there is no subprocess, shell, eval or exec here, only
# an HTTP request and text rendering.
SANDBOX_ENDPOINT = "https://emkc.org/api/v2/piston/execute"
SANDBOX_TIMEOUT = 15.0
SANDBOX_OUTPUT_LIMIT = 4000
SANDBOX_CODE_LIMIT = 100_000
SANDBOX_WARNING = (
    "Runs in a remote, network-isolated container (5s timeout). "
    "Never paste secrets."
)
SANDBOX_COOLDOWN_SECONDS = 5
SANDBOX_RUN_LABEL = "[ run in sandbox ]"
SANDBOX_RUNNING_LABEL = "[ running... ]"
SANDBOX_SUPPORTED = (
    "python",
    "javascript",
    "typescript",
    "c",
    "cpp",
    "rust",
    "go",
    "bash",
    "ruby",
    "lua",
)
# enaid language tag -> Piston language name
SANDBOX_LANGUAGES = {
    "python": "python",
    "py": "python",
    "python3": "python",
    "javascript": "javascript",
    "js": "javascript",
    "node": "javascript",
    "typescript": "typescript",
    "ts": "typescript",
    "c": "c",
    "cpp": "c++",
    "c++": "c++",
    "cxx": "c++",
    "rust": "rust",
    "rs": "rust",
    "go": "go",
    "golang": "go",
    "bash": "bash",
    "sh": "bash",
    "shell": "bash",
    "ruby": "ruby",
    "rb": "ruby",
    "lua": "lua",
}
SANDBOX_FILENAMES = {
    "python": "main.py",
    "javascript": "main.js",
    "typescript": "main.ts",
    "c": "main.c",
    "c++": "main.cpp",
    "rust": "main.rs",
    "go": "main.go",
    "bash": "main.sh",
    "ruby": "main.rb",
    "lua": "main.lua",
}

_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESC_RE = re.compile(r"\x1b(?!\[)[@-_]")
# ESC is handled separately so the SGR colour kept above survives.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")


def sandbox_language(tag: Any) -> str | None:
    """The Piston language for an enaid tag, or None when unsupported."""
    key = str(tag or "").strip().lower()
    key = key[1:-1] if key.startswith("[") and key.endswith("]") else key
    return SANDBOX_LANGUAGES.get(key)


def runnable_post(post: dict[str, Any] | None) -> bool:
    """Whether `v` can offer to run this post in the sandbox."""
    if not post:
        return False
    if sandbox_language(post.get("language")) is None:
        return False
    return bool(str(post.get("code_snippet") or "").strip())


def sanitize_sandbox_scalar(value: Any, limit: int = 32) -> Any:
    """A short non-text field from the sandbox: the exit code and the signal.

    Numbers pass through unchanged; anything string-shaped loses escapes and
    control characters before it is rendered beside the output, so a hostile
    response cannot smuggle a terminal sequence in through `signal`.
    """
    if value is None or isinstance(value, (int, float)):
        return value
    return sanitize_text(str(value))[:limit]


def sanitize_sandbox_output(value: Any, limit: int = SANDBOX_OUTPUT_LIMIT) -> str:
    """Keep SGR colour, drop every other escape, and cap the text."""
    text = str(value or "")
    text = _OSC_RE.sub("", text)
    text = _ESC_RE.sub("", text)
    text = _CSI_RE.sub(
        lambda match: (
            match.group(0)
            if match.group(0).endswith("m")
            and re.fullmatch(r"\x1b\[[0-9;]*m", match.group(0))
            else ""
        ),
        text,
    )
    text = _CONTROL_RE.sub("", text)
    text = re.sub(r"\x1b(?!\[[0-9;]*m)", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > limit:
        marker = "\n[output truncated]"
        text = text[: max(0, limit - len(marker))] + marker[:limit]
    return text


def sandbox_output_text(result: dict[str, Any]) -> Text:
    """A rendered run result; remote text is never treated as markup."""
    if not result.get("ok"):
        return Text(
            f"[!] {result.get('error') or 'sandbox unavailable; try again later'}",
            style=TEXT,
        )
    body = Text()
    body.append("stdout\n", style=MUTED)
    stdout = result.get("stdout") or ""
    body.append_text(Text.from_ansi(stdout) if stdout else Text("(empty)", style=MUTED))
    body.append("\nstderr\n", style=MUTED)
    stderr = result.get("stderr") or ""
    body.append_text(
        Text.from_ansi(stderr, style=DANGER)
        if stderr
        else Text("(empty)", style=MUTED)
    )
    status = f"\nexit {result.get('code')}"
    if result.get("signal"):
        status += f"  signal {result.get('signal')}"
    body.append(status, style=MUTED)
    return body


async def run_in_sandbox(language: str, code: str) -> dict[str, Any]:
    """POST one snippet to Piston and return sanitized stdout/stderr.

    Never runs the snippet on this machine, and never raises: every failure is
    returned as ``{"ok": False, "error": ...}`` so a modal can show it.
    """
    piston = sandbox_language(language)
    if piston is None:
        pretty = sanitize_text(str(language or "unknown")) or "unknown"
        return {
            "ok": False,
            "error": (
                f"unsupported language: {pretty} // supported: "
                + ", ".join(SANDBOX_SUPPORTED)
            ),
        }

    snippet = str(code or "")
    if not snippet.strip():
        return {"ok": False, "error": "this post has no code"}
    if len(snippet) > SANDBOX_CODE_LIMIT:
        return {"ok": False, "error": "snippet is too large for the sandbox"}

    payload = {
        "language": piston,
        "version": "*",
        "files": [
            {
                "name": SANDBOX_FILENAMES.get(piston, "main.txt"),
                "content": snippet,
            }
        ],
        "run_timeout": 3000,
        "compile_timeout": 5000,
        "run_memory_limit": 128000000,
    }

    try:
        async with httpx.AsyncClient(
            timeout=SANDBOX_TIMEOUT, verify=ssl_verify(), http2=False
        ) as client:
            response = await client.post(SANDBOX_ENDPOINT, json=payload)
        response.raise_for_status()
        data = response.json()
    except httpx.TimeoutException:
        return {"ok": False, "error": "sandbox timed out; try again"}
    except httpx.HTTPStatusError as exc:
        return {
            "ok": False,
            "error": f"sandbox unavailable (HTTP {exc.response.status_code})",
        }
    except Exception:
        return {"ok": False, "error": "sandbox unavailable; try again later"}

    run = data.get("run") if isinstance(data, dict) else None
    if not isinstance(run, dict):
        return {"ok": False, "error": "sandbox returned an unexpected response"}

    return {
        "ok": True,
        "stdout": sanitize_sandbox_output(run.get("stdout")),
        "stderr": sanitize_sandbox_output(run.get("stderr")),
        "code": sanitize_sandbox_scalar(run.get("code")),
        "signal": sanitize_sandbox_scalar(run.get("signal")),
        "language": data.get("language") or piston,
        "version": data.get("version") or "",
    }


def post_kind(post: dict[str, Any]) -> str:
    """Which filter tab one post belongs to: program, ascii or random."""
    if post["language"] in ASCII_LANGUAGES:
        return "ascii"
    if post["language"] == RANDOM_LANGUAGE:
        return "random"
    return "program"


def pinned(post: dict[str, Any]) -> bool:
    """Whether a moderator pinned this post to the top of the feed."""
    try:
        return int(post.get("is_pinned") or 0) == 1
    except (TypeError, ValueError):
        return False


def pinned_first(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lift the pinned post (at most one) above the rest, order intact."""
    top = [post for post in posts if pinned(post)]
    if not top:
        return list(posts)
    return top + [post for post in posts if not pinned(post)]


def filter_posts(
    posts: list[dict[str, Any]],
    name: str,
    me_id: int = 0,
    friend_ids: Any = (),
    saved_ids: Any = (),
) -> list[dict[str, Any]]:
    """The feed as one filter sees it.

    ``all`` keeps the backend's newest-first order, ``top`` re-sorts by the
    persisted yank count, ``friends`` is accepted friends plus your own posts,
    and ``saved`` is the operator's private bookmark list. Whatever the filter,
    a pinned post that survives it sits on top. An unknown name falls back to
    ``all`` rather than showing nothing.
    """
    if name not in FILTERS:
        name = "all"
    if name == "all":
        return pinned_first(list(posts))
    if name == "top":
        ordered = sorted(
            posts,
            key=lambda post: (
                int(post.get("yanks") or 0),
                str(post.get("created_at") or ""),
                int(post.get("id") or 0),
            ),
            reverse=True,
        )
        return pinned_first(ordered)
    if name == "friends":
        people = {int(uid) for uid in friend_ids} | {int(me_id)}
        return pinned_first(
            [post for post in posts if int(post["user_id"]) in people]
        )
    if name == "saved":
        saved = {int(post_id) for post_id in saved_ids}
        return pinned_first(
            [post for post in posts if int(post["id"]) in saved]
        )
    return pinned_first([post for post in posts if post_kind(post) == name])


def search_posts(
    posts: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    """Live `/` filter: keywords, `[language]` tags, or `@handle`.

    Every whitespace-separated term must match somewhere in the post, so the
    filter narrows as the operator types. ``@name`` only looks at the author's
    handle; a bare word may match the author, the language tag, the caption or
    the snippet. An empty query keeps the feed as it was.
    """
    terms = [term for term in sanitize_text(query).lower().split() if term]
    if not terms:
        return list(posts)

    found: list[dict[str, Any]] = []
    for post in posts:
        author = sanitize_text(post.get("username") or "").lower()
        language = sanitize_text(post.get("language") or "").lower()
        kind = post_kind(post)
        body = sanitize_text(
            f"{post.get('caption') or ''}\n{post.get('code_snippet') or ''}"
        ).lower()
        for term in terms:
            if term.startswith("@"):
                if term[1:] not in author:
                    break
            elif term in (language, kind) or term in author or term in body:
                continue
            else:
                break
        else:
            found.append(post)
    return found


FRAMES_FILE_SUFFIXES = (".js", ".txt", ".ansi", ".asc", ".text")


def frames_from_file(raw: str) -> tuple[tuple[tuple[str, ...], ...], str]:
    """Load frames from a typed path. Returns (frames, error message).

    The box takes a local .js/.txt file or an http(s) URL and nothing else: a
    ``file:`` or ``data:`` URL is refused instead of followed, a path carrying
    control characters is rejected, and ``read_frames`` caps how much text one
    paste can pull into memory.
    """
    path = str(raw or "").strip().strip("\"'")
    if not path:
        return (), "enter a .js or .txt path first"
    if any(ord(char) < 32 for char in path):
        return (), "that path carries control characters"
    if not path.startswith(("http://", "https://")) and not path.lower().endswith(
        FRAMES_FILE_SUFFIXES
    ):
        return (), "frames come from a .js/.txt file or an http(s) URL"
    try:
        frames = read_frames(path)
    except OSError as exc:
        return (), f"cannot read {path}: {exc}"
    if not frames:
        return (), f"no frames found in {path}"
    return frames, ""


def make_editor(text: str = "", *, widget_id: str, line_numbers: bool = True) -> TextArea:
    """A TextArea using enaid's monochrome editor theme."""
    area = TextArea(
        text,
        theme="css",
        show_line_numbers=line_numbers,
        tab_behavior="focus",
        id=widget_id,
    )
    area.register_theme(ENAID_EDITOR_THEME)
    area.theme = "enaid"
    return area


def code_syntax(code: str, language: str, *, wrap: bool = False) -> Syntax:
    """Highlight a snippet, falling back to plain text for unknown lexers.

    A feed card never wraps (a snippet reads as it was written); the full-post
    viewer passes ``wrap=True`` so a long line is readable, not cropped.
    """
    source = sanitize_text(code).rstrip("\n")
    lexer = sanitize_text(language).strip().lower() or "text"
    try:
        return Syntax(
            source,
            lexer,
            theme="ansi_dark",
            line_numbers=True,
            word_wrap=wrap,
            background_color=BG,
            padding=0,
        )
    except Exception:
        return Syntax(
            source,
            "text",
            theme="ansi_dark",
            line_numbers=True,
            word_wrap=wrap,
            background_color=BG,
            padding=0,
        )


class AnimatedArtView(Static):
    """Draws one frame of an ASCII animation, sized to its content box."""

    def __init__(
        self,
        animation: AsciiAnimation | None = None,
        *,
        rows: int = 14,
        widget_id: str | None = None,
        classes: str = "",
        accent: str | None = None,
    ) -> None:
        super().__init__("", id=widget_id, classes=classes)
        self.animation = animation
        self.rows = rows
        self.accent = accent
        self._spec_hash = _spec_hash(animation)
        self._frame = 0
        self._phase = 0.0
        self.last_frame: tuple[str, ...] = ()

    def on_mount(self) -> None:
        self._paint()

    def on_resize(self) -> None:
        self._paint()

    def set_animation(
        self,
        animation: AsciiAnimation | None,
        rows: int | None = None,
        accent: str | None = None,
    ) -> None:
        self.animation = animation
        self._spec_hash = _spec_hash(animation)
        self._frame = 0
        self._phase = 0.0
        if accent is not None:
            self.accent = accent
        if rows is not None:
            self.rows = rows
        self.styles.height = self.rows
        self._paint()

    def set_rows(self, rows: int) -> None:
        """Resize the viewport without restarting the animation."""
        if rows == self.rows:
            return
        self.rows = rows
        self.styles.height = rows
        self._paint()

    def advance(self) -> None:
        animation = self.animation
        if animation is None or not animation.animated:
            return
        if not ANIMATION_ENABLED:
            # animate_ascii off: hold the first frame, spend nothing on ticks
            self.show_static()
            return
        self._phase += animation.speed
        frame = int(self._phase) % animation.frame_count
        if frame != self._frame:
            self._frame = frame
            self._paint()

    def show_static(self) -> None:
        """Freeze on frame 0: unselected posts show one crisp preview."""
        if self._frame == 0 and self._phase == 0.0:
            return
        self._frame = 0
        self._phase = 0.0
        self._paint()

    def _paint(self) -> None:
        animation = self.animation
        if animation is None:
            self.last_frame = ()
            self.update("")
            return
        width = self.content_size.width
        if width <= 0:
            return
        height = min(self.rows, max(1, self.content_size.height or self.rows))
        lines, text = cached_frame(
            animation, self._spec_hash, self._frame, width, height, self.accent
        )
        self.last_frame = lines
        self.update(text)


def _spec_hash(animation: AsciiAnimation | None) -> int:
    """Stable identity for one parsed spec; hashed once per animation bind."""
    return 0 if animation is None else hash(animation)


def cached_frame(
    animation: AsciiAnimation,
    spec_hash: int,
    frame: int,
    width: int,
    height: int,
    accent: str | None,
) -> tuple[tuple[str, ...], Text]:
    """Return (lines, rendered Text) for one frame, rendering it only once."""
    key = (spec_hash, frame, width, height, accent)
    hit = _FRAME_CACHE.get(key)
    if hit is not None:
        _FRAME_CACHE.move_to_end(key)
        return hit
    lines = tuple(animation.render(frame, width, height, accent))
    entry = (lines, _render_rows(list(lines)))
    _FRAME_CACHE[key] = entry
    while len(_FRAME_CACHE) > FRAME_CACHE_MAX:
        _FRAME_CACHE.popitem(last=False)
    return entry


def _render_rows(lines: list[str]) -> Text:
    """Turn rendered rows into one Text, decoding ANSI SGR per row.

    Rows arrive already sanitized (AsciiAnimation cleans on construction);
    this is the second gate before anything is handed to the terminal.
    """
    out = Text(no_wrap=True, overflow="crop")
    for index, line in enumerate(lines):
        if index:
            out.append("\n")
        line = sanitize_ansi(line)
        if "\x1b[" in line:
            out.append_text(Text.from_ansi(line))
        else:
            out.append(line, style=TEXT)
    return out


class ChoiceRow(Static, can_focus=True):
    """One-line ASCII picker: [x] program   [ ] ascii   [ ] random."""

    BINDINGS = [
        Binding("left", "shift(-1)", "previous", show=False),
        Binding("right", "shift(1)", "next", show=False),
        Binding("space", "shift(1)", "next", show=False),
    ]

    class Changed(Message):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    def __init__(
        self,
        options: list[tuple[str, str]],
        value: str,
        *,
        widget_id: str,
        classes: str = "choice-row",
    ) -> None:
        super().__init__("", id=widget_id, classes=classes)
        self.options = list(options)
        self.value = value
        self._spans: list[tuple[int, int, str]] = []

    def render(self) -> Text:
        line = Text()
        self._spans = []
        for index, (label, value) in enumerate(self.options):
            if index:
                line.append("  ", style=MUTED)
            active = value == self.value
            start = len(line.plain)
            line.append("[x]" if active else "[ ]", style=TEXT if active else MUTED)
            line.append(" " + label, style=f"bold {TEXT}" if active else MUTED)
            self._spans.append((start, len(line.plain), value))
        return line

    def set_value(self, value: str) -> None:
        if value == self.value:
            return
        self.value = value
        self.refresh()
        self.post_message(self.Changed(value))

    def action_shift(self, delta: int) -> None:
        values = [value for _, value in self.options]
        current = values.index(self.value) if self.value in values else 0
        self.set_value(values[(current + delta) % len(values)])

    def on_click(self, event: events.Click) -> None:
        for start, end, value in self._spans:
            if start <= event.x < end:
                self.set_value(value)
                break
        else:
            self.action_shift(1)
        event.stop()


class FeedTabs(Static):
    """The `[all] [program] ... [top]` filter strip above the feed.

    `tab` cycles it from the keyboard, and a click on one bracketed tab picks
    that filter directly, so the two ways of driving it agree.
    """

    class Selected(Message):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    def __init__(self, value: str = "all") -> None:
        super().__init__("", id="feed-tabs")
        self.value = value if value in FILTERS else "all"
        self._spans: list[tuple[int, int, str]] = []

    def render(self) -> Text:
        line = Text()
        self._spans = []
        for index, name in enumerate(FILTERS):
            if index:
                line.append("  ", style=MUTED)
            active = name == self.value
            start = len(line.plain)
            line.append(f"[{name}]", style=f"bold {PRIMARY}" if active else MUTED)
            self._spans.append((start, len(line.plain), name))
        return line

    def set_value(self, value: str) -> None:
        """Move the highlight without echoing a message back to the screen."""
        value = value if value in FILTERS else "all"
        if value == self.value:
            return
        self.value = value
        self.refresh()

    def refresh_theme(self) -> None:
        """Re-render the strip so the active tab wears the new primary."""
        self.refresh()

    def tab_at(self, x: int) -> str | None:
        """The filter under one column of the rendered strip, if any."""
        for start, end, name in self._spans:
            if start <= x < end:
                return name
        return None

    def on_click(self, event: events.Click) -> None:
        name = self.tab_at(event.x)
        event.stop()
        if name is not None and name != self.value:
            self.post_message(self.Selected(name))


class ActionLabel(Static, can_focus=True):
    """A one-line clickable action, e.g. `[ LOGIN WITH GITHUB ]`."""

    BINDINGS = [Binding("enter", "press", "press", show=False)]

    class Pressed(Message):
        def __init__(self, control: "ActionLabel") -> None:
            super().__init__()
            self._control = control

        @property
        def control(self) -> "ActionLabel":
            """Lets `@on(ActionLabel.Pressed, "#login-github")` match by id."""
            return self._control

    def __init__(
        self,
        label: str,
        *,
        widget_id: str,
        classes: str = "",
        render_style: str = TEXT,
    ) -> None:
        super().__init__("", id=widget_id, classes=classes)
        self.label = label
        self.render_style = render_style

    def render(self) -> Text:
        return Text(f" {self.label} ", style=f"bold {self.render_style}")

    def action_press(self) -> None:
        self.post_message(self.Pressed(self))

    def on_click(self, event: events.Click) -> None:
        self.post_message(self.Pressed(self))
        event.stop()


class SandboxRunnerModal(ModalScreen[None]):
    """`v` on a program post: run it in a remote, isolated container.

    The only thing that leaves this machine is an HTTPS request to Piston;
    the snippet is never handed to a local shell.
    """

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, post: dict[str, Any]) -> None:
        super().__init__()
        self.post = post
        # namespaced: plain `_running` is already used inside Textual widgets
        self._sandbox_running = False
        self._sandbox_cooldown = 0
        self._sandbox_cooldown_timer: Any = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="sandbox-modal", classes="modal"):
            yield Static(Text(SANDBOX_WARNING, style=MUTED), id="sandbox-warning")
            yield ActionLabel(
                SANDBOX_RUN_LABEL,
                widget_id="sandbox-run",
                classes="github-button",
            )
            yield Static(Text("", style=TEXT), id="sandbox-output")
            yield Static(Text("esc: close", style=MUTED), classes="modal-hint")

    def on_mount(self) -> None:
        box = self.query_one("#sandbox-modal", VerticalScroll)
        box.border_title = Text("[ SANDBOX RUNNER ]")
        box.styles.border_title_color = ACCENT
        language = sanitize_text(str(self.post.get("language") or "unknown"))
        if sandbox_language(language) is None:
            self._show(
                Text(
                    f"[!] unsupported language: {language} // supported: "
                    + ", ".join(SANDBOX_SUPPORTED),
                    style=TEXT,
                )
            )

    def _show(self, body: Text) -> None:
        self.query_one("#sandbox-output", Static).update(body)

    def _set_run_button(self, label: str, *, disabled: bool) -> None:
        button = self.query_one("#sandbox-run", ActionLabel)
        button.label = label
        button.disabled = disabled
        button.refresh()

    def _start_cooldown(self) -> None:
        """Lock the button for five seconds after a completed run."""
        self._stop_cooldown()
        self._sandbox_cooldown = SANDBOX_COOLDOWN_SECONDS
        self._set_run_button(
            f"[ wait {self._sandbox_cooldown}s... ]", disabled=True
        )
        self._sandbox_cooldown_timer = self.set_interval(
            1.0, self._tick_cooldown
        )

    def _stop_cooldown(self) -> None:
        if self._sandbox_cooldown_timer is not None:
            self._sandbox_cooldown_timer.stop()
            self._sandbox_cooldown_timer = None

    def _tick_cooldown(self) -> None:
        """One second of the visible countdown, then unlock at zero."""
        self._sandbox_cooldown = max(0, self._sandbox_cooldown - 1)
        if not self.is_mounted:
            self._stop_cooldown()
            return
        if self._sandbox_cooldown:
            self._set_run_button(
                f"[ wait {self._sandbox_cooldown}s... ]", disabled=True
            )
            return
        self._stop_cooldown()
        self._set_run_button(SANDBOX_RUN_LABEL, disabled=False)

    def on_unmount(self) -> None:
        self._stop_cooldown()

    @on(ActionLabel.Pressed, "#sandbox-run")
    async def run_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        # this also blocks Enter/click messages that arrive while disabled
        if self._sandbox_running or self._sandbox_cooldown:
            return
        self._sandbox_running = True
        self._set_run_button(SANDBOX_RUNNING_LABEL, disabled=True)
        self._show(Text("dispatching to the remote sandbox...", style=MUTED))
        try:
            result = await run_in_sandbox(
                str(self.post.get("language") or ""),
                str(self.post.get("code_snippet") or ""),
            )
        except Exception:
            result = {"ok": False, "error": "sandbox unavailable; try again later"}
        finally:
            self._sandbox_running = False
        if self.is_mounted:
            self._show(sandbox_output_text(result))
            self._start_cooldown()

    def action_close(self) -> None:
        self.dismiss(None)


# ----------------------------------------------------------------- profile
# The two-column profile header: a compact emblem on the left, and on the right
# the username banner, badge showcase and key-value metadata rows.

# A crisp 21x8 retro terminal skull; the fallback emblem when no avatar is set.
DEFAULT_EMBLEM: tuple[str, ...] = (
    "     .------------.",
    "    /  .--------.  \\",
    "   /  /         \\  \\",
    "  |  |  .--.--.  |  |",
    "  |  |  |  ||  | |  |",
    "  |  |  '--''--' |  |",
    "   \\  \\         /  /",
    "    '--'--------'--'",
)

# The emblem's column count, measured from its widest row, never cropped.
PROFILE_ART_WIDTH = max(len(row) for row in DEFAULT_EMBLEM)
PROFILE_ART_MIN_WIDTH = PROFILE_ART_WIDTH
PROFILE_ART_MAX_WIDTH = 28
PROFILE_ART_PAD_RIGHT = 2
PROFILE_ART_HEIGHT = 8
PROFILE_KEY_WIDTH = 8
# The tall primary banner: 4x8 dot-matrix glyphs drawn with half-blocks so
# two pixel rows share one terminal row: a 4-row-tall banner, 5 columns per
# character (4 glyph columns + 1 gap).
DOT_FONT_ROWS = 8
DOT_FONT_WIDTH = 4
DOT_FONT: dict[str, tuple[str, ...]] = {
    "A": (".##.", "#..#", "#..#", "####", "#..#", "#..#", "#..#", "...."),
    "B": ("###.", "#..#", "#..#", "###.", "#..#", "#..#", "###.", "...."),
    "C": (".##.", "#..#", "#...", "#...", "#...", "#..#", ".##.", "...."),
    "D": ("###.", "#..#", "#..#", "#..#", "#..#", "#..#", "###.", "...."),
    "E": ("####", "#...", "#...", "###.", "#...", "#...", "####", "...."),
    "F": ("####", "#...", "#...", "###.", "#...", "#...", "#...", "...."),
    "G": (".##.", "#..#", "#...", "#.##", "#..#", "#..#", ".###", "...."),
    "H": ("#..#", "#..#", "#..#", "####", "#..#", "#..#", "#..#", "...."),
    "I": ("###.", ".#..", ".#..", ".#..", ".#..", ".#..", "###.", "...."),
    "J": ("..##", "...#", "...#", "...#", "#..#", "#..#", ".##.", "...."),
    "K": ("#..#", "#.#.", "##..", "##..", "#.#.", "#..#", "#..#", "...."),
    "L": ("#...", "#...", "#...", "#...", "#...", "#...", "####", "...."),
    "M": ("#..#", "####", "####", "#..#", "#..#", "#..#", "#..#", "...."),
    "N": ("#..#", "##.#", "##.#", "#.##", "#.##", "#..#", "#..#", "...."),
    "O": (".##.", "#..#", "#..#", "#..#", "#..#", "#..#", ".##.", "...."),
    "P": ("###.", "#..#", "#..#", "###.", "#...", "#...", "#...", "...."),
    "Q": (".##.", "#..#", "#..#", "#..#", "#.##", "#.#.", ".##.", "...."),
    "R": ("###.", "#..#", "#..#", "###.", "#.#.", "#..#", "#..#", "...."),
    "S": (".##.", "#..#", "#...", ".##.", "...#", "#..#", ".##.", "...."),
    "T": ("####", ".#..", ".#..", ".#..", ".#..", ".#..", ".#..", "...."),
    "U": ("#..#", "#..#", "#..#", "#..#", "#..#", "#..#", ".##.", "...."),
    "V": ("#..#", "#..#", "#..#", "#..#", "#..#", ".##.", ".##.", "...."),
    "W": ("#..#", "#..#", "#..#", "#..#", "####", "####", "#..#", "...."),
    "X": ("#..#", "#..#", ".##.", ".##.", "#..#", "#..#", "#..#", "...."),
    "Y": ("#..#", "#..#", ".##.", ".##.", ".#..", ".#..", ".#..", "...."),
    "Z": ("####", "...#", "..#.", "..#.", ".#..", ".#..", "####", "...."),
    "a": ("....", "....", ".##.", "...#", ".###", "#..#", ".###", "...."),
    "b": ("#...", "#...", "###.", "#..#", "#..#", "#..#", "###.", "...."),
    "c": ("....", "....", ".##.", "#..#", "#...", "#..#", ".##.", "...."),
    "d": ("...#", "...#", ".###", "#..#", "#..#", "#..#", ".###", "...."),
    "e": ("....", "....", ".##.", "#..#", "####", "#...", ".##.", "...."),
    "f": (".##.", ".#..", "###.", ".#..", ".#..", ".#..", ".#..", "...."),
    "g": ("....", "....", ".###", "#..#", "#..#", ".###", "...#", ".##."),
    "h": ("#...", "#...", "###.", "#..#", "#..#", "#..#", "#..#", "...."),
    "i": (".#..", "....", ".#..", ".#..", ".#..", ".#..", ".#..", "...."),
    "j": ("..#.", "....", "..#.", "..#.", "..#.", "..#.", "#.#.", ".#.."),
    "k": ("#...", "#...", "#.#.", "##..", "##..", "#.#.", "#..#", "...."),
    "l": (".#..", ".#..", ".#..", ".#..", ".#..", ".#..", ".##.", "...."),
    "m": ("....", "....", "####", "#..#", "#..#", "#..#", "#..#", "...."),
    "n": ("....", "....", "###.", "#..#", "#..#", "#..#", "#..#", "...."),
    "o": ("....", "....", ".##.", "#..#", "#..#", "#..#", ".##.", "...."),
    "p": ("....", "....", "###.", "#..#", "#..#", "###.", "#...", "#..."),
    "q": ("....", "....", ".###", "#..#", "#..#", ".###", "...#", "...#"),
    "r": ("....", "....", "#.##", "##..", "#...", "#...", "#...", "...."),
    "s": ("....", "....", ".###", "#...", ".##.", "...#", "###.", "...."),
    "t": (".#..", ".#..", "###.", ".#..", ".#..", ".#..", ".##.", "...."),
    "u": ("....", "....", "#..#", "#..#", "#..#", "#..#", ".###", "...."),
    "v": ("....", "....", "#..#", "#..#", "#..#", ".##.", ".##.", "...."),
    "w": ("....", "....", "#..#", "#..#", "#..#", "####", "#..#", "...."),
    "x": ("....", "....", "#..#", ".##.", ".##.", "#..#", "#..#", "...."),
    "y": ("....", "....", "#..#", "#..#", "#..#", ".###", "...#", ".##."),
    "z": ("....", "....", "####", "..#.", "..#.", ".#..", "####", "...."),
    "0": (".##.", "#..#", "#.##", "#.##", "#..#", "#..#", ".##.", "...."),
    "1": (".#..", "##..", ".#..", ".#..", ".#..", ".#..", "###.", "...."),
    "2": (".##.", "#..#", "...#", "..#.", ".#..", "#...", "####", "...."),
    "3": ("###.", "...#", "...#", ".##.", "...#", "...#", "###.", "...."),
    "4": ("#..#", "#..#", "#..#", "####", "...#", "...#", "...#", "...."),
    "5": ("####", "#...", "###.", "...#", "...#", "#..#", ".##.", "...."),
    "6": (".##.", "#...", "#...", "###.", "#..#", "#..#", ".##.", "...."),
    "7": ("####", "...#", "..#.", "..#.", ".#..", ".#..", ".#..", "...."),
    "8": (".##.", "#..#", "#..#", ".##.", "#..#", "#..#", ".##.", "...."),
    "9": (".##.", "#..#", "#..#", ".###", "...#", "...#", ".##.", "...."),
    "@": (".##.", "#..#", "#.##", "#.##", "#...", "#..#", ".##.", "...."),
    "_": ("....", "....", "....", "....", "....", "....", "....", "####"),
    "-": ("....", "....", "....", "####", "....", "....", "....", "...."),
    ".": ("....", "....", "....", "....", "....", "....", ".##.", "...."),
    " ": ("....", "....", "....", "....", "....", "....", "....", "...."),
}

# The compact fallback: 3x5 glyphs, a 3-row-tall banner, 4 columns per char.
DOT_COMPACT_ROWS = 5
DOT_COMPACT_WIDTH = 3
DOT_COMPACT_FONT: dict[str, tuple[str, ...]] = {
    "A": (".#.", "#.#", "###", "#.#", "#.#"),
    "B": ("##.", "#.#", "##.", "#.#", "##."),
    "C": (".##", "#..", "#..", "#..", ".##"),
    "D": ("##.", "#.#", "#.#", "#.#", "##."),
    "E": ("###", "#..", "##.", "#..", "###"),
    "F": ("###", "#..", "##.", "#..", "#.."),
    "G": (".##", "#..", "#.#", "#.#", ".##"),
    "H": ("#.#", "#.#", "###", "#.#", "#.#"),
    "I": ("###", ".#.", ".#.", ".#.", "###"),
    "J": ("..#", "..#", "..#", "#.#", ".#."),
    "K": ("#.#", "#.#", "##.", "#.#", "#.#"),
    "L": ("#..", "#..", "#..", "#..", "###"),
    "M": ("#.#", "###", "###", "#.#", "#.#"),
    "N": ("#.#", "##.", "#.#", "#.#", "#.#"),
    "O": (".#.", "#.#", "#.#", "#.#", ".#."),
    "P": ("##.", "#.#", "##.", "#..", "#.."),
    "Q": (".#.", "#.#", "#.#", "###", ".##"),
    "R": ("##.", "#.#", "##.", "#.#", "#.#"),
    "S": (".##", "#..", ".#.", "..#", "##."),
    "T": ("###", ".#.", ".#.", ".#.", ".#."),
    "U": ("#.#", "#.#", "#.#", "#.#", "###"),
    "V": ("#.#", "#.#", "#.#", "#.#", ".#."),
    "W": ("#.#", "#.#", "###", "###", "#.#"),
    "X": ("#.#", "#.#", ".#.", "#.#", "#.#"),
    "Y": ("#.#", "#.#", ".#.", ".#.", ".#."),
    "Z": ("###", "..#", ".#.", "#..", "###"),
    "a": ("...", "...", "###", "#.#", ".##"),
    "b": ("#..", "#..", "##.", "#.#", "##."),
    "c": ("...", "...", ".##", "#..", ".##"),
    "d": ("..#", "..#", ".##", "#.#", ".##"),
    "e": ("...", ".##", "#.#", "###", "#.."),
    "f": (".##", "#..", "##.", "#..", "#.."),
    "g": ("...", ".##", "#.#", ".##", "..#"),
    "h": ("#..", "#..", "##.", "#.#", "#.#"),
    "i": (".#.", "...", ".#.", ".#.", ".#."),
    "j": ("..#", "...", "..#", "..#", ".#."),
    "k": ("#..", "#..", "#.#", "##.", "#.#"),
    "l": (".#.", ".#.", ".#.", ".#.", ".#."),
    "m": ("...", "...", "###", "#.#", "#.#"),
    "n": ("...", "...", "##.", "#.#", "#.#"),
    "o": ("...", "...", ".#.", "#.#", ".#."),
    "p": ("...", "##.", "#.#", "##.", "#.."),
    "q": ("...", ".##", "#.#", ".##", "..#"),
    "r": ("...", "...", "##.", "#..", "#.."),
    "s": ("...", "...", ".##", ".#.", "##."),
    "t": ("#..", "###", "#..", "#..", ".#."),
    "u": ("...", "...", "#.#", "#.#", ".##"),
    "v": ("...", "...", "#.#", "#.#", ".#."),
    "w": ("...", "...", "#.#", "###", "#.#"),
    "x": ("...", "...", "#.#", ".#.", "#.#"),
    "y": ("...", "#.#", "#.#", ".##", "..#"),
    "z": ("...", "...", "###", ".#.", "###"),
    "0": ("###", "#.#", "#.#", "#.#", "###"),
    "1": (".#.", "##.", ".#.", ".#.", "###"),
    "2": ("##.", "..#", ".#.", "#..", "###"),
    "3": ("##.", "..#", ".#.", "..#", "##."),
    "4": ("#.#", "#.#", "###", "..#", "..#"),
    "5": ("###", "#..", "##.", "..#", "##."),
    "6": (".##", "#..", "###", "#.#", "###"),
    "7": ("###", "..#", ".#.", ".#.", ".#."),
    "8": ("###", "#.#", "###", "#.#", "###"),
    "9": ("###", "#.#", "###", "..#", "##."),
    "@": (".##", "#.#", "###", "#..", ".##"),
    "_": ("...", "...", "...", "...", "###"),
    "-": ("...", "...", "###", "...", "..."),
    ".": ("...", "...", "...", "...", ".#."),
    " ": ("...", "...", "...", "...", "..."),
}


def _half_block(top: str, bottom: str) -> str:
    """Two pixel rows as one row of full/half blocks."""
    out: list[str] = []
    for high, low in zip(top, bottom):
        above = high == "#"
        below = low == "#"
        if above and below:
            out.append("\u2588")
        elif above:
            out.append("\u2580")
        elif below:
            out.append("\u2584")
        else:
            out.append(" ")
    return "".join(out)


def _render_dot_rows(
    text: str,
    font: dict[str, tuple[str, ...]],
    pixel_rows: int,
    pixel_width: int,
) -> list[str] | None:
    """Render ``text`` as half-block rows, or None when a glyph is missing."""
    glyphs: list[tuple[str, ...]] = []
    for char in text:
        glyph = font.get(char)
        if glyph is None:
            return None
        glyphs.append(glyph)
    if not glyphs:
        return []
    blank = "." * pixel_width
    rows: list[str] = []
    for top_row in range(0, pixel_rows, 2):
        cells: list[str] = []
        for glyph in glyphs:
            top = glyph[top_row]
            bottom = (
                glyph[top_row + 1]
                if top_row + 1 < pixel_rows
                else blank
            )
            cells.append(_half_block(top, bottom))
        rows.append(" ".join(cells))
    return rows


def dot_matrix_rows(text: str) -> list[str] | None:
    """Render ``text`` as 4 tall half-block rows (the primary banner)."""
    return _render_dot_rows(text, DOT_FONT, DOT_FONT_ROWS, DOT_FONT_WIDTH)


def compact_dot_matrix_rows(text: str) -> list[str] | None:
    """Render ``text`` as 3 compact half-block rows (the fallback banner)."""
    return _render_dot_rows(
        text, DOT_COMPACT_FONT, DOT_COMPACT_ROWS, DOT_COMPACT_WIDTH
    )


def dot_matrix_width(text: str) -> int:
    """Columns the tall banner needs, including the glyph gaps."""
    return max(0, len(text) * (DOT_FONT_WIDTH + 1) - 1)


def compact_dot_matrix_width(text: str) -> int:
    """Columns the compact banner needs, including the glyph gaps."""
    return max(0, len(text) * (DOT_COMPACT_WIDTH + 1) - 1)


def visible_cell_width(lines: Any) -> int:
    """Widest visible row in cells, with ANSI escape codes stripped."""
    widest = 0
    for line in lines or ():
        clean = sanitize_ansi(str(line))
        clean = _CSI_RE.sub("", clean)
        clean = _OSC_RE.sub("", clean)
        clean = _ESC_RE.sub("", clean)
        width = Text(clean).cell_len
        if width > widest:
            widest = width
    return widest


def profile_art_width(
    frames: Any, cap: int = PROFILE_ART_MAX_WIDTH
) -> int:
    """Exact cell width of rendered art, capped so one emblem stays sane."""
    widest = 0
    for frame in frames or ():
        widest = max(widest, visible_cell_width(frame))
    if widest <= 0:
        return PROFILE_ART_WIDTH
    return min(int(cap), widest)


def profile_art_box_width(
    frames: Any, cap: int = PROFILE_ART_MAX_WIDTH
) -> int:
    """Box width for #profile-art: visible cells plus the right padding."""
    return profile_art_width(frames, cap) + PROFILE_ART_PAD_RIGHT


def username_banner(username: str, accent: str, width: int | None = None) -> Text:
    """The handle banner: tall dot-matrix, compact dots, then styled text."""
    handle = sanitize_text(username)
    # a caller with no measured width (tests, first paint) gets the tall banner
    unmeasured = width is None or width <= 0
    rows = dot_matrix_rows(handle)
    if rows is not None and (
        unmeasured or dot_matrix_width(handle) <= width
    ):
        return Text("\n".join(rows), style=f"bold {accent}")
    compact = compact_dot_matrix_rows(handle)
    if compact is not None and (
        unmeasured or compact_dot_matrix_width(handle) <= width
    ):
        return Text("\n".join(compact), style=f"bold {accent}")
    return Text(handle, style=f"bold {accent}")


def profile_badges_text(user: dict[str, Any] | None) -> Text:
    """Every badge in its tier colour, separated by mid-dots.

    An operator with no badges gets a clean dotted divider instead.
    """
    names = badge_names(user)
    out = Text()
    if not names:
        out.append(" \u00b7 " * 10, style=MUTED)
        return out
    for index, name in enumerate(names):
        if index:
            out.append(" \u00b7 ", style=MUTED)
        out.append_text(badge_text(name))
    return out


def profile_role(user: dict[str, Any]) -> str:
    """The operator role shown in the metadata rows."""
    badges = set(badge_names(user))
    if "owner" in badges or int(user.get("is_owner") or 0) == 1:
        return "owner"
    if "mod" in badges or int(user.get("is_mod") or 0) == 1:
        return "mod"
    return "operator"


def _meta_row(key: str, value: str, style: str = TEXT) -> Text:
    row = Text()
    row.append(f"{key.upper():<{PROFILE_KEY_WIDTH}}", style=MUTED)
    row.append(value, style=style)
    return row


def normalize_profile_stats(
    stats: dict[str, Any] | None,
) -> dict[str, int]:
    """Safe POSTS / FOLLOWERS / FOLLOWING counters for the profile footer."""
    raw = stats if isinstance(stats, dict) else {}
    out: dict[str, int] = {}
    for key in ("posts", "followers", "following"):
        try:
            out[key] = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            out[key] = 0
    return out


def profile_meta_text(
    user: dict[str, Any],
    stats: dict[str, Any] | None,
    accent: str,
) -> Text:
    """Stat bar plus custom STATUS / BIO rows under the badge showcase."""
    counts = normalize_profile_stats(stats)
    meta = Text()
    for index, key in enumerate(("POSTS", "FOLLOWERS", "FOLLOWING")):
        if index:
            meta.append("   ", style=MUTED)
        meta.append(f"{key} ", style=MUTED)
        meta.append(str(counts[key.lower()]), style=TEXT)
    custom = short_status(sanitize_text(user.get("status")), limit=36)
    if custom:
        meta.append("\n")
        meta.append_text(_meta_row("status", f"[ {custom} ]", accent))
    bio = display_bio(user.get("bio"))
    if bio:
        meta.append("\n")
        meta.append_text(_meta_row("bio", bio, TEXT))
    return meta


def profile_avatar_animation(user: dict[str, Any]) -> AsciiAnimation:
    """The avatar preview: the stored art, or the default Braille emblem."""
    spec = user.get("ascii_avatar") or ""
    if not spec.strip():
        return AsciiAnimation(
            "flipbook", "emblem", frames=(DEFAULT_EMBLEM,)
        )
    animation = parse_animation(spec)
    if animation is not None:
        return animation
    # unknown placeholder: show the stored text, sanitized on build
    rows = tuple(spec.splitlines())
    return AsciiAnimation("flipbook", "static", frames=(rows,))


def profile_rule_text() -> Text:
    """A full-width horizontal divider under the identity block."""
    return Text("\u2500" * 200, style=MUTED)


class _ProfileColumn(Vertical):
    """A vertical box that takes its child widgets at construction."""

    def __init__(self, children: list[Any] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._children = list(children)

    def compose(self) -> ComposeResult:
        yield from self._children


class _ProfileRow(Horizontal):
    """A horizontal box that takes its child widgets at construction."""

    def __init__(self, children: list[Any] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._children = list(children)

    def compose(self) -> ComposeResult:
        yield from self._children


class ProfilePanel(VerticalScroll):
    """The ID card profile: banner and badges on the left, portrait on the
    right, then the metadata across the footer under a full-width divider.
    The portrait always keeps its full unclipped cell width.
    """

    def __init__(self) -> None:
        super().__init__(id="profile")
        self._timer: Any = None
        self._paused = False
        self._animated = False
        self._animation: AsciiAnimation | None = None
        self._user: dict[str, Any] | None = None
        self._stats = normalize_profile_stats(None)
        self._art_width = PROFILE_ART_WIDTH + PROFILE_ART_PAD_RIGHT
        self._art = AnimatedArtView(
            widget_id="profile-art",
            classes="profile-art",
            rows=PROFILE_ART_HEIGHT,
        )
        self._name = Static("", id="profile-name")
        self._badges = Static("", id="profile-badges")
        self._meta = Static("", id="profile-meta")
        self._rule = Static(
            profile_rule_text(), id="profile-rule", classes="profile-rule"
        )

    def _card_root(self) -> Any:
        top = _ProfileRow(
            [
                _ProfileColumn(
                    [self._name, self._badges], id="profile-info"
                ),
                Static("\u2502", id="profile-sep"),
                self._art,
            ],
            id="profile-top",
        )
        return _ProfileColumn(
            [top, self._rule, self._meta], id="profile-header"
        )

    def compose(self) -> ComposeResult:
        yield self._card_root()

    def on_mount(self) -> None:
        self.border_title = Text("[ PROFILE ]")

    def show(
        self, user: dict[str, Any], stats: dict[str, Any] | None = None
    ) -> None:
        self._user = user
        self._stats = normalize_profile_stats(stats)
        accent = user["accent_color"] if HEX_RE.match(user["accent_color"]) else MUTED
        handle = sanitize_text(user["username"])
        title = Text(f"[ PROFILE // @{handle} ]")
        self.border_title = title

        animation = profile_avatar_animation(user)
        self._animation = animation
        art = self._art
        art_width = profile_art_box_width(animation.frames)
        self._art_width = art_width
        art.styles.width = art_width
        art.styles.min_width = art_width
        art.set_animation(
            animation, rows=self._art_rows(animation), accent=accent
        )
        self._sync_timer(animation)

        self._name.update(
            username_banner(handle, accent, self._name_width())
        )
        self._badges.update(profile_badges_text(user))
        self._meta.update(profile_meta_text(user, self._stats, accent))
        self.scroll_home(animate=False)

    def refresh_theme(self) -> None:
        """Repaint the portrait and identity card in the live palette."""
        if self._user is None:
            self.refresh(repaint=True)
            return
        self.show(self._user, self._stats)

    # ----------------------------------------------------------- animation

    def _info_width(self) -> int:
        """Columns beside the portrait: the ID card left column."""
        width = self.content_size.width
        if width <= 0:
            return 40
        return max(8, width - self._art_width)

    def _name_width(self) -> int:
        """Banner width: the ID card left column."""
        return self._info_width()

    def _art_rows(self, animation: AsciiAnimation) -> int:
        """Row budget for the compact portrait column."""
        natural = min(PROFILE_ART_HEIGHT, animation.rows)
        content = self.content_size.height
        if content <= 0:
            return natural
        return max(4, min(natural, content))

    def on_resize(self) -> None:
        animation = self._animation
        if animation is None:
            return
        self._art.set_rows(self._art_rows(animation))
        if self._user is not None:
            accent = (
                self._user["accent_color"]
                if HEX_RE.match(self._user["accent_color"])
                else MUTED
            )
            self._name.update(
                username_banner(
                    sanitize_text(self._user["username"]),
                    accent,
                    self._name_width(),
                )
            )

    def _sync_timer(self, animation: AsciiAnimation) -> None:
        running = animation.animated and ANIMATION_ENABLED
        self._animated = running
        if running and self._timer is None:
            self._timer = self.set_interval(1 / ANIMATION_FPS, self._tick)
            if self._paused:
                self._timer.pause()
        elif not running and self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick(self) -> None:
        if self._paused or not (self.display and self.visible):
            return
        if self._art.is_mounted:
            self._art.advance()

    def pause_animation(self) -> None:
        self._paused = True
        if self._timer is not None:
            self._timer.pause()

    def resume_animation(self) -> None:
        self._paused = False
        if self._timer is not None:
            self._timer.resume()
        if self._animation is not None:
            self._sync_timer(self._animation)

    def freeze_animation(self) -> None:
        """`animate_ascii` is off: stop the timer and hold frame 0."""
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._art.is_mounted:
            self._art.show_static()


def peer_line(peer: dict[str, Any], selected: bool = False) -> Text:
    """One directory row: cursor, presence dot, handle, activity, state, tag."""
    state = presence_state_of(peer)
    line = Text()
    line.append("> " if selected else "  ", style=PRIMARY)
    line.append(presence_glyph(state), style=presence_color(state))
    line.append(f" @{sanitize_text(peer['username'])}", style=TEXT)
    line.append_text(badges_text(peer, limit=COMPACT_BADGES))
    activity = activity_label(peer)
    if activity:
        line.append("  ")
        line.append(activity, style=PRIMARY)
    status_text = short_status(peer["status"])
    if status_text:
        line.append("  ")
        line.append(status_text, style=MUTED)
    line.append("  ")
    line.append(peer["tag"], style=TEXT if peer["tag"] == "[=]" else MUTED)
    return line


# ---------------------------------------------------------------------- chat
#
# [ CHAT ] is an IRC room, so its lines read the way a 1993 client drew them:
# `[HH:MM] [owner] @orparton: message`, an emote as `* @orparton waves`, and a
# local `[SYSTEM]` line for joins, clears and refusals.

CHAT_HELP = (
    ("/me <text>", "emote an action"),
    ("/clear", "empty this pane"),
    ("/users", "list who is active"),
    ("/del <id>", "remove a line ([mod] or [owner])"),
    ("/help", "this list"),
)
CHAT_MAX_LINES = 300


def chat_stamp(value: Any) -> str:
    """`HH:MM` from a stored timestamp, however it was written."""
    raw = sanitize_text(str(value or "")).strip()
    for part in raw.replace("T", " ").split():
        if len(part) == 5 and part[2] == ":" and part[:2].isdigit():
            return part
    return "--:--"


def chat_line_text(message: dict[str, Any]) -> Text:
    """One chat row: `[HH:MM] [role] @handle: text`, or an italic emote."""
    line = Text()
    line.append(f"[{chat_stamp(message.get('created_at'))}] ", style=MUTED)
    role = str(message.get("role") or "user").strip().lower()
    handle = sanitize_text(str(message.get("username") or "unknown"))
    body = sanitize_text(str(message.get("body") or ""))
    if role in ("owner", "mod"):
        line.append_text(badge_text(role))
        line.append(" ")
    if int(message.get("is_action") or 0) == 1:
        line.append(f"* @{handle} ", style=f"italic {ACCENT}")
        line.append(body, style=f"italic {ACCENT}")
        return line
    line.append(f"@{handle}", style=f"bold {TEXT}")
    line.append(": ", style=MUTED)
    line.append(body, style=TEXT)
    return line


def chat_notice_text(text: str) -> Text:
    """A local `[SYSTEM]` line: a clear, a refused command, a join."""
    line = Text()
    line.append("[SYSTEM] ", style=f"bold {PRIMARY}")
    line.append(sanitize_text(text), style=MUTED)
    return line


def chat_online_text(user: dict[str, Any]) -> Text:
    """One row of the `●` list down the side of the room."""
    line = Text()
    line.append("\u25cf ", style=ACCENT)
    line.append(f"@{sanitize_text(str(user.get('username') or ''))}", style=TEXT)
    role = str(user.get("role") or "user").strip().lower()
    if role in ("owner", "mod"):
        line.append_text(badges_text({"badges": [role]}, limit=1))
    return line


class PeerRow(Static):
    """One clickable row of the [ USERS ] directory."""

    def __init__(self, peer: dict[str, Any], selected: bool = False) -> None:
        super().__init__(peer_line(peer, selected), classes="peer")
        self.peer = peer
        self.selected = selected
        self.set_class(selected, "selected")

    def set_selected(self, selected: bool) -> None:
        if selected == self.selected:
            return
        self.selected = selected
        self.set_class(selected, "selected")
        self.update(peer_line(self.peer, selected))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        panel = self.parent
        if isinstance(panel, PeersPanel):
            panel.activate(self.peer)


class PeersPanel(VerticalScroll):
    """Directory of registered users and friendship state.

    It takes focus with `u`: j/k (or the arrows) walk the rows, enter loads
    that operator into [ PROFILE ], and `f` sends or accepts a request with
    them. Clicking a row does what enter does.
    """

    BINDINGS = [
        Binding("j", "cursor_down", "down", show=False),
        Binding("down", "cursor_down", "down", show=False),
        Binding("k", "cursor_up", "up", show=False),
        Binding("up", "cursor_up", "up", show=False),
        Binding("enter", "open_peer", "open", show=False),
    ]

    class Activated(Message):
        """The operator asked for one directory row's profile."""

        def __init__(self, peer: dict[str, Any]) -> None:
            super().__init__()
            self.peer = peer

    def __init__(self, widget_id: str = "peers") -> None:
        super().__init__(id=widget_id)
        self._peers: list[dict[str, Any]] = []
        self._rows: list[PeerRow] = []
        self._index = 0

    def on_mount(self) -> None:
        self._paint_title()

    def _paint_title(self) -> None:
        title = Text("[ USERS ]")
        title.append("  \u25cf online  \u25d0 idle  \u25cb offline", style=MUTED)
        self.border_title = title

    def current_peer(self) -> dict[str, Any] | None:
        if 0 <= self._index < len(self._peers):
            return self._peers[self._index]
        return None

    async def load(self, peers: list[dict[str, Any]]) -> None:
        self._peers = list(peers)
        await self.remove_children()
        self._rows = []
        if not peers:
            self._index = 0
            await self.mount(
                Static(Text("no other users registered", style=MUTED), classes="peer")
            )
            return

        self._index = max(0, min(self._index, len(self._peers) - 1))
        self._rows = [
            PeerRow(peer, index == self._index)
            for index, peer in enumerate(self._peers)
        ]
        await self.mount_all(self._rows)

    def refresh_theme(self) -> None:
        """Repaint the title and every row in the palette that is live now."""
        self._paint_title()
        for row in self._rows:
            row.update(peer_line(row.peer, row.selected))
        self.refresh(repaint=True)

    def select(self, index: int) -> None:
        """Move the row cursor without leaving the panel."""
        if not self._peers:
            return
        index = max(0, min(len(self._peers) - 1, int(index)))
        self._index = index
        for row_index, row in enumerate(self._rows):
            row.set_selected(row_index == index)
        if self._rows:
            self._rows[index].scroll_visible(animate=False)

    def step(self, delta: int) -> None:
        self.select(self._index + delta)

    def activate(self, peer: dict[str, Any]) -> None:
        """Select one row, take focus, and hand it to the screen."""
        for index, candidate in enumerate(self._peers):
            if int(candidate.get("id") or 0) == int(peer.get("id") or 0):
                self.select(index)
                break
        self.focus()
        self.post_message(self.Activated(peer))

    def action_cursor_down(self) -> None:
        self.step(1)

    def action_cursor_up(self) -> None:
        self.step(-1)

    def action_open_peer(self) -> None:
        peer = self.current_peer()
        if peer is not None:
            self.activate(peer)


class PostCard(Vertical):
    """One code post: author line, caption, highlighted snippet."""

    def __init__(self, post: dict[str, Any], selected: bool = False) -> None:
        super().__init__()
        self.post = post
        self.selected = selected
        self.add_class("post")
        self.set_class(selected, "selected")
        self.animation = (
            parse_animation(post["code_snippet"])
            if post["language"] in ASCII_LANGUAGES
            else None
        )
        self.plain = post["language"] == RANDOM_LANGUAGE
        self._art_view: AnimatedArtView | None = None
        # lines the card leaves out of a long post, for the hint and for tests
        self.hidden_lines = 0

    def compose(self) -> ComposeResult:
        yield Static(self._header(), classes="post-head")
        yield Static(
            Text("  " + sanitize_text(self.post["caption"]), style=TEXT),
            classes="post-caption",
        )
        if self.animation is not None:
            # a real animation previews itself: every frame is on screen
            yield AnimatedArtView(
                self.animation,
                rows=14,
                classes="post-art",
                accent=self._accent(),
            )
        else:
            preview, self.hidden_lines = preview_post_code(
                self.post["code_snippet"]
            )
            if self.plain:
                # random: no lexer, no line numbers, no language tag
                yield Static(
                    Text(sanitize_text(preview), style=TEXT),
                    classes="post-code",
                )
            else:
                yield Static(self._code(preview), classes="post-code")
            if self.hidden_lines:
                yield Static(preview_hint(self.hidden_lines), classes="post-more")

    def on_mount(self) -> None:
        if self.animation is None:
            return
        view = self.query_one(".post-art", AnimatedArtView)
        view.border_title = Text(f"[ {self.animation.label.upper()} ]")
        self._art_view = view

    def tick_art(self) -> None:
        """Only the selected post animates; everything else stays still."""
        if not self.selected or self._art_view is None:
            return
        if not ANIMATION_ENABLED:
            self._art_view.show_static()
            return
        if self.animation is None or not self.animation.animated:
            return
        if not self.visible_in_feed():
            return
        self._art_view.advance()

    def visible_in_feed(self) -> bool:
        feed = self.parent
        if not isinstance(feed, FeedPanel):
            return False
        viewport = feed.content_region
        return self.region.y < viewport.bottom and self.region.bottom > viewport.y

    def _accent(self) -> str:
        """A server-supplied colour is only used when it is a real hex colour."""
        accent = str(self.post.get("accent_color") or "")
        return accent if HEX_RE.match(accent) else MUTED

    def _header(self) -> Text:
        header = Text()
        header.append("> " if self.selected else "  ", style=PRIMARY)
        header.append(
            f"@{sanitize_text(self.post['username'])}",
            style=f"bold {self._accent()}",
        )
        header.append_text(
            badges_text(
                {"badges": self.post.get("author_badges") or []},
                limit=COMPACT_BADGES,
            )
        )
        if pinned(self.post):
            header.append("  [pinned]", style=f"bold {PRIMARY}")
        if int(self.post.get("bookmarked") or 0):
            header.append("  [saved]", style=f"bold {ACCENT}")
        header.append(f"  [{post_tag(self.post)}]", style=TEXT)
        header.append(f"  {yank_badge(self.post)}", style=MUTED)
        header.append(f"  {reply_badge(self.post)}", style=MUTED)
        header.append(f"  {sanitize_text(self.post['created_at'])[:16]}", style=MUTED)
        return header

    def refresh_theme(self) -> None:
        """Re-render the baked header and caption with the live colours."""
        try:
            self.query_one(".post-head", Static).update(self._header())
            self.query_one(".post-caption", Static).update(
                Text("  " + sanitize_text(self.post["caption"]), style=TEXT)
            )
        except NoMatches:
            pass

    def _code(self, code: str | None = None) -> Syntax:
        source = self.post["code_snippet"] if code is None else code
        return code_syntax(source, self.post["language"])

    def set_yanks(self, count: int) -> None:
        """Repaint just the header after a yank, without rebuilding the card."""
        self.post["yanks"] = max(0, int(count))
        try:
            self.query_one(".post-head", Static).update(self._header())
        except NoMatches:
            pass

    def set_selected(self, selected: bool) -> None:
        if selected == self.selected:
            return
        self.selected = selected
        self.set_class(selected, "selected")
        self.query_one(".post-head", Static).update(self._header())
        if not selected and self._art_view is not None:
            # back to the preview frame: no timer, no wasted renders
            self._art_view.show_static()


class FeedPanel(VerticalScroll):
    """Scrollable code feed with a single active post cursor."""

    class SelectionChanged(Message):
        def __init__(self, post: dict[str, Any]) -> None:
            super().__init__()
            self.post = post

    def __init__(self) -> None:
        super().__init__(id="feed")
        self._posts: list[dict[str, Any]] = []
        self._index = 0
        self._art_timer: Any = None
        self._art_paused = False
        self.filter = "all"

    def on_mount(self) -> None:
        self.border_title = Text("[ FEED ]")
        self._sync_art_timer()

    def set_filter(self, name: str) -> None:
        """Name the active filter in the border; the screen does the filtering."""
        name = name if name in FILTERS else "all"
        self.filter = name
        title = Text("[ FEED ]")
        title.append(f"  // {name}", style=MUTED)
        self.border_title = title

    def refresh_theme(self) -> None:
        """Repaint the border title and every card after a palette switch."""
        self.set_filter(self.filter)
        for card in self.query(PostCard):
            card.refresh_theme()
        self.refresh(repaint=True)

    # ------------------------------------------------------------- animation

    def _selected_card(self) -> PostCard | None:
        cards = list(self.query(PostCard))
        if 0 <= self._index < len(cards):
            return cards[self._index]
        return None

    def _should_run(self) -> bool:
        """Tick only the selected card, and only while it is on screen.

        Unselected [ascii] posts keep the static frame they were mounted
        with, so a feed of twenty animations still costs one render per tick.
        """
        if not ANIMATION_ENABLED:
            return False
        if self._art_paused or not (self.display and self.visible):
            return False
        card = self._selected_card()
        if card is None or card.animation is None or not card.animation.animated:
            return False
        return card.visible_in_feed()

    def _sync_art_timer(self) -> None:
        running = self._should_run()
        if running and self._art_timer is None:
            self._art_timer = self.set_interval(1 / ANIMATION_FPS, self._tick_art)
        elif not running and self._art_timer is not None:
            self._art_timer.stop()
            self._art_timer = None

    def _tick_art(self) -> None:
        if self._art_paused:
            return
        if not self._should_run():
            # the selected card is off screen: stop paying for the timer
            # (deferred, never cancel the timer from inside its own callback)
            self.call_later(self._sync_art_timer)
            return
        card = self._selected_card()
        if card is not None:
            card.tick_art()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._sync_art_timer()
        # card regions settle a frame after the scroll, so re-check once they do
        self.call_after_refresh(self._sync_art_timer)

    def on_resize(self) -> None:
        self._sync_art_timer()
        self.call_after_refresh(self._sync_art_timer)

    def pause_animation(self) -> None:
        self._art_paused = True
        self._sync_art_timer()

    def resume_animation(self) -> None:
        self._art_paused = False
        self._sync_art_timer()

    def freeze_animation(self) -> None:
        """`animate_ascii` is off: no timer, every card on its preview frame."""
        if self._art_timer is not None:
            self._art_timer.stop()
            self._art_timer = None
        for card in self.query(PostCard):
            if card._art_view is not None:
                card._art_view.show_static()

    async def load(
        self, posts: list[dict[str, Any]], select_id: int | None = None
    ) -> None:
        await self.remove_children()
        self._posts = posts
        self._index = 0
        if not posts:
            self._sync_art_timer()
            hint = "no posts yet. press n and ship something."
            if self.filter != "all":
                hint = f"nothing in [{self.filter}]. press tab for another view."
            await self.mount(
                Static(Text(hint, style=MUTED), classes="feed-empty")
            )
            return

        await self.mount_all([PostCard(post) for post in posts])
        self._sync_art_timer()
        if select_id is not None:
            for index, post in enumerate(posts):
                if post["id"] == select_id:
                    self._index = index
                    break
        self._select(self._index, notify=False)
        # regions are only trustworthy once the new cards have been laid out
        self.call_after_refresh(self._sync_art_timer)

    def current_post(self) -> dict[str, Any] | None:
        if not self._posts:
            return None
        return self._posts[self._index]

    def update_yanks(self, post_id: int, count: int) -> None:
        """Show a fresh yank count on one post, wherever it sits in the feed."""
        count = max(0, int(count))
        for index, post in enumerate(self._posts):
            if int(post["id"]) != int(post_id):
                continue
            post["yanks"] = count
            cards = list(self.query(PostCard))
            if 0 <= index < len(cards):
                cards[index].set_yanks(count)
            return

    def step(self, delta: int) -> None:
        if not self._posts:
            return
        target = max(0, min(len(self._posts) - 1, self._index + delta))
        if target != self._index:
            self._index = target
            self._select(target)

    def _select(self, index: int, notify: bool = True) -> None:
        cards = list(self.query(PostCard))
        for card_index, card in enumerate(cards):
            card.set_selected(card_index == index)
        if cards and 0 <= index < len(cards):
            cards[index].scroll_visible(animate=False)
        self.call_after_refresh(self._sync_art_timer)
        if notify:
            self.post_message(self.SelectionChanged(self._posts[index]))


class GitHubLoginModal(ModalScreen[str | None]):
    """GitHub's OAuth device flow: show a code, poll, hand back the token.

    Nothing secret is involved. The operator types the short code on github,
    github approves the device, and the resulting access token is what the
    screen passes to ``db.github_login`` -- verified server-side, never trusted
    because it came from this side.
    """

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("o", "open_browser", "open", show=False),
    ]

    def __init__(self, client_id: str | None = None) -> None:
        super().__init__()
        self.client_id = client_id
        self._uri = GITHUB_VERIFY_URL

    def compose(self) -> ComposeResult:
        with Vertical(id="github-login", classes="modal"):
            yield Static(
                Text("requesting a device code from github...", style=MUTED),
                id="github-code",
            )
            yield Static(Text("esc: cancel", style=MUTED), classes="modal-hint")

    def on_mount(self) -> None:
        box = self.query_one("#github-login", Vertical)
        box.border_title = Text("[ LOGIN WITH GITHUB ]")
        box.styles.border_title_color = ACCENT
        self.run_worker(self._run(), group="github", exclusive=True)

    def _waiting(self, user_code: str, uri: str) -> Text:
        body = Text()
        body.append("1. open  ", style=MUTED)
        body.append(uri, style=f"bold {TEXT}")
        body.append("\n2. enter code  ", style=MUTED)
        body.append(user_code, style=f"bold {PRIMARY}")
        body.append("\n\nwaiting for github to approve this device", style=MUTED)
        return body

    async def _run(self) -> None:
        try:
            start = await github_device_start(self.client_id)
        except EnaidError as exc:
            self._fail(str(exc))
            return

        self._uri = str(start["verification_uri"])
        self.query_one("#github-code", Static).update(
            self._waiting(str(start["user_code"]), self._uri)
        )
        self.action_open_browser()

        try:
            token = await github_device_wait(
                str(start["device_code"]),
                client_id=self.client_id,
                interval=int(start["interval"]),
                expires_in=int(start["expires_in"]),
            )
        except EnaidError as exc:
            self._fail(str(exc))
            return

        if self.is_mounted:
            self.dismiss(token)

    def _fail(self, message: str) -> None:
        if not self.is_mounted:
            return
        self.query_one(".modal-hint", Static).update(
            Text(f"[!] {message}   esc: cancel", style=TEXT)
        )

    def action_open_browser(self) -> None:
        """Best effort: a headless terminal has no browser to open."""
        try:
            webbrowser.open(self._uri)
        except Exception:
            pass

    def action_cancel(self) -> None:
        self.workers.cancel_group(self, "github")
        self.dismiss(None)


class DeleteAccountModal(ModalScreen[dict[str, Any] | None]):
    """Self-serve erasure needs the exact handle (or DELETE) typed out.

    Typing the handle is the acknowledgement; the current passcode (and the 2fa
    code when the second factor is on) is the proof the relay requires, because
    erasing an account is exactly what a stolen session token would be used
    for.
    """

    BINDINGS = [Binding("escape", "cancel", "cancel", show=False)]

    def __init__(self, username: str, totp_enabled: bool = False) -> None:
        super().__init__()
        self.username = sanitize_text(username)
        self.totp_enabled = bool(totp_enabled)

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-account", classes="modal"):
            yield Static(
                Text("this cannot be undone", style=f"bold {DANGER}"),
                classes="field-label",
            )
            yield Static(
                Text(
                    f"deletes @{self.username} and every post, reply, message "
                    "and friendship.",
                    style=MUTED,
                ),
                id="delete-account-body",
            )
            yield Input(
                placeholder=f"type {self.username} or DELETE",
                max_length=16,
                id="delete-confirm",
                classes="compact-input",
            )
            yield Static(
                Text("current passcode  //  proves this is you"),
                classes="field-label",
            )
            yield Input(
                placeholder="current passcode",
                password=True,
                max_length=128,
                id="delete-passcode",
                classes="compact-input",
            )
            if self.totp_enabled:
                yield Static(Text("2fa code"), classes="field-label")
                yield Input(
                    placeholder="6-digit code, or a backup code",
                    max_length=12,
                    id="delete-totp",
                    classes="compact-input",
                )
            yield Static(
                Text("enter: delete   esc: keep", style=MUTED),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#delete-account", Vertical)
        box.border_title = Text("[ DELETE ACCOUNT ]")
        box.styles.border_title_color = DANGER
        self.query_one("#delete-confirm", Input).focus()

    @on(Input.Submitted, "#delete-confirm")
    def confirm_typed(self, event: Input.Submitted) -> None:
        typed = sanitize_text(event.value).strip().lstrip("@")
        if not (typed == "DELETE" or typed.casefold() == self.username.casefold()):
            self.query_one(".modal-hint", Static).update(
                Text("[!] type your exact username or DELETE", style=TEXT)
            )
            return
        passcode = self.query_one("#delete-passcode", Input).value
        if not passcode:
            self.query_one(".modal-hint", Static).update(
                Text("[!] enter your current passcode", style=TEXT)
            )
            return
        code = ""
        if self.totp_enabled:
            code = self.query_one("#delete-totp", Input).value.strip()
            if not code:
                self.query_one(".modal-hint", Static).update(
                    Text("[!] enter your 2fa code", style=TEXT)
                )
                return
        self.dismiss({"passcode": passcode, "totp_code": code or None})

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmDeleteModal(ModalScreen[bool]):
    """Two-key confirmation before a post leaves the shared feed."""

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("n", "cancel", "cancel", show=False),
        Binding("y", "confirm", "confirm", show=False),
        Binding("enter", "confirm", "confirm", show=False),
    ]

    def __init__(self, post: dict[str, Any]) -> None:
        super().__init__()
        self.post = post

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-delete", classes="modal"):
            yield Static(Text("delete this post?", style=MUTED), classes="field-label")
            body = Text()
            body.append(f"@{sanitize_text(self.post['username'])}", style=f"bold {TEXT}")
            body.append(f"  {sanitize_text(self.post['created_at'])[:16]}\n", style=MUTED)
            body.append("  " + sanitize_text(self.post["caption"]), style=TEXT)
            yield Static(body, id="confirm-body")
            yield Static(
                Text("y / enter: delete    n / esc: keep", style=MUTED),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#confirm-delete", Vertical)
        box.border_title = Text("[ DELETE POST ]")
        box.styles.border_title_color = ACCENT

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class BadgesModal(ModalScreen[None]):
    """The `[ BADGES ]` card: every badge, its color, and live progress."""

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("b", "close", "close", show=False),
        Binding("q", "close", "close", show=False),
    ]

    def __init__(self, user: dict[str, Any], friend_count: int = 0) -> None:
        super().__init__()
        self.user = user
        self.friend_count = max(0, int(friend_count or 0))

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="badges-modal", classes="modal"):
            yield Static(badges_body(self.user, self.friend_count), id="badges-body")
            yield Static(Text("b / esc: close", style=MUTED), classes="modal-hint")

    def on_mount(self) -> None:
        box = self.query_one("#badges-modal", VerticalScroll)
        box.border_title = Text("[ BADGES ]")
        box.styles.border_title_color = ACCENT

    def action_close(self) -> None:
        self.dismiss(None)


DM_POLL_SECONDS = 5


def reply_body(reply: dict[str, Any], selected: bool = False) -> Text:
    """One comment row: cursor, author, timestamp, then the body."""
    line = Text()
    line.append("> " if selected else "  ", style=PRIMARY)
    line.append(
        f"@{sanitize_text(reply.get('username') or 'unknown')}",
        style=f"bold {TEXT}",
    )
    line.append(
        f"  {sanitize_text(str(reply.get('created_at') or ''))[:16]}", style=MUTED
    )
    line.append("\n  ")
    line.append(sanitize_text(str(reply.get("body") or "")), style=TEXT)
    return line


class ReplyRow(Static):
    """One clickable comment inside [ REPLIES ]."""

    def __init__(self, reply: dict[str, Any], selected: bool = False) -> None:
        super().__init__(reply_body(reply, selected), classes="reply-row")
        self.reply = reply
        self.selected = selected
        self.set_class(selected, "selected")

    def set_selected(self, selected: bool) -> None:
        if selected == self.selected:
            return
        self.selected = selected
        self.set_class(selected, "selected")
        self.update(reply_body(self.reply, selected))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        panel = self.parent
        if isinstance(panel, ReplyList):
            panel.activate(self.reply)


class ReplyList(VerticalScroll):
    """Scrollable comments with a single cursor; `d` deletes the selection."""

    BINDINGS = [
        Binding("j", "cursor_down", "down", show=False),
        Binding("down", "cursor_down", "down", show=False),
        Binding("k", "cursor_up", "up", show=False),
        Binding("up", "cursor_up", "up", show=False),
        Binding("d", "delete_reply", "delete", show=False),
    ]

    class DeleteRequested(Message):
        def __init__(self, reply: dict[str, Any]) -> None:
            super().__init__()
            self.reply = reply

    def __init__(self) -> None:
        super().__init__(id="replies-list")
        self._replies: list[dict[str, Any]] = []
        self._rows: list[ReplyRow] = []
        self._index = 0

    async def set_replies(self, replies: list[dict[str, Any]]) -> None:
        self._replies = list(replies)
        await self.remove_children()
        self._rows = []
        if not self._replies:
            self._index = 0
            await self.mount(
                Static(
                    Text("no replies yet. be the first.", style=MUTED),
                    classes="reply-row",
                )
            )
            return
        self._index = max(0, min(self._index, len(self._replies) - 1))
        self._rows = [
            ReplyRow(reply, index == self._index)
            for index, reply in enumerate(self._replies)
        ]
        await self.mount_all(self._rows)

    def current_reply(self) -> dict[str, Any] | None:
        if 0 <= self._index < len(self._replies):
            return self._replies[self._index]
        return None

    def select(self, index: int) -> None:
        if not self._replies:
            return
        index = max(0, min(len(self._replies) - 1, int(index)))
        self._index = index
        for row_index, row in enumerate(self._rows):
            row.set_selected(row_index == index)
        if self._rows:
            self._rows[index].scroll_visible(animate=False)

    def activate(self, reply: dict[str, Any]) -> None:
        for index, candidate in enumerate(self._replies):
            if int(candidate.get("id") or 0) == int(reply.get("id") or 0):
                self.select(index)
                break
        self.focus()

    def action_cursor_down(self) -> None:
        self.select(self._index + 1)

    def action_cursor_up(self) -> None:
        self.select(self._index - 1)

    def action_delete_reply(self) -> None:
        reply = self.current_reply()
        if reply is not None:
            self.post_message(self.DeleteRequested(reply))


class RepliesModal(ModalScreen[bool]):
    """`[ REPLIES ]`: read a post's comments, post one, delete your own."""

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, post: dict[str, Any], me: dict[str, Any]) -> None:
        super().__init__()
        self.post = dict(post)
        self.me = dict(me)
        self.changed = False

    @property
    def _me_id(self) -> int:
        return int(self.me.get("id") or 0)

    def compose(self) -> ComposeResult:
        with Vertical(id="replies-modal", classes="modal"):
            yield Static(self._heading(), id="replies-head")
            yield ReplyList()
            yield Input(
                placeholder=f"reply to @{sanitize_text(self.post.get('username') or '')}"
                f"  (max {MAX_REPLY})",
                max_length=MAX_REPLY,
                id="reply-body",
                classes="compact-input",
            )
            yield Static(
                Text(
                    "enter: reply   tab: browse   d: delete selected   esc: close",
                    style=MUTED,
                ),
                classes="modal-hint",
            )

    def _heading(self) -> Text:
        head = Text()
        head.append(
            f"@{sanitize_text(self.post.get('username') or '')}",
            style=f"bold {TEXT}",
        )
        head.append(
            f"  {sanitize_text(str(self.post.get('created_at') or ''))[:16]}",
            style=MUTED,
        )
        head.append("\n  ")
        head.append(sanitize_text(str(self.post.get("caption") or "")), style=TEXT)
        return head

    def on_mount(self) -> None:
        box = self.query_one("#replies-modal", Vertical)
        box.border_title = Text("[ REPLIES ]")
        box.styles.border_title_color = ACCENT
        self.run_worker(self._load(), group="replies")

    async def _load(self) -> None:
        try:
            replies = await self.app.db.list_replies(self.post["id"])
        except EnaidError as exc:
            self._note(str(exc))
            return
        if not self.is_mounted:
            return
        await self.query_one(ReplyList).set_replies(replies)
        self.query_one("#reply-body", Input).focus()

    def _note(self, message: str, ok: bool = False) -> None:
        marker = "[+]" if ok else "[!]"
        try:
            self.query_one(".modal-hint", Static).update(
                Text(f"{marker} {sanitize_text(message)}", style=TEXT)
            )
        except NoMatches:
            pass

    @on(Input.Submitted, "#reply-body")
    async def submit_reply(self, event: Input.Submitted) -> None:
        event.stop()
        body = event.value
        try:
            await self.app.db.create_reply(self._me_id, self.post["id"], body)
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#reply-body", Input).value = ""
        await self._load()
        self._note("reply posted", ok=True)

    @on(ReplyList.DeleteRequested)
    async def delete_reply(self, event: ReplyList.DeleteRequested) -> None:
        event.stop()
        try:
            await self.app.db.delete_reply(self._me_id, int(event.reply["id"]))
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        await self._load()
        self._note("reply deleted", ok=True)

    def action_close(self) -> None:
        self.dismiss(self.changed)


# --------------------------------------------------------------------- inbox


def conversation_line(
    conversation: dict[str, Any], selected: bool = False
) -> Text:
    """One conversation row: cursor, handle, unread count."""
    line = Text()
    line.append("> " if selected else "  ", style=PRIMARY)
    line.append(
        f"@{sanitize_text(conversation.get('username') or 'unknown')}",
        style=f"bold {TEXT}",
    )
    try:
        unread = max(0, int(conversation.get("unread") or 0))
    except (TypeError, ValueError):
        unread = 0
    if unread:
        line.append(f"  ({unread})", style=f"bold {PRIMARY}")
    return line


class ConversationRow(Static):
    """One clickable conversation in the inbox's left pane."""

    class Chosen(Message):
        def __init__(self, conversation: dict[str, Any]) -> None:
            super().__init__()
            self.conversation = conversation

    def __init__(
        self, conversation: dict[str, Any], selected: bool = False
    ) -> None:
        super().__init__(
            conversation_line(conversation, selected), classes="conversation"
        )
        self.conversation = conversation
        self.set_class(selected, "selected")

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.post_message(self.Chosen(self.conversation))


class InboxModal(ModalScreen[bool]):
    """`[ INBOX // DMs ]`: two panes, a reply box, and a five-second refresh."""

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, me: dict[str, Any]) -> None:
        super().__init__()
        self.me = dict(me)
        self.changed = False
        self._peer_id = 0
        self._conversations: list[dict[str, Any]] = []
        self._timer: Any = None
        self._busy = False

    @property
    def _me_id(self) -> int:
        return int(self.me.get("id") or 0)

    def compose(self) -> ComposeResult:
        with Vertical(id="inbox-modal", classes="modal"):
            with Horizontal(id="inbox-body"):
                with Vertical(id="inbox-left"):
                    yield Static(
                        Text("conversations", style=MUTED), classes="field-label"
                    )
                    yield VerticalScroll(id="inbox-list")
                with Vertical(id="inbox-right"):
                    yield Input(
                        placeholder="@handle  //  start a new dm",
                        max_length=17,
                        id="dm-to",
                        classes="compact-input",
                    )
                    yield VerticalScroll(id="dm-thread")
                    yield Input(
                        placeholder=f"message (max {MAX_DM} chars)",
                        max_length=MAX_DM,
                        id="dm-body",
                        classes="compact-input",
                    )
            yield Static(
                Text(
                    "enter: send   click a conversation   esc: close",
                    style=MUTED,
                ),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#inbox-modal", Vertical)
        box.border_title = Text("[ INBOX // DMs ]")
        box.styles.border_title_color = ACCENT
        self.query_one("#dm-to", Input).focus()
        self.run_worker(self._load(), group="inbox")
        self._timer = self.set_interval(DM_POLL_SECONDS, self._poll)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _current(self) -> dict[str, Any] | None:
        for conversation in self._conversations:
            if int(conversation.get("peer_id") or 0) == self._peer_id:
                return conversation
        return None

    async def _load(self, mark: bool = True) -> None:
        """Refresh the snapshot, mark the inbox read, and repaint both panes."""
        db = self.app.db
        try:
            await db.refresh()
            conversations = await db.dm_conversations(self._me_id)
            unread = await db.unread_dm_count(self._me_id)
        except EnaidError as exc:
            self._note(str(exc))
            return

        if mark and unread:
            try:
                await db.mark_dms_read(self._me_id)
            except EnaidError:
                pass
            else:
                self.changed = True
                for conversation in conversations:
                    conversation["unread"] = 0

        self._conversations = conversations
        if not self._peer_id and conversations:
            self._peer_id = int(conversations[0].get("peer_id") or 0)
        if not self.is_mounted:
            return
        await self._paint_inbox()

    async def _paint_inbox(self) -> None:
        listing = self.query_one("#inbox-list", VerticalScroll)
        await listing.remove_children()
        if not self._conversations:
            await listing.mount(
                Static(Text("no conversations yet", style=MUTED), classes="peer")
            )
        else:
            await listing.mount_all(
                [
                    ConversationRow(
                        conversation,
                        int(conversation.get("peer_id") or 0) == self._peer_id,
                    )
                    for conversation in self._conversations
                ]
            )

        thread = self.query_one("#dm-thread", VerticalScroll)
        await thread.remove_children()
        await thread.mount(
            Static(self._thread_text(), id="dm-thread-body", classes="dm-thread")
        )
        thread.call_after_refresh(thread.scroll_end, animate=False)

    def _thread_text(self) -> Text:
        conversation = self._current()
        if conversation is None:
            return Text(
                "select a conversation, or type a @handle and send the first message.",
                style=MUTED,
            )
        username = sanitize_text(str(conversation.get("username") or "unknown"))
        messages = conversation.get("messages") or []
        out = Text()
        out.append(f"@{username}", style=f"bold {TEXT}")
        out.append(f"  //  {len(messages)} messages", style=MUTED)
        for message in messages:
            outgoing = int(message.get("sender_id") or 0) == self._me_id
            out.append("\n\n")
            out.append("me" if outgoing else f"@{username}", style=PRIMARY if outgoing else TEXT)
            out.append(
                f"  {sanitize_text(str(message.get('created_at') or ''))[:16]}",
                style=MUTED,
            )
            out.append("\n  ")
            out.append(sanitize_text(str(message.get("body") or "")), style=TEXT)
        return out

    def _note(self, message: str, ok: bool = False) -> None:
        marker = "[+]" if ok else "[!]"
        try:
            self.query_one(".modal-hint", Static).update(
                Text(f"{marker} {sanitize_text(message)}", style=TEXT)
            )
        except NoMatches:
            pass

    @on(ConversationRow.Chosen)
    async def conversation_chosen(self, event: ConversationRow.Chosen) -> None:
        event.stop()
        conversation = event.conversation
        self._peer_id = int(conversation.get("peer_id") or 0)
        self.query_one("#dm-to", Input).value = "@" + str(
            conversation.get("username") or ""
        )
        await self._paint_inbox()
        self.query_one("#dm-body", Input).focus()

    @on(Input.Submitted, "#dm-to")
    def to_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.query_one("#dm-body", Input).focus()

    @on(Input.Submitted, "#dm-body")
    async def send_message(self, event: Input.Submitted) -> None:
        event.stop()
        handle = (
            sanitize_text(self.query_one("#dm-to", Input).value)
            .strip()
            .lstrip("@")
            .lower()
        )
        if not handle:
            self._note("enter a @handle first")
            return
        try:
            users = await self.app.db.all_users()
        except EnaidError as exc:
            self._note(str(exc))
            return
        target = next(
            (
                user
                for user in users
                if str(user.get("username") or "").casefold() == handle
            ),
            None,
        )
        if target is None:
            self._note("no such operator")
            return
        try:
            await self.app.db.send_dm(self._me_id, int(target["id"]), event.value)
        except EnaidError as exc:
            self._note(str(exc))
            return

        self.changed = True
        self._peer_id = int(target["id"])
        self.query_one("#dm-body", Input).value = ""
        await self._load(mark=False)
        self._note(f"sent to @{handle}", ok=True)

    def _poll(self) -> None:
        """Five-second heartbeat, so an open inbox keeps up with new messages."""
        if self._busy or not self.is_mounted:
            return
        self._busy = True
        self.run_worker(self._poll_once(), group="inbox-poll")

    async def _poll_once(self) -> None:
        try:
            await self._load()
        finally:
            self._busy = False

    def action_close(self) -> None:
        self.dismiss(self.changed)


# --------------------------------------------------------------- moderation


class ModerationModal(ModalScreen[bool]):
    """`[ MODERATION ]`: ban, unban, badge grants and [mod] appointments."""

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, me: dict[str, Any]) -> None:
        super().__init__()
        self.me = dict(me)
        self.changed = False
        self._pending_ban = ""
        self._on_wall = False
        self._suspend_minutes = SUSPEND_PRESETS[0][0]

    @property
    def _me_id(self) -> int:
        return int(self.me.get("id") or 0)

    @property
    def _is_owner(self) -> bool:
        return is_owner(self.me)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="mod-modal", classes="modal"):
            yield Static(
                Text("ban & permanently lock", style=MUTED), classes="field-label"
            )
            with Horizontal(classes="mod-ban-row"):
                yield Input(
                    placeholder="@username",
                    max_length=17,
                    id="mod-ban",
                    classes="compact-input",
                )
                yield Input(
                    placeholder="reason (optional)",
                    max_length=80,
                    id="mod-ban-reason",
                    classes="compact-input",
                )
            yield ActionLabel(
                self._wall_label(),
                widget_id="mod-ban-wall",
                render_style=MUTED,
            )
            yield ActionLabel(
                "[ BAN & LOCK USER ]",
                widget_id="mod-ban-go",
                classes="github-button",
            )
            yield Static(
                Text("banned usernames", style=MUTED), classes="field-label"
            )
            yield Static(Text("loading...", style=MUTED), id="mod-banned")
            yield Input(
                placeholder="@username to unban",
                max_length=17,
                id="mod-unban",
                classes="compact-input",
            )
            yield ActionLabel(
                "[ UNBAN USERNAME ]",
                widget_id="mod-unban-go",
                classes="github-button",
            )
            yield Static(
                Text("pending unban appeals", style=MUTED), classes="field-label"
            )
            with Vertical(id="mod-appeals"):
                yield Static(Text("loading...", style=MUTED))
            yield Static(
                Text("timed suspension  //  mute, never erase", style=MUTED),
                classes="field-label",
            )
            with Horizontal(classes="mod-ban-row"):
                yield Input(
                    placeholder="@username",
                    max_length=17,
                    id="mod-suspend",
                    classes="compact-input",
                )
                yield Input(
                    placeholder="reason (optional)",
                    max_length=80,
                    id="mod-suspend-reason",
                    classes="compact-input",
                )
            with Horizontal(classes="suspend-presets"):
                for minutes, label in SUSPEND_PRESETS:
                    yield ActionLabel(
                        f"[ {label} ]",
                        widget_id=f"mod-suspend-{minutes}",
                        classes="suspend-preset",
                        render_style=MUTED,
                    )
            with Horizontal(classes="mod-badge-actions"):
                yield ActionLabel(
                    "[ SUSPEND ]",
                    widget_id="mod-suspend-go",
                    classes="github-button",
                )
                yield ActionLabel(
                    "[ UNSUSPEND ]",
                    widget_id="mod-unsuspend-go",
                    classes="github-button",
                )
            yield Static(
                Text("active suspensions", style=MUTED), classes="field-label"
            )
            yield Static(Text("loading...", style=MUTED), id="mod-suspended")
            if self._is_owner:
                yield Static(
                    Text("custom badge  //  grant or remove", style=MUTED),
                    classes="field-label",
                )
                yield Input(
                    placeholder="@username",
                    max_length=17,
                    id="mod-badge-user",
                    classes="compact-input",
                )
                yield Input(
                    placeholder="lowercase tag: vip, bug-hunter",
                    max_length=24,
                    id="mod-badge-tag",
                    classes="compact-input",
                )
                with Horizontal(classes="mod-badge-actions"):
                    yield ActionLabel(
                        "[ GRANT BADGE ]",
                        widget_id="mod-badge-grant",
                        classes="github-button",
                    )
                    yield ActionLabel(
                        "[ REMOVE BADGE ]",
                        widget_id="mod-badge-remove",
                        classes="github-button",
                    )
            if self._is_owner:
                yield Static(
                    Text("moderator  //  promote or demote", style=MUTED),
                    classes="field-label",
                )
                yield Input(
                    placeholder="@username",
                    max_length=17,
                    id="mod-promote",
                    classes="compact-input",
                )
                with Horizontal(classes="mod-badge-actions"):
                    yield ActionLabel(
                        "[ PROMOTE MOD ]",
                        widget_id="mod-promote-go",
                        classes="github-button",
                    )
                    yield ActionLabel(
                        "[ DEMOTE MOD ]",
                        widget_id="mod-demote-go",
                        classes="github-button",
                    )
            yield Static(Text(""), id="mod-hint", classes="modal-hint")

    def on_mount(self) -> None:
        box = self.query_one("#mod-modal", VerticalScroll)
        box.border_title = Text(
            "[ MODERATION // OWNER ]" if self._is_owner else "[ MODERATION // MOD ]"
        )
        box.styles.border_title_color = ACCENT
        self.query_one("#mod-ban", Input).focus()
        self._paint_presets()
        self._paint_wall()
        self.run_worker(self._reload_mod_lists(), group="mod")

    async def _reload_mod_lists(self) -> None:
        await self._reload_banned()
        await self._reload_appeals()
        await self._reload_suspended()

    def _wall_label(self) -> str:
        return "[{}] include on wall of shame".format("x" if self._on_wall else " ")

    def _paint_wall(self) -> None:
        """The opt-in toggle keeps its words; only the box and colour move."""
        try:
            button = self.query_one("#mod-ban-wall", ActionLabel)
        except NoMatches:
            return
        button.label = self._wall_label()
        button.render_style = ACCENT if self._on_wall else MUTED
        button.refresh()

    def _paint_presets(self) -> None:
        """Mark the selected duration: the label text itself never moves."""
        for minutes, _label in SUSPEND_PRESETS:
            try:
                button = self.query_one(f"#mod-suspend-{minutes}", ActionLabel)
            except NoMatches:
                continue
            button.render_style = ACCENT if minutes == self._suspend_minutes else MUTED
            button.refresh()

    def _handle(self, widget_id: str) -> str:
        return (
            sanitize_text(self.query_one(widget_id, Input).value)
            .strip()
            .lstrip("@")
            .lower()
        )

    def _note(self, message: str, ok: bool = False) -> None:
        marker = "[+]" if ok else "[!]"
        self.query_one("#mod-hint", Static).update(
            Text(f"{marker} {sanitize_text(message)}", style=TEXT)
        )

    async def _reload_banned(self) -> None:
        try:
            handles = await self.app.db.banned_usernames(self._me_id)
        except EnaidError as exc:
            self._note(str(exc))
            handles = []
        if not self.is_mounted:
            return
        body = Text()
        if handles:
            body.append(", ".join(f"@{handle}" for handle in handles), style=TEXT)
        else:
            body.append("none", style=MUTED)
        self.query_one("#mod-banned", Static).update(body)

    async def _reload_appeals(self) -> None:
        try:
            entries = await self.app.db.ban_appeals(self._me_id)
        except EnaidError as exc:
            self._note(str(exc))
            entries = []
        if not self.is_mounted:
            return
        try:
            box = self.query_one("#mod-appeals", Vertical)
        except NoMatches:
            return
        await box.remove_children()
        if not entries:
            await box.mount(Static(Text("none", style=MUTED)))
            return
        for entry in entries:
            await box.mount(self._appeal_row(entry))

    def _appeal_row(self, entry: dict[str, Any]) -> Horizontal:
        """One appealed handle, its message, and the two ways to settle it."""
        handle = str(entry.get("username") or "")
        body = Text()
        body.append(f"@{handle}", style=f"bold {ACCENT}")
        body.append(
            "  " + str(entry.get("message") or ""), style=TEXT
        )
        return Horizontal(
            Static(body, classes="mod-appeal-text"),
            ActionLabel(
                "[ unban ]",
                widget_id=f"appeal-unban-{handle}",
                classes="github-button mod-appeal-unban",
            ),
            ActionLabel(
                "[ dismiss ]",
                widget_id=f"appeal-dismiss-{handle}",
                classes="github-button mod-appeal-dismiss",
            ),
            classes="mod-appeal",
        )

    async def _reload_suspended(self) -> None:
        try:
            entries = await self.app.db.suspended_users(self._me_id)
        except EnaidError as exc:
            self._note(str(exc))
            entries = []
        if not self.is_mounted:
            return
        body = Text()
        if not entries:
            body.append("none", style=MUTED)
        else:
            for index, entry in enumerate(entries):
                if index:
                    body.append("\n")
                body.append(f"@{entry['username']}", style=f"bold {DANGER}")
                body.append(" until ", style=MUTED)
                body.append(_until_text(entry.get("suspended_until")), style=MUTED)
                body.append(" \u2014 ", style=MUTED)
                body.append(
                    str(entry.get("suspend_reason") or ""), style=TEXT
                )
        self.query_one("#mod-suspended", Static).update(body)

    @on(ActionLabel.Pressed, "#mod-ban-wall")
    def wall_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self._on_wall = not self._on_wall
        self._paint_wall()
        self._note(
            "this ban will appear on the wall of shame"
            if self._on_wall
            else "this ban will stay off the wall of shame"
        )

    @on(ActionLabel.Pressed, "#mod-ban-go")
    async def ban_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        handle = self._handle("#mod-ban")
        if not handle:
            self._note("enter a @username")
            return
        # the reason rides beside the handle, and is cleaned in the backend
        reason = self.query_one("#mod-ban-reason", Input).value
        if self._pending_ban != handle:
            # a permanent ban is destructive: the second press is the consent
            self._pending_ban = handle
            self._note(f"press again to permanently ban @{handle}")
            return
        self._pending_ban = ""
        try:
            user = await self.app.db.get_user(handle)
        except EnaidError as exc:
            self._note(str(exc))
            return
        if user is None:
            self._note("no such operator")
            return
        try:
            await self.app.db.ban_user(
                self._me_id,
                int(user["id"]),
                reason,
                on_wall_of_shame=self._on_wall,
            )
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-ban", Input).value = ""
        self.query_one("#mod-ban-reason", Input).value = ""
        suffix = " // on the wall of shame" if self._on_wall else ""
        self._note(f"banned @{handle} // handle locked{suffix}", ok=True)
        await self._reload_banned()
        await self._reload_appeals()

    @on(ActionLabel.Pressed, "#mod-unban-go")
    async def unban_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        handle = self._handle("#mod-unban")
        if not handle:
            self._note("enter a @username")
            return
        try:
            lifted = await self.app.db.unban_username(self._me_id, handle)
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-unban", Input).value = ""
        self._note(f"@{lifted} is no longer banned", ok=True)
        await self._reload_banned()

    @on(ActionLabel.Pressed, ".mod-appeal-unban")
    async def appeal_unban_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._resolve_appeal(event, approve=True)

    @on(ActionLabel.Pressed, ".mod-appeal-dismiss")
    async def appeal_dismiss_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._resolve_appeal(event, approve=False)

    async def _resolve_appeal(
        self, event: ActionLabel.Pressed, approve: bool
    ) -> None:
        widget_id = event.control.id or ""
        prefix = "appeal-unban-" if approve else "appeal-dismiss-"
        handle = widget_id[len(prefix) :] if widget_id.startswith(prefix) else ""
        if not handle:
            return
        try:
            await self.app.db.resolve_appeal(
                self._me_id, handle, approve=approve
            )
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self._note(
            f"@{handle} is no longer banned"
            if approve
            else f"appeal from @{handle} dismissed",
            ok=True,
        )
        self.query_one("#mod-unban", Input).value = ""
        await self._reload_banned()
        await self._reload_appeals()

    @on(ActionLabel.Pressed, ".suspend-preset")
    def preset_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        widget_id = event.control.id or ""
        try:
            minutes = int(widget_id.rsplit("-", 1)[-1])
        except ValueError:
            return
        if minutes not in SUSPEND_LABELS:
            return
        self._suspend_minutes = minutes
        self._paint_presets()
        self._note(f"suspension length: {SUSPEND_LABELS[minutes]}")

    @on(ActionLabel.Pressed, "#mod-suspend-go")
    async def suspend_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        handle = self._handle("#mod-suspend")
        if not handle:
            self._note("enter a @username")
            return
        reason = self.query_one("#mod-suspend-reason", Input).value
        try:
            entry = await self.app.db.suspend_user(
                self._me_id, handle, self._suspend_minutes, reason
            )
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-suspend", Input).value = ""
        self.query_one("#mod-suspend-reason", Input).value = ""
        self._note(
            f"@{entry['username']} suspended for "
            f"{SUSPEND_LABELS[self._suspend_minutes]}",
            ok=True,
        )
        await self._reload_suspended()

    @on(ActionLabel.Pressed, "#mod-unsuspend-go")
    async def unsuspend_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        handle = self._handle("#mod-suspend")
        if not handle:
            self._note("enter a @username")
            return
        try:
            lifted = await self.app.db.unsuspend_user(self._me_id, handle)
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-suspend", Input).value = ""
        self._note(f"@{lifted} is no longer suspended", ok=True)
        await self._reload_suspended()

    @on(ActionLabel.Pressed, "#mod-badge-grant")
    async def grant_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._change_badge(remove=False)

    @on(ActionLabel.Pressed, "#mod-badge-remove")
    async def remove_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._change_badge(remove=True)

    async def _change_badge(self, remove: bool) -> None:
        handle = self._handle("#mod-badge-user")
        tag = self._handle("#mod-badge-tag")
        if not handle or not tag:
            self._note("enter a @username and a lowercase badge tag")
            return
        try:
            user = await self.app.db.get_user(handle)
        except EnaidError as exc:
            self._note(str(exc))
            return
        if user is None:
            self._note("no such operator")
            return
        try:
            await self.app.db.grant_badge(
                self._me_id, int(user["id"]), tag, remove=remove
            )
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        action = "removed" if remove else "granted"
        self._note(f"[{tag}] {action} for @{handle}", ok=True)

    @on(ActionLabel.Pressed, "#mod-promote-go")
    async def promote_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._change_mod(True)

    @on(ActionLabel.Pressed, "#mod-demote-go")
    async def demote_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._change_mod(False)

    async def _change_mod(self, promote: bool) -> None:
        try:
            self.query_one("#mod-promote", Input)
        except NoMatches:
            return  # only the [owner] sees the appointment controls
        handle = self._handle("#mod-promote")
        if not handle:
            self._note("enter a @username")
            return
        try:
            user = await self.app.db.get_user(handle)
        except EnaidError as exc:
            self._note(str(exc))
            return
        if user is None:
            self._note("no such operator")
            return
        try:
            await self.app.db.set_mod(self._me_id, int(user["id"]), is_mod=promote)
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-promote", Input).value = ""
        self._note(
            f"@{handle} is now a [mod]"
            if promote
            else f"@{handle} is no longer a [mod]",
            ok=True,
        )

    def action_close(self) -> None:
        self.dismiss(self.changed)


class WallOfShameModal(ModalScreen[None]):
    """`w`: the public [ WALL OF SHAME ] -- locked handles and their reasons."""

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="shame-modal", classes="modal"):
            yield Static(Text("loading...", style=MUTED), id="shame-body")
            yield ActionLabel(
                "[ CLOSE ]", widget_id="shame-close", classes="github-button"
            )

    def on_mount(self) -> None:
        box = self.query_one("#shame-modal", VerticalScroll)
        box.border_title = Text("[ WALL OF SHAME ]")
        box.styles.border_title_color = CRIMSON
        box.styles.border = ("round", CRIMSON)
        self.run_worker(self._load(), group="shame")

    async def _load(self) -> None:
        try:
            entries = await self.app.db.banned_users()
        except EnaidError as exc:
            if self.is_mounted:
                self.query_one("#shame-body", Static).update(
                    Text(f"[!] {exc}", style=DANGER)
                )
            return
        if not self.is_mounted:
            return
        body = Text()
        if not entries:
            body.append("no banned users yet \u2014 keep it clean", style=MUTED)
        else:
            for index, entry in enumerate(entries):
                if index:
                    body.append("\n")
                body.append(f"@{entry['username']}", style=f"bold {CRIMSON}")
                body.append(" \u2014 ", style=MUTED)
                body.append(
                    str(entry.get("reason") or DEFAULT_BAN_REASON), style=TEXT
                )
        self.query_one("#shame-body", Static).update(body)

    @on(ActionLabel.Pressed, "#shame-close")
    def close_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class NewPostModal(ModalScreen[dict[str, Any] | None]):
    """Compose a new post: a program, ascii art, or plain text."""

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("ctrl+s", "publish", "publish", show=False),
    ]

    # What the editor is expected to hold, one line per type.
    TYPE_HINTS = {
        "program": "code  //  highlighted with the [language] tag",
        "ascii": "art  //  static, ---FRAME--- flipbook, or @3d:skull",
        "random": "text  //  plain monospace, no language tag",
    }

    def compose(self) -> ComposeResult:
        with Vertical(id="new-post", classes="modal"):
            yield Static(Text("caption"), classes="field-label")
            yield Input(
                placeholder="what does it do?",
                max_length=120,
                id="post-caption",
                classes="compact-input",
            )
            yield Static(Text("type"), classes="field-label")
            yield ChoiceRow(
                [("program", "program"), ("ascii", "ascii"), ("random", "random")],
                "program",
                widget_id="post-type",
            )
            yield Input(
                placeholder=FRAMES_PLACEHOLDER,
                max_length=200,
                id="post-frames-file",
                classes="compact-input",
            )
            yield Static(Text("language"), classes="field-label", id="post-language-label")
            yield Input(
                value="python",
                placeholder="python / rust / c / ...",
                max_length=20,
                id="post-language",
                classes="compact-input",
            )
            yield Static(Text(""), classes="field-label", id="post-hint")
            yield make_editor(widget_id="post-code")
            yield Static(
                Text("ctrl+s: publish   esc: cancel   enter in frames: load"),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        self.query_one("#new-post", Vertical).border_title = Text("[ NEW POST ]")
        self._sync_type(self.query_one("#post-type", ChoiceRow).value)
        self.query_one("#post-caption", Input).focus()

    def _sync_type(self, kind: str) -> None:
        """Only programs carry a language tag; hiding a field collapses its row."""
        program = kind == "program"
        self.query_one("#post-language-label", Static).display = program
        self.query_one("#post-language", Input).display = program
        self.query_one("#post-hint", Static).update(
            Text(self.TYPE_HINTS.get(kind, ""), style=MUTED)
        )

    @on(ChoiceRow.Changed)
    def type_changed(self, event: ChoiceRow.Changed) -> None:
        # the type picker is the only ChoiceRow left in this modal
        self._sync_type(event.value)

    def _error(self, message: str) -> None:
        self.query_one(".modal-hint", Static).update(Text(f"[!] {message}", style=TEXT))

    def _notice(self, message: str) -> None:
        self.query_one(".modal-hint", Static).update(Text(f"[+] {message}", style=TEXT))

    @on(Input.Submitted, "#post-frames-file")
    def load_frames_file(self, event: Input.Submitted) -> None:
        frames, problem = frames_from_file(event.value)
        if problem:
            self._error(problem)
            return
        self.query_one("#post-type", ChoiceRow).set_value("ascii")
        self.query_one("#post-code", TextArea).text = frames_source(frames)
        self._notice(f"loaded {len(frames)} frames {event.value.strip()}")

    def action_publish(self) -> None:
        caption = sanitize_text(self.query_one("#post-caption", Input).value).strip()
        body = sanitize_ansi(self.query_one("#post-code", TextArea).text).strip("\n")
        kind = self.query_one("#post-type", ChoiceRow).value

        if not caption:
            self._error("a caption is required")
            return
        if not body.strip():
            self._error("the editor is empty")
            return

        if kind == "ascii":
            problem = spec_error(body)
            if problem is not None:
                self._error(problem)
                return
            body = normalize_spec(body)
            self.dismiss({"caption": caption, "language": "ascii", "code": body})
            return

        if kind == "random":
            self.dismiss({"caption": caption, "language": RANDOM_LANGUAGE, "code": body})
            return

        language = self.query_one("#post-language", Input).value.strip().lower()
        language = re.sub(r"[^a-z0-9+#.-]", "", language.strip("[]"))
        self.dismiss(
            {
                "caption": caption,
                "language": language or "text",
                "code": body,
            }
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class EditProfileModal(ModalScreen[dict[str, Any] | None]):
    """Edit the logged-in operator's bio, status, accent, and portrait."""

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("ctrl+s", "save", "save", show=False),
    ]

    def __init__(
        self,
        user: dict[str, Any],
        on_linked: Callable[[dict[str, Any]], None] | None = None,
        on_delete: Callable[[str, str | None], None] | None = None,
    ) -> None:
        super().__init__()
        self.user = user
        self.on_linked = on_linked
        self.on_delete = on_delete
        self._github_only = int(user.get("github_only") or 0) == 1
        self._totp = int(user.get("totp_enabled") or 0) == 1
        parsed = parse_animation(user["ascii_avatar"])
        self.preset = (
            parsed.preset if parsed is not None and parsed.kind == "preset" else "custom"
        )

    @property
    def _linked(self) -> bool:
        return int(self.user.get("github_id") or 0) > 0

    def _lock_label(self) -> str:
        """The `[ ]`/`[x]` github-only toggle label."""
        mark = "x" if self._github_only else " "
        return f"[{mark}] lock account to github login only"

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="edit-profile", classes="modal"):
            yield Static(Text("portrait"), classes="field-label")
            yield ChoiceRow(
                [("custom", "custom")]
                + [(name, name) for name in PRESETS],
                self.preset,
                widget_id="edit-preset",
            )
            yield Input(
                placeholder=FRAMES_PLACEHOLDER,
                max_length=200,
                id="edit-frames-file",
                classes="compact-input",
            )
            yield Static(
                Text("ascii avatar  //  @3d:knot or ANSI ---FRAME--- frames"),
                classes="field-label",
                id="edit-avatar-label",
            )
            yield make_editor(self.user["ascii_avatar"], widget_id="edit-avatar")
            with Horizontal(id="edit-identity-row"):
                with Vertical(id="edit-status-col"):
                    yield Static(
                        Text("Custom status (optional, max 80 chars)"),
                        classes="field-label",
                    )
                    yield Input(
                        value=display_status(self.user["status"]),
                        placeholder="working on something? (max 80 chars)",
                        max_length=80,
                        id="edit-status",
                        classes="compact-input",
                    )
                with Vertical(id="edit-accent-col"):
                    yield Static(Text("accent (#hex)"), classes="field-label")
                    yield Input(
                        value=self.user["accent_color"],
                        placeholder="#rrggbb",
                        max_length=7,
                        id="edit-accent",
                        classes="compact-input",
                    )
            yield Static(Text("bio"), classes="field-label")
            yield Input(
                value=display_bio(self.user["bio"]),
                placeholder="short bio",
                max_length=140,
                id="edit-bio",
                classes="compact-input",
            )
            yield Static(
                Text("── SECURITY ──"),
                id="edit-security-head",
                classes="section-divider",
            )
            if self._linked:
                # a linked account shows its verified status, never the button
                yield Static(github_status_text(self.user), id="edit-github-status")
            else:
                yield ActionLabel(
                    "[ link github ]",
                    widget_id="edit-github",
                    classes="github-button",
                )
            with Horizontal(id="edit-security-row"):
                if self._linked:
                    yield ActionLabel(
                        self._lock_label(),
                        widget_id="edit-github-only",
                        classes="github-toggle",
                    )
                yield Static(two_factor_status_text(self.user), id="edit-totp-status")
                yield ActionLabel(
                    two_factor_button_label(self._totp),
                    widget_id="edit-totp",
                    classes="github-button",
                )
            # the credential this account already has: linking a second
            # identity, turning the github-only lock on, starting 2fa and
            # erasing the account all cost the passcode, and the 2fa code on
            # top of it when the second factor is on
            yield Static(Text("passcode"), classes="field-label")
            yield Input(
                placeholder="current passcode",
                password=True,
                max_length=128,
                id="edit-link-passcode",
                classes="compact-input",
            )
            if self._totp:
                yield Static(Text("2fa code"), classes="field-label")
                yield Input(
                    placeholder="6-digit code, or a backup code",
                    max_length=12,
                    id="edit-link-code",
                    classes="compact-input",
                )
            yield Static(
                Text(self._hint_text(self.preset == "custom")),
                classes="modal-hint",
            )
            if not is_owner(self.user):
                yield ActionLabel(
                    "[ delete account ]",
                    widget_id="edit-delete",
                    classes="danger-button",
                    render_style=DANGER,
                )

    @on(ActionLabel.Pressed, "#edit-delete")
    def delete_button_pressed(self, event: ActionLabel.Pressed) -> None:
        """Typing the handle plus the passcode is the second key."""
        event.stop()
        self.app.push_screen(
            DeleteAccountModal(
                str(self.user.get("username") or ""), totp_enabled=self._totp
            ),
            self._after_delete_confirm,
        )

    def _after_delete_confirm(self, details: dict[str, Any] | None) -> None:
        if not details:
            return
        if self.on_delete is not None:
            self.on_delete(
                str(details.get("passcode") or ""),
                details.get("totp_code") or None,
            )
        self.dismiss(None)

    def on_mount(self) -> None:
        self.query_one("#edit-profile", VerticalScroll).border_title = Text(
            "[ EDIT PROFILE ]"
        )
        self.query_one("#edit-status", Input).focus()
        self._sync_preset(self.query_one("#edit-preset", ChoiceRow).value)

    def _hint_text(self, custom: bool) -> str:
        text = "ctrl+s: save   esc: cancel"
        if custom:
            text += "   enter in frames: load"
        return text

    def _sync_preset(self, preset: str) -> None:
        """Show the raw ascii fields only while custom artwork is selected."""
        custom = preset == "custom"
        for selector, cls in (
            ("#edit-frames-file", Input),
            ("#edit-avatar-label", Static),
            ("#edit-avatar", TextArea),
        ):
            self.query_one(selector, cls).display = custom
        self.query_one(".modal-hint", Static).update(
            Text(self._hint_text(custom), style=MUTED)
        )

    @on(ChoiceRow.Changed)
    def preset_changed(self, event: ChoiceRow.Changed) -> None:
        # the portrait picker is the only ChoiceRow in this modal
        self._sync_preset(event.value)

    def _error(self, message: str) -> None:
        self.query_one(".modal-hint", Static).update(Text(f"[!] {message}", style=TEXT))

    def _notice(self, message: str) -> None:
        self.query_one(".modal-hint", Static).update(Text(f"[+] {message}", style=TEXT))

    @on(Input.Submitted, "#edit-frames-file")
    def load_frames_file(self, event: Input.Submitted) -> None:
        frames, problem = frames_from_file(event.value)
        if problem:
            self._error(problem)
            return
        self.query_one("#edit-preset", ChoiceRow).set_value("custom")
        self.query_one("#edit-avatar", TextArea).text = frames_source(frames)
        self._notice(f"loaded {len(frames)} frames {event.value.strip()}")

    @on(ActionLabel.Pressed, "#edit-github")
    def github_button_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self.app.push_screen(GitHubLoginModal(), self._after_github)

    def _after_github(self, token: str | None) -> None:
        if token:
            self.run_worker(self._link_github(token), group="github", exclusive=True)

    def _link_code(self) -> tuple[str, str]:
        """The passcode and 2fa code typed into the link fields, if present."""
        try:
            passcode = self.query_one("#edit-link-passcode", Input).value
        except NoMatches:
            passcode = ""
        try:
            code = self.query_one("#edit-link-code", Input).value.strip()
        except NoMatches:
            code = ""
        return passcode, code

    async def _link_github(self, token: str) -> None:
        """Link the device-flow token to this row, then show [gh] at once."""
        passcode, code = self._link_code()
        try:
            user = await self.app.db.link_github(
                int(self.user["id"]),
                token,
                passcode=passcode,
                totp_code=code or None,
            )
        except (EnaidError, sqlite3.Error) as exc:
            self._error(str(exc))
            return

        self.user = user
        self._github_only = int(user.get("github_only") or 0) == 1
        await self._show_linked()
        login = sanitize_text(user.get("github_login") or "").strip().lstrip("@")
        where = f" (@{login})" if login else ""
        self._notice(f"github linked{where} // [gh] earned")
        if self.on_linked is not None:
            self.on_linked(user)

    async def _show_linked(self) -> None:
        """Swap the button for the linked status line and the lock toggle."""
        if not self.is_mounted:
            return
        try:
            self.query_one("#edit-github", ActionLabel).display = False
        except NoMatches:
            pass
        if not self.query("#edit-github-status"):
            await self.mount(
                Static(github_status_text(self.user), id="edit-github-status"),
                before=self.query_one("#edit-security-row", Horizontal),
            )
        if not self.query("#edit-github-only"):
            await self.mount(
                ActionLabel(
                    self._lock_label(),
                    widget_id="edit-github-only",
                    classes="github-toggle",
                ),
                before=self.query_one("#edit-totp-status", Static),
            )

    @on(ActionLabel.Pressed, "#edit-totp")
    def totp_button_pressed(self, event: ActionLabel.Pressed) -> None:
        """Enable opens [ SETUP 2FA ]; disable asks for one current code."""
        event.stop()
        # imported here: modals.py imports this module, so a top-level import
        # would be a cycle
        from modals import DisableTotpModal, SetupTotpModal

        if self._totp:
            self.app.push_screen(
                DisableTotpModal(int(self.user["id"])), self._after_totp
            )
        else:
            self.run_worker(self._begin_totp(SetupTotpModal), group="totp")

    async def _begin_totp(self, modal: Any) -> None:
        """Ask the backend for a fresh secret, then show it with its URI.

        Starting 2fa changes how the account opens, so the passcode typed into
        this card travels with the request; the relay refuses to mint a secret
        without it.
        """
        passcode, code = self._link_code()
        if not passcode:
            self._error("enter your current passcode to set up 2fa")
            return
        try:
            setup = await self.app.db.begin_totp_setup(
                int(self.user["id"]), passcode=passcode, totp_code=code or None
            )
        except (EnaidError, sqlite3.Error) as exc:
            self._error(str(exc))
            return

        self.app.push_screen(
            modal(
                int(self.user["id"]),
                str(setup.get("secret") or ""),
                str(setup.get("otpauth_uri") or ""),
                passcode=passcode,
                totp_code=code or None,
            ),
            self._after_totp,
        )

    def _after_totp(self, result: dict[str, Any] | None) -> None:
        """Repaint the card once the second factor changed."""
        if not result:
            return
        self._totp = int(result.get("totp_enabled") or 0) == 1
        self.user = dict(self.user, totp_enabled=1 if self._totp else 0)
        try:
            self.query_one("#edit-totp", ActionLabel).label = two_factor_button_label(
                self._totp
            )
            self.query_one("#edit-totp", ActionLabel).refresh()
            self.query_one("#edit-totp-status", Static).update(
                two_factor_status_text(self.user)
            )
        except NoMatches:  # pragma: no cover - the card closed first
            return
        if self._totp:
            self._notice("2fa enabled // save your backup codes")
        else:
            self._notice("2fa disabled")

    @on(ActionLabel.Pressed, "#edit-github-only")
    def github_only_pressed(self, event: ActionLabel.Pressed) -> None:
        """Flip the lock checkbox; the worker enforces it on save."""
        event.stop()
        self._github_only = not self._github_only
        button = self.query_one("#edit-github-only", ActionLabel)
        button.label = self._lock_label()
        button.refresh()

    def action_save(self) -> None:
        status = " ".join(
            sanitize_text(self.query_one("#edit-status", Input).value).split()
        )
        if len(status) > 80:
            self._error("status must be under 80 chars")
            return
        accent = sanitize_text(self.query_one("#edit-accent", Input).value).strip()
        bio = sanitize_text(self.query_one("#edit-bio", Input).value).strip()
        avatar = sanitize_ansi(self.query_one("#edit-avatar", TextArea).text).strip("\n")
        preset = self.query_one("#edit-preset", ChoiceRow).value

        if not HEX_RE.match(accent):
            self._error("accent must be a hex color like #7bd88f")
            return
        if preset != "custom":
            stored = (self.user["ascii_avatar"] or "").strip()
            if preset == self.preset and stored.startswith(PRESET_PREFIX):
                # keep any speed=/scale= options the operator already tuned
                avatar = stored
            else:
                avatar = f"{PRESET_PREFIX}{preset}"
        else:
            problem = spec_error(avatar)
            if problem is not None:
                self._error(problem)
                return
            avatar = normalize_spec(avatar)

        result = {
            "status": status,
            "accent_color": accent,
            "bio": bio,
            "ascii_avatar": avatar,
        }
        if self._linked:
            result["github_only"] = 1 if self._github_only else 0
            was_locked = int(self.user.get("github_only") or 0) == 1
            if self._github_only and not was_locked:
                # narrowing how the account opens is a step-up change
                passcode, code = self._link_code()
                if not passcode:
                    self._error(
                        "enter your current passcode to lock the account to github"
                    )
                    return
                result["passcode"] = passcode
                if code:
                    result["totp_code"] = code
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)
