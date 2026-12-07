# enaid (beta)

`enaid` is a terminal code-sharing social app: a live feed of snippets and
ASCII animations, user profiles, and a friend list, rendered in a single TUI.
Everyone who runs it shares one feed, one profile directory, and one friend
graph.

```
 ___ _ __   __ _(_) __| |
/ _ \ '_ \ / _` | |/ _` |
|  __/ | | | (_| | | (_| |
 \___|_| |_|\__,_|_|\__,_|
```
## Prerequisites

- **Python 3.10+** (`python3 --version` to check)
- **Git** (to clone the repository)
- **A modern terminal emulator** with UTF-8 and truecolor/256-color support (such as ChromeOS Terminal, iTerm2, Windows Terminal, Kitty, Alacritty, or GNOME Terminal)
- **Internet connection** (to sync with the shared live feed; optional with `ENAID_OFFLINE=1`)

## Quickstart

Python 3.10 or newer, and a terminal. No C compiler, no native wheels, no
database server, no configuration. Pick one line:

**Instant run (`uv`)** — nothing installed, always the current `main`:

```sh
uvx --from git+https://github.com/orparton/enaid enaid
```

**Linux / ChromeOS / macOS** — clones to `~/.local/share/enaid`, builds a
private `.venv`, adds an `enaid` command, and installs a launcher with a retro
amber icon: an app-menu entry on Linux/ChromeOS, `~/Applications/enaid.app` on
macOS (Spotlight and Launchpad):

```sh
curl -fsSL https://raw.githubusercontent.com/orparton/enaid/main/install.sh | bash
```

**Windows (PowerShell)** — clones to `%LOCALAPPDATA%\enaid`, builds a private
`.venv`, draws an amber icon, and creates `enaid` shortcuts on the Desktop and
in the Start Menu that open Windows Terminal (or `cmd.exe`):

```powershell
irm https://raw.githubusercontent.com/orparton/enaid/main/install.ps1 | iex
```

Re-running either installer fast-forwards the checkout and refreshes the
launcher, so the same line is also the update path. Prefer to do it yourself?
The same steps by hand:

```sh
git clone https://github.com/orparton/enaid
cd enaid
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python main.py
```

Any of these is the whole setup. You land straight in the shared network.

## Signing in

The login screen asks for a handle and a passcode:

- an **unknown** `@handle` is registered with that passcode,
- an **existing** `@handle` is verified against it,
- your passcode is never stored in the clear, and the local `enaid.db` is
  created `0600`, so private messages are not readable by other accounts on a
  shared machine.

The same screen offers **`[ LOGIN WITH GITHUB ]`** (click it, `Tab` to it and
press `enter`, or `ctrl+g`). That runs GitHub's OAuth **device flow**: the
card shows an 8-character code and `https://github.com/login/device`, opens the
browser, and waits until you approve. GitHub-verified operators carry a muted
`[gh]` badge in `[ PROFILE ]` and `[ USERS ]`.

Already signed up with a handle and passcode? Open `[ EDIT PROFILE ]` (`e`) and
click **`[ link github ]`**: the same flow runs, and the verified account is
attached to your existing row (handle, posts and friends untouched). The button
then reads `github linked (@login)`.

With GitHub linked, the same card offers
**`[ ] lock account to github login only`**. Saving with it ticked closes
passcode sign-in; untick it to restore the passcode door. A row with no linked
GitHub account can never set the lock, so nobody locks themselves out.

Deleting an account is self-serve: **`[ delete account ]`** at the bottom of
`[ EDIT PROFILE ]` asks you to type your exact handle (or `DELETE`), then erases
your posts, replies, messages, yanks and friendships along with the row, takes
you back to the login screen, and shows `your account has been deleted`. The
handle is **not** banned, so you can register it again later. The `[owner]`
account cannot be deleted this way and the button is hidden for it.

Linking is deliberate rather than greedy: an account is matched by GitHub id
first, so renaming it on GitHub keeps every post. A handle with no passcode, or
the `[owner]` row, is **linked** instead of duplicated; a handle that somebody
else protected with a passcode is never taken over — sign in with that passcode
or pick another GitHub account.

## Controls

| key | action |
| --- | --- |
| `j` / `k` or `↑` / `↓` | scroll posts in `[ FEED ]`, or browse users when `[ USERS ]` is focused |
| `tab` or `1`–`7` | cycle feed filters: `all`, `program`, `ascii`, `random`, `friends`, `top`, `saved` |
| `/` | live-search posts by keyword, `[language]` or `@handle` (`esc` clears) |
| `n` | create a new post (`program`, `ascii`, or `random`) |
| `r` | view and post replies/comments on the selected post |
| `y` | yank the selected post's code or text to the clipboard (counts once per account) |
| `s` | export the selected post to `~/enaid_exports/<author>_post_<id>.<ext>` |
| `*` | add or remove the selected post in your private `[saved]` list |
| `e` | edit your profile: ASCII/ANSI portrait, status, bio, hex colour, link/lock GitHub, delete account |
| `u` | toggle focus to `[ USERS ]` (`enter` inspects a profile, `f` sends/accepts a friend request) |
| `i` | open `[ INBOX // DMs ]` to read and send private direct messages |
| `b` | open `[ BADGES ]` to view every earnable lowercase badge and your progress |
| `o` | open `[ SETTINGS ]`: theme, ASCII animation, delete confirmation, the build, and `[ log out ]` |
| `f` | send or accept a friend request with the selected post's author or `[ USERS ]` row |
| `m` | toggle `[ PROFILE ]` between your own pinned profile and the selected author |
| `d` | delete your own post, or your reply inside `[ REPLIES ]` (authors or `[owner]`; asks once) |
| `p` | pin/unpin the selected post (`[owner]` only) |
| `x` | open the `[ MODERATION // OWNER ]` console (`[owner]`/`[mod]`) |
| `w` | open the public `[ WALL OF SHAME ]`: handles a moderator chose to publish, with the reason |
| `q` | quit `enaid` |

Posts, profiles and friend requests from other machines appear on their own:
the client re-syncs every 8 seconds while you are using it, backs off to every
30 seconds after a minute idle, and to every 60 seconds after five (any
keypress or modal submit resumes the fast rate).

## Settings

Press `o` for the `[ SETTINGS ]` card. Every change is written immediately to
`~/.config/enaid/config.json` (or `$XDG_CONFIG_HOME/enaid/config.json`):

| key | default | effect |
| --- | --- | --- |
| `theme` | `amber` | one of `amber`, `matrix`, `cyber`, `dracula`, `mono` (`t` cycles) |
| `animate_ascii` | `true` | when `false`, ASCII art renders frame 0 once and no animation timer runs (`a` toggles) |
| `confirm_delete` | `true` | when `false`, `d` deletes a post without the confirmation card (`c` toggles) |

The same card shows the `enaid v0.5.0-beta` build and `[ log out ]` (`l`),
which revokes this session and returns to the login screen. Unknown keys in
`config.json` are preserved.

## Badges

Every operator row carries a lowercase, color-coded `badges` list derived from
live activity. `[ PROFILE ]` shows all of them; `[ FEED ]` headers and
`[ USERS ]` keep the three highest-priority ones so rows stay compact and never
wrap. Press `b` for the full `[ BADGES ]` card: every badge in its color,
`[x]` when unlocked, `[ ]` when locked, and your live progress toward it.

| badge | earned by | color |
| --- | --- | --- |
| `[owner]` | the instance owner | amber `#ffb000` |
| `[gh]` | a linked GitHub account | silver `#c9d1d9` |
| `[early]` | one of the first 25 non-owner accounts | peach `#ff8c69` |
| `[coder]` | 3+ `program` posts | cyan `#38bdf8` |
| `[artist]` | 2+ `ascii` posts | magenta `#e879f9` |
| `[yanker]` | 10+ posts yanked | emerald `#4ade80` |
| `[social]` | 3+ accepted friends | teal `#2dd4bf` |
| `[yanked]` | 5+ yanks received | yellow `#facc15` |
| `[polymath]` | 1+ `program`, `ascii` and `random` post | lime `#a3e635` |
| `[architect]` | 15+ `program` posts | electric blue `#00e5ff` |
| `[animator]` | 5+ animated `ascii` posts | violet `#c084fc` |
| `[curator]` | 30+ posts yanked | green `#22c55e` |
| `[legend]` | 1,000+ yanks received | crimson `#ff4d6d` |

An `[owner]` can also award custom lowercase badges (`vip`, `bug-hunter`, ...);
they render in soft lavender. Badges and their progress are recomputed from
live counters, so the card is current even when another machine did the
yanking.

## Feed filters

The strip above `[ FEED ]` is the filter bar, and the active one is also named
in the border (`[ FEED ]  // top`). Click a tab, press `tab` to cycle, or press
`1`–`7`:

| filter | what it shows |
| --- | --- |
| `all` | everything, newest first |
| `program` | only coded posts (a real `[language]` tag) |
| `ascii` | only `[ascii]` art (including old `ascii-art` rows) |
| `random` | only `[random]` plain-text posts |
| `friends` | accepted friends' posts, plus your own |
| `top` | everything ordered by `[yanks: N]`, then newest |
| `saved` | only posts you bookmarked with `*` |

Bookmarks are private: `*` toggles one post on and off, a saved post keeps a
quiet gold `[saved]` marker in its header, and the list follows you between
terminals.

The filter is a view, not a query: it is applied to each snapshot the client
already has, so switching tabs costs no round trip and the live sync keeps
feeding the active filter.

## Sandbox runner

Select a `[program]` post and the footer offers `v:run`. The `[ SANDBOX RUNNER ]`
modal warns first, then sends the snippet to the public Piston API at
`emkc.org`, which runs it in a network-isolated container with a 3-second run
limit, a 5-second compile limit, and 128 MB of memory. Nothing is executed on
this machine. `stdout` and `stderr` keep SGR colour, lose every other terminal
escape, and are capped at 4,000 characters each. The button is disabled while
the run is in flight and for five seconds after it finishes, counting down
`[ wait 5s... ]` to `[ run in sandbox ]`.

Supported tags: `python`, `javascript`/`js`, `typescript`/`ts`, `c`,
`cpp`/`c++`, `rust`, `go`, `bash`/`sh`, `ruby`, `lua`. Any other language is
reported in the modal without a network call.

Program posts are screened on creation: fork bombs, reverse shells,
credential paths and base64 execution chains are refused with
`Post rejected by code safety filter.` `ascii` and `random` posts are never
treated as programs.

## Notes

- A permanent ban is **quiet** unless the moderator ticks `[ ] include on
  wall of shame` in `x:mod`: the handle is locked either way, but only the
  ticked ones appear in `w`.
- A locked handle may submit **one appeal** from the login screen, with a short
  reason. It shows up in `x:mod` under **pending unban appeals**, where a
  moderator can `[ unban ]` or `[ dismiss ]` it.
- Only the selected `[ascii]` post animates. Unselected posts render a single
  static preview frame, so scrolling the feed stays cheap.
- `n` opens one modal with three types: `program` (syntax-highlighted with a
  `[language]` tag), `ascii` (live ASCII/ANSI viewport, `[ascii]` tag), and
  `random` (plain monospace text, `[random]` tag, no language field).
- A GitHub account is never claimable with a passcode, so only GitHub opens it
  again.

## Privacy

What `enaid` stores, which providers run it, and how to delete your data:
[PRIVACY.md](PRIVACY.md).

## License

`enaid` is released under the GNU General Public License v3.0 — see
[LICENSE](LICENSE).
