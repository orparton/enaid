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

"""Modal screens kept out of the widget file: the v0.4 [ ALERTS ] inbox.

``widgets.py`` predates v0.4 and is already the largest module in the app, so
the alerts screen lives here and is imported by ``main.py`` alongside the rest.
"""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Callable

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from ascii_anim import sanitize_ansi, sanitize_text
from db import EnaidError
import widgets
from widgets import APP_VERSION, ActionLabel

# What each alert kind reads as next to the actor's handle.
ALERT_VERBS = {
    "reply": "replied to your post",
    "yank": "yanked your post",
    "mention": "mentioned you",
    "friend": "friend request",
}


def alert_line(alert: dict[str, Any], selected: bool = False) -> Text:
    """One row of [ ALERTS ]: unread mark, actor, what happened, snippet."""
    unread = not int(alert.get("is_read") or 0)
    actor = sanitize_text(str(alert.get("actor_username") or "someone"))
    kind = str(alert.get("kind") or "")
    line = Text()
    line.append("> " if selected else "  ", style=widgets.PRIMARY)
    line.append("[!] " if unread else "[ ] ", style=widgets.PRIMARY if unread else widgets.MUTED)
    line.append(f"@{actor}", style=f"bold {widgets.TEXT}")
    line.append(f"  {ALERT_VERBS.get(kind, kind)}", style=widgets.MUTED)
    snippet = sanitize_text(str(alert.get("snippet") or ""))
    if snippet:
        line.append(f'  "{snippet}"', style=widgets.TEXT)
    when = sanitize_text(str(alert.get("created_at") or ""))[:16]
    if when:
        line.append(f"  {when}", style=widgets.MUTED)
    if int(alert.get("post_id") or 0):
        line.append("  [post]", style=widgets.PRIMARY)
    return line


class AlertRow(Static):
    """One clickable alert; clicking opens the post it points at."""

    def __init__(self, alert: dict[str, Any], selected: bool = False) -> None:
        super().__init__(alert_line(alert, selected), classes="alert-row")
        self.alert = alert
        self.selected = selected
        self.set_class(selected, "selected")

    def set_selected(self, selected: bool) -> None:
        if selected == self.selected:
            return
        self.selected = selected
        self.set_class(selected, "selected")
        self.update(alert_line(self.alert, selected))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.post_message(AlertsModal.Opened(self.alert))


class AlertsModal(ModalScreen[int | None]):
    """`[ ALERTS ]`: replies, yanks, mentions and friend requests.

    Opening the screen marks the caller's alerts read, and choosing one (enter
    or a click) closes with that alert's post id so the feed can jump to it.
    """

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("enter", "open_selected", "open", show=False),
        Binding("j", "cursor_down", "down", show=False),
        Binding("down", "cursor_down", "down", show=False),
        Binding("k", "cursor_up", "up", show=False),
        Binding("up", "cursor_up", "up", show=False),
    ]

    class Opened(Message):
        """One row asked for the post it references."""

        def __init__(self, alert: dict[str, Any]) -> None:
            super().__init__()
            self.alert = alert

    def __init__(self, me: dict[str, Any]) -> None:
        super().__init__()
        self.me = dict(me)
        self.changed = False
        self._alerts: list[dict[str, Any]] = []
        self._rows: list[AlertRow] = []
        self._index = 0

    @property
    def _me_id(self) -> int:
        return int(self.me.get("id") or 0)

    def compose(self) -> ComposeResult:
        with Vertical(id="alerts-modal", classes="modal"):
            yield Static(
                Text("replies, yanks, mentions and friend requests", style=widgets.MUTED),
                id="alerts-head",
            )
            yield VerticalScroll(id="alerts-list")
            yield Static(
                Text(
                    "j/k: browse   enter: open post   click: open   esc: close",
                    style=widgets.MUTED,
                ),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#alerts-modal", Vertical)
        box.border_title = Text("[ ALERTS ]")
        box.styles.border_title_color = widgets.ACCENT
        self.set_focus(None)
        self.run_worker(self._load(), group="alerts")

    # ------------------------------------------------------------------- data

    async def _load(self) -> None:
        db = self.app.db
        try:
            alerts = await db.list_alerts(self._me_id)
            if any(not int(alert.get("is_read") or 0) for alert in alerts):
                await db.mark_alerts_read(self._me_id)
                self.changed = True
                for alert in alerts:
                    alert["is_read"] = 1
        except EnaidError as exc:
            self._note(str(exc))
            return
        if not self.is_mounted:
            return
        self._alerts = list(alerts)
        await self._paint()

    async def _paint(self) -> None:
        listing = self.query_one("#alerts-list", VerticalScroll)
        await listing.remove_children()
        self._rows = []
        if not self._alerts:
            await listing.mount(
                Static(
                    Text("no alerts yet. post, reply and @mention away.", style=widgets.MUTED),
                    classes="alert-row",
                )
            )
            return
        self._index = max(0, min(self._index, len(self._alerts) - 1))
        self._rows = [
            AlertRow(alert, index == self._index)
            for index, alert in enumerate(self._alerts)
        ]
        await listing.mount_all(self._rows)

    def current_alert(self) -> dict[str, Any] | None:
        if 0 <= self._index < len(self._alerts):
            return self._alerts[self._index]
        return None

    def select(self, index: int) -> None:
        if not self._alerts:
            return
        index = max(0, min(len(self._alerts) - 1, int(index)))
        self._index = index
        for row_index, row in enumerate(self._rows):
            row.set_selected(row_index == index)
        if self._rows:
            self._rows[index].scroll_visible(animate=False)

    # --------------------------------------------------------------- actions

    def action_cursor_down(self) -> None:
        self.select(self._index + 1)

    def action_cursor_up(self) -> None:
        self.select(self._index - 1)

    def action_open_selected(self) -> None:
        alert = self.current_alert()
        if alert is not None:
            self._open(alert)

    def on_alerts_modal_opened(self, event: Opened) -> None:
        event.stop()
        self._open(event.alert)

    def _open(self, alert: dict[str, Any]) -> None:
        post_id = int(alert.get("post_id") or 0)
        if not post_id:
            self._note("that alert has no post attached")
            return
        self.dismiss(post_id)

    def action_close(self) -> None:
        self.dismiss(None)

    def _note(self, message: str) -> None:
        try:
            self.query_one(".modal-hint", Static).update(
                Text(f"[!] {sanitize_text(message)}", style=widgets.TEXT)
            )
        except Exception:  # pragma: no cover - the hint is best effort
            pass


# What the viewer's quick buttons hand back to the main screen; the screen
# then presses the matching hotkey, so the two paths never diverge.
VIEWER_ACTIONS = frozenset({"yank", "save", "run", "replies"})


class PostViewerModal(ModalScreen[str | None]):
    """`enter` on a feed card: the whole post, scrollable and untruncated.

    A card in [ FEED ] collapses after twelve lines, so this is where a long
    program or art post is actually read. The buttons and hotkeys both close
    the card with the name of one action; ``main`` performs it on the same
    selected post, which is what keeps `y`/`s`/`v` operating on the full body.
    """

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("y", "yank", "yank", show=False),
        Binding("s", "save", "save", show=False),
        Binding("v", "run", "run", show=False),
        Binding("r", "replies", "replies", show=False),
    ]

    def __init__(self, post: dict[str, Any], me: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.post = dict(post)
        self.me = dict(me or {})

    @property
    def code(self) -> str:
        """The stored body, always whole: the card's preview never writes back."""
        return str(self.post.get("code_snippet") or "")

    def compose(self) -> ComposeResult:
        caption = sanitize_text(str(self.post.get("caption") or "")).strip()
        with Vertical(id="viewer-modal", classes="modal"):
            yield Static(self._meta(), id="viewer-meta")
            yield Static(
                Text(caption, style=widgets.TEXT)
                if caption
                else Text("(no caption)", style=widgets.MUTED),
                id="viewer-caption",
            )
            with VerticalScroll(id="viewer-body"):
                yield Static(self._body(), id="viewer-code")
            with Horizontal(id="viewer-actions"):
                yield ActionLabel(
                    "[ yank (y) ]", widget_id="viewer-yank", classes="github-button"
                )
                yield ActionLabel(
                    "[ save file (s) ]",
                    widget_id="viewer-save",
                    classes="github-button",
                )
                yield ActionLabel(
                    "[ run sandbox (v) ]",
                    widget_id="viewer-run",
                    classes="github-button",
                )
                yield ActionLabel(
                    "[ replies (r) ]",
                    widget_id="viewer-replies",
                    classes="github-button",
                )
            yield Static(
                Text(
                    f"{len(self.code.splitlines())} lines   "
                    "esc: close   y: yank   s: save   v: run   r: replies",
                    style=widgets.MUTED,
                ),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#viewer-modal", Vertical)
        handle = sanitize_text(str(self.post.get("username") or "unknown"))
        box.border_title = Text(f"[ POST VIEWER // @{handle} ]")
        box.styles.border_title_color = widgets.ACCENT

    def _meta(self) -> Text:
        """Author, badges, tag and the counts a card shows, all in one line."""
        post = self.post
        line = Text()
        line.append(
            f"@{sanitize_text(str(post.get('username') or 'unknown'))}",
            style=f"bold {widgets.TEXT}",
        )
        line.append_text(
            widgets.badges_text({"badges": post.get("author_badges") or []})
        )
        line.append(f"  [{widgets.post_tag(post)}]", style=widgets.TEXT)
        line.append(f"  {widgets.yank_badge(post)}", style=widgets.MUTED)
        line.append(f"  {widgets.reply_badge(post)}", style=widgets.MUTED)
        when = sanitize_text(str(post.get("created_at") or ""))[:16]
        if when:
            line.append(f"  {when}", style=widgets.MUTED)
        if widgets.pinned(post):
            line.append("  [pinned]", style=f"bold {widgets.PRIMARY}")
        if int(post.get("bookmarked") or 0):
            line.append("  [saved]", style=f"bold {widgets.ACCENT}")
        return line

    def _body(self) -> Any:
        """The full body: art keeps its colour, code keeps its lexer."""
        if widgets.post_tag(self.post) == "ascii":
            return Text.from_ansi(sanitize_ansi(self.code))
        return widgets.code_syntax(
            self.code, str(self.post.get("language") or ""), wrap=True
        )

    @on(ActionLabel.Pressed)
    def _pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        choice = str(event.control.id or "").replace("viewer-", "", 1)
        if choice in VIEWER_ACTIONS:
            self.dismiss(choice)

    def action_yank(self) -> None:
        self.dismiss("yank")

    def action_save(self) -> None:
        self.dismiss("save")

    def action_run(self) -> None:
        self.dismiss("run")

    def action_replies(self) -> None:
        self.dismiss("replies")

    def action_close(self) -> None:
        self.dismiss(None)


def switch_label(value: Any) -> str:
    """`on` / `off` for one boolean preference."""
    return "on" if bool(value) else "off"


# The footer keeps only the daily keys, so the card carries the rest: a row of
# one-click shortcuts and the post/feed keys worth discovering. Each quick
# action closes the card and presses the matching hotkey on the main screen.
QUICK_ACTIONS = (
    ("edit", "[ edit profile (e) ]"),
    ("badges", "[ badges (b) ]"),
    ("users", "[ users directory (u) ]"),
    ("profile", "[ my profile (m) ]"),
    ("mod", "[ mod console (x) ]"),
)
POST_HOTKEYS = (
    ("enter", "inspect"),
    ("f", "friend"),
    ("s", "save"),
    ("*", "bookmark"),
    ("d", "delete"),
    ("v", "run"),
    ("t", "theme"),
)
# Only the [owner] and appointed [mod]s can pin.
MOD_HOTKEYS = (("p", "pin"),)
HOTKEYS_PER_LINE = 3
# Two buttons per row keeps every label inside the 76-column card.
ACTIONS_PER_ROW = 2


class SettingsModal(ModalScreen[str | None]):
    """`o`: quick actions, local preferences, the build, log out.

    It closes with the chosen quick action's name (or ``None``) so the main
    screen can press the matching hotkey once the card is out of the way.

    Every toggle is applied and written to ``config.json`` the moment it
    changes, so closing the card never loses a preference. ``on_apply`` is the
    app's own save hook: it normalises the patch, repaints the theme and
    starts or freezes the ASCII timers, then hands the result back.
    """

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("o", "close", "close", show=False),
        Binding("t", "cycle_theme", "theme", show=False),
        Binding("a", "toggle_animate", "animate", show=False),
        Binding("c", "toggle_confirm", "confirm", show=False),
        Binding("l", "logout", "logout", show=False),
        # the quick actions are clickable, and their keys work here too
        Binding("e", "go('edit')", "edit profile", show=False),
        Binding("b", "go('badges')", "badges", show=False),
        Binding("u", "go('users')", "users", show=False),
        Binding("m", "go('profile')", "my profile", show=False),
        Binding("x", "go('mod')", "mod console", show=False),
    ]

    def __init__(
        self,
        settings: dict[str, Any],
        *,
        themes: tuple[str, ...] | None = None,
        on_apply: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        on_logout: Callable[[], Any] | None = None,
        moderator: bool = False,
        version: str = APP_VERSION,
    ) -> None:
        super().__init__()
        self.settings = dict(settings or {})
        self.themes = tuple(themes or ())
        self.version = str(version)
        self.moderator = bool(moderator)
        self._on_apply = on_apply
        self._on_logout = on_logout

    # ------------------------------------------------------------------ render

    def compose(self) -> ComposeResult:
        with Vertical(id="settings-modal", classes="modal"):
            yield Static(
                Text(
                    "local preferences // ~/.config/enaid/config.json",
                    style=widgets.MUTED,
                ),
                id="settings-head",
            )
            yield ActionLabel(self._theme_label(), widget_id="settings-theme")
            yield ActionLabel(self._animate_label(), widget_id="settings-animate")
            yield ActionLabel(self._confirm_label(), widget_id="settings-confirm")
            yield Static(self._info_text(), id="settings-info")
            yield Static(
                Text("quick actions", style=widgets.MUTED), classes="settings-label"
            )
            actions = self._quick_actions()
            for start in range(0, len(actions), ACTIONS_PER_ROW):
                with Horizontal(classes="settings-actions"):
                    for target, label in actions[start : start + ACTIONS_PER_ROW]:
                        yield ActionLabel(label, widget_id=f"settings-go-{target}")
            yield Static(self._hotkeys_text(), id="settings-hotkeys")
            yield ActionLabel(
                "[ log out ]", widget_id="settings-logout", render_style=widgets.ACCENT
            )
            yield Static(
                Text(
                    "t: theme   a: animate ascii   c: confirm delete   "
                    "l: log out   esc: close",
                    style=widgets.MUTED,
                ),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#settings-modal", Vertical)
        box.border_title = Text("[ SETTINGS ]")
        box.styles.border_title_color = widgets.ACCENT
        self.query_one("#settings-hotkeys", Static).border_title = (
            "[ post & feed hotkeys ]"
        )
        self.set_focus(None)

    def _theme_label(self) -> str:
        return f"[ theme: {self.settings.get('theme', 'amber')} ]"

    def _animate_label(self) -> str:
        return f"[ animate ascii: {switch_label(self.settings.get('animate_ascii', True))} ]"

    def _confirm_label(self) -> str:
        return f"[ confirm delete: {switch_label(self.settings.get('confirm_delete', True))} ]"

    def _quick_actions(self) -> tuple[tuple[str, str], ...]:
        """The clickable shortcuts; the mod console exists only for moderators."""
        return tuple(
            (target, label)
            for target, label in QUICK_ACTIONS
            if target != "mod" or self.moderator
        )

    def _hotkeys_text(self) -> Text:
        """The post and feed keys the footer no longer has room for."""
        entries = list(POST_HOTKEYS)
        if self.moderator:
            entries.extend(MOD_HOTKEYS)
        out = Text()
        for index, (keys, label) in enumerate(entries):
            if index:
                out.append("\n" if index % HOTKEYS_PER_LINE == 0 else "  ")
            out.append(keys, style=f"bold {widgets.ACCENT}")
            out.append(":" + label, style=widgets.MUTED)
        return out

    def _info_text(self) -> Text:
        info = Text()
        info.append("build  ", style=widgets.MUTED)
        info.append(f"enaid v{self.version}", style=f"bold {widgets.TEXT}")
        return info

    def _paint(self) -> None:
        """Relabel the toggles after a change; safe before the card mounts."""
        if not self.is_mounted:
            return
        for widget_id, label in (
            ("settings-theme", self._theme_label()),
            ("settings-animate", self._animate_label()),
            ("settings-confirm", self._confirm_label()),
        ):
            try:
                button = self.query_one(f"#{widget_id}", ActionLabel)
            except Exception:  # pragma: no cover - the card is still mounting
                continue
            button.label = label
            button.refresh()
        try:
            self.query_one("#settings-info", Static).update(self._info_text())
        except Exception:  # pragma: no cover - the card is still mounting
            pass
        # a live theme change repaints the card's own frame and accent
        try:
            box = self.query_one("#settings-modal", Vertical)
            box.styles.border_title_color = widgets.ACCENT
        except Exception:  # pragma: no cover - the card is still mounting
            pass
        try:
            logout = self.query_one("#settings-logout", ActionLabel)
            logout.render_style = widgets.ACCENT
            logout.refresh()
        except Exception:  # pragma: no cover - the card is still mounting
            pass
        try:
            keys = self.query_one("#settings-hotkeys", Static)
            keys.styles.border_title_color = widgets.ACCENT
            keys.update(self._hotkeys_text())
        except Exception:  # pragma: no cover - the card is still mounting
            pass

    def refresh_theme(self) -> None:
        """A palette switch under the open card repaints its own frame."""
        self._paint()

    # --------------------------------------------------------------- toggles

    def _commit(self) -> None:
        """Hand the whole settings dict to the app, which saves and applies it."""
        if self._on_apply is not None:
            updated = self._on_apply(dict(self.settings))
            if isinstance(updated, dict):
                self.settings = updated
        self._paint()

    def action_toggle_animate(self) -> None:
        self.settings["animate_ascii"] = not bool(
            self.settings.get("animate_ascii", True)
        )
        self._commit()

    def action_toggle_confirm(self) -> None:
        self.settings["confirm_delete"] = not bool(
            self.settings.get("confirm_delete", True)
        )
        self._commit()

    def action_cycle_theme(self) -> None:
        current = str(self.settings.get("theme", "amber"))
        if self.themes:
            index = self.themes.index(current) if current in self.themes else 0
            self.settings["theme"] = self.themes[(index + 1) % len(self.themes)]
        self._commit()

    @on(ActionLabel.Pressed)
    def settings_control_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        control_id = str(getattr(event.control, "id", "") or "")
        actions = {
            "settings-theme": self.action_cycle_theme,
            "settings-animate": self.action_toggle_animate,
            "settings-confirm": self.action_toggle_confirm,
            "settings-logout": self.action_logout,
        }
        action = actions.get(control_id)
        if action is not None:
            action()
            return
        prefix = "settings-go-"
        if control_id.startswith(prefix):
            self.action_go(control_id[len(prefix) :])

    # ---------------------------------------------------------------- actions

    def action_logout(self) -> None:
        """`l`: close the card first, then revoke the session behind it."""
        callback = self._on_logout
        self.dismiss(None)
        if callback is not None:
            self.call_later(callback)

    def action_go(self, target: str) -> None:
        """Close the card so the main screen can press that quick action's key."""
        if target == "mod" and not self.moderator:
            return
        self.dismiss(target)

    def action_close(self) -> None:
        self.dismiss(None)


# --------------------------------------------------------------- two-factor

BACKUP_HINT = (
    "each backup code signs you in once, and they are never shown again"
)


def grouped_secret(secret: str, size: int = 4) -> str:
    """The base32 key in readable groups, so a hand can type it into an app."""
    clean = re.sub(r"[^A-Z2-7]", "", sanitize_text(str(secret or "")).upper())
    return " ".join(clean[i : i + size] for i in range(0, len(clean), size))


def backup_codes_text(codes: list[str]) -> Text:
    """The five codes, numbered, with the one line that makes them matter."""
    out = Text()
    out.append("backup codes\n", style=f"bold {widgets.ACCENT}")
    for index, code in enumerate(codes, start=1):
        out.append(f"  {index}. {code}", style=widgets.TEXT)
        if index < len(codes):
            out.append("\n")
    out.append(f"\n\n{BACKUP_HINT}", style=widgets.MUTED)
    return out


class SetupTotpModal(ModalScreen[dict[str, Any] | None]):
    """[ SETUP 2FA ]: prove the secret with one code, then keep five backups.

    The secret is shown as a grouped base32 key plus the otpauth:// URI any
    authenticator can import. No QR bitmap is drawn: a terminal has no camera,
    and a block-art QR is unusable at 80 columns.
    """

    BINDINGS = [
        Binding("escape", "cancel", "close", show=False),
        Binding("ctrl+s", "confirm", "activate", show=False),
    ]

    def __init__(
        self,
        user_id: int,
        secret: str,
        uri: str = "",
        *,
        passcode: str = "",
        totp_code: str | None = None,
    ) -> None:
        super().__init__()
        self.user_id = int(user_id)
        self.secret = secret
        self.uri = uri
        # the proof the card collected before it asked for the secret: the
        # relay requires it again when the second factor is confirmed
        self.passcode = passcode
        self.totp_code = totp_code
        self._codes: list[str] = []
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="totp-modal", classes="modal"):
            yield Static(
                Text(
                    "add this key to any authenticator app, then type the code it shows",
                    style=widgets.MUTED,
                ),
                id="totp-lead",
            )
            yield Static(
                Text(grouped_secret(self.secret), style=f"bold {widgets.TEXT}"),
                id="totp-key",
            )
            yield Static(Text(self.uri, style=widgets.MUTED), id="totp-uri")
            yield Static(Text("2fa code", style=widgets.MUTED), classes="field-label")
            yield Input(
                placeholder="123456",
                max_length=12,
                id="totp-code",
                classes="compact-input",
            )
            with Horizontal(id="totp-actions"):
                yield ActionLabel("[ activate 2fa ]", widget_id="totp-confirm")
                yield ActionLabel("[ copy backup codes ]", widget_id="totp-copy")
            yield Static("", id="totp-backup")
            yield Static(
                Text("enter: activate   esc: close", style=widgets.MUTED),
                id="totp-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#totp-modal", Vertical)
        box.border_title = Text("[ SETUP 2FA ]")
        box.styles.border_title_color = widgets.ACCENT
        self.query_one("#totp-code", Input).focus()

    def _notice(self, message: str, *, error: bool = False) -> None:
        prefix = "[!] " if error else "[+] "
        self.query_one("#totp-hint", Static).update(
            Text(prefix + message, style=widgets.ACCENT if error else widgets.MUTED)
        )

    @on(Input.Submitted, "#totp-code")
    def code_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_confirm()

    @on(ActionLabel.Pressed, "#totp-confirm")
    def confirm_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self.action_confirm()

    @on(ActionLabel.Pressed, "#totp-copy")
    def copy_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self._copy_codes()

    def action_confirm(self) -> None:
        """First press activates, the next one closes the card."""
        if self._codes:
            self.dismiss({"totp_enabled": 1, "backup_codes": self._codes})
            return
        self.run_worker(self._confirm(), group="totp")

    async def _confirm(self) -> None:
        if self._busy:
            return
        code = self.query_one("#totp-code", Input).value.strip()
        if not code:
            self._notice("type the 6-digit code your app shows", error=True)
            return

        self._busy = True
        try:
            result = await self.app.db.confirm_totp_setup(
                self.user_id,
                code,
                passcode=self.passcode,
                totp_code=self.totp_code,
            )
        except (EnaidError, sqlite3.Error) as exc:
            self._notice(str(exc), error=True)
            return
        finally:
            self._busy = False

        codes = [str(item) for item in result.get("backup_codes") or []]
        self._codes = codes
        self.query_one("#totp-backup", Static).update(backup_codes_text(codes))
        self.query_one("#totp-code", Input).disabled = True
        self._notice("2fa is on // press enter to close")
        self._copy_codes()

    def _copy_codes(self) -> None:
        """Codes shown once are worth one clipboard press."""
        if not self._codes:
            self._notice("activate 2fa first: there are no codes yet", error=True)
            return
        try:
            self.app.copy_to_clipboard("\n".join(self._codes))
        except Exception:  # pragma: no cover - a terminal without a clipboard
            self._notice("no clipboard here // copy the codes by hand", error=True)
            return
        self._notice("backup codes copied to the clipboard")

    def action_cancel(self) -> None:
        # closing after activation still reports it, so the card behind updates
        if self._codes:
            self.dismiss({"totp_enabled": 1, "backup_codes": self._codes})
        else:
            self.dismiss(None)


class DisableTotpModal(ModalScreen[dict[str, Any] | None]):
    """[ DISABLE 2FA ]: one current code, or one backup code, turns it off."""

    BINDINGS = [Binding("escape", "cancel", "close", show=False)]

    def __init__(self, user_id: int) -> None:
        super().__init__()
        self.user_id = int(user_id)
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="totp-modal", classes="modal"):
            yield Static(
                Text(
                    "2fa is on for this handle: a current code (or a backup code) turns it off",
                    style=widgets.MUTED,
                ),
                id="totp-lead",
            )
            yield Static(Text("2fa code", style=widgets.MUTED), classes="field-label")
            yield Input(
                placeholder="123456 or a backup code",
                max_length=12,
                id="totp-code",
                classes="compact-input",
            )
            with Horizontal(id="totp-actions"):
                yield ActionLabel("[ disable 2fa ]", widget_id="totp-confirm")
            yield Static(
                Text("enter: disable   esc: close", style=widgets.MUTED),
                id="totp-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#totp-modal", Vertical)
        box.border_title = Text("[ DISABLE 2FA ]")
        box.styles.border_title_color = widgets.ACCENT
        self.query_one("#totp-code", Input).focus()

    def _notice(self, message: str) -> None:
        self.query_one("#totp-hint", Static).update(
            Text("[!] " + message, style=widgets.ACCENT)
        )

    @on(Input.Submitted, "#totp-code")
    def code_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.run_worker(self._disable(), group="totp")

    @on(ActionLabel.Pressed, "#totp-confirm")
    def confirm_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        self.run_worker(self._disable(), group="totp")

    async def _disable(self) -> None:
        if self._busy:
            return
        code = self.query_one("#totp-code", Input).value.strip()
        if not code:
            self._notice("a current code is required to turn 2fa off")
            return

        self._busy = True
        try:
            await self.app.db.disable_totp(self.user_id, code)
        except (EnaidError, sqlite3.Error) as exc:
            self._notice(str(exc))
            return
        finally:
            self._busy = False
        self.dismiss({"totp_enabled": 0})

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------- chat
#
# The room polls only while it is the active, focused screen: every poll is a
# Turso read, and a closed or idle modal must cost nothing. A slow relay cannot
# stack reads either, because a poll that is still in flight skips its turn.

CHAT_POLL_SECONDS = 2.5
CHAT_IDLE_SECONDS = 60


def chat_poll_delay(idle_for: float) -> float:
    """Seconds between chat polls, stretched once nobody is typing."""
    if idle_for >= CHAT_IDLE_SECONDS:
        return CHAT_POLL_SECONDS * 4
    return CHAT_POLL_SECONDS


def chat_should_poll(active: bool, in_flight: bool) -> bool:
    """Whether a poll may start: the room is open and no read is in flight."""
    return bool(active) and not bool(in_flight)


class ChatModal(ModalScreen[bool]):
    """`c`: the retro IRC room, [ CHAT ] #general.

    The log is incremental: the first read takes the newest fifty rows, and
    every later read sends the newest id it rendered, so a poll reads only the
    handful of lines nobody has seen instead of the whole table.
    """

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("q", "close", "close", show=False),
        Binding("pageup", "scroll_up", "up", show=False),
        Binding("pagedown", "scroll_down", "down", show=False),
    ]

    def __init__(self, me: dict[str, Any]) -> None:
        super().__init__()
        self.me = dict(me or {})
        self.changed = False
        self._timer: Any = None
        self._polling = False
        self._since = 0
        self._seen: set[int] = set()
        self._lines = 0
        self._online: list[dict[str, Any]] = []
        self._last_activity = time.monotonic()

    @property
    def _me_id(self) -> int:
        return int(self.me.get("id") or 0)

    def compose(self) -> ComposeResult:
        with Vertical(id="chat-modal", classes="modal"):
            with Horizontal(id="chat-body"):
                yield VerticalScroll(id="chat-log")
                with Vertical(id="chat-side"):
                    yield Static(
                        Text("active", style=widgets.MUTED), id="chat-users-head"
                    )
                    yield VerticalScroll(id="chat-users")
            yield Input(
                placeholder="> message, /me waves, /help",
                id="chat-input",
                max_length=284,
                classes="compact-input",
            )
            yield Static(
                Text(
                    "enter: send   esc: back to feed   /help: commands",
                    style=widgets.MUTED,
                ),
                id="chat-hint",
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#chat-modal", Vertical)
        box.border_title = Text("[ CHAT ] #general")
        box.styles.border_title_color = widgets.ACCENT
        self.query_one("#chat-input", Input).focus()
        self._timer = self.set_interval(CHAT_POLL_SECONDS, self._tick)
        self.run_worker(self._poll(), group="chat")

    def on_unmount(self) -> None:
        self._pause()

    def _pause(self) -> None:
        """Stop the timer: nothing polls a room nobody is looking at."""
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def on_screen_suspend(self, event: events.ScreenSuspend) -> None:
        self._pause()

    def on_screen_resume(self, event: events.ScreenResume) -> None:
        if self._timer is None:
            self._timer = self.set_interval(CHAT_POLL_SECONDS, self._tick)
        self.run_worker(self._poll(), group="chat")

    def _active(self) -> bool:
        """True only while this room is the screen in front of the user."""
        try:
            return bool(self.is_mounted) and self.app.screen is self
        except Exception:  # pragma: no cover - a shutting-down app
            return False

    def on_key(self, event: events.Key) -> None:
        self._last_activity = time.monotonic()

    def _idle_for(self) -> float:
        return time.monotonic() - self._last_activity

    def _tick(self) -> None:
        """The 2.5s beat: poll only while open, focused and recently used."""
        if not chat_should_poll(self._active(), self._polling):
            return
        if self._idle_for() >= CHAT_IDLE_SECONDS:
            return  # open but untouched: no read, no bill
        self.run_worker(self._poll(), group="chat")

    # ------------------------------------------------------------------- data

    async def _poll(self) -> None:
        if self._polling or not self.is_mounted:
            return
        self._polling = True
        try:
            db = self.app.db
            since = self._since
            snapshot = await db.chat_snapshot(since or None)
            messages = self._clean(snapshot.get("messages"))
            if since and messages and int(messages[0].get("id") or 0) > since + 1:
                # the window moved past this buffer, so appending would leave a
                # silent hole where the pruned lines were: start the log again
                await self._clear_log()
                snapshot = await db.chat_snapshot(None)
                messages = self._clean(snapshot.get("messages"))
            await self._adopt(messages, snapshot.get("online"))
            newest = int(snapshot.get("last_id") or 0)
            if newest > self._since:
                self._since = newest
        except EnaidError as exc:
            self._note(str(exc))
        except Exception:
            pass  # a dropped poll must never take the room down
        finally:
            self._polling = False

    @staticmethod
    def _clean(rows: Any) -> list[dict[str, Any]]:
        return [row for row in rows or [] if isinstance(row, dict)]

    async def _adopt(
        self,
        messages: list[dict[str, Any]],
        online: Any = None,
    ) -> None:
        """Append the lines this buffer has not shown, then refresh presence."""
        if online is not None:
            await self._paint_online(self._clean(online))
        fresh = [
            message
            for message in messages
            if int(message.get("id") or 0) not in self._seen
        ]
        if not fresh:
            return
        try:
            log = self.query_one("#chat-log", VerticalScroll)
        except Exception:  # pragma: no cover - the room just closed
            return
        await log.mount_all(
            [
                Static(widgets.chat_line_text(message), classes="chat-line")
                for message in fresh
            ]
        )
        self._seen.update(int(message.get("id") or 0) for message in fresh)
        self._since = max(
            [self._since] + [int(message.get("id") or 0) for message in fresh]
        )
        self._lines += len(fresh)
        await self._trim(log)
        log.scroll_end(animate=False)

    async def _trim(self, log: VerticalScroll) -> None:
        """Keep the pane bounded: the room is a window, the buffer is too."""
        while self._lines > widgets.CHAT_MAX_LINES:
            children = list(log.children)
            if not children:
                self._lines = 0
                return
            await children[0].remove()
            self._lines -= 1

    async def _paint_online(self, online: list[dict[str, Any]]) -> None:
        self._online = online
        try:
            self.query_one("#chat-users-head", Static).update(
                Text(f"active ({len(online)})", style=widgets.MUTED)
            )
            listing = self.query_one("#chat-users", VerticalScroll)
        except Exception:  # pragma: no cover - the room just closed
            return
        await listing.remove_children()
        if not online:
            await listing.mount(
                Static(Text("nobody", style=widgets.MUTED), classes="chat-online")
            )
            return
        await listing.mount_all(
            [
                Static(widgets.chat_online_text(entry), classes="chat-online")
                for entry in online
            ]
        )

    async def _clear_log(self) -> None:
        self._seen = set()
        self._lines = 0
        self._since = 0
        try:
            await self.query_one("#chat-log", VerticalScroll).remove_children()
        except Exception:  # pragma: no cover - the room just closed
            pass

    # ---------------------------------------------------------- input / slash

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        value = str(event.value or "").strip()
        event.input.value = ""
        if value:
            await self._command(value)

    async def _command(self, value: str) -> None:
        self._last_activity = time.monotonic()
        lowered = value.lower()
        if lowered in ("/help", "/?", "?"):
            for name, what in widgets.CHAT_HELP:
                await self._append_notice(f"{name}  {what}")
            return
        if lowered == "/clear":
            await self._clear_log()
            await self._append_notice("chat cleared")
            return
        if lowered == "/users":
            names = ", ".join(f"@{entry['username']}" for entry in self._online)
            await self._append_notice(names or "nobody is active")
            return
        if lowered == "/del" or lowered.startswith("/del "):
            await self._delete(value[4:].strip())
            return
        await self._send(value)

    async def _send(self, value: str) -> None:
        try:
            message = await self.app.db.send_chat(self._me_id, value)
        except EnaidError as exc:
            await self._append_notice(str(exc))
            return
        self.changed = True
        if message:
            await self._adopt([message])

    async def _delete(self, argument: str) -> None:
        """`/del <id>`: the backend decides who may remove a line."""
        try:
            message_id = int(argument)
        except (TypeError, ValueError):
            await self._append_notice("usage: /del <id>")
            return
        if message_id <= 0:
            await self._append_notice("usage: /del <id>")
            return
        try:
            await self.app.db.delete_chat_message(self._me_id, message_id)
        except EnaidError as exc:
            await self._append_notice(str(exc))
            return
        self.changed = True
        await self._append_notice(f"deleted #{message_id}")
        await self._clear_log()
        await self._poll()

    # ----------------------------------------------------------------- output

    async def _append_notice(self, message: str) -> None:
        try:
            log = self.query_one("#chat-log", VerticalScroll)
        except Exception:  # pragma: no cover - the room just closed
            return
        await log.mount(
            Static(widgets.chat_notice_text(message), classes="chat-line")
        )
        self._lines += 1
        await self._trim(log)
        log.scroll_end(animate=False)

    def _note(self, message: str) -> None:
        try:
            self.query_one("#chat-hint", Static).update(
                Text("[!] " + sanitize_text(message), style=widgets.TEXT)
            )
        except Exception:  # pragma: no cover - the hint is best effort
            pass

    def action_scroll_up(self) -> None:
        self.query_one("#chat-log", VerticalScroll).scroll_page_up(animate=False)

    def action_scroll_down(self) -> None:
        self.query_one("#chat-log", VerticalScroll).scroll_page_down(animate=False)

    def action_close(self) -> None:
        self._pause()
        self.dismiss(self.changed)
