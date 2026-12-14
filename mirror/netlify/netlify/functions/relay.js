/**
 * enaid relay mirror -- a zero-dependency Netlify function in front of the
 * public relay, the backup to mirror/vercel/ for networks that block
 * orparton.com or *.workers.dev.
 *
 * Deploy once, from this folder:
 *
 *   cd mirror/netlify
 *   npx netlify deploy --prod
 *
 * The endpoint is https://<site>.netlify.app/api/relay (`netlify.toml` routes
 * it to this function), which is what `db.py` lists as the second fallback.
 * Deployments that omit netlify.toml can still reach it at
 * `/.netlify/functions/relay`.
 *
 * Client address: the relay rate-limits per address, but a mirror strips the
 * caller's one down to its own, so a whole school would share a single bucket.
 * This function forwards the address it actually saw in `x-mirror-client-ip`,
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

const { createHmac } = require("node:crypto");

const UPSTREAM = (
  process.env.ENAID_RELAY_UPSTREAM || "https://enaid.orparton.com"
).replace(/\/+$/, "");
const MIRROR_SECRET = String(process.env.MIRROR_HMAC_SECRET || "");

const JSON_HEADERS = {
  "content-type": "application/json",
  "cache-control": "no-store",
};

function reply(statusCode, payload) {
  return {
    statusCode,
    headers: { ...JSON_HEADERS },
    body: typeof payload === "string" ? payload : JSON.stringify(payload),
  };
}

/** The address this request came from, as Netlify reported it. */
function clientAddress(event) {
  const incoming = event.headers || {};
  const forwarded = String(incoming["x-forwarded-for"] || "");
  const first = forwarded.split(",")[0].trim();
  return first || String(incoming["client-ip"] || "").trim();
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

exports.handler = async function handler(event) {
  if (event.httpMethod !== "POST") {
    return reply(405, { ok: false, error: "POST only" });
  }

  // Netlify hands body over as text, possibly base64-encoded for binary
  // content; the relay speaks JSON either way, so pass the bytes through.
  const body = event.isBase64Encoded
    ? Buffer.from(event.body || "", "base64").toString("utf8")
    : event.body || "{}";

  const headers = mirrorHeaders(clientAddress(event));

  try {
    const upstream = await fetch(UPSTREAM, {
      method: "POST",
      headers,
      body,
      signal: AbortSignal.timeout(10_000),
    });
    const text = await upstream.text();
    return reply(upstream.status, text);
  } catch (error) {
    return reply(502, {
      ok: false,
      error:
        "mirror could not reach the relay (" +
        (error?.name || "error") +
        ")",
    });
  }
};
