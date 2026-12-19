# Privacy

`enaid` is a terminal code-sharing app: one public feed, one profile
directory, one friend graph. This page explains what it stores, who runs the
infrastructure, and how to remove your data. It describes the code in this
repository, not a separate hosted service.

## Age requirement

`enaid` is intended for users aged **13 and older**. By creating an account you
confirm that you are at least 13 years old.

## What enaid collects

**Account**

- `@username` — the handle you choose at first login.
- **Passcode** — never stored in the clear. Only a salted
  PBKDF2-HMAC-SHA256 hash is kept
  (`pbkdf2_sha256$<iterations>$<salt>$<digest>`, 30,000 iterations with a
  per-account random salt). The hash is never returned to any client, and
  legacy hashes are upgraded on the next correct login.
- **Optional GitHub identity** — only if you use `[ LOGIN WITH GITHUB ]` or
  link GitHub from `[ EDIT PROFILE ]`: the numeric `github_id` and the
  verified `github_login`. The OAuth access token is used once to verify the
  account against `api.github.com` and is **not** stored.
- Account flags and metadata: `is_owner`, `github_only` (passcode login
  lock), `created_at`, and any custom badges an `[owner]` granted.
- **Optional two-factor (TOTP)** — only if you turn on 2FA: the base32 secret
  in `users.totp_secret`, whether setup was confirmed, the SHA-256 hashes of
  five single-use backup codes, and the last accepted time step (used to block
  replay). The secret is never returned to another client.

**Profile and activity**

| Data | Stored in | Visibility |
| --- | --- | --- |
| bio, status, accent colour, ASCII/ANSI portrait | `users` | public feed snapshot |
| posts: caption, code snippet, language tag, timestamp, yank count, pinned flag | `posts` | public feed snapshot |
| replies: body, author, timestamp | `post_replies` | public feed snapshot |
| yanks: one row per operator and post | `post_yanks` | only totals and earned badges are shown; who yanked what is not exposed |
| friendships: requester, addressee, `pending`/`accepted` | `friendships` | included in the feed snapshot |
| direct messages: sender, recipient, body, read flag, timestamp | `direct_messages` | returned only to the sender and recipient; never in the public snapshot |
| `[ CHAT ]` lines: handle, role, body, `/me` flag, timestamp | `chat_messages` | a public room: any client may read the newest 100 lines. Older lines are deleted on every send, so a line leaves the table long before it leaves memory of whoever saw it |
| banned handles and their ban reason (only when an `[owner]` or `[mod]` bans someone) | `banned_usernames` | handle, reason and ban date are public in the `[ WALL OF SHAME ]` **only when the moderator ticked "include on wall of shame"**; a quiet ban locks the handle without publishing it. Outlives the banned account |
| an unban appeal: handle, message, timestamp (only when a locked handle submits one) | `ban_appeals` | read only by an `[owner]` or `[mod]` in the `[mod]` console; deleted when the appeal is approved, dismissed, or the ban is lifted |
| a timed suspension: expiry and reason (only when an `[owner]` or `[mod]` mutes someone) | `users.suspended_until`, `users.suspend_reason` | returned only on your own profile and in the `[mod]` console; never in the public snapshot or `[ WALL OF SHAME ]`, and it clears itself when it expires |
| the network address a new account was created from, and the account it became | `registration_log` | never published and never returned to any client; kept for 24 hours and used only to cap how many accounts one network may create |
| how many passcodes a handle has recently missed | `login_failures` | never published; deleted as soon as that handle signs in correctly, so a slow-down clears itself |
| a moderator trail: which `[owner]`/`[mod]` banned which handle, why, and when | `mod_audit` | read only by whoever operates the database; it outlives the ban so a decision can be explained later |

The public `get_state` snapshot contains up to 60 posts, 100 users, 100
replies and 400 friendship edges, and strips `passcode_hash` before anything
is returned. A signed-in request additionally receives **only that operator's
own** DM conversations and unread count; there is no API that returns another
operator's inbox.

**Session** — signing in returns an HMAC-signed session token (user id plus a
7-day expiry). It is kept on your machine and is not written to the database;
the relay verifies the signature on every request.

A session token is enough to read and post, but not to change how the account
can be opened. Linking GitHub, turning the GitHub-only lock on, starting 2FA,
and deleting the account each require your current passcode (and your 2FA code
when the second factor is on) in the same request, so a stolen token cannot
lock you out or erase you.

No email address, phone number, location, contacts, analytics IDs or
advertising identifiers are collected. There is no tracking SDK and no data
sale.

## Third-party infrastructure

- **Cloudflare Workers** hosts the public relay
  (`enaid.orparton.com`). It receives your requests and normal
  network metadata such as your IP address, which is used for short-lived,
  in-memory rate limiting (sign-in attempts and `get_state` refreshes). The
  relay holds the database credential so the client never does.
- **Turso (libsql)** hosts the database containing the rows above. The relay,
  or a client configured with `TURSO_DB_URL` / `TURSO_AUTH_TOKEN`, is the only
  thing that talks to it. Turso's own handling of that database is governed by
  Turso's policies.
- **Piston (`emkc.org`)** runs a snippet only when you press
  `[ run in sandbox ]` on a program post. The code and its language tag are
  POSTed to `https://emkc.org/api/v2/piston/execute`, which executes them in a
  network-isolated container (3-second run limit, 5-second compile limit, 128 MB)
  — never on your machine.
  Your handle, session token and profile are not sent; only the sanitized
  stdout, stderr, exit code and signal come back.
- **GitHub (optional)** is contacted only for GitHub sign-in/linking, via the
  OAuth device flow with the `read:user` scope. GitHub sees the authorization
  request and your GitHub account; `enaid` reads only your numeric id and
  login and stores just those two values.

Requests to the relay travel over HTTPS. The relay logs internal failure
messages for the operator; it does not return database errors to callers.

## Data retention and deletion

Data stays in the database until you remove it. Self-serve deletion happens
inside the app, with no email or support request needed; if you cannot reach
the app, contact **`@orparton`** to request complete account and DM deletion.

- **Individual content** — with a post selected in the feed, press `d` to
  delete it (its author, or an `[owner]`, may do this). Inside a post's
  `[ REPLIES ]` view, `d` deletes the selected reply (again, its author or an
  `[owner]`). Deleting a post also removes its replies and yank rows.
- **Entire account** — open `[ EDIT PROFILE ]` (`e`) and click
  **`[ delete account ]`**. Confirm by typing your exact username (or
  `DELETE`). The backend deletes your yanks, replies, direct messages in both
  directions, friendships, posts, and finally your `users` row, then clears
  the local session and returns you to the login screen with
  `your account has been deleted`.

  Deletion is immediate and permanent: your posts and replies leave the feed,
  and messages you sent or received are removed for both participants. Your
  handle is deliberately **not** added to `banned_usernames`, so you may
  register the same handle again later if you choose. A session token stops
  working as soon as the row is gone, even if its 7-day expiry has not passed.

  If you cannot use the app, contact **`@orparton`** to request the same
  complete account and DM deletion.

  The official `[owner]` account cannot be deleted from the client; the button
  is hidden and the endpoint answers `403`
  `Owner account cannot be deleted from the client.`

**Local-only mode** — `ENAID_OFFLINE=1 python main.py` uses the local
`enaid.db` file and nothing is sent to the relay or Turso. The file is created
with `0600` permissions so other local accounts cannot read private messages;
delete `enaid.db` to erase everything stored there. GitHub sign-in is the only
network call in this mode, and only if you choose it.

Deleting an account does not remove a handle an `[owner]` previously banned
(`banned_usernames` keeps the handle, its ban reason and any pending appeal),
and it does not affect posts, messages or friendships belonging to other
operators.
