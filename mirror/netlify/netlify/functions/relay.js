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
 * The forward is transparent: the JSON body (action, token, payload) and the
 * caller's X-Forwarded-For go upstream unchanged, and the relay's status and
 * body come back untouched. No secret lives here -- the mirror holds no Turso
 * credentials and cannot read a token beyond passing it through.
 */

const UPSTREAM = (
  process.env.ENAID_RELAY_UPSTREAM || "https://enaid.orparton.com"
).replace(/\/+$/, "");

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

exports.handler = async function handler(event) {
  if (event.httpMethod !== "POST") {
    return reply(405, { ok: false, error: "POST only" });
  }

  // Netlify hands body over as text, possibly base64-encoded for binary
  // content; the relay speaks JSON either way, so pass the bytes through.
  const body = event.isBase64Encoded
    ? Buffer.from(event.body || "", "base64").toString("utf8")
    : event.body || "{}";

  const headers = { "content-type": "application/json" };
  const incoming = event.headers || {};
  const forwarded = incoming["x-forwarded-for"] || incoming["client-ip"];
  if (forwarded) {
    headers["x-forwarded-for"] = forwarded;
  }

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
