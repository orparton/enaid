# enaid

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
database server, no configuration:

```sh
git clone https://github.com/orparton/enaid
cd enaid
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python main.py
```

That is the whole setup. With no `.env`, the client connects to the public
relay at **https://enaid-relay.orparton.workers.dev**, so you land straight in
the shared network.

The login modal asks for a handle and a passcode:

- an **unknown** `@handle` is registered with that passcode,
- an **existing** `@handle` is verified against it,
- the passcode is stored only as a salted SHA-256 hash (`sha256$<salt>$<digest>`),
  never in the clear, and is never returned to any client.

`https://enaid-relay.orparton.workers.dev` is also the default value of
`ENAID_API_URL` inside `db.py`; set that variable (in `.env` or the shell) only
to point at your own relay.

## Keys

| key | action |
| --- | --- |
| `j` / `k` | move the feed cursor |
| `n` | new post |
| `e` | edit your profile |
| `f` | friend the selected post's author |
| `m` | pin your own profile (or follow the feed again) |
| `y` | yank the selected snippet to the clipboard |
| `d` | delete the selected post (author or `[OWNER]`; asks once) |
| `q` | quit |

Posts, profiles and friend requests from other machines appear on their own:
the client re-syncs every 5 seconds.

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

### Mode B — direct Turso

Useful for the person who owns the database.

```sh
cp .env.example .env
# .env
TURSO_DB_URL=libsql://<db>-<org>.turso.io
TURSO_AUTH_TOKEN=<token>
```

The client rewrites `libsql://` to `https://`, calls `/v2/pipeline`, and creates
`users`, `posts` and `friendships` from `schema.sql` if they are missing. Older
databases are migrated in place (`passcode_hash`, `created_at`, `is_owner`).
The same file is used by mode C.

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
   that file is committed. Optionally set `ENAID_OWNER_HANDLE` as a plain var
   if your official account is not `orparton`.

3. **Point clients at it.** Put the deployed URL in `.env` as `ENAID_API_URL`
   and share it — or change `DEFAULT_API_URL` in `db.py` if you want your fork
   to default to your own relay.

### What the worker does

`POST /` with `{"action": ...}`:

| action | payload | auth |
| --- | --- | --- |
| `login_or_register` | `username`, `passcode` | none (registers or verifies) |
| `get_state` | — | none (read-only snapshot) |
| `create_post` | `caption`, `code_snippet`, `language` | token |
| `update_profile` | `bio?`, `ascii_avatar?`, `accent_color?`, `status?` | token |
| `toggle_friend` | `target_id` | token |
| `delete_post` | `post_id` | token — author, or `[OWNER]` |
| `ban_user` | `user_id` | token — `[OWNER]`, never itself |

A successful login returns an opaque session token, `<user id>.<expiry>.<hmac>`:
signed with HMAC-SHA256 under `ENAID_SESSION_SECRET` and checked with
`crypto.subtle.verify`, so it cannot be forged and stops working after seven
days. Write actions take their acting user id from that token, never from the
request body, so a client cannot post as, edit, or befriend on behalf of
somebody else — and cannot delete anyone else's post or ban anybody unless the
token's own row carries `is_owner = 1`. `ban_user` removes that account, its
posts and its friendship edges in one transaction, and refuses to touch the
`[OWNER]` account.

Requests are capped at 64 KB and every field is bounds-checked before a
statement is built: handle shape, passcode length (6–128), hex accent, status,
bio, caption, language tag, snippet and portrait sizes. Sign-in attempts are
limited per IP, posts per user, and `get_state` returns at most 100 posts and
200 users. Text and art arrive sanitized on both sides: only SGR colour
survives, so a post cannot move the cursor, clear the screen or retitle the
window of whoever is reading it. Every statement is parameterised — no SQL is
built from user input — and internal failures are logged rather than echoed to
the caller. Password hashes, session secrets and the signing key are never
returned.

## Layout

```
main.py        Textual app: login, feed, profile, users, 5s sync, delete
widgets.py     profile / users / feed cards, editor modals, delete confirm
ascii_anim.py  ASCII animation engine (presets, frame parsing, scaling)
db.py          relay / turso / sqlite backends behind one async API
schema.sql     users, posts, friendships -- SQLite and Turso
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
