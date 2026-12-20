# enaid - a terminal code-sharing social app.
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

"""enaid - a terminal code-sharing social app."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.theme import Theme
from textual.widgets import Input, Static

import widgets as widgets_module
from ascii_anim import sanitize_ansi, sanitize_text
from db import (
    BANNED_USERNAME_ERROR,
    HANDLE_RE,
    HANDLE_RULE,
    PASSCODE_MIN,
    Database,
    EnaidError,
    configure,
    is_moderator,
)
from widgets import (
    ACCENT,
    APP_VERSION,
    PRIMARY,
    BG,
    FILTERS,
    ActionLabel,
    BadgesModal,
    FeedPanel,
    FeedTabs,
    GitHubLoginModal,
    HEX_RE,
    InboxModal,
    MUTED,
    ModerationModal,
    WallOfShameModal,
    display_status,
    filter_posts,
    post_kind,
    presence_text,
    search_posts,
    ConfirmDeleteModal,
    EditProfileModal,
    NewPostModal,
    PeersPanel,
    ProfilePanel,
    RepliesModal,
    SURFACE,
    SandboxRunnerModal,
    runnable_post,
    sandbox_language,
    TEXT,
    badges_text,
)
from modals import AlertsModal, ChatModal, PostViewerModal, SettingsModal

LOGO = r""" ___ _ __   __ _(_) __| |
/ _ \ '_ \ / _` | |/ _` |
|  __/ | | | (_| | | (_| |
 \___|_| |_|\__,_|_|\__,_|"""


def brand_text() -> Text:
    """The top-left header: `enaid v<APP_VERSION>`, styled for the topbar."""
    return Text(f"enaid v{APP_VERSION}", style=f"bold {PRIMARY}")

# Below these sizes the stacked left column cannot show the whole portrait
# next to the peer list (it is too short, or too narrow to fit the art), so
# the compact layout takes over.
COMPACT_HEIGHT = 40
# the footer's worst case -- all three badges in double digits -- is 128
COMPACT_WIDTH = 128

# How often the feed and peer list re-check the backend for other machines.
# Eight seconds stays responsive, and the relay serves every terminal in a
# colo from one five-second snapshot, so Turso sees a fraction of those polls.
# After a minute with no keys the timer stretches to 30s, and after five
# minutes to 60s, so an idle terminal barely touches the backend.
SYNC_SECONDS = 8
IDLE_SYNC_SECONDS = 30
IDLE_AFTER_SECONDS = 60
DEEP_IDLE_SYNC_SECONDS = 60
DEEP_IDLE_AFTER_SECONDS = 300


# ---------------------------------------------------------------- themes
#
# Five retro CRT/terminal palettes. Every one carries the same five slots, so
# switching re-points Textual's CSS variables and the Rich colours widgets
# render with, and a rebuild repaints the whole screen in the new phosphor.
THEME_ORDER = ("amber", "matrix", "cyber", "dracula", "mono")
DEFAULT_THEME = "amber"
# Every palette keeps its panels on pure black; `primary` paints panel borders
# and cursors, `accent` paints panel titles and the secondary highlights.
THEMES: dict[str, dict[str, str]] = {
    "amber": {
        "background": "#000000",
        "surface": "#1a1208",
        "text": "#ffe8c2",
        "muted": "#a87b32",
        "primary": "#ffb000",
        "accent": "#ffd166",
    },
    "matrix": {
        "background": "#000000",
        "surface": "#03170b",
        "text": "#d8ffd8",
        "muted": "#2fd15a",
        "primary": "#00ff66",
        "accent": "#80ffaa",
    },
    "cyber": {
        "background": "#000000",
        "surface": "#0d1430",
        "text": "#e6f9ff",
        "muted": "#3f8fb0",
        "primary": "#00f0ff",
        "accent": "#ff2a85",
    },
    "dracula": {
        "background": "#000000",
        "surface": "#282a36",
        "text": "#f8f8f2",
        "muted": "#9aa7e0",
        "primary": "#bd93f9",
        "accent": "#ff79c6",
    },
    "mono": {
        "background": "#000000",
        "surface": "#141414",
        "text": "#f8fafc",
        "muted": "#94a3b8",
        "primary": "#f8fafc",
        "accent": "#94a3b8",
    },
}


def theme_key(name: Any) -> str:
    """A known theme key, falling back to the amber CRT default."""
    candidate = str(name or "").strip().lower()
    return candidate if candidate in THEMES else DEFAULT_THEME


def next_theme(name: Any) -> str:
    """The palette `t` cycles to next, wrapping after mono."""
    index = THEME_ORDER.index(theme_key(name))
    return THEME_ORDER[(index + 1) % len(THEME_ORDER)]


def build_theme(name: str) -> Theme:
    """One Textual theme from a palette slot table."""
    key = theme_key(name)
    palette = THEMES[key]
    return Theme(
        name=f"enaid-{key}",
        primary=palette["primary"],
        secondary=palette["accent"],
        warning=palette["accent"],
        error=palette["accent"],
        success=palette["primary"],
        accent=palette["accent"],
        foreground=palette["text"],
        background=palette["background"],
        surface=palette["surface"],
        panel=palette["muted"],
        boost=palette["surface"],
        dark=True,
    )


# Preferences are local, never something the relay sees. config.json carries
# the theme plus the two switches; keys this app does not know are preserved.
DEFAULT_SETTINGS: dict[str, Any] = {
    "theme": DEFAULT_THEME,
    "animate_ascii": True,
    "confirm_delete": True,
}


def config_dir() -> Path:
    """``$XDG_CONFIG_HOME/enaid`` or ``~/.config/enaid``."""
    override = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(override) if override else Path.home() / ".config"
    return base / "enaid"


def config_path() -> Path:
    return config_dir() / "config.json"


def _as_bool(value: Any, default: bool) -> bool:
    """A config value as a bool: real bools, 0/1, and on/off strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def normalize_settings(data: Any) -> dict[str, Any]:
    """A complete settings dict; anything unreadable falls back to default."""
    raw = data if isinstance(data, dict) else {}
    return {
        "theme": theme_key(raw.get("theme")),
        "animate_ascii": _as_bool(
            raw.get("animate_ascii"), DEFAULT_SETTINGS["animate_ascii"]
        ),
        "confirm_delete": _as_bool(
            raw.get("confirm_delete"), DEFAULT_SETTINGS["confirm_delete"]
        ),
    }


def _read_config(path: str | Path | None = None) -> dict[str, Any]:
    """The raw config file, or an empty dict when none is readable."""
    target = Path(path) if path is not None else config_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_settings(path: str | Path | None = None) -> dict[str, Any]:
    """Every local preference, normalised, with amber/on/on defaults."""
    return normalize_settings(_read_config(path))


def save_settings(
    settings: dict[str, Any] | None, path: str | Path | None = None
) -> dict[str, Any]:
    """Persist preferences, keeping any other keys the file carries."""
    target = Path(path) if path is not None else config_path()
    merged = load_settings(target)
    for key in DEFAULT_SETTINGS:
        if isinstance(settings, dict) and key in settings:
            merged[key] = settings[key]
    merged = normalize_settings(merged)
    data = _read_config(target)
    data.update(merged)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        scratch = target.with_suffix(".tmp")
        scratch.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        scratch.replace(target)
    except OSError:
        pass  # a read-only home must never take the app down
    return merged


def load_theme_preference(path: str | Path | None = None) -> str:
    """The saved theme key, or the amber default when nothing is readable."""
    return load_settings(path)["theme"]


def save_theme_preference(name: Any, path: str | Path | None = None) -> str:
    """Persist the chosen theme, keeping the other preferences."""
    return save_settings({"theme": theme_key(name)}, path)["theme"]


def delete_needs_confirmation(settings: dict[str, Any] | None) -> bool:
    """`confirm_delete` on: `d` asks before a post leaves the feed."""
    return bool(normalize_settings(settings).get("confirm_delete"))


def sync_delay(idle_for: float) -> float:
    """The sync cadence for a client that has been idle this many seconds."""
    if idle_for >= DEEP_IDLE_AFTER_SECONDS:
        return float(DEEP_IDLE_SYNC_SECONDS)
    if idle_for >= IDLE_AFTER_SECONDS:
        return float(IDLE_SYNC_SECONDS)
    return float(SYNC_SECONDS)


# --------------------------------------------------------------- post export
#
# `s` writes the selected post to ~/enaid_exports. The extension follows what
# the post actually is, and the body is the same sanitized text the feed shows:
# no ANSI/control escapes in a program or random file, SGR colour kept only for
# ASCII art (where the colour is the art).
EXPORT_DIR = "enaid_exports"
EXPORT_EXTENSIONS = {
    "python": "py",
    "py": "py",
    "python3": "py",
    "javascript": "js",
    "js": "js",
    "node": "js",
    "typescript": "ts",
    "ts": "ts",
    "rust": "rs",
    "rs": "rs",
    "go": "go",
    "golang": "go",
    "c": "c",
    "cpp": "cpp",
    "c++": "cpp",
    "cxx": "cpp",
    "bash": "sh",
    "sh": "sh",
    "shell": "sh",
    "html": "html",
    "css": "css",
}
# any CSI/OSC introducer counts as ANSI art, even when the feed keeps only
# SGR colour from the saved file
_ANSI_RE = re.compile(r"\x1b[\[\]]|\x9b")


def export_root() -> Path:
    """``~/enaid_exports`` (or ``$ENAID_EXPORT_DIR`` for a custom location)."""
    override = (os.environ.get("ENAID_EXPORT_DIR") or "").strip()
    return Path(override).expanduser() if override else Path.home() / EXPORT_DIR


def export_handle(value: Any) -> str:
    """A handle safe for one filename, never a path fragment."""
    handle = re.sub(r"[^a-z0-9_-]+", "_", str(value or "").lower()).strip("_")
    return handle or "unknown"


def export_extension(post: dict[str, Any]) -> str:
    """The natural extension for this post's kind and language."""
    kind = post_kind(post)
    if kind == "ascii":
        body = str(post.get("code_snippet") or "")
        if body.lstrip().startswith("window.frames"):
            return "js"
        if _ANSI_RE.search(body):
            return "ans"
        return "txt"
    if kind == "random":
        return "txt"
    tag = str(post.get("language") or "").strip().lower()
    tag = tag[1:-1] if tag.startswith("[") and tag.endswith("]") else tag
    return EXPORT_EXTENSIONS.get(tag, "txt")


def export_filename(post: dict[str, Any]) -> str:
    """``<author>_post_<id>.<ext>``, with both parts sanitized."""
    post_id = int(post.get("id") or 0)
    return f"{export_handle(post.get('username'))}_post_{post_id}.{export_extension(post)}"


def export_body(post: dict[str, Any]) -> str:
    """The post's content, sanitized for a file on disk."""
    raw = str(post.get("code_snippet") or "")
    text = sanitize_ansi(raw) if post_kind(post) == "ascii" else sanitize_text(raw)
    return text if text.endswith("\n") else text + "\n"


def export_post(post: dict[str, Any], directory: str | Path | None = None) -> Path:
    """Write one post under ``directory`` (default ``~/enaid_exports``)."""
    target = Path(directory) if directory is not None else export_root()
    target.mkdir(parents=True, exist_ok=True)
    path = target / export_filename(post)
    path.write_text(export_body(post), encoding="utf-8")
    return path


def export_display(path: str | Path) -> str:
    """``~/enaid_exports/...`` for a path under the home directory."""
    try:
        relative = Path(path).expanduser().resolve().relative_to(Path.home().resolve())
    except (OSError, ValueError):
        return str(path)
    return f"~/{relative}"


def _post_ids(values: Any) -> set[int]:
    """Normalize a private id list from any backend without raising."""
    ids: set[int] = set()
    for value in values or ():
        try:
            ids.add(int(value))
        except (TypeError, ValueError):
            continue
    return ids


# The footer only prints the keys a session presses all day. Everything else
# stays live as a hotkey and is listed inside [ SETTINGS ] (`o`), so the bar
# fits on one line even in a narrow terminal instead of wrapping.
KEYBINDS = [
    ("j/k", "scroll"),
    ("tab", "filter"),
    ("/", "search"),
    ("n", "post"),
    ("r", "reply"),
    ("y", "yank"),
    ("i", "inbox"),
    ("c", "chat"),
    ("a", "alerts"),
    ("w", "shame"),
    ("o", "settings"),
    ("q", "quit"),
]

# A quick action in [ SETTINGS ] closes the card and then dispatches the very
# hotkey the main screen already answers, so the footer and the card can never
# drift apart: both routes run one implementation.
SETTINGS_ACTIONS = {
    "edit": "edit_profile",
    "badges": "badges",
    "users": "focus_users",
    "profile": "my_profile",
    "mod": "mod",
}


def keybar_text(unread: int = 0, alerts: int = 0, banned: int = 0) -> Text:
    """The footer: the daily keys, plus the live unread, alert and ban counts."""
    counts = {"i": unread, "a": alerts, "w": banned}
    labels = {"i": "inbox", "a": "alerts", "w": "shame"}
    bar = Text()
    for index, (keys, label) in enumerate(KEYBINDS):
        if index:
            bar.append("  ", style=MUTED)
        waiting = int(counts.get(keys) or 0) > 0
        text = f"{labels[keys]} ({counts[keys]})" if waiting else label
        bar.append(keys, style=f"bold {ACCENT}" if waiting else f"bold {TEXT}")
        bar.append(":" + text, style=ACCENT if waiting else MUTED)
    return bar


def _fingerprint(
    me: dict[str, Any],
    posts: list[dict[str, Any]],
    peers: list[dict[str, Any]],
    unread: int = 0,
    alerts: int = 0,
    banned: int = 0,
) -> tuple[Any, ...]:
    """One comparable value for a whole view of the world.

    The sync timer only rebuilds widgets when this changes, so an idle feed
    costs nothing and the animation timer is never restarted for no reason.
    """
    return (
        me["id"],
        me["bio"],
        me["ascii_avatar"],
        me["accent_color"],
        me["status"],
        me.get("is_owner", 0),
        me.get("is_mod", 0),
        tuple(me.get("badges") or ()),
        # a bookmark toggled on another terminal repaints this one's markers
        tuple(sorted(_post_ids(me.get("bookmarked_post_ids")))),
        int(unread or 0),
        int(alerts or 0),
        int(banned or 0),
        tuple(
            (
                post["id"],
                post["created_at"],
                post["caption"],
                int(post.get("yanks") or 0),
                int(post.get("is_pinned") or 0),
                int(post.get("reply_count") or 0),
            )
            for post in posts
        ),
        tuple(
            (
                peer["id"],
                peer["username"],
                peer["status"],
                peer["bio"],
                peer["ascii_avatar"],
                peer["accent_color"],
                peer["tag"],
                peer.get("is_owner", 0),
                peer.get("github_id", 0),
                # presence and activity move every heartbeat, so a peer that
                # posts or goes idle repaints the directory on the next tick
                peer.get("last_seen_at", 0),
                peer.get("activity", ""),
                tuple(peer.get("badges") or ()),
            )
            for peer in peers
        ),
    )


# the login preview stays a compact teaser: six freshest rows, then a count
LOGIN_PREVIEW = 6


class LoginScreen(Screen):
    """Handle + passcode login; unknown handles register on first use.

    GitHub is the second door: the device flow proves the github identity, and
    the relay (or a direct backend) turns it into the same sort of session.
    """

    # ctrl+g, not g: the handle field has focus and g is a handle character
    BINDINGS = [
        Binding("ctrl+q", "quit_app", "quit", show=False),
        Binding("ctrl+g", "github_login", "github", show=False),
    ]

    def __init__(self, notice: str = "") -> None:
        super().__init__()
        self._busy = False
        # a github sign-in that is waiting on its 2fa code: the device token is
        # kept so the same card can finish it without starting over
        self._github_token = ""
        self.notice = notice

    def compose(self) -> ComposeResult:
        with Vertical(id="login-wrap"):
            with Vertical(id="login-box"):
                yield Static(Text(LOGO, style=f"bold {TEXT}"), id="login-logo")
                yield Static(
                    Text("terminal code social // user login", style=MUTED),
                    id="login-tag",
                )
                yield Static(Text("handle", style=MUTED), classes="field-label")
                yield Input(
                    placeholder="@handle  (unknown handles register here)",
                    max_length=16,
                    id="login-handle",
                    classes="compact-input",
                )
                yield Static(Text("passcode", style=MUTED), classes="field-label")
                yield Input(
                    placeholder=f"{PASSCODE_MIN}+ chars  (verifies, or becomes your passcode)",
                    password=True,
                    max_length=128,
                    id="login-passcode",
                    classes="compact-input",
                )
                # only revealed once the relay says this handle has 2fa on
                with Vertical(id="login-2fa"):
                    yield Static(Text("2fa code", style=MUTED), classes="field-label")
                    yield Input(
                        placeholder="6-digit code, or a backup code",
                        max_length=12,
                        id="login-2fa-code",
                        classes="compact-input",
                    )
                yield Static("", id="login-error")
                with Vertical(id="login-appeal"):
                    yield Static(
                        Text(
                            "banned? one appeal, read by a moderator",
                            style=MUTED,
                        ),
                        classes="field-label",
                    )
                    yield Input(
                        placeholder="why should the ban be lifted? (max 280)",
                        max_length=280,
                        id="login-appeal-message",
                        classes="compact-input",
                    )
                    yield ActionLabel(
                        "[ appeal ban ]",
                        widget_id="login-appeal-go",
                        classes="github-button",
                    )
                yield ActionLabel(
                    "[ LOGIN WITH GITHUB ]",
                    widget_id="login-github",
                    classes="github-button",
                )
                yield Static("", id="login-seeds")
                yield Static(
                    Text(
                        "enter: sign in / register   ctrl+g: github   ctrl+q: quit",
                        style=MUTED,
                    ),
                    id="login-hint",
                )

    async def on_mount(self) -> None:
        self.query_one("#login-box", Vertical).border_title = Text("[ ENAID // LOGIN ]")

        tag = Text()
        if self.app.startup_error:
            tag.append("\n[!] ", style=TEXT)
            tag.append(self.app.startup_error, style=MUTED)
        self.query_one("#login-tag", Static).update(tag)
        if self.notice:
            self.query_one("#login-error", Static).update(
                Text(f"[+] {self.notice}", style=MUTED)
            )

        self.query_one("#login-appeal", Vertical).styles.display = "none"
        self.query_one("#login-2fa", Vertical).styles.display = "none"
        self.query_one("#login-handle", Input).focus()
        await self._show_operators()

    async def _show_operators(self) -> None:
        """Preview the newest registrations; the directory has the full list."""
        seeds = Text()
        seeds.append("newest users", style=MUTED)
        seeds.append("  //  (C) 2026 Pronotra Entertainment", style=MUTED)
        try:
            users = await self.app.db.all_users()
        except EnaidError as exc:
            users = []
            seeds.append(f"\n  [!] {exc}", style=TEXT)
        else:
            users.sort(key=lambda user: int(user.get("id") or 0), reverse=True)
        newest = users[:LOGIN_PREVIEW]
        for user in newest:
            accent = user["accent_color"] if HEX_RE.match(user["accent_color"]) else TEXT
            custom = display_status(user["status"])
            seeds.append("\n  ")
            seeds.append_text(presence_text(user))
            seeds.append(f" @{sanitize_text(user['username'])}", style=accent)
            if custom:
                seeds.append(f"  {custom}", style=MUTED)
        hidden = len(users) - len(newest)
        if hidden > 0:
            seeds.append(f"\n  ...and {hidden} more", style=MUTED)
        self.query_one("#login-seeds", Static).update(seeds)

    def _error(self, message: str) -> None:
        self.query_one("#login-error", Static).update(Text(f"[!] {message}", style=TEXT))

    def _show_appeal(self, handle: str) -> None:
        """A banned handle gets its one appeal, right here on the login card."""
        try:
            box = self.query_one("#login-appeal", Vertical)
        except NoMatches:
            return
        box.styles.display = "block"
        message = self.query_one("#login-appeal-message", Input)
        message.value = ""
        message.focus()
        self.query_one("#login-error", Static).update(
            Text(
                f"[!] @{handle} is permanently banned \u2014 you may appeal once",
                style=TEXT,
            )
        )

    def _hide_appeal(self) -> None:
        try:
            self.query_one("#login-appeal", Vertical).styles.display = "none"
        except NoMatches:
            return

    def _show_2fa(self, handle: str) -> None:
        """2fa is on for that handle: the passcode was only the first factor."""
        try:
            box = self.query_one("#login-2fa", Vertical)
        except NoMatches:
            return
        box.styles.display = "block"
        code = self.query_one("#login-2fa-code", Input)
        code.value = ""
        code.focus()
        where = f"@{handle.lower()}" if HANDLE_RE.fullmatch(handle) else "this account"
        self.query_one("#login-error", Static).update(
            Text(
                f"[!] 2fa is on for {where} \u2014 enter the code",
                style=TEXT,
            )
        )

    @on(ActionLabel.Pressed, "#login-appeal-go")
    async def appeal_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        await self._send_appeal()

    async def _send_appeal(self, access_token: str | None = None) -> None:
        """Submit the one appeal a banned handle may leave.

        Only the handle's real owner may file it, so the passcode already typed
        on this card travels with the message. A github-only handle has no
        passcode: it proves itself with a fresh device-flow token instead.
        """
        if self._busy:
            return
        handle = self.query_one("#login-handle", Input).value.strip().lstrip("@")
        if not HANDLE_RE.fullmatch(handle):
            self._error(HANDLE_RULE)
            return
        message = self.query_one("#login-appeal-message", Input).value
        if not message.strip():
            self._error("write a short reason for the appeal")
            return

        passcode = self.query_one("#login-passcode", Input).value
        if not passcode and not access_token:
            # no passcode to offer: ask github to vouch for the handle instead
            self.app.push_screen(GitHubLoginModal(), self._appeal_with_github)
            return

        self._busy = True
        try:
            await self.app.db.submit_appeal(
                handle,
                message,
                passcode=passcode or None,
                access_token=access_token,
            )
        except (EnaidError, sqlite3.Error) as exc:
            self._error(str(exc))
            return
        finally:
            self._busy = False

        self.query_one("#login-appeal-message", Input).value = ""
        self._hide_appeal()
        self.query_one("#login-error", Static).update(
            Text(
                f"[+] appeal sent for @{handle.lower()} // a moderator will review it",
                style=MUTED,
            )
        )

    def _appeal_with_github(self, token: str | None) -> None:
        """Finish an appeal with the github identity instead of a passcode."""
        if not token:
            self._error(
                "an appeal needs your passcode, or the github account it was linked to"
            )
            return
        self.run_worker(self._send_appeal(token), group="appeal")

    def action_github_login(self) -> None:
        self.app.push_screen(GitHubLoginModal(), self._after_github)

    @on(ActionLabel.Pressed, "#login-github")
    def github_button_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self.action_github_login()

    def _after_github(self, token: str | None) -> None:
        if token:
            self.run_worker(self._complete_github(token), group="login")

    async def _complete_github(self, token: str) -> None:
        """Swap the device-flow token for a signed-in operator."""
        if self._busy:
            return
        self._hide_appeal()
        self._busy = True
        self.query_one("#login-error", Static).update(Text(""))
        try:
            user = await self.app.db.github_login(token)
        except (EnaidError, sqlite3.Error) as exc:
            self._error(str(exc))
            return
        finally:
            self._busy = False

        if user.get("requires_2fa"):
            # github is one factor only: the same card asks for the code
            self._github_token = token
            self._show_2fa("github")
            return

        self.app.set_operator(user)
        self.app.switch_screen(MainScreen())

    async def _finish_github_login(self, totp_code: str) -> None:
        """Complete a github sign-in that is waiting on its second factor."""
        self._busy = True
        self.query_one("#login-error", Static).update(Text(""))
        try:
            user = await self.app.db.github_login(
                self._github_token, totp_code=totp_code or None
            )
        except (EnaidError, sqlite3.Error) as exc:
            self._error(str(exc))
            return
        finally:
            self._busy = False

        if user.get("requires_2fa"):
            self._show_2fa("github")
            return
        self._github_token = ""
        self.app.set_operator(user)
        self.app.switch_screen(MainScreen())

    @on(Input.Submitted)
    async def handle_login(self, event: Input.Submitted) -> None:
        if event.input.id == "login-handle":
            self.query_one("#login-passcode", Input).focus()
            return
        if event.input.id == "login-appeal-message":
            await self._send_appeal()
            return
        await self._submit()

    async def _submit(self) -> None:
        if self._busy:
            return

        totp_code = self.query_one("#login-2fa-code", Input).value.strip()
        if self._github_token:
            await self._finish_github_login(totp_code)
            return

        handle = self.query_one("#login-handle", Input).value.strip().lstrip("@")
        passcode = self.query_one("#login-passcode", Input).value

        if not HANDLE_RE.fullmatch(handle):
            self._error(HANDLE_RULE)
            self.query_one("#login-handle", Input).focus()
            return
        if len(passcode) < PASSCODE_MIN:
            self._error(f"passcode must be at least {PASSCODE_MIN} chars")
            self.query_one("#login-passcode", Input).focus()
            return

        self._hide_appeal()
        self._busy = True
        self.query_one("#login-error", Static).update(Text(""))
        try:
            user = await self.app.db.login_or_register(
                handle, passcode, totp_code=totp_code or None
            )
        except (EnaidError, sqlite3.Error) as exc:
            message = str(exc)
            if message == BANNED_USERNAME_ERROR:
                self._show_appeal(handle)
            else:
                self._error(message)
            return
        finally:
            self._busy = False

        if user.get("requires_2fa"):
            # no session yet: the same card asks for the second factor
            self._show_2fa(handle)
            return

        self.app.set_operator(user)
        self.app.switch_screen(MainScreen())

    def action_quit_app(self) -> None:
        self.app.exit()


class MainScreen(Screen):
    """Feed, profile, peers, and the keybind bar."""

    BINDINGS = [
        Binding("j", "cursor_down", "scroll", show=False),
        Binding("down", "cursor_down", "scroll", show=False),
        Binding("k", "cursor_up", "scroll", show=False),
        Binding("up", "cursor_up", "scroll", show=False),
        Binding("n", "new_post", "new-post", show=False),
        Binding("e", "edit_profile", "edit-profile", show=False),
        Binding("f", "friend", "friend", show=False),
        Binding("m", "my_profile", "my-profile", show=False),
        Binding("b", "badges", "badges", show=False),
        Binding("y", "yank_code", "yank", show=False),
        Binding("s", "save_post", "save", show=False),
        Binding("asterisk", "toggle_bookmark", "bookmark", show=False),
        Binding("d", "delete_post", "delete", show=False),
        Binding("enter", "inspect_post", "inspect", show=False),
        Binding("r", "reply", "reply", show=False),
        Binding("i", "inbox", "inbox", show=False),
        Binding("c", "chat", "chat", show=False),
        Binding("a", "alerts", "alerts", show=False),
        Binding("t", "theme", "theme", show=False),
        Binding("o", "settings", "settings", show=False),
        Binding("v", "run_sandbox", "run", show=False),
        Binding("x", "mod", "mod", show=False),
        Binding("w", "shame", "shame", show=False),
        Binding("p", "pin_post", "pin", show=False),
        Binding("u", "focus_users", "users", show=False),
        Binding("slash", "search", "search", show=False),
        Binding("escape", "clear_search", "clear", show=False),
        Binding("tab", "cycle_filter", "filter", show=False),
        Binding("1", "pick_filter('all')", "all", show=False),
        Binding("2", "pick_filter('program')", "program", show=False),
        Binding("3", "pick_filter('ascii')", "ascii", show=False),
        Binding("4", "pick_filter('random')", "random", show=False),
        Binding("5", "pick_filter('friends')", "friends", show=False),
        Binding("6", "pick_filter('top')", "top", show=False),
        Binding("7", "pick_filter('saved')", "saved", show=False),
        Binding("ctrl+l", "logout", "logout", show=False),
        Binding("q", "quit_app", "quit", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._pinned_self = False
        self._flash_timer: Any = None
        self._compact = False
        self._syncing = False
        self._sync_error: str | None = None
        self._fingerprint: tuple[Any, ...] | None = None
        # which feed filter is showing, and the peers it needs for [friends]
        self._filter = "all"
        self._peers: list[dict[str, Any]] = []
        # posts this session already counted, so a repeat `y` copies without
        # bumping the badge a second time
        self._yanked: set[int] = set()
        # the last snapshot the feed was built from, so `/` can narrow it live
        self._posts: list[dict[str, Any]] = []
        self._search = ""
        # a directory pick pins [ PROFILE ] to that operator until `m`
        self._profile_user_id: int | None = None
        # unread DMs and alerts, shown in the footer and refreshed every tick
        self._unread = 0
        self._alerts = 0
        # public Wall of Shame size, shown as `w:shame (N)` in the footer
        self._banned = 0
        # adaptive polling: full speed while the keyboard is in use, slower
        # once nobody has touched it for a while
        self._sync_timer: Any = None
        self._sync_interval = float(SYNC_SECONDS)
        self._last_activity = time.monotonic()

    @property
    def profile(self) -> ProfilePanel:
        return self.query_one(ProfilePanel)

    @property
    def peers(self) -> PeersPanel:
        return self.query_one("#peers", PeersPanel)

    @property
    def feed(self) -> FeedPanel:
        return self.query_one(FeedPanel)

    def compose(self) -> ComposeResult:
        yield Horizontal(
            Static(brand_text(), id="brand"),
            Static("", id="who"),
            id="topbar",
        )
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield ProfilePanel()
                yield PeersPanel()
            with Vertical(id="right"):
                yield FeedTabs()
                yield Input(
                    placeholder="search posts  //  word, [language], @handle   esc clears",
                    id="feed-search",
                    classes="compact-input",
                )
                yield FeedPanel()
                yield PeersPanel(widget_id="peers-dock")
        yield Static(keybar_text(), id="keybar")

    async def on_mount(self) -> None:
        self._apply_compact(self._is_compact(self.app.size.width, self.app.size.height))
        self.query_one("#feed-search", Input).display = False
        self._set_keybar()
        self.set_focus(None)
        self.feed.set_filter(self._filter)
        await self._reload_all()
        self._schedule_sync()

    # ---------------------------------------------------------------- layout

    def _is_compact(self, width: int, height: int) -> bool:
        return height < COMPACT_HEIGHT or width < COMPACT_WIDTH

    def _apply_compact(self, compact: bool) -> None:
        """Swap between the stacked left column and the short-screen fallback."""
        if compact == self._compact:
            return
        self._compact = compact
        self.query_one("#body", Horizontal).set_class(compact, "compact")

    def on_resize(self, event: events.Resize) -> None:
        self._apply_compact(self._is_compact(event.size.width, event.size.height))

    def refresh_theme(self) -> None:
        """Repaint the chrome and every panel after a live palette switch."""
        if not self.is_mounted:
            return
        self.query_one("#brand", Static).update(brand_text())
        me = self.app.operator or {}
        if me:
            self.query_one("#who", Static).update(self._who_text(me))
        self._set_keybar()
        try:
            self.query_one(FeedTabs).refresh_theme()
        except NoMatches:
            pass
        for panel in self.query(PeersPanel):
            panel.refresh_theme()
        self.feed.refresh_theme()
        self.profile.refresh_theme()
        self.refresh(repaint=True)

    def on_screen_suspend(self, event: events.ScreenSuspend) -> None:
        self.profile.pause_animation()
        self.feed.pause_animation()

    def on_screen_resume(self, event: events.ScreenResume) -> None:
        self.profile.resume_animation()
        self.feed.resume_animation()

    # ------------------------------------------------------------------ data

    def _set_keybar(self) -> None:
        """Repaint the footer, including the live inbox and alert counts."""
        try:
            self.query_one("#keybar", Static).update(
                keybar_text(self._unread, self._alerts, self._banned)
            )
        except NoMatches:
            pass

    async def _unread_count(self, me_id: int) -> int:
        try:
            return max(0, int(await self.app.db.unread_dm_count(int(me_id))))
        except EnaidError:
            return 0

    async def _alert_count(self, me_id: int) -> int:
        try:
            return max(0, int(await self.app.db.unread_alert_count(int(me_id))))
        except EnaidError:
            return 0

    async def _banned_count(self) -> int:
        """The public Wall of Shame size: every signed-in caller may read it."""
        try:
            return len(await self.app.db.banned_users())
        except EnaidError:
            return 0

    def _who_text(self, user: dict[str, Any]) -> Text:
        """Top-right identity: `@handle [badges]`, no state word or dot."""
        who = Text()
        who.append(f"@{user['username']}", style=f"bold {TEXT}")
        who.append_text(badges_text(user, limit=3))
        return who

    def _visible(self, posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The posts the active filter and live search show, in order."""
        me = self.app.operator or {}
        friends = [
            int(peer["id"]) for peer in self._peers if peer.get("tag") == "[=]"
        ]
        saved = _post_ids(me.get("bookmarked_post_ids"))
        # the marker and the [saved] tab read the same per-post flag
        for post in posts:
            post["bookmarked"] = 1 if int(post.get("id") or 0) in saved else 0
        visible = filter_posts(
            posts, self._filter, int(me.get("id") or 0), friends, saved
        )
        return search_posts(visible, self._search)

    async def _reload_all(
        self, select_id: int | None = None, flash: str | None = None
    ) -> None:
        db = self.app.db
        me = await db.get_user_by_id(self.app.operator["id"])
        if me is None:
            return
        # every reload is also this terminal's heartbeat
        await db.touch_presence(me["id"])
        posts = await db.list_posts()
        peers = await db.list_users(me["id"])
        self._posts = posts
        self._peers = peers
        self._unread = await self._unread_count(me["id"])
        self._alerts = await self._alert_count(me["id"])
        self._banned = await self._banned_count()
        self.app.set_operator(me)
        self._fingerprint = _fingerprint(
            me, posts, peers, self._unread, self._alerts, self._banned
        )
        self.query_one("#who", Static).update(self._who_text(me))
        await self.feed.load(self._visible(posts), select_id=select_id)
        await self._load_peers(peers)
        await self._sync_profile()
        if flash:
            self.flash(flash)
        else:
            self._set_keybar()

    async def _reload_posts(self, flash: str | None = None) -> None:
        db = self.app.db
        # refresh the operator first: [saved] markers and the saved filter are
        # rendered from the bookmark list this reload is about to show
        me = await db.get_user_by_id(self.app.operator["id"])
        if me is not None:
            self.app.set_operator(me)
        posts = await db.list_posts()
        self._posts = posts
        await self.feed.load(self._visible(posts))
        self._set_keybar()
        await self._sync_profile()
        if me is not None:
            self._unread = await self._unread_count(me["id"])
            self._alerts = await self._alert_count(me["id"])
            self._banned = await self._banned_count()
            self._peers = await db.list_users(me["id"])
            peers = self._peers
            self._fingerprint = _fingerprint(
                me, posts, peers, self._unread, self._alerts, self._banned
            )
        if flash:
            self.flash(flash)
        else:
            self._set_keybar()

    async def _refresh_social(self) -> None:
        db = self.app.db
        me = await db.get_user_by_id(self.app.operator["id"])
        if me is None:
            return
        self.app.set_operator(me)
        self._unread = await self._unread_count(me["id"])
        self._alerts = await self._alert_count(me["id"])
        peers = await db.list_users(me["id"])
        self._peers = peers
        await self._load_peers(peers)
        await self._sync_profile()
        self._banned = await self._banned_count()
        self._fingerprint = _fingerprint(
            me, await db.list_posts(), peers, self._unread, self._alerts, self._banned
        )

    # --------------------------------------------------------------- live sync

    def on_key(self, event: events.Key) -> None:
        """Any keypress means someone is here: poll at the full rate again."""
        self._note_activity()

    def _note_activity(self) -> None:
        """A keypress, post, reply or DM just happened."""
        self._last_activity = time.monotonic()
        if not self.is_mounted:
            return
        if self._sync_interval != SYNC_SECONDS or self._sync_timer is None:
            self._schedule_sync(SYNC_SECONDS)

    def _sync_delay(self) -> float:
        """8s while in use, 30s after a keyless minute, 60s after five."""
        return sync_delay(time.monotonic() - self._last_activity)

    def _schedule_sync(self, delay: float | None = None) -> None:
        """Queue the next sync, replacing any tick still waiting."""
        if self._sync_timer is not None:
            self._sync_timer.stop()
            self._sync_timer = None
        self._sync_interval = self._sync_delay() if delay is None else float(delay)
        self._sync_timer = self.set_timer(self._sync_interval, self._sync_tick)

    def _sync_tick(self) -> None:
        """Heartbeat: pull the shared feed, re-arming at the current cadence."""
        self._sync_timer = None
        self._schedule_sync()
        if self._syncing or not self.is_mounted:
            return
        if self.app.screen is not self:
            return  # a modal is open; never rebuild the feed under it
        self._syncing = True
        self.run_worker(self._sync_remote(), group="sync")

    async def _sync_remote(self) -> None:
        """Refresh, then touch the UI only when something actually changed."""
        try:
            db = self.app.db
            await db.refresh()
            me = await db.get_user_by_id(self.app.operator["id"])
            if me is None:
                return
            await db.touch_presence(me["id"])
            posts = await db.list_posts()
            peers = await db.list_users(me["id"])
            unread = await self._unread_count(me["id"])
            alerts = await self._alert_count(me["id"])
            banned = await self._banned_count()

            fingerprint = _fingerprint(
                me, posts, peers, unread, alerts, banned
            )
            if fingerprint == self._fingerprint:
                self._sync_error = None
                return

            selected = self.feed.current_post()
            select_id = selected["id"] if selected else None
            self._fingerprint = fingerprint
            self._sync_error = None
            self._posts = posts
            self._peers = peers
            self._unread = unread
            self._alerts = alerts
            self._banned = banned
            self.app.set_operator(me)
            self.query_one("#who", Static).update(self._who_text(me))
            await self.feed.load(self._visible(posts), select_id=select_id)
            await self._load_peers(peers)
            await self._sync_profile()
            self._set_keybar()
        except EnaidError as exc:
            message = str(exc)
            if message != self._sync_error:
                self._sync_error = message
                self.flash(f"sync: {message}")
        except Exception:
            pass  # a dropped sync must never take the app down
        finally:
            self._syncing = False

    async def _load_peers(self, peers: list[dict[str, Any]]) -> None:
        """Both peer panels exist; only one is shown per layout mode."""
        for panel in self.query(PeersPanel):
            await panel.load(peers)

    async def _sync_profile(self, post: dict[str, Any] | None = None) -> None:
        if post is None:
            post = self.feed.current_post()

        db = self.app.db
        if self._profile_user_id is not None:
            # a directory pick outranks both the feed cursor and `m`
            user = await db.get_user_by_id(self._profile_user_id)
        elif self._pinned_self or post is None:
            user = await db.get_user_by_id(self.app.operator["id"])
        else:
            user = await db.get_user_by_id(post["user_id"])

        if user is not None:
            stats = await db.profile_stats(user["id"])
            self.profile.show(user, stats)

    @on(FeedPanel.SelectionChanged)
    async def feed_selection_changed(self, event: FeedPanel.SelectionChanged) -> None:
        self._set_keybar()
        if self._profile_user_id is None and not self._pinned_self:
            await self._sync_profile(event.post)

    # --------------------------------------------------------------- actions

    def action_cursor_down(self) -> None:
        self.feed.step(1)

    def action_cursor_up(self) -> None:
        self.feed.step(-1)

    # ----------------------------------------------------------------- filters

    def action_cycle_filter(self) -> None:
        """`tab`: all -> program -> ascii -> random -> friends -> top -> all."""
        index = FILTERS.index(self._filter) if self._filter in FILTERS else 0
        self._set_filter(FILTERS[(index + 1) % len(FILTERS)])

    def action_pick_filter(self, name: str) -> None:
        """`1`-`6`: jump straight to one filter."""
        self._set_filter(name)

    @on(FeedTabs.Selected)
    def feed_tab_selected(self, event: FeedTabs.Selected) -> None:
        event.stop()
        self._set_filter(event.value)

    def _set_filter(self, name: str) -> None:
        name = name if name in FILTERS else "all"
        self._filter = name
        try:
            self.query_one(FeedTabs).set_value(name)
        except NoMatches:
            pass
        self.feed.set_filter(name)
        self.run_worker(self._apply_filter(), group="posts")

    async def _apply_filter(self) -> None:
        """Re-render the feed under the new filter, newest selection first."""
        try:
            posts = await self.app.db.list_posts()
        except EnaidError as exc:
            self.flash(f"filter: {exc}")
            return
        self._posts = posts
        visible = self._visible(posts)
        await self.feed.load(visible)
        self._set_keybar()
        await self._sync_profile()
        count = len(visible)
        self.flash(f"filter: {self._filter} // {count} post{'s' if count != 1 else ''}")

    def action_new_post(self) -> None:
        self.app.push_screen(NewPostModal(), self._after_new_post)

    def _after_new_post(self, result: dict[str, Any] | None) -> None:
        self._note_activity()
        if not result:
            return
        self.run_worker(self._publish_post(result), group="posts")

    async def _publish_post(self, result: dict[str, Any]) -> None:
        self._note_activity()
        try:
            await self.app.db.add_post(
                self.app.operator["id"],
                result["caption"],
                result["code"],
                result["language"],
            )
        except EnaidError as exc:
            self.flash(f"post failed: {exc}")
            return
        await self._reload_posts("post published")

    async def action_edit_profile(self) -> None:
        user = await self.app.db.get_user_by_id(self.app.operator["id"])
        if user is not None:
            self.app.push_screen(
                EditProfileModal(
                    user,
                    on_linked=self._github_linked,
                    on_delete=self._delete_account,
                ),
                self._after_edit_profile,
            )

    def _after_edit_profile(self, result: dict[str, Any] | None) -> None:
        self._note_activity()
        if not result:
            return
        self.run_worker(self._save_profile(result), group="profile")

    def _delete_account(self, passcode: str = "", totp_code: str | None = None) -> None:
        """The [ EDIT PROFILE ] card confirmed: erase this operator for good.

        The passcode (and the 2fa code when one is set) rides along: the relay
        deletes nothing on a session token alone.
        """
        self.run_worker(self._purge_account(passcode, totp_code), group="profile")

    async def _purge_account(self, passcode: str, totp_code: str | None) -> None:
        try:
            await self.app.db.delete_account(
                self.app.operator["id"], passcode=passcode, totp_code=totp_code
            )
        except (EnaidError, sqlite3.Error) as exc:
            self.flash(f"account not deleted: {exc}")
            return

        if self._sync_timer is not None:
            self._sync_timer.stop()
            self._sync_timer = None
        self.app.set_operator({})
        self.app.switch_screen(
            LoginScreen(notice="your account has been deleted")
        )

    def _github_linked(self, user: dict[str, Any]) -> None:
        """A link completed under the modal: rebuild so [gh] shows at once."""
        self.app.set_operator(user)
        self.run_worker(self._reload_after_link(), group="profile")

    async def _reload_after_link(self) -> None:
        selected = self.feed.current_post()
        select_id = selected["id"] if selected else None
        await self._reload_all(
            select_id=select_id, flash="github linked // [gh] earned"
        )

    async def _save_profile(self, result: dict[str, Any]) -> None:
        db = self.app.db
        fields: dict[str, Any] = {
            "bio": result["bio"],
            "ascii_avatar": result["ascii_avatar"],
            "accent_color": result["accent_color"],
            "status": result["status"],
        }
        if result.get("github_only") is not None:
            fields["github_only"] = result["github_only"]
        # the proof collected on the card, when the change needed one
        if result.get("passcode"):
            fields["passcode"] = result["passcode"]
        if result.get("totp_code"):
            fields["totp_code"] = result["totp_code"]
        try:
            await db.update_profile(self.app.operator["id"], **fields)
        except EnaidError as exc:
            self.flash(f"profile not saved: {exc}")
            return

        user = await db.get_user_by_id(self.app.operator["id"])
        if user is not None:
            self.app.set_operator(user)
        selected = self.feed.current_post()
        select_id = selected["id"] if selected else None
        await self._reload_all(select_id=select_id, flash="profile updated")

    def _focused_peer(self) -> dict[str, Any] | None:
        """The [ USERS ] row keys act on, while that panel has focus."""
        try:
            panel = self._peer_panel()
        except NoMatches:
            return None
        if not panel.has_focus:
            return None
        return panel.current_peer()

    async def action_friend(self) -> None:
        """`f`: friend the directory's selection, or the selected post's author."""
        peer = self._focused_peer()
        if peer is not None:
            await self._friend_with(
                int(peer["id"]), str(peer["username"]), "that user is you"
            )
            return

        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        await self._friend_with(
            int(post["user_id"]), str(post["username"]), "that post is yours"
        )

    async def _friend_with(
        self, user_id: int, handle: str, own_message: str
    ) -> None:
        if user_id == int(self.app.operator["id"]):
            self.flash(own_message)
            return

        try:
            result = await self.app.db.friend_action(
                self.app.operator["id"], user_id
            )
        except EnaidError as exc:
            self.flash(f"friend: {exc}")
            return
        messages = {
            "sent": f"friend request sent to @{handle}",
            "accepted": f"friend request from @{handle} accepted",
            "already": f"already friends with @{handle}",
            "pending": f"request to @{handle} already pending",
        }
        self.flash(messages.get(result, "no friendship change"))
        if result in ("sent", "accepted"):
            self.run_worker(self._refresh_social(), group="social")

    async def action_badges(self) -> None:
        """`b`: the badge grid for whoever's profile is showing."""
        db = self.app.db
        post = self.feed.current_post()
        if self._pinned_self or post is None:
            user = await db.get_user_by_id(self.app.operator["id"])
        else:
            user = await db.get_user_by_id(post["user_id"])
        if user is None:
            self.flash("no operator selected")
            return
        friends = await db.friend_count(user["id"])
        self.app.push_screen(BadgesModal(user, friends))

    async def action_my_profile(self) -> None:
        if self._profile_user_id is not None:
            # `m` is the way back from a directory pick
            self._profile_user_id = None
            self._pinned_self = True
        else:
            self._pinned_self = not self._pinned_self
        await self._sync_profile()
        if self._pinned_self:
            self.flash(f"profile pinned to @{self.app.operator['username']}")
        else:
            post = self.feed.current_post()
            if post is not None:
                self.flash(f"profile follows feed // @{post['username']}")
            else:
                self.flash("profile follows feed")

    def action_run_sandbox(self) -> None:
        """`v`: run the selected program in the remote, isolated sandbox."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        language = str(post.get("language") or "")
        if sandbox_language(language) is None:
            self.flash(f"run: {sanitize_text(language)} is not supported")
            return
        if not runnable_post(post):
            self.flash("that post has no code to run")
            return
        self.app.push_screen(SandboxRunnerModal(post))

    def action_delete_post(self) -> None:
        """Ask once, then remove the selected post from the shared feed."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        if post["user_id"] != self.app.operator["id"] and not is_moderator(
            self.app.operator
        ):
            self.flash("only the author or a moderator can delete that post")
            return
        post_id = post["id"]
        if not delete_needs_confirmation(self.app.user_settings()):
            # `confirm_delete` off: `d` removes the post in one keypress
            self._after_delete(True, post_id)
            return
        self.app.push_screen(
            ConfirmDeleteModal(post),
            lambda confirmed: self._after_delete(confirmed, post_id),
        )

    def _after_delete(self, confirmed: bool | None, post_id: int) -> None:
        self._note_activity()
        if not confirmed:
            self.flash("delete cancelled")
            return
        self.run_worker(self._delete_post(post_id), group="posts")

    async def _delete_post(self, post_id: int) -> None:
        try:
            await self.app.db.delete_post(self.app.operator["id"], post_id)
        except EnaidError as exc:
            self.flash(f"delete failed: {exc}")
            return
        await self._reload_posts("post deleted")

    def action_yank_code(self) -> None:
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        # clipboard text is pasted into shells: keep SGR colour, lose escapes
        code = sanitize_ansi(post["code_snippet"])
        self.app.copy_to_clipboard(code)
        lines = len(code.splitlines())

        # your own snippet still lands on the clipboard, but it never counts as
        # a yank for you or toward your own [yanked] badge
        if int(post["user_id"]) == int(self.app.operator["id"]):
            self.flash(
                f"your own post // {lines} lines -> clipboard (not counted)"
            )
            return

        # optimistic badge first: one bump per post per session, then the
        # backend's dedup table decides what the stored number really is
        post_id = int(post["id"])
        if post_id not in self._yanked:
            self._yanked.add(post_id)
            self.feed.update_yanks(post_id, int(post.get("yanks") or 0) + 1)
        self.flash(f"yanked @{post['username']} // {lines} lines -> clipboard")
        self.run_worker(self._sync_yank(post_id), group="yanks")

    async def _sync_yank(self, post_id: int) -> None:
        """Persist one yank in the background and adopt the stored count."""
        try:
            count = await self.app.db.yank_post(
                self.app.operator["id"], post_id
            )
        except EnaidError as exc:
            self.flash(f"yank not saved: {exc}")
            return
        self.feed.update_yanks(post_id, count)

    # --------------------------------------------------------- export + saves

    def action_save_post(self) -> None:
        """`s`: write the selected post into ``~/enaid_exports``."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        try:
            path = export_post(post)
        except OSError as exc:
            self.flash(f"save failed: {exc}")
            return
        self.flash(f"saved -> {export_display(path)}")

    async def action_toggle_bookmark(self) -> None:
        """`*`: add or remove the selected post in my private saved list."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        try:
            bookmarked = await self.app.db.toggle_bookmark(
                self.app.operator["id"], post["id"]
            )
        except EnaidError as exc:
            self.flash(f"bookmark: {exc}")
            return
        self._note_activity()
        verb = "bookmarked" if bookmarked else "bookmark removed"
        await self._reload_posts(
            f"{verb} // @{post['username']} post #{post['id']}"
        )

    # ------------------------------------------------------------------- pinned

    async def action_pin_post(self) -> None:
        """`p`: [owner]/[mod] pin/unpin of the selected post."""
        if not is_moderator(self.app.operator):
            self.flash("only an [owner] or [mod] can pin a post")
            return
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        try:
            pinned = await self.app.db.pin_post(
                self.app.operator["id"], post["id"]
            )
        except EnaidError as exc:
            self.flash(f"pin: {exc}")
            return
        await self._reload_posts(
            "post pinned to the top" if pinned else "post unpinned"
        )

    # -------------------------------------------------------------------- users

    def _peer_panel(self) -> PeersPanel:
        """Whichever directory is on screen: the dock replaces it when compact."""
        return self.query_one("#peers-dock" if self._compact else "#peers", PeersPanel)

    def action_focus_users(self) -> None:
        """`u`: move focus between the feed and the user directory."""
        try:
            panel = self._peer_panel()
        except NoMatches:
            return
        if panel.has_focus:
            self.feed.focus()
            self.flash("feed focused")
            return
        panel.focus()
        peer = panel.current_peer()
        if peer is not None:
            self.flash(f"users focused // @{peer['username']}")
        else:
            self.flash("users focused")

    @on(PeersPanel.Activated)
    async def peer_activated(self, event: PeersPanel.Activated) -> None:
        """Enter (or a click) on a directory row loads that operator."""
        event.stop()
        self._profile_user_id = int(event.peer["id"])
        self._pinned_self = False
        await self._sync_profile()
        self.flash(f"profile // @{event.peer['username']}")

    # ------------------------------------------------------------------- search

    def action_search(self) -> None:
        """`/`: open the compact live-search bar above the feed."""
        search = self.query_one("#feed-search", Input)
        search.display = True
        search.focus()

    @on(Input.Changed, "#feed-search")
    async def feed_search_changed(self, event: Input.Changed) -> None:
        """Every keystroke narrows the feed; no backend round trip needed."""
        event.stop()
        if event.value == self._search:
            return
        self._search = event.value
        await self.feed.load(self._visible(self._posts))
        self._set_keybar()

    @on(Input.Submitted, "#feed-search")
    def feed_search_submitted(self, event: Input.Submitted) -> None:
        """Enter keeps the term and gives the keyboard back to the feed."""
        event.stop()
        self.query_one("#feed-search", Input).display = False
        self.set_focus(self.feed)

    async def action_clear_search(self) -> None:
        """`esc`: drop the term, close the bar, and show the whole feed again."""
        search = self.query_one("#feed-search", Input)
        if not self._search and not search.display:
            return
        self._search = ""
        search.value = ""
        search.display = False
        self.set_focus(self.feed)
        await self.feed.load(self._visible(self._posts))
        self._set_keybar()

    def action_quit_app(self) -> None:
        self.app.exit()

    def action_logout(self) -> None:
        """`ctrl+l`: revoke this session and return to the login screen."""
        self.run_worker(self._logout(), group="logout")

    async def _logout(self) -> None:
        me = self.app.operator or {}
        try:
            if me.get("id"):
                await self.app.db.logout(int(me["id"]))
        except EnaidError as exc:
            # the token is dead locally either way; the relay may be offline
            self.flash(str(exc))
        if self._sync_timer is not None:
            self._sync_timer.stop()
            self._sync_timer = None
        self.app.operator = None
        self.app.switch_screen(LoginScreen("signed out"))

    # ------------------------------------------------------------------ flash

    def flash(self, message: str) -> None:
        bar = self.query_one("#keybar", Static)
        bar.update(Text(f">> {sanitize_text(message)}", style="reverse"))
        if self._flash_timer is not None:
            self._flash_timer.stop()
        self._flash_timer = self.set_timer(2.5, self._restore_keybar)

    def _restore_keybar(self) -> None:
        if self.is_mounted:
            self._set_keybar()

    # ------------------------------------------------------------------- v0.3

    def action_inspect_post(self) -> None:
        """`enter`: read the selected post in full, scrollable and untruncated."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        self.app.push_screen(
            PostViewerModal(post, self.app.operator or {}), self._after_inspect
        )

    def _after_inspect(self, choice: str | None) -> None:
        """The viewer hands back the one action pressed inside it."""
        self._note_activity()
        if choice == "yank":
            self.action_yank_code()
        elif choice == "save":
            self.action_save_post()
        elif choice == "run":
            self.action_run_sandbox()
        elif choice == "replies":
            self.action_reply()

    def action_reply(self) -> None:
        """`r`: open the selected post's [ REPLIES ] thread."""
        post = self.feed.current_post()
        if post is None:
            self.flash("no post selected")
            return
        self.app.push_screen(
            RepliesModal(post, self.app.operator or {}), self._after_replies
        )

    def _after_replies(self, changed: bool | None) -> None:
        self._note_activity()
        if changed:
            self.run_worker(self._reload_posts("replies updated"), group="replies")
        else:
            self._set_keybar()

    def action_inbox(self) -> None:
        """`i`: the two-pane private inbox."""
        self.app.push_screen(InboxModal(self.app.operator or {}), self._after_inbox)

    def _after_inbox(self, changed: bool | None) -> None:
        self._note_activity()
        self.run_worker(
            self._reload_all(flash="inbox updated" if changed else None),
            group="inbox",
        )

    def action_chat(self) -> None:
        """`c`: the live IRC room, [ CHAT ] #general.

        The room polls on its own while it is open, and stops the moment it is
        closed, so a terminal that is reading the feed costs nothing there.
        """
        self.app.push_screen(ChatModal(self.app.operator or {}), self._after_chat)

    def _after_chat(self, changed: bool | None = None) -> None:
        self._note_activity()
        if changed:
            self.run_worker(self._reload_posts(), group="chat")
        else:
            self._set_keybar()

    def action_mod(self) -> None:
        """`x`: the moderation console, open to the [owner] and [mod]s."""
        if not is_moderator(self.app.operator or {}):
            self.flash("only an [owner] or [mod] can open moderation")
            return
        self.app.push_screen(
            ModerationModal(self.app.operator or {}), self._after_mod
        )

    def _after_mod(self, changed: bool | None) -> None:
        self._note_activity()
        if changed:
            self.run_worker(
                self._reload_all(flash="moderation updated"), group="mod"
            )
        else:
            self._set_keybar()

    def action_shame(self) -> None:
        """`w`: the public [ WALL OF SHAME ] -- every signed-in operator reads it."""
        self.app.push_screen(WallOfShameModal(), self._after_shame)

    def _after_shame(self, _result: None = None) -> None:
        self._note_activity()
        self._set_keybar()

    # --------------------------------------------------------------- v0.4

    def action_alerts(self) -> None:
        """`a`: the [ ALERTS ] inbox; opening it marks everything read."""
        self.app.push_screen(
            AlertsModal(self.app.operator or {}), self._after_alerts
        )

    def _after_alerts(self, post_id: int | None) -> None:
        self._note_activity()
        self.run_worker(self._reload_after_alerts(post_id), group="alerts")

    async def _reload_after_alerts(self, post_id: int | None) -> None:
        """Repaint the footer, and jump the feed to the alert's post."""
        await self._reload_posts()
        self._fingerprint = None  # the read/unread state just moved
        if post_id:
            await self.feed.load(self._visible(self._posts), select_id=int(post_id))
            await self._sync_profile(self.feed.current_post())
            self.flash("jumped to alert")

    def action_theme(self) -> None:
        """`t`: cycle amber -> matrix -> cyber -> dracula -> mono, live."""
        name = self.app.cycle_theme()
        self.app.notify(f"theme: {name}", timeout=1.5)
        self._fingerprint = None
        self.run_worker(self._reload_all(), group="theme")

    def action_settings(self) -> None:
        """`o`: preferences, quick actions, the build, and log out."""
        self.app.push_screen(
            SettingsModal(
                self.app.user_settings(),
                themes=THEME_ORDER,
                on_apply=self.app.apply_user_settings,
                on_logout=self.action_logout,
                moderator=is_moderator(self.app.operator or {}),
            ),
            self._after_settings,
        )

    def _after_settings(self, action: str | None) -> None:
        """A quick action picked in [ SETTINGS ] runs its own screen hotkey."""
        name = SETTINGS_ACTIONS.get(str(action or ""))
        if name is None:
            return
        self._note_activity()
        self.run_worker(
            self.app.run_action(name, default_namespace=self), group="settings"
        )


class EnaidApp(App[None]):
    CSS_PATH = "enaid.tcss"
    TITLE = "enaid"

    def __init__(self, env_file: str | None = None) -> None:
        super().__init__()
        self.startup_error: str | None = None
        self.operator: dict[str, Any] | None = None
        self._theme_name = DEFAULT_THEME
        self._settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        try:
            self.db = configure(env_file=env_file)
        except EnaidError as exc:
            # misconfigured .env: keep the app usable and show the reason
            self.startup_error = str(exc)
            self.db = Database()

    def apply_theme(self, name: Any) -> str:
        """Switch every colour source to one palette and return its key.

        Textual's CSS variables follow ``self.theme``; the Rich colours the
        widgets build strings with live as module globals, so both are moved.
        """
        global ACCENT, BG, MUTED, PRIMARY, SURFACE, TEXT
        key = theme_key(name)
        palette = THEMES[key]
        self.theme = f"enaid-{key}"
        self._theme_name = key
        # widgets and main both read their own module globals at render time;
        # modals reads `widgets.*` directly, so it follows along for free.
        widgets_module.apply_palette(palette)
        PRIMARY = palette["primary"]
        ACCENT = palette["accent"]
        BG = palette["background"]
        SURFACE = palette["surface"]
        TEXT = palette["text"]
        MUTED = palette["muted"]
        self.refresh_theme()
        return key

    def refresh_theme(self) -> None:
        """Repaint every open screen in the palette `apply_theme` installed.

        Text holds the colour it was built with, so the panels have to rebuild
        their text instead of just invalidating the cache: this is what makes
        `t` and [ SETTINGS ] recolour an already-open [ PROFILE ], [ USERS ],
        [ FEED ] and both bars.
        """
        if not getattr(self, "is_running", False):
            return
        for screen in self.screen_stack:
            hook = getattr(screen, "refresh_theme", None)
            if callable(hook):
                hook()

    def cycle_theme(self) -> str:
        """Advance one palette, and remember the choice for next launch."""
        key = self.apply_theme(next_theme(getattr(self, "_theme_name", DEFAULT_THEME)))
        self._settings = save_settings({"theme": key})
        return key

    def user_settings(self) -> dict[str, Any]:
        """A copy of the live preferences, for the [ SETTINGS ] card."""
        return dict(self._settings)

    def apply_user_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Persist a settings patch and apply it to the running app."""
        self._settings = save_settings(settings)
        self.apply_theme(self._settings["theme"])
        widgets_module.set_animation_enabled(self._settings["animate_ascii"])
        self._apply_animation_preferences()
        return dict(self._settings)

    def _apply_animation_preferences(self) -> None:
        """Start or freeze the ASCII timers on whichever screen is showing."""
        if not self.is_running:
            return
        screen = self.screen
        if not isinstance(screen, MainScreen):
            return
        if self._settings.get("animate_ascii", True):
            screen.profile.resume_animation()
            screen.feed.resume_animation()
        else:
            screen.profile.freeze_animation()
            screen.feed.freeze_animation()

    async def on_mount(self) -> None:
        for name in THEME_ORDER:
            self.register_theme(build_theme(name))
        self._settings = load_settings()
        self.apply_theme(self._settings["theme"])
        widgets_module.set_animation_enabled(self._settings["animate_ascii"])
        try:
            await self.db.connect()
            await self.db.initialize()
        except EnaidError as exc:
            self.startup_error = str(exc)
        self.push_screen(LoginScreen())

    async def on_unmount(self) -> None:
        await self.db.close()

    def set_operator(self, user: dict[str, Any]) -> None:
        self.operator = user


def main(argv: list[str] | None = None) -> None:
    """Run the app; ``--env-file`` is the only file a login may be read from."""
    parser = argparse.ArgumentParser(prog="enaid", add_help=True)
    parser.add_argument(
        "--version",
        action="version",
        version=f"enaid v{APP_VERSION} (C) 2026 Pronotra Entertainment",
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        default=None,
        help="read configuration from this file instead of the package .env",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    EnaidApp(env_file=args.env_file).run()


if __name__ == "__main__":
    main()
