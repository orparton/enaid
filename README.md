# enaid (beta)

`enaid` is a terminal code-sharing social app: a live feed of snippets and
ASCII animations, user profiles, and a friend list, rendered in a single
TUI. Everyone who runs it from this repo shares one feed, one profile
directory, and one friend graph.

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
- **Internet connection** (to sync with the shared live feed; optional if running in `ENAID_OFFLINE=1` mode)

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

Any of these is the whole setup. With no `.env`, the client connects to the
public relay at **https://enaid-relay.orparton.workers.dev**, so you land
straight in the shared network.

The login modal asks for a handle and a passcode:

- an **unknown** `@handle` is registered with that passcode,
- an **existing** `@handle` is verified against it,
- the passcode is stored only as PBKDF2-HMAC-SHA256
  (`pbkdf2_sha256$<iterations>$<salt>$<digest>`), never in the clear and never
  returned to any client. Older `sha256$...` rows still verify and are
  upgraded to PBKDF2 on the next correct login.
- the local `enaid.db` is created `0600`, so private messages are not readable
  by other accounts on a shared machine.

The same screen offers **`[ LOGIN WITH GITHUB ]`** (click it, `Tab` to it and
press `enter`, or `ctrl+g`). That runs GitHub's OAuth **device flow**: the
modal shows an 8-character code and `https://github.com/login/device`, opens
the browser, and polls GitHub until you approve. The resulting access token
goes to the relay, which verifies it straight against `api.github.com`, takes
the verified lowercase login as the handle, records the account's numeric
`github_id`, and returns the ordinary 7-day session token. GitHub-verified
operators carry a muted `[gh]` badge in `[ PROFILE ]` and `[ USERS ]`.

Already signed up with a handle and passcode? Open `[ EDIT PROFILE ]` (`e`) and
click **`[ link github ]`**: the same device flow runs, the verified account is
written onto your existing row (handle, posts and friends untouched), and the
button becomes `github linked (@login)` as `[gh]` appears.

With github linked, the same card offers
**`[ ] lock account to github login only`**. Saving with it ticked closes
passcode sign-in: `login_or_register` answers `403` with
`Account is locked to GitHub login. Use [ login with github ].` until it is
unticked. A row with no `github_id` can never set the lock, so nobody locks
themselves out; the `[owner]` account locks itself automatically whenever its
github account is attached.

Deleting an account is self-serve: **`[ delete account ]`** at the bottom of
`[ EDIT PROFILE ]` asks you to type your exact handle (or `DELETE`), then the
relay erases your posts, replies, messages, yanks and friendships along with
the row, takes you back to the login screen, and shows
`your account has been deleted`. The handle is **not** banned, so you can
register it again later. The `[owner]` account cannot be deleted this way
(`403` `Owner account cannot be deleted from the client.`) and the button is
hidden for it.

Linking is deliberate rather than greedy: an account is matched by `github_id`
first, so renaming it on GitHub keeps every post. A handle with no passcode, or
the `[owner]` row, is **linked** instead of duplicated; a handle that somebody
else protected with a passcode is never taken over — sign in with that passcode
or pick another GitHub account. `GITHUB_CLIENT_ID` overrides the public app id
(`Ov23li5FFUm5csIGl72A`) in `db.py`; no client secret is involved anywhere.

`https://enaid-relay.orparton.workers.dev` is also the default value of
`ENAID_API_URL` inside `db.py`; set that variable (in `.env` or the shell) only
to point at your own relay.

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
| `o` | open `[ SETTINGS ]`: theme, ASCII animation, delete confirmation, the active relay and build, and `[ log out ]` |
| `f` | send or accept a friend request with the selected post's author or `[ USERS ]` row |
| `m` | toggle `[ PROFILE ]` between your own pinned profile and the selected author |
| `d` | delete your own post, or your reply inside `[ REPLIES ]` (authors or `[owner]`; asks once) |
| `p` | pin/unpin the selected post (`[owner]` only) |
| `x` | open the `[ MODERATION // OWNER ]` console (`[owner]` only) |
| `q` | quit `enaid` |

Posts, profiles and friend requests from other machines appear on their own:
the client re-syncs every 8 seconds while you are using it, backs off to every
30 seconds after a minute idle, and to every 60 seconds after five (any
keypress or modal submit resumes the fast rate). The relay answers an
unchanged poll with a version stamp instead of the whole feed, and serves all
terminals in a colo from one cached snapshot.

## Settings

Press `o` for the `[ SETTINGS ]` card. Every change is written immediately to
`~/.config/enaid/config.json` (or `$XDG_CONFIG_HOME/enaid/config.json`):

| key | default | effect |
| --- | --- | --- |
| `theme` | `amber` | one of `amber`, `matrix`, `cyber`, `dracula`, `mono` (`t` cycles) |
| `animate_ascii` | `true` | when `false`, ASCII art renders frame 0 once and no animation timer runs (`a` toggles) |
| `confirm_delete` | `true` | when `false`, `d` deletes a post without the confirmation card (`c` toggles) |

The same card shows the active relay host, the `enaid v0.5.0-beta` build, and
`[ log out ]` (`l`), which revokes this session and returns to the login
screen. Unknown keys in `config.json` are preserved.

## Badges

Every operator row carries a lowercase, color-coded `badges` list derived from
live activity. `[ PROFILE ]` shows all of them; `[ FEED ]` headers and
`[ USERS ]` keep the three highest-priority ones so rows stay compact and never
wrap. Press `b` for the full `[ BADGES ]` card: every badge in its color,
`[x]` when unlocked, `[ ]` when locked, and your live progress toward it.

| badge | earned by | color |
| --- | --- | --- |
| `[owner]` | `is_owner = 1` | amber `#ffb000` |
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

An `[owner]` can also award custom lowercase badges (`vip`, `bug-hunter`, ...)
with the owner-only `grant_badge` relay action; they render in soft lavender.

The relay's `get_state` (and both Python backends) recomputes every user's
`badges` list from live counters and returns the `badge_stats` behind it, so the
modal's progress is current even when another machine did the yanking.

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

Bookmarks are private: `post_bookmarks` is keyed by `(user_id, post_id)`, the
relay only ever returns the caller's own `bookmarked_post_ids`, and `*` toggles
one row on and off. A saved post keeps a quiet gold `[saved]` marker in its
header, and the list follows you between terminals.

The filter is a view, not a query: it is applied to each snapshot the client
already has, so switching tabs costs no round trip and the live sync
keeps feeding the active filter.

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

Program posts are screened on creation too, in the relay and in both local
backends. Fork bombs, reverse shells (`/dev/tcp/`, `nc -e`, `bash -i >&`),
credential paths (`~/.ssh`, `/etc/shadow`, `.wrangler`, `TURSO_AUTH_TOKEN`,
`ENAID_SESSION_SECRET`), and base64 execution chains are refused with
`Post rejected by code safety filter.` `ascii` and `random` posts are never
treated as programs.

## Backends

`db.py` picks one backend from the environment, in this order:

| Mode | Set | Backend | Secrets in repo |
| --- | --- | --- | --- |
| A — public relay | nothing, or `ENAID_API_URL` | the Cloudflare Worker in `relay/` (defaults to the public one) | none |
| B — direct Turso | `TURSO_DB_URL` + `TURSO_AUTH_TOKEN` | Turso `/v2/pipeline` over httpx | in `.env`, git-ignored |
| C — offline | `ENAID_OFFLINE=1` | local `enaid.db` | none |

```sh
python main.py                     # mode A, shared network
ENAID_OFFLINE=1 python main.py     # mode C, private local database
```

Mode C seeds a small local feed and is handy for development or for hacking on
the UI without touching anyone else's data. `ENAID_OFFLINE` wins over
everything else, including a configured relay.

In mode A the client holds no database credential: it posts small JSON actions
to the Worker, and only the Worker knows how to reach Turso.


## Deploy your own relay (free)

Only needed if you forked the project; the public relay already exists.

1. **Create the database** at [turso.tech](https://turso.tech) and grab its URL
   and a token:

   ```sh
   turso db create enaid
   turso db show enaid --url       # libsql://...
   turso db tokens create enaid    # copy this once
   ```

2. **Deploy the worker.** It is one file, zero dependencies, and the free
   Workers plan is enough:

   ```sh
   cd relay
   npx wrangler login
   npx wrangler secret put TURSO_DB_URL         # libsql://<db>-<org>.turso.io
   npx wrangler secret put TURSO_AUTH_TOKEN     # the token from step 1
   npx wrangler secret put ENAID_SESSION_SECRET # any long random string
   npx wrangler deploy
   ```

   Secrets live encrypted on Cloudflare. Do not put them in `wrangler.toml`;
   that file is committed. The official handle is `orparton`; a handle match
   never grants `[owner]`. To grant it, set a numeric
   `ENAID_OWNER_GITHUB_ID` plain var for the account that owns it, or set an
   `ENAID_OWNER_BOOTSTRAP` secret and call `bootstrap_owner` once from the
   signed-in official account.

3. **Point clients at it.** Put the deployed URL in `.env` as `ENAID_API_URL`
   and share it — or change `DEFAULT_API_URL` in `db.py` if you want your fork
   to default to your own relay.

### What the worker does

`POST /` with `{"action": ...}`:

| action | payload | auth |
| --- | --- | --- |
| `login_or_register` | `username`, `passcode` | none (registers or verifies) |
| `github_login` | `access_token` | none — verified against `api.github.com` |
| `link_github` | `access_token` | token — links github to the signed-in account |
| `get_state` | optional `token` | none (read-only; a token adds that user's inbox and, for `[owner]`, the banned handles) |
| `create_post` | `caption`, `code_snippet`, `language` | token |
| `update_profile` | `bio?`, `ascii_avatar?`, `accent_color?`, `status?`, `github_only?` | token |
| `toggle_friend` | `target_id` | token |
| `yank_post` | `post_id` | token — returns the post's `yanks` total |
| `toggle_bookmark` | `post_id` | token — returns `bookmarked` and the caller's private `bookmarked_post_ids` |
| `pin_post` | `post_id` | token — `[owner]`; pins or unpins, only one post at a time |
| `delete_post` | `post_id` | token — author, or `[owner]` |
| `ban_user` | `user_id` | token — `[owner]`, never itself; records a permanent handle ban |
| `unban_username` | `username` | token — `[owner]`; lifts a permanent handle ban |
| `grant_badge` | `user_id`, `badge`, `remove?` | token — `[owner]`; grants, or removes with `remove: 1` |
| `create_reply` | `post_id`, `body` | token — max 500 chars, filtered |
| `delete_reply` | `reply_id` | token — reply author, or `[owner]` |
| `send_dm` | `recipient_id` or `username`, `body` | token — max 1,000 chars, filtered |
| `mark_dms_read` | — | token — marks the caller's received messages read |
| `logout` | — | token — bumps `token_version`, revoking every live session |
| `bootstrap_owner` | `bootstrap` | token — `[owner]` via the `ENAID_OWNER_BOOTSTRAP` secret |

A successful login returns an opaque session token,
`<user id>.<token version>.<expiry>.<hmac>`:
signed with HMAC-SHA256 under `ENAID_SESSION_SECRET` and checked with
`crypto.subtle.verify`, so it cannot be forged and stops working after seven
days. Write actions take their acting user id from that token, never from the
request body, so a client cannot post as, edit, or befriend on behalf of
somebody else — and cannot delete anyone else's post or ban anybody unless the
token's own row carries `is_owner = 1`. `ban_user` removes that account, its
posts and its friendship edges in one transaction, and refuses to touch the
`[owner]` account.

A ban is permanent by handle as well as by account: `ban_user` records the
lowercased username in `banned_usernames` before the row disappears, so
`login_or_register` and `github_login` both refuse it with `This username has
been permanently banned.` (`403`, code `banned`). `banned_by` records whether a
`[mod]` or the `[owner]` issued it: a `[mod]` may lift only a mod-issued ban,
while an owner-issued ban (and any legacy row with no provenance) can only be
lifted by `[owner]`.

Replies and private messages are first-class rows (`post_replies` and
`direct_messages`). Every post in `get_state` carries its `replies` list and
`reply_count`, which the feed renders as `[replies: N]`; `r` opens the thread,
where `enter` posts and `d` removes a selected reply you wrote (an `[owner]`
can remove anyone's). DMs are split into conversations by peer, with
`unread_dm_count` and `is_read` driving the footer's `i:inbox (N)` badge; the
inbox re-checks every 5 seconds while it is open. Both are sanitized for ANSI
and control characters, length-limited, rate-limited, and filtered like posts.

Submissions are filtered server-side before they reach the database. The relay
fetches the two newline-delimited lists from `BurntRouter/filtered-word-lists`
(0.1.1) at runtime and stores neither in this repository:
`worldfilter_blanketbanned` is matched anywhere inside a submission, while
`wordfilter_onlyifstandalone` only matches a whole word, so `night` and `grape`
are not flagged for containing `nig` or `rape` (a term in both lists is matched
as a whole word only, since the curated files carry `nig` in each). Both live in Worker memory and
the Cloudflare Cache API for 24 hours; if GitHub is unreachable the filter
fails open instead of blocking everyone. Comma-separated `ENAID_BLOCKED_TERMS`
is merged into the blanket tier, so an operator's own terms always apply,
including when the app talks to the database directly. Matching folds case,
common leetspeak (`@`/`4`, `3`, `1`/`!`, `0`, `$`/`5`, `7`) and separators, so
`b@d-w0rd` is caught like `badword`. Handles, bios, statuses, post captions and
snippets are checked; a hit is a `400` with `Submission blocked by content
filter.`

Requests are capped at 64 KB and every field is bounds-checked before a
statement is built: handle shape, passcode length (6–128), hex accent, status,
bio, caption, language tag, snippet and portrait sizes. Sign-in attempts are
limited per IP, as are `get_state` refreshes (20 a minute), and posts and yanks
are limited per user. One `get_state` returns at most 60 posts, 100 users, 100
replies and 100 DMs, so a single sync reads a predictable number of rows. Text
and art arrive sanitized on both sides: only SGR colour
survives, so a post cannot move the cursor, clear the screen or retitle the
window of whoever is reading it. Every statement is parameterised — no SQL is
built from user input — and internal failures are logged rather than echoed to
the caller. Password hashes, session secrets and the signing key are never
returned.

Yanks are counted server-side in `post_yanks`, one row per operator and post:
`y` always copies the snippet, but a post's `[yanks: N]` badge only ever gains
one from each account, and the number survives reloads.

`s` exports the selected post to `~/enaid_exports/` (created on first use) as
`<author>_post_<id>.<ext>`. `program` posts follow their language (`python` →
`.py`, `javascript` → `.js`, `typescript` → `.ts`, `rust` → `.rs`, `go` → `.go`,
`c`/`cpp` → `.c`/`.cpp`, `bash`/`sh` → `.sh`, `html`/`.css`, else `.txt`).
`ascii` art becomes `.js` when the body is a `window.frames` animation, `.ans`
when it carries ANSI colour, and `.txt` otherwise; `random` posts are `.txt`.
Program and random text are stripped of terminal escapes, while ASCII art keeps
only its SGR colour — the same sanitizing the feed applies.

`github_login` never trusts the body: the token is checked against
`api.github.com/user` first, the verified login is sanitized to
`^[a-z0-9_-]{3,16}$`, and only then is a row linked or created. `github_id` is
stored on `users` (unique when present), and both columns migrate onto an
existing database automatically.

## Layout

```
main.py        Textual app: login (passcode or github), feed, filters, 8s/30s/60s sync
widgets.py     profile / users / feed cards, filter tabs, editor modals
db.py          relay / turso / sqlite backends + github device flow
schema.sql     users, posts, post_yanks, post_bookmarks, friendships
relay/         Cloudflare Worker + wrangler config
```

## Notes

- No secrets are hardcoded anywhere in this repo; `.env` and `*.db` are
  git-ignored. The only baked-in URL is the public relay, which is meant to be
  public.
- Only the selected `[ascii]` post animates. Unselected posts render a single
  static preview frame, so scrolling the feed stays cheap.
- `n` opens one modal with three types: `program` (syntax-highlighted with a
  `[language]` tag), `ascii` (live ASCII/ANSI viewport, `[ascii]` tag), and
  `random` (plain monospace text, `[random]` tag, no language field).
- Deleting `enaid.db` resets the offline seed data only.
- A GitHub account is never claimable with a passcode: its row stores a hash
  of a random string nobody knows, so only GitHub opens it again.

## License

`enaid` is released under the GNU General Public License v3.0 — see
[LICENSE](LICENSE).

## Privacy

What `enaid` stores, which providers run it, and how to delete your data:
[PRIVACY.md](PRIVACY.md).
