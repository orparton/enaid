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

"""enaid // import ``window.frames`` ANSI art from a file or URL.

Turns a downloaded ansi_up.js style frames file into either a profile
portrait or an ``[ascii-art]`` feed post, so long arrays never have to go
through the terminal clipboard.

    python import_ansi.py ./frames.js --user hexwitch
    python import_ansi.py https://example.test/frames.js --post
    python import_ansi.py frames.js --out frames.en.txt

Anything that parses as ``window.frames = [ ... ]``, as a bare array of ANSI
strings, or as a ``---FRAME---`` separated text works. The stored spec is the
normalized escaped form, so the database stays free of raw control bytes.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ascii_anim import (
    frames_source,
    parse_animation,
    read_frames,
    visible_width,
)
from db import DB_PATH, Database


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="import_ansi.py",
        description="Import window.frames ANSI art into enaid.",
    )
    parser.add_argument("source", help="local .js/.txt path or http(s) URL")
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--user",
        metavar="HANDLE",
        help="save the frames as this operator's ascii_avatar",
    )
    target.add_argument(
        "--post",
        action="store_true",
        help="create an [ascii-art] post (the default)",
    )
    target.add_argument(
        "--out",
        metavar="FILE",
        help="write the normalized window.frames text and skip the database",
    )
    parser.add_argument(
        "--as",
        dest="author",
        metavar="HANDLE",
        help="post author (default: the first registered operator)",
    )
    parser.add_argument("--caption", default=None, help="caption for the new post")
    parser.add_argument("--db", default=str(DB_PATH), help="database path")
    return parser


def summarize(frames: tuple[tuple[str, ...], ...]) -> str:
    rows = max(len(frame) for frame in frames)
    columns = max(
        visible_width(line) for frame in frames for line in frame
    )
    colored = any("\x1b[" in line for frame in frames for line in frame)
    return (
        f"{len(frames)} frames, {rows} rows, {columns} cols, "
        f"{'ansi' if colored else 'plain'}"
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        frames = read_frames(args.source)
    except OSError as exc:
        print(f"[!] cannot read {args.source}: {exc}")
        return 1

    if not frames:
        print("[!] no window.frames array or ---FRAME--- flipbook in that source")
        return 1

    spec = frames_source(frames)
    print(f"[+] {args.source}: {summarize(frames)}")
    if not any("\x1b[" in line for frame in frames for line in frame):
        print("[~] no ANSI escapes found, this is plain text art")

    if args.out:
        destination = Path(args.out).expanduser()
        destination.write_text(spec + "\n", encoding="utf-8")
        print(f"[+] wrote {destination}")
        return 0

    database = Database(args.db)
    database.connect()
    try:
        database.initialize()
        if args.user:
            return save_avatar(database, args.user, spec)
        return create_post(database, frames, spec, args)
    finally:
        database.close()


def save_avatar(database: Database, handle: str, spec: str) -> int:
    user = database.get_user(handle)
    if user is None:
        print(f"[!] no operator named @{handle}")
        return 1
    database.update_profile(
        user["id"],
        bio=user["bio"],
        ascii_avatar=spec,
        accent_color=user["accent_color"],
        status=user["status"],
    )
    print(f"[+] @{user['username']} portrait updated")
    return 0


def create_post(
    database: Database,
    frames: tuple[tuple[str, ...], ...],
    spec: str,
    args: argparse.Namespace,
) -> int:
    if args.author:
        author = database.get_user(args.author)
    else:
        users = database.all_users()
        author = users[0] if users else None
    if author is None:
        print("[!] no operator to post as, pass --as HANDLE")
        return 1

    caption = args.caption or (
        f"window.frames import, {len(frames)} frames at "
        f"{max(visible_width(line) for line in frames[0])} cols. ansi phosphor."
    )
    post_id = database.add_post(author["id"], caption, spec, "ascii-art")
    parsed = parse_animation(spec)
    label = parsed.label if parsed is not None else "unparsed"
    print(f"[+] post #{post_id} by @{author['username']} ({label})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
