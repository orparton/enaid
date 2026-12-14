/**
 * enaid relay mirror -- a zero-dependency Vercel function in front of the
 * public relay, for networks that block orparton.com or *.workers.dev.
 *
 * Deploy once, from this folder:
 *
 *   cd mirror/vercel
 *   npx vercel --prod
 *
 * then point the client at it:
 *
 *   ENAID_RELAY_FALLBACK_URL=https://<project>.vercel.app
 *
 * The client uses it only after the primary relay fails to connect, and the
 * session stays on it while it answers. `vercel.json` sends `POST /` here, so
 * the mirror URL is a bare host; `/api/relay` works too, for both POST and
 * anything that probes the endpoint. Every other request, including a browser
 * GET `/`, is served the static page in `public/index.html`.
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

const UPSTREAM =
  (process.env.ENAID_RELAY_UPSTREAM || "https://enaid.orparton.com").replace(/\/+$/, "");
const MIRROR_SECRET = String(process.env.MIRROR_HMAC_SECRET || "");

/** The address this request came from, as the platform reported it. */
function clientAddress(request) {
  const forwarded = String(request.headers["x-forwarded-for"] || "");
  const first = forwarded.split(",")[0].trim();
  return first || String(request.headers["client-ip"] || "").trim();
}

/** Identity headers for the relay: the caller's address, signed when we can. */
function mirrorHeaders(clientIp) {
  const headers = { "content-type": "application/json" };
  const forwarded = clientIp;
  if (forwarded) headers["x-forwarded-for"] = forwarded;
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

module.exports = async function handler(request, response) {
  if (request.method !== "POST") {
    response.status(405).json({ ok: false, error: "POST only" });
    return;
  }

  // Vercel parses a JSON content-type into request.body; anything else (or a
  // raw read) arrives as a string, so accept both without touching the bytes.
  const body =
    typeof request.body === "string"
      ? request.body
      : JSON.stringify(request.body ?? {});

  const headers = mirrorHeaders(clientAddress(request));

  try {
    const upstream = await fetch(UPSTREAM, {
      method: "POST",
      headers,
      body,
      signal: AbortSignal.timeout(10_000),
    });
    const text = await upstream.text();
    response.status(upstream.status);
    response.setHeader("content-type", "application/json");
    response.setHeader("cache-control", "no-store");
    response.send(text);
  } catch (error) {
    response.status(502).json({
      ok: false,
      error: "mirror could not reach the relay (" + (error?.name || "error") + ")",
    });
  }
};
