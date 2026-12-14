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
 * The forward is transparent: the JSON body (action, token, payload) and the
 * caller's X-Forwarded-For go upstream unchanged, and the relay's status and
 * body come back untouched. No secret lives here -- the mirror holds no Turso
 * credentials and cannot read a token beyond passing it through.
 */

const UPSTREAM =
  (process.env.ENAID_RELAY_UPSTREAM || "https://enaid.orparton.com").replace(/\/+$/, "");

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

  const headers = { "content-type": "application/json" };
  const forwarded = request.headers["x-forwarded-for"];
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
