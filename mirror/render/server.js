/**
 * enaid relay mirror -- a zero-dependency Render web service in front of the
 * public relay, the third built-in mirror after mirror/vercel/ and
 * mirror/netlify/, for networks that block orparton.com or *.workers.dev.
 *
 * Deploy once, from this folder, as a Render Web Service:
 *
 *   cd mirror/render
 *   # New > Web Service, runtime Node, build `npm install`, start `npm start`,
 *   # health check path /healthz.
 *
 * The endpoint is https://<service>.onrender.com/api/relay, which is what
 * `db.py` lists as the third fallback. `GET /` serves the static project page
 * in public/index.html, and `GET /healthz` answers Render's health check so a
 * sleeping instance is woken by the platform rather than by a login.
 *
 * Client address: the relay rate-limits per address, but a mirror strips the
 * caller's one down to its own, so a whole school would share a single bucket.
 * This service forwards the address it actually saw in `x-mirror-client-ip`,
 * signed with MIRROR_HMAC_SECRET over `<timestamp>:<address>` and accompanied
 * by `x-mirror-timestamp`/`x-mirror-sig`. Set the identical secret on the
 * Worker and here, and every client behind this mirror keeps its own bucket.
 * Without the secret the address is still forwarded, unsigned, and the relay
 * puts the room in a separate, wider bucket instead of trusting it.
 *
 * The forward is otherwise transparent: the JSON body (action, token, payload)
 * and the relay's status and body pass through untouched. No database secret
 * lives here -- the mirror holds no Turso credentials and cannot read a token
 * beyond passing it through.
 */

import { createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const UPSTREAM = (
  process.env.ENAID_RELAY_UPSTREAM || "https://enaid.orparton.com"
).replace(/\/+$/, "");
const MIRROR_SECRET = String(process.env.MIRROR_HMAC_SECRET || "");
const PORT = Number(process.env.PORT) || 3000;
// One action is a login, a post or a page of the feed; anything past this is
// not the relay's protocol, so the body is refused instead of buffered blindly.
const BODY_LIMIT = 1_000_000;
const JSON_HEADERS = {
  "content-type": "application/json",
  "cache-control": "no-store",
};

// Read once: the page never changes while the instance runs, and Render's
// filesystem is read-only anyway.
let page = null;
try {
  page = readFileSync(join(HERE, "public", "index.html"));
} catch {
  page = null; // reported per request, so /api/relay still forwards
}

function sendJson(response, status, payload, extra = {}) {
  response.writeHead(status, { ...JSON_HEADERS, ...extra });
  response.end(JSON.stringify(payload));
}

/** The address this request came from: Render's header, then the socket. */
function clientAddress(request) {
  const forwarded = String(request.headers["x-forwarded-for"] || "");
  const first = forwarded.split(",")[0].trim();
  if (first) return first;
  return String(request.socket?.remoteAddress || "").trim();
}

/** Identity headers for the relay: the caller's address, signed when we can. */
function mirrorHeaders(clientIp) {
  const headers = { "content-type": "application/json" };
  if (clientIp) headers["x-forwarded-for"] = clientIp;
  if (!clientIp) return headers;
  headers["x-mirror-client-ip"] = clientIp;
  if (MIRROR_SECRET) {
    // seconds, not milliseconds: the relay accepts a one-minute window
    const stamp = String(Math.floor(Date.now() / 1000));
    headers["x-mirror-timestamp"] = stamp;
    headers["x-mirror-sig"] = createHmac("sha256", MIRROR_SECRET)
      .update(`${stamp}:${clientIp}`)
      .digest("hex");
  }
  return headers;
}

function readBody(request) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    request.on("data", (chunk) => {
      size += chunk.length;
      if (size > BODY_LIMIT) {
        reject(new Error("body too large"));
        request.destroy();
        return;
      }
      chunks.push(chunk);
    });
    request.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    request.on("error", reject);
  });
}

async function forward(request, response) {
  let body;
  try {
    body = await readBody(request);
  } catch {
    sendJson(response, 413, { ok: false, error: "request body too large" });
    return;
  }

  const headers = mirrorHeaders(clientAddress(request));

  try {
    const upstream = await fetch(UPSTREAM, {
      method: "POST",
      headers,
      body: body || "{}",
      signal: AbortSignal.timeout(10_000),
    });
    const text = await upstream.text();
    response.writeHead(upstream.status, JSON_HEADERS);
    response.end(text);
  } catch (error) {
    sendJson(response, 502, {
      ok: false,
      error:
        "mirror could not reach the relay (" + (error?.name || "error") + ")",
    });
  }
}

const server = createServer(async (request, response) => {
  const method = request.method || "GET";
  const path = (request.url || "/").split("?")[0].replace(/\/+$/, "") || "/";
  const readable = method === "GET" || method === "HEAD";

  if ((path === "/" || path === "/index.html") && readable) {
    if (!page) {
      response.writeHead(503, { "content-type": "text/plain; charset=utf-8" });
      response.end("mirror page unavailable\n");
      return;
    }
    response.writeHead(200, {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "public, max-age=300",
    });
    response.end(method === "HEAD" ? undefined : page);
    return;
  }

  if (path === "/healthz" && readable) {
    response.writeHead(200, JSON_HEADERS);
    response.end(method === "HEAD" ? undefined : JSON.stringify({ ok: true }));
    return;
  }

  if (path === "/api/relay") {
    if (method !== "POST") {
      sendJson(
        response,
        405,
        { ok: false, error: "POST only" },
        { allow: "POST" },
      );
      return;
    }
    await forward(request, response);
    return;
  }

  if (path === "/" || path === "/index.html" || path === "/healthz") {
    sendJson(
      response,
      405,
      { ok: false, error: "GET only" },
      { allow: "GET, HEAD" },
    );
    return;
  }

  sendJson(response, 404, { ok: false, error: "not found" });
});

server.listen(PORT, () => {
  console.log(`enaid mirror listening on :${PORT} -> ${UPSTREAM}`);
});
