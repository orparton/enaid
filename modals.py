"""Modal screens kept out of the widget file: the v0.4 [ ALERTS ] inbox.

``widgets.py`` predates v0.4 and is already the largest module in the app, so
the alerts screen lives here and is imported by ``main.py`` alongside the rest.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Static

from ascii_anim import sanitize_text
from db import EnaidError
from widgets import AMBER, MUTED, TEXT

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
    line.append("> " if selected else "  ", style=AMBER)
    line.append("[!] " if unread else "[ ] ", style=AMBER if unread else MUTED)
    line.append(f"@{actor}", style=f"bold {TEXT}")
    line.append(f"  {ALERT_VERBS.get(kind, kind)}", style=MUTED)
    snippet = sanitize_text(str(alert.get("snippet") or ""))
    if snippet:
        line.append(f'  "{snippet}"', style=TEXT)
    when = sanitize_text(str(alert.get("created_at") or ""))[:16]
    if when:
        line.append(f"  {when}", style=MUTED)
    if int(alert.get("post_id") or 0):
        line.append("  [post]", style=AMBER)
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
                Text("replies, yanks, mentions and friend requests", style=MUTED),
                id="alerts-head",
            )
            yield VerticalScroll(id="alerts-list")
            yield Static(
                Text(
                    "j/k: browse   enter: open post   click: open   esc: close",
                    style=MUTED,
                ),
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        box = self.query_one("#alerts-modal", Vertical)
        box.border_title = Text("[ ALERTS ]")
        box.styles.border_title_color = AMBER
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
                    Text("no alerts yet. post, reply and @mention away.", style=MUTED),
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
                Text(f"[!] {sanitize_text(message)}", style=TEXT)
            )
        except Exception:  # pragma: no cover - the hint is best effort
            pass
