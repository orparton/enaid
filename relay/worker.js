/**
 * enaid relay -- a single-file, zero-dependency Cloudflare Worker in front of
 * Turso (libsql).
 *
 * The published client never holds a Turso credential. It posts small JSON
 * actions here; this worker validates them, authenticates the caller, and
 * forwards parameterised statements to Turso's /v2/pipeline HTTP API.
 *
 * Secrets (set with `wrangler secret put`, never committed):
 *   TURSO_DB_URL          libsql://<db>-<org>.turso.io
 *   TURSO_AUTH_TOKEN      database token with read+write on that database
 *   ENAID_SESSION_SECRET  random string used to sign session tokens
 *
 * Optional plain vars (wrangler.toml or `wrangler secret put`):
 *   ENAID_OWNER_HANDLE    handle with the [OWNER] role, default "orparton"
 *
 * Actions:
 *   login_or_register {username, passcode}          -> {token, user}
 *   get_state         [token]                       -> {users, posts, friendships}
 *   create_post       {token, caption, code_snippet, language}
 *   update_profile    {token, bio?, ascii_avatar?, accent_color?, status?}
 *   toggle_friend     {token, target_id}
 *   delete_post       {token, post_id}              author or [OWNER] only
 *
 * Every write is scoped to the caller's own row: the token is the identity, so
 * a request can never edit someone else's profile, or post as someone else.
 * The one exception is delete_post, which an [OWNER] may use on any post.
 */

const ACTIONS = new Set([
  "login_or_register",
  "get_state",
  "create_post",
  "update_profile",
  "toggle_friend",
  "delete_post",
]);

const HANDLE_RE = /^[a-z0-9_-]{3,16}$/;
const HANDLE_RULE = "handle must be 3-16 chars: a-z, 0-9, _ or -";
const ACCENT_RE = /^#[0-9a-fA-F]{6}$/;
const LANGUAGE_RE = /^[a-z0-9+#.-]{1,20}$/;
const STATUSES = new Set(["online", "away", "offline"]);

const MAX_BODY_BYTES = 64 * 1024;
const MAX_PASSCODE = 128;
const MIN_PASSCODE = 4;
const MAX_CAPTION = 200;
const MAX_CODE = 20000;
const MAX_BIO = 300;
const MAX_AVATAR = 20000;
const FEED_LIMIT = 60;

// The official account: registering or logging in as this handle grants the
// [OWNER] role. Override with the ENAID_OWNER_HANDLE var; never client-supplied.
const DEFAULT_OWNER_HANDLE = "orparton";

// Starter portrait for a freshly registered handle (edit it with `e`).
const NEW_AVATAR = [
  "      .------------------.",
  "     /  enaid@new ~ $     \\",
  "    /   > whoami          \\",
  "   /    > _               \\",
  "  /________________________\\",
  "  |                        |",
  "  |   [ ]           [ ]    |",
  "  |  ####################  |",
  "  |  #   NEW OPERATOR   #  |",
  "  |  ####################  |",
  "   \\______________________/",
].join("\n");

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS users (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     username TEXT NOT NULL UNIQUE COLLATE NOCASE,
     passcode_hash TEXT NOT NULL DEFAULT '',
     bio TEXT NOT NULL DEFAULT '',
     ascii_avatar TEXT NOT NULL DEFAULT '',
     accent_color TEXT NOT NULL DEFAULT '#7bd88f',
     status TEXT NOT NULL DEFAULT 'offline',
     is_owner INTEGER NOT NULL DEFAULT 0,
     created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M', 'now'))
   )`,
  `CREATE TABLE IF NOT EXISTS posts (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     caption TEXT NOT NULL,
     code_snippet TEXT NOT NULL,
     language TEXT NOT NULL,
     created_at TEXT NOT NULL
   )`,
  `CREATE TABLE IF NOT EXISTS friendships (
     user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     friend_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
     status TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
     PRIMARY KEY (user_id, friend_id),
     CHECK (user_id != friend_id)
   )`,
  `CREATE INDEX IF NOT EXISTS idx_posts_created ON posts (created_at DESC, id DESC)`,
  `CREATE INDEX IF NOT EXISTS idx_friendships_friend ON friendships (friend_id, status)`,
];

// Columns added after the first release. Each runs once per isolate and fails
// harmlessly when the database already has it.
const MIGRATIONS = [
  `ALTER TABLE users ADD COLUMN passcode_hash TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE users ADD COLUMN is_owner INTEGER NOT NULL DEFAULT 0`,
];

// --------------------------------------------------------------- utilities

const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "POST, OPTIONS",
  "access-control-allow-headers": "content-type",
  "access-control-max-age": "86400",
};

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...CORS },
  });
}

function fail(message, status = 400, code = "error") {
  return json({ ok: false, error: message, code }, status);
}

function text(value, max) {
  const raw = typeof value === "string" ? value : "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  return trimmed.slice(0, max);
}

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function randomHex(size) {
  return hex(crypto.getRandomValues(new Uint8Array(size)));
}

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function sha256(input) {
  const data = new TextEncoder().encode(input);
  return hex(new Uint8Array(await crypto.subtle.digest("SHA-256", data)));
}

/** Must match db.hash_passcode() byte for byte. */
async function hashPasscode(passcode, salt) {
  const digest = await sha256(salt + passcode);
  return `sha256$${salt}$${digest}`;
}

async function verifyPasscode(passcode, stored) {
  const parts = typeof stored === "string" ? stored.split("$") : [];
  if (parts.length !== 3 || parts[0] !== "sha256" || !parts[1]) return false;
  const candidate = await hashPasscode(passcode, parts[1]);
  return constantTimeEqual(candidate, stored);
}

function sessionSecret(env) {
  const secret = env.ENAID_SESSION_SECRET || env.TURSO_AUTH_TOKEN || "";
  if (!secret) throw new Error("relay is missing ENAID_SESSION_SECRET");
  return secret;
}

function ownerHandle(env) {
  const raw = typeof env.ENAID_OWNER_HANDLE === "string" ? env.ENAID_OWNER_HANDLE : "";
  return raw.trim().replace(/^@/, "").toLowerCase() || DEFAULT_OWNER_HANDLE;
}

function isOwnerRow(row) {
  return Number(row?.is_owner || 0) === 1;
}

async function issueToken(env, userId) {
  const signature = await sha256(`${sessionSecret(env)}:${userId}`);
  return `${userId}.${signature}`;
}

async function readToken(env, raw) {
  if (typeof raw !== "string" || !raw.includes(".")) return null;
  const [id, signature] = raw.split(".");
  if (!/^\d+$/.test(id)) return null;
  const expected = await sha256(`${sessionSecret(env)}:${id}`);
  return constantTimeEqual(signature || "", expected) ? Number(id) : null;
}

// ------------------------------------------------------------ turso pipeline

function encodeValue(value) {
  if (value === null || value === undefined) return { type: "null" };
  if (typeof value === "boolean") return { type: "integer", value: value ? "1" : "0" };
  if (typeof value === "number") {
    return Number.isInteger(value)
      ? { type: "integer", value: String(value) }
      : { type: "float", value };
  }
  return { type: "text", value: String(value) };
}

function decodeValue(cell) {
  if (!cell || typeof cell !== "object") return null;
  switch (cell.type) {
    case "integer":
      return Number(cell.value);
    case "float":
      return Number(cell.value);
    case "text":
      return cell.value;
    case "blob":
      return cell.base64 ?? null;
    default:
      return null;
  }
}

function decodeRows(result) {
  const cols = (result.cols || []).map((col) => col.name);
  return (result.rows || []).map((row) => {
    const record = {};
    row.forEach((cell, index) => {
      record[cols[index]] = decodeValue(cell);
    });
    return record;
  });
}

function pipelineUrl(rawUrl) {
  const url = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!url) throw new Error("relay is missing TURSO_DB_URL");
  const http = url
    .replace(/^libsql:\/\//, "https://")
    .replace(/^wss:\/\//, "https://")
    .replace(/^ws:\/\//, "http://");
  if (!/^https?:\/\//.test(http)) {
    throw new Error("TURSO_DB_URL must be a libsql:// or https:// url");
  }
  return `${http}/v2/pipeline`;
}

/**
 * Run statements in one ordered batch. Returns the results for the statements
 * only (the pipeline's own close frame is trimmed off).
 */
async function runBatch(env, statements) {
  const requests = statements.map(({ sql, args }) => {
    const stmt = { sql };
    if (args && args.length) stmt.args = args.map(encodeValue);
    return { type: "execute", stmt };
  });
  requests.push({ type: "close" });

  let response;
  try {
    response = await fetch(pipelineUrl(env.TURSO_DB_URL), {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${env.TURSO_AUTH_TOKEN}`,
      },
      body: JSON.stringify({ requests }),
    });
  } catch (error) {
    throw new Error("turso unreachable");
  }

  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`turso http ${response.status}: ${detail.slice(0, 200)}`);
  }

  const payload = await response.json();
  const results = payload.results || [];
  const out = [];
  for (let index = 0; index < statements.length; index += 1) {
    const entry = results[index] || {};
    if (entry.type !== "ok") {
      const message = entry.error?.message || "statement failed";
      throw new Error(message);
    }
    const result = entry.response?.result || {};
    out.push({
      rows: decodeRows(result),
      affected: Number(result.affected_row_count || 0),
      lastInsertRowId:
        result.last_insert_rowid == null ? null : Number(result.last_insert_rowid),
    });
  }
  return out;
}

/** One transaction: BEGIN, the statements, COMMIT. */
async function runWrite(env, statements) {
  const batch = [{ sql: "BEGIN" }, ...statements, { sql: "COMMIT" }];
  const results = await runBatch(env, batch);
  return results.slice(1, -1);
}

// ------------------------------------------------------------------- schema

let schemaReady = null;

async function applySchema(env) {
  await runBatch(
    env,
    SCHEMA.map((sql) => ({ sql })),
  );
  for (const sql of MIGRATIONS) {
    try {
      await runBatch(env, [{ sql }]);
    } catch (error) {
      // duplicate column: this database was created by an older relay
    }
  }
}

function ensureSchema(env) {
  if (schemaReady === null) {
    schemaReady = applySchema(env).catch((error) => {
      schemaReady = null;
      throw error;
    });
  }
  return schemaReady;
}

// ------------------------------------------------------------------ handlers

function publicUser(row) {
  if (!row) return null;
  const { passcode_hash: _ignored, ...rest } = row;
  return rest;
}

async function currentUser(env, token) {
  const userId = await readToken(env, token);
  if (!userId) return null;
  const [result] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [userId] },
  ]);
  return result.rows[0] ? { id: userId, row: result.rows[0] } : null;
}

async function loginOrRegister(env, body) {
  // keep the cap above the allowed length so a long handle is rejected by
  // HANDLE_RE instead of being silently sliced into a different account
  const username = text(body.username, 64).replace(/^@/, "");
  if (!HANDLE_RE.test(username)) {
    return fail(HANDLE_RULE);
  }
  const passcode = typeof body.passcode === "string" ? body.passcode : "";
  if (passcode.length < MIN_PASSCODE || passcode.length > MAX_PASSCODE) {
    return fail(`passcode must be ${MIN_PASSCODE}-${MAX_PASSCODE} chars`);
  }

  const [found] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE username = ? COLLATE NOCASE", args: [username] },
  ]);
  let row = found.rows[0];
  const official = username.toLowerCase() === ownerHandle(env);

  if (!row) {
    const hash = await hashPasscode(passcode, randomHex(8));
    const [inserted] = await runWrite(env, [
      {
        sql: `INSERT INTO users (username, passcode_hash, bio, ascii_avatar, accent_color, status, is_owner)
              VALUES (?, ?, ?, ?, ?, 'online', ?)`,
        args: [
          username,
          hash,
          "",
          NEW_AVATAR,
          "#7bd88f",
          official ? 1 : 0,
        ],
      },
    ]);
    const [again] = await runBatch(env, [
      { sql: "SELECT * FROM users WHERE id = ?", args: [inserted.lastInsertRowId] },
    ]);
    row = again.rows[0];
  } else if (!row.passcode_hash) {
    // a handle without a passcode is claimable, once
    const hash = await hashPasscode(passcode, randomHex(8));
    await runWrite(env, [
      { sql: "UPDATE users SET passcode_hash = ? WHERE id = ?", args: [hash, row.id] },
    ]);
    row.passcode_hash = hash;
  } else if (!(await verifyPasscode(passcode, row.passcode_hash))) {
    return fail("passcode rejected for that handle", 403, "auth");
  }

  if (!row) return fail("could not open that operator", 500);

  const writes = [
    { sql: "UPDATE users SET status = 'online' WHERE id = ?", args: [row.id] },
  ];
  if (official) {
    // an older row for the official handle is promoted on sight
    writes.push({ sql: "UPDATE users SET is_owner = 1 WHERE id = ?", args: [row.id] });
  }
  await runWrite(env, writes);
  row.status = "online";
  if (official) row.is_owner = 1;

  return json({
    ok: true,
    token: await issueToken(env, row.id),
    user: publicUser(row),
  });
}

async function getState(env) {
  const [users, posts, friendships] = await runBatch(env, [
    { sql: "SELECT * FROM users ORDER BY username COLLATE NOCASE" },
    {
      sql: `SELECT * FROM posts ORDER BY created_at DESC, id DESC LIMIT ${FEED_LIMIT}`,
    },
    { sql: "SELECT user_id, friend_id, status FROM friendships" },
  ]);

  return json({
    ok: true,
    users: users.rows.map(publicUser),
    posts: posts.rows,
    friendships: friendships.rows,
  });
}

async function createPost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401);

  const caption = text(body.caption, MAX_CAPTION);
  const code = typeof body.code_snippet === "string" ? body.code_snippet : "";
  const language = text(body.language, 20).toLowerCase();

  if (!caption) return fail("a caption is required");
  if (!code.trim()) return fail("the post body is empty");
  if (code.length > MAX_CODE) return fail(`code must be under ${MAX_CODE} chars`);
  if (!LANGUAGE_RE.test(language)) return fail("unsupported language tag");

  const [inserted] = await runWrite(env, [
    {
      sql: `INSERT INTO posts (user_id, caption, code_snippet, language, created_at)
            VALUES (?, ?, ?, ?, strftime('%Y-%m-%d %H:%M', 'now'))`,
      args: [me.id, caption, code, language],
    },
  ]);

  return json({ ok: true, id: inserted.lastInsertRowId });
}

async function updateProfile(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401);

  let bio = null;
  let avatar = null;
  let accent = null;
  let status = null;

  if (body.bio !== undefined) {
    bio = text(body.bio, MAX_BIO);
  }
  if (body.ascii_avatar !== undefined) {
    avatar = typeof body.ascii_avatar === "string" ? body.ascii_avatar : "";
    if (avatar.length > MAX_AVATAR) {
      return fail(`portrait must be under ${MAX_AVATAR} chars`);
    }
  }
  if (body.accent_color !== undefined) {
    accent = text(body.accent_color, 7);
    if (!ACCENT_RE.test(accent)) return fail("accent must be a hex color like #7bd88f");
  }
  if (body.status !== undefined) {
    status = text(body.status, 24).toLowerCase();
    if (!STATUSES.has(status)) return fail("status must be online, away or offline");
  }

  await runWrite(env, [
    {
      sql: `UPDATE users SET
              bio = COALESCE(?, bio),
              ascii_avatar = COALESCE(?, ascii_avatar),
              accent_color = COALESCE(?, accent_color),
              status = COALESCE(?, status)
            WHERE id = ?`,
      args: [bio, avatar, accent, status, me.id],
    },
  ]);

  const [updated] = await runBatch(env, [
    { sql: "SELECT * FROM users WHERE id = ?", args: [me.id] },
  ]);

  return json({ ok: true, user: publicUser(updated.rows[0]) });
}

async function toggleFriend(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401);

  const target = Number(body.target_id);
  if (!Number.isInteger(target) || target <= 0) return fail("target_id is required");
  if (target === me.id) return json({ ok: true, result: "self" });

  const [exists] = await runBatch(env, [
    { sql: "SELECT id FROM users WHERE id = ?", args: [target] },
  ]);
  if (!exists.rows[0]) return fail("no such operator", 404);

  const [links] = await runBatch(env, [
    {
      sql: `SELECT user_id, friend_id, status FROM friendships
            WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)`,
      args: [me.id, target, target, me.id],
    },
  ]);

  const outgoing = links.rows.find((row) => row.user_id === me.id)?.status;
  const incoming = links.rows.find((row) => row.user_id === target)?.status;

  if (outgoing === "accepted" || incoming === "accepted") {
    return json({ ok: true, result: "already" });
  }
  if (incoming === "pending") {
    await runWrite(env, [
      {
        sql: "UPDATE friendships SET status = 'accepted' WHERE user_id = ? AND friend_id = ?",
        args: [target, me.id],
      },
      {
        sql: `INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'accepted')
              ON CONFLICT(user_id, friend_id) DO UPDATE SET status = 'accepted'`,
        args: [me.id, target],
      },
    ]);
    return json({ ok: true, result: "accepted" });
  }
  if (outgoing === "pending") {
    return json({ ok: true, result: "pending" });
  }

  await runWrite(env, [
    {
      sql: `INSERT INTO friendships (user_id, friend_id, status) VALUES (?, ?, 'pending')
            ON CONFLICT(user_id, friend_id) DO NOTHING`,
      args: [me.id, target],
    },
  ]);
  return json({ ok: true, result: "sent" });
}

async function deletePost(env, body) {
  const me = await currentUser(env, body.token);
  if (!me) return fail("sign in again: session token rejected", 401);

  const postId = Number(body.post_id);
  if (!Number.isInteger(postId) || postId <= 0) return fail("post_id is required");

  const [found] = await runBatch(env, [
    { sql: "SELECT id, user_id FROM posts WHERE id = ?", args: [postId] },
  ]);
  const post = found.rows[0];
  if (!post) return fail("that post is already gone", 404);

  // author, or the official account -- never anyone else
  if (Number(post.user_id) !== me.id && !isOwnerRow(me.row)) {
    return fail("only the author or an [OWNER] can delete that post", 403);
  }

  await runWrite(env, [{ sql: "DELETE FROM posts WHERE id = ?", args: [postId] }]);
  return json({ ok: true, deleted: postId });
}

// -------------------------------------------------------------------- routes

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }
    if (request.method === "GET") {
      return json({ ok: true, service: "enaid-relay", actions: [...ACTIONS] });
    }
    if (request.method !== "POST") {
      return fail("POST only", 405);
    }

    const declared = Number(request.headers.get("content-length") || 0);
    if (declared > MAX_BODY_BYTES) return fail("request body too large", 413);

    let body;
    try {
      const raw = await request.text();
      if (raw.length > MAX_BODY_BYTES) return fail("request body too large", 413);
      body = JSON.parse(raw || "{}");
    } catch (error) {
      return fail("invalid JSON body");
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return fail("invalid JSON body");
    }

    const action = body.action;
    if (!ACTIONS.has(action)) return fail("unknown action", 404);

    try {
      await ensureSchema(env);
      switch (action) {
        case "login_or_register":
          return await loginOrRegister(env, body);
        case "get_state":
          return await getState(env);
        case "create_post":
          return await createPost(env, body);
        case "update_profile":
          return await updateProfile(env, body);
        case "toggle_friend":
          return await toggleFriend(env, body);
        case "delete_post":
          return await deletePost(env, body);
        default:
          return fail("unknown action", 404);
      }
    } catch (error) {
      return fail(error?.message || "relay failed", 500);
    }
  },
};
