"""Widgets and modal screens for enaid: profile, peers, feed and editors."""

from __future__ import annotations

import re
import sqlite3
import webbrowser
from collections import OrderedDict
from typing import Any, Callable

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
    GITHUB_VERIFY_URL,
    MAX_DM,
    MAX_REPLY,
    EnaidError,
    badge_progress,
    github_device_start,
    github_device_wait,
    is_owner,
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

BG = "#0c0c0c"
SURFACE = "#141414"
TEXT = "#d4d4d4"
MUTED = "#4a4a4a"
AMBER = "#ffb000"
DANGER = "#ff5f5f"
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

ENAID_EDITOR_THEME = TextAreaTheme(
    name="enaid",
    base_style=Style(color=TEXT, bgcolor=BG),
    gutter_style=Style(color=MUTED, bgcolor=BG),
    cursor_style=Style(color=BG, bgcolor=AMBER),
    cursor_line_style=Style(bgcolor=SURFACE),
    cursor_line_gutter_style=Style(color=TEXT, bgcolor=SURFACE),
    selection_style=Style(color=BG, bgcolor=TEXT),
    bracket_matching_style=Style(color=AMBER, underline=True),
    syntax_styles={
        "keyword": Style(color="#d7af5f"),
        "string": Style(color="#87af87"),
        "comment": Style(color=MUTED, italic=True),
        "function": Style(color="#87afd7"),
        "type": Style(color="#afaf87"),
        "number": Style(color="#d78787"),
        "operator": Style(color=TEXT),
        "variable": Style(color=TEXT),
    },
)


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


def display_bio(bio: str | None) -> str:
    """The bio as the UI shows it: the retired signup placeholder reads blank."""
    text = sanitize_text(bio).strip()
    return "" if text == LEGACY_BIO else text


def short_status(status: str, limit: int = PEER_STATUS_MAX) -> str:
    """Collapse a status to one line, elided if it exceeds the row budget."""
    text = " ".join(sanitize_text(status).split())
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
FILTERS = ("all", "program", "ascii", "random", "friends", "top")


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
) -> list[dict[str, Any]]:
    """The feed as one filter sees it.

    ``all`` keeps the backend's newest-first order, ``top`` re-sorts by the
    persisted yank count, and ``friends`` is accepted friends plus your own
    posts. Whatever the filter, a pinned post that survives it sits on top.
    An unknown name falls back to ``all`` rather than showing nothing.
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


def frames_from_file(raw: str) -> tuple[tuple[tuple[str, ...], ...], str]:
    """Load frames from a typed path. Returns (frames, error message)."""
    path = raw.strip().strip("\"'")
    if not path:
        return (), "enter a .js or .txt path first"
    try:
        frames = read_frames(path)
    except OSError:
        return (), f"cannot read {path}"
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


def code_syntax(code: str, language: str) -> Syntax:
    """Highlight a snippet, falling back to plain text for unknown lexers."""
    source = sanitize_text(code).rstrip("\n")
    lexer = sanitize_text(language).strip().lower() or "text"
    try:
        return Syntax(
            source,
            lexer,
            theme="ansi_dark",
            line_numbers=True,
            word_wrap=False,
            background_color=BG,
            padding=0,
        )
    except Exception:
        return Syntax(
            source,
            "text",
            theme="ansi_dark",
            line_numbers=True,
            word_wrap=False,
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
            line.append(f"[{name}]", style=f"bold {AMBER}" if active else MUTED)
            self._spans.append((start, len(line.plain), name))
        return line

    def set_value(self, value: str) -> None:
        """Move the highlight without echoing a message back to the screen."""
        value = value if value in FILTERS else "all"
        if value == self.value:
            return
        self.value = value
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


class ProfilePanel(VerticalScroll):
    """Large ASCII portrait + identity card for the inspected operator.

    The portrait is sized to the visible box so the whole artwork stays inside
    the border; a long bio still scrolls instead of being cropped.
    """

    # handle line, status line, badge line, bio line, and the gap above them
    META_ROWS = 5

    def __init__(self) -> None:
        super().__init__(id="profile")
        self._timer: Any = None
        self._paused = False
        self._animated = False
        self._animation: AsciiAnimation | None = None

    def compose(self) -> ComposeResult:
        yield AnimatedArtView(widget_id="profile-art", classes="profile-art", rows=14)
        yield Static("", id="profile-meta")

    def on_mount(self) -> None:
        self.border_title = Text("[ PROFILE ]")

    def show(self, user: dict[str, Any], friend_count: int) -> None:
        accent = user["accent_color"] if HEX_RE.match(user["accent_color"]) else MUTED
        handle = sanitize_text(user["username"])
        status = sanitize_text(user["status"]) or "offline"
        title = Text(f"[ PROFILE // @{handle} ]")
        title.append_text(badges_text(user, limit=COMPACT_BADGES))
        self.border_title = title
        self.styles.border = ("solid", accent)
        self.styles.border_title_color = accent

        art = self.query_one("#profile-art", AnimatedArtView)
        animation = parse_animation(user["ascii_avatar"])
        if animation is None:
            # unknown placeholder: show the stored text, sanitized on build
            rows = tuple((user["ascii_avatar"] or "").splitlines())
            animation = AsciiAnimation("flipbook", "static", frames=(rows,))
        self._animation = animation
        art.set_animation(animation, rows=self._art_rows(animation), accent=accent)
        self._sync_timer(animation)

        meta = Text()
        meta.append(f"@{handle}", style=f"bold {accent}")
        meta.append("\n")
        online = status == "online"
        meta.append(status_tag(status), style=TEXT if online else MUTED)
        meta.append(f" {status}", style=MUTED)
        meta.append("   ")
        meta.append("[=]", style=MUTED)
        meta.append(f" {friend_count} friends", style=TEXT)
        meta.append("\n")
        if badge_names(user):
            # every earned badge, in full, each in its own tier colour
            meta.append_text(badges_text(user))
            meta.append("\n")
        meta.append(display_bio(user["bio"]), style=TEXT)
        self.query_one("#profile-meta", Static).update(meta)
        self.scroll_home(animate=False)

    # ----------------------------------------------------------- animation

    def _art_rows(self, animation: AsciiAnimation) -> int:
        """Rows the portrait may use: the whole box, minus the identity card.

        Keeping the viewport inside the card is what stops an oversized
        portrait from being cut off at the bottom border.
        """
        natural = min(24, animation.rows)
        content = self.content_size.height
        if content <= 0:
            return natural
        meta = self.META_ROWS
        try:
            measured = self.query_one("#profile-meta", Static).outer_size.height
        except NoMatches:
            measured = 0
        if measured > 0:
            meta = measured
        return max(6, min(natural, content - meta))

    def on_resize(self) -> None:
        animation = self._animation
        if animation is None:
            return
        try:
            art = self.query_one("#profile-art", AnimatedArtView)
        except NoMatches:
            return
        art.set_rows(self._art_rows(animation))

    def _sync_timer(self, animation: AsciiAnimation) -> None:
        running = animation.animated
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
        try:
            self.query_one("#profile-art", AnimatedArtView).advance()
        except NoMatches:
            pass

    def pause_animation(self) -> None:
        self._paused = True
        if self._timer is not None:
            self._timer.pause()

    def resume_animation(self) -> None:
        self._paused = False
        if self._timer is not None:
            self._timer.resume()


def peer_line(peer: dict[str, Any], selected: bool = False) -> Text:
    """One directory row: cursor, status, handle, badges, tag."""
    online = peer["status"] == "online"
    line = Text()
    line.append("> " if selected else "  ", style=AMBER)
    line.append(status_tag(peer["status"]), style=TEXT if online else MUTED)
    line.append(f" @{sanitize_text(peer['username'])}", style=TEXT)
    line.append_text(badges_text(peer, limit=COMPACT_BADGES))
    status_text = short_status(peer["status"])
    if status_text:
        line.append("  ")
        line.append(status_text, style=MUTED)
    line.append("  ")
    line.append(peer["tag"], style=TEXT if peer["tag"] == "[=]" else MUTED)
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
        self.border_title = Text("[ USERS ]")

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

    def compose(self) -> ComposeResult:
        yield Static(self._header(), classes="post-head")
        yield Static(
            Text("  " + sanitize_text(self.post["caption"]), style=TEXT),
            classes="post-caption",
        )
        if self.animation is not None:
            yield AnimatedArtView(
                self.animation,
                rows=14,
                classes="post-art",
                accent=self._accent(),
            )
        elif self.plain:
            # random: no lexer, no line numbers, no language tag
            yield Static(
                Text(sanitize_text(self.post["code_snippet"]), style=TEXT),
                classes="post-code",
            )
        else:
            yield Static(self._code(), classes="post-code")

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
        header.append("> " if self.selected else "  ", style=AMBER)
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
            header.append("  [pinned]", style=f"bold {AMBER}")
        header.append(f"  [{post_tag(self.post)}]", style=TEXT)
        header.append(f"  {yank_badge(self.post)}", style=MUTED)
        header.append(f"  {reply_badge(self.post)}", style=MUTED)
        header.append(f"  {sanitize_text(self.post['created_at'])[:16]}", style=MUTED)
        return header

    def _code(self) -> Syntax:
        return code_syntax(self.post["code_snippet"], self.post["language"])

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
        box.styles.border_title_color = AMBER
        self.run_worker(self._run(), group="github", exclusive=True)

    def _waiting(self, user_code: str, uri: str) -> Text:
        body = Text()
        body.append("1. open  ", style=MUTED)
        body.append(uri, style=f"bold {TEXT}")
        body.append("\n2. enter code  ", style=MUTED)
        body.append(user_code, style=f"bold {AMBER}")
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


class DeleteAccountModal(ModalScreen[bool]):
    """Self-serve erasure needs the exact handle (or DELETE) typed out."""

    BINDINGS = [Binding("escape", "cancel", "cancel", show=False)]

    def __init__(self, username: str) -> None:
        super().__init__()
        self.username = sanitize_text(username)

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
        if typed == "DELETE" or typed.casefold() == self.username.casefold():
            self.dismiss(True)
            return
        self.query_one(".modal-hint", Static).update(
            Text("[!] type your exact username or DELETE", style=TEXT)
        )

    def action_cancel(self) -> None:
        self.dismiss(False)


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
        box.styles.border_title_color = AMBER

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
        box.styles.border_title_color = AMBER

    def action_close(self) -> None:
        self.dismiss(None)


DM_POLL_SECONDS = 5


def reply_body(reply: dict[str, Any], selected: bool = False) -> Text:
    """One comment row: cursor, author, timestamp, then the body."""
    line = Text()
    line.append("> " if selected else "  ", style=AMBER)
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
        box.styles.border_title_color = AMBER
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
    line.append("> " if selected else "  ", style=AMBER)
    line.append(
        f"@{sanitize_text(conversation.get('username') or 'unknown')}",
        style=f"bold {TEXT}",
    )
    try:
        unread = max(0, int(conversation.get("unread") or 0))
    except (TypeError, ValueError):
        unread = 0
    if unread:
        line.append(f"  ({unread})", style=f"bold {AMBER}")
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
        box.styles.border_title_color = AMBER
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
            out.append("me" if outgoing else f"@{username}", style=AMBER if outgoing else TEXT)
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
            yield Input(
                placeholder="@username",
                max_length=17,
                id="mod-ban",
                classes="compact-input",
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
        box.styles.border_title_color = AMBER
        self.query_one("#mod-ban", Input).focus()
        self.run_worker(self._reload_banned(), group="mod")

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

    @on(ActionLabel.Pressed, "#mod-ban-go")
    async def ban_pressed(self, event: ActionLabel.Pressed) -> None:
        event.stop()
        handle = self._handle("#mod-ban")
        if not handle:
            self._note("enter a @username")
            return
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
            await self.app.db.ban_user(self._me_id, int(user["id"]))
        except EnaidError as exc:
            self._note(str(exc))
            return
        self.changed = True
        self.query_one("#mod-ban", Input).value = ""
        self._note(f"banned @{handle} // handle locked for good", ok=True)
        await self._reload_banned()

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
        on_delete: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.user = user
        self.on_linked = on_linked
        self.on_delete = on_delete
        self._github_only = int(user.get("github_only") or 0) == 1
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
                [("custom art", "custom")]
                + [(name, name) for name in PRESETS],
                self.preset,
                widget_id="edit-preset",
            )
            yield Static(Text("status"), classes="field-label")
            yield Input(
                value=self.user["status"],
                placeholder="online / away / offline",
                max_length=24,
                id="edit-status",
                classes="compact-input",
            )
            yield Static(Text("accent"), classes="field-label")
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
            yield Input(
                placeholder=FRAMES_PLACEHOLDER,
                max_length=200,
                id="edit-frames-file",
                classes="compact-input",
            )
            yield Static(
                Text("ascii avatar  //  @3d:knot or ANSI ---FRAME--- frames"),
                classes="field-label",
            )
            yield make_editor(self.user["ascii_avatar"], widget_id="edit-avatar")
            if self._linked:
                # a linked account shows its verified status, never the button
                yield Static(github_status_text(self.user), id="edit-github-status")
                yield ActionLabel(
                    self._lock_label(),
                    widget_id="edit-github-only",
                    classes="github-toggle",
                )
            else:
                yield ActionLabel(
                    "[ link github ]",
                    widget_id="edit-github",
                    classes="github-button",
                )
            yield Static(
                Text("ctrl+s: save   esc: cancel   enter in frames: load"),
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
        """Typing the handle is the second key before anything is erased."""
        event.stop()
        self.app.push_screen(
            DeleteAccountModal(str(self.user.get("username") or "")),
            self._after_delete_confirm,
        )

    def _after_delete_confirm(self, confirmed: bool | None) -> None:
        if not confirmed:
            return
        if self.on_delete is not None:
            self.on_delete()
        self.dismiss(None)

    def on_mount(self) -> None:
        self.query_one("#edit-profile", VerticalScroll).border_title = Text(
            "[ EDIT PROFILE ]"
        )
        self.query_one("#edit-status", Input).focus()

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

    async def _link_github(self, token: str) -> None:
        """Link the device-flow token to this row, then show [gh] at once."""
        try:
            user = await self.app.db.link_github(int(self.user["id"]), token)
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
        hint = self.query_one(".modal-hint", Static)
        if not self.query("#edit-github-status"):
            await self.mount(
                Static(github_status_text(self.user), id="edit-github-status"),
                before=hint,
            )
        if not self.query("#edit-github-only"):
            await self.mount(
                ActionLabel(
                    self._lock_label(),
                    widget_id="edit-github-only",
                    classes="github-toggle",
                ),
                before=hint,
            )

    @on(ActionLabel.Pressed, "#edit-github-only")
    def github_only_pressed(self, event: ActionLabel.Pressed) -> None:
        """Flip the lock checkbox; the worker enforces it on save."""
        event.stop()
        self._github_only = not self._github_only
        button = self.query_one("#edit-github-only", ActionLabel)
        button.label = self._lock_label()
        button.refresh()

    def action_save(self) -> None:
        status = sanitize_text(self.query_one("#edit-status", Input).value).strip() or "offline"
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
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)
