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
- **Internet connection** (to sync with the shared live feed)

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


## Restricted networks

Some school and office filters block `orparton.com` and `*.workers.dev`. If
the default relay cannot be reached at all (connection refused, DNS, proxy or
TLS failure), the client walks a built-in list of mirrors:

```sh
https://enaid-vercel.vercel.app            # 1st
https://enaid-bbs.netlify.app/api/relay    # 2nd
https://enaid.onrender.com/api/relay       # 3rd
```

No configuration is needed. Each host gets a 3-second connect timeout (10
seconds for the Render mirror, whose free instance sleeps when idle), and the
first one that answers becomes the active relay for the rest of the session.
Set `ENAID_RELAY_FALLBACK_URL` to replace the list with your own, comma
separated; a relay you name with `ENAID_API_URL` uses no mirror unless that
variable is set.

```sh
ENAID_RELAY_FALLBACK_URL=https://first.example,https://second.example/api/relay python main.py
```

Mirrors are used **only** after a failed connect, and the session stays on the
one that answers; an error the relay itself returns never switches hosts. The
login line reads `relay <host> (mirror)` so it is always visible which one is
live. `mirror/vercel/`, `mirror/netlify/` and `mirror/render/` each hold a
zero-dependency proxy with a static project page at `/`; all of them forward
the JSON body and `X-Forwarded-For` unchanged and keep no credentials of their
own.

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

Deleting an account is easy: **`[ delete account ]`** at the bottom of
`[ EDIT PROFILE ]` asks you to type your exact handle (or `DELETE`), then erases
your posts, replies, messages, yanks and friendships along with the row, takes
you back to the login screen, and shows `your account has been deleted`. The
handle is **not** banned, so you can register it again later.

## Badges

Every user row carries a `badges` list derived from
live activity. `[ PROFILE ]` shows all of them; `[ FEED ]` headers and
`[ USERS ]` keep the three highest-priority ones so rows stay compact and never
wrap. Press `b` for the full `[ BADGES ]` card: every badge in its color,
`[x]` when unlocked, `[ ]` when locked, and your live progress toward it.

| badge | earned by | color |
| --- | --- | --- |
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


## Chat

Press `c` (or click `c:chat` in the footer) for `[ CHAT ] #general`, a live
IRC-style room shared by everyone on the relay. Lines read
`[21:07] [owner] @orparton: message`, a `/me waves` action reads
`[21:07] * @orparton waves`, and the right-hand strip lists who is active
right now (`●`, two-minute window).

Type in the `>` bar and press `enter`. `esc` (or `q` when the bar is not
focused) goes back to the feed. Commands: `/me <text>`, `/clear`, `/users`,
`/del <id>` (a `[mod]` or `[owner]` only), `/help`.

The room is a rolling window, not an archive: only the newest 100 lines are
stored, and a poll reads the few lines you have not seen yet, every 2.5s, and
only while the room is open. Closing it, or leaving it untouched for a minute,
stops the polling, so reading the feed never costs a chat read.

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

## Examples

`examples/` holds two posts to start from:

- `examples/wave_demo.js` — a dependency-free Node script, saved as a
  `program` post so `v` runs it in the sandbox;
- `examples/banner.txt` — a compact retro BBS banner (12 lines, 52 columns),
  saved as an `ascii` post so it renders without collapsing.

## Importing ANSI art

`import_ansi.py` turns a downloaded `window.frames` ANSI art file into a
profile portrait or an `ascii` feed post, so long frame arrays never have to
go through the terminal clipboard:

```sh
python import_ansi.py ./frames.js --user hexwitch
python import_ansi.py https://example.test/frames.js --post
python import_ansi.py frames.js --out frames.en.txt
```

It accepts `window.frames = [ ... ]` files, bare arrays of ANSI strings, and
`---FRAME---` separated text. Use `--db PATH` to choose a database file.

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

## Contributing

Branching strategy and Pull Request rules: [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Copyright (C) 2026 Pronotra Entertainment. Licensed under the [GNU General Public License v3.0].
