import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";

import {
  BADGE_ORDER,
  BADGE_PRIORITY,
  computeBadges,
  getState,
  linkGithub,
  parseExtraBadges,
} from "./worker.js";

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
  assert.ok(!computeBadges(operator({ id: 26 })).includes("early"));
  assert.ok(computeBadges(operator({ id: 25 })).includes("early"));
});

test("early belongs to the first 25 non-owner accounts", () => {
  const earlyIds = new Set(Array.from({ length: 25 }, (_, index) => index + 2));
  const badges = (fields) => computeBadges(operator(fields), {}, earlyIds);
  assert.ok(!badges({ id: 1, is_owner: 1 }).includes("early"));
  assert.ok(badges({ id: 26 }).includes("early"));
  assert.ok(!badges({ id: 27 }).includes("early"));
  assert.ok(!badges({ id: 3, is_owner: 1 }).includes("early"));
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
  // a non-owner earns every badge except [owner]
  const expected = BADGE_ORDER.filter((name) => name !== "owner");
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
  assert.deepEqual(BADGE_PRIORITY.slice(0, 2), ["owner", "legend"]);
});

// ------------------------------------------------------------------ linking

const LINK_ENV = {
  TURSO_DB_URL: "libsql://enaid-test.turso.io",
  TURSO_AUTH_TOKEN: "test-token",
  ENAID_SESSION_SECRET: "test-session-secret",
};

/** A valid 7-day relay session token for one user id. */
function sessionToken(userId, secret = LINK_ENV.ENAID_SESSION_SECRET) {
  const expires = Math.floor(Date.now() / 1000) + 3600;
  const payload = `${userId}.${expires}`;
  const signature = createHmac("sha256", secret).update(payload).digest("hex");
  return `${payload}.${signature}`;
}

/** Turso pipeline cells, shaped the way runBatch decodes them. */
const intCell = (value) => ({ type: "integer", value: String(value) });
const textCell = (value) => ({ type: "text", value });
const nullCell = () => ({ type: "null" });
const okResult = (cols = [], rows = []) => ({
  type: "ok",
  response: { result: { cols: cols.map((name) => ({ name })), rows } },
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
function stubLink({ userId = 7, holderId = null, login = 4242 } = {}) {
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
              textCell("sha256$salt$digest"),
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
  const stub = stubLink();
  try {
    const response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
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
  const stub = stubLink({ holderId: 9 });
  try {
    const response = await linkGithub(LINK_ENV, {
      token: sessionToken(7),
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
            ["id", "username", "is_owner", "github_id", "extra_badges"],
            [[int(3), text("hexwitch"), int(0), nul(), text("VIP, bug-hunter")]],
          );
        }
        if (sql.includes("FROM users WHERE is_owner = 0 ORDER BY id")) {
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
        if (sql.includes("FROM post_yanks GROUP BY")) {
          return ok(["user_id", "total"], [[int(3), int(10)]]);
        }
        if (sql.includes("JOIN posts p")) {
          return ok(["user_id", "total"], [[int(3), int(1000)]]);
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
    assert.equal(user.badge_stats.yanks_received, 1000);
    assert.equal(user.badge_stats.yanks_given, 10);
    assert.equal(user.badge_stats.friends, 3);
    assert.deepEqual(user.badges, [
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
