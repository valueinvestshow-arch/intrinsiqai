// Sign in with Google (OAuth 2.0, authorization-code flow). Needs two secrets: GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.
//   GET /api/auth/google            -> sends the browser to Google
//   GET /api/auth/google/callback   -> Google sends it back here; we sign the person in and go to /app
// Only the email address is requested. An account is keyed by email, so Google and the email link reach the same account.
import { randomToken, createSession, sessionCookie } from "../lib.js";

const STATE_COOKIE = "__Host-bb_oauth";
const JOIN_COOKIE = "__Host-bb_join";   // set when someone starts from the waitlist form, with consent ticked
const JOIN_CONSENT_TEXT = "Email me about BuyBelow early access. Unsubscribe any time.";
const joinCookie = (value, clear = false) => `${JOIN_COOKIE}=${clear ? "" : value}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${clear ? 0 : 600}`;
const stateCookie = (value, clear = false) => `${STATE_COOKIE}=${clear ? "" : value}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${clear ? 0 : 600}`;
const redirectUri = (request) => new URL("/api/auth/google/callback", request.url).toString();
const back = (request, why) => new URL("/app?signin=" + why, request.url).toString();

function cookie(request, name) {
  for (const part of (request.headers.get("Cookie") || "").split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return null;
}

// Secrets pasted into the dashboard sometimes carry spaces, line breaks, quotes or the "NAME=" prefix from a settings file.
const clean = (v, name) => String(v || "").trim().replace(new RegExp("^" + name + "\\s*=\\s*"), "").replace(/^["']|["']$/g, "").trim();
export const googleEnabled = (env) => !!(env.GOOGLE_CLIENT_ID && env.GOOGLE_CLIENT_SECRET);

export function start({ request, env }) {
  if (!googleEnabled(env)) return Response.redirect(back(request, "google-off"), 302);
  // "state" ties Google's reply to this browser, so nobody can be signed in to an account by a forged link.
  const state = randomToken(24);
  const url = new URL("https://accounts.google.com/o/oauth2/v2/auth");
  url.search = new URLSearchParams({ client_id: clean(env.GOOGLE_CLIENT_ID, "GOOGLE_CLIENT_ID"), redirect_uri: redirectUri(request), response_type: "code", scope: "openid email", state, prompt: "select_account" }).toString();
  const headers = new Headers({ Location: url.toString(), "Cache-Control": "no-store" });
  headers.append("Set-Cookie", stateCookie(state));
  // Joining the waitlist needs the consent box ticked on the page; remember which form it came from.
  const q = new URL(request.url).searchParams, form = q.get("join");
  headers.append("Set-Cookie", (form === "hero" || form === "final") && q.get("consent") === "1" ? joinCookie(form) : joinCookie("", true));
  return new Response(null, { status: 302, headers });
}

// The ID token comes straight from Google over HTTPS in exchange for our secret, so its contents can be trusted
// without checking the signature; we still check who it was issued for and that it is current.
function readIdToken(idToken, clientId) {
  try {
    const part = idToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const claims = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(part), (c) => c.charCodeAt(0))));
    const issuerOk = claims.iss === "https://accounts.google.com" || claims.iss === "accounts.google.com";
    if (!issuerOk || claims.aud !== clientId || !(claims.exp * 1000 > Date.now())) return null;
    if (!claims.email || claims.email_verified !== true) return null;
    return String(claims.email).trim().toLowerCase();
  } catch { return null; }
}

export async function callback({ request, env }) {
  const url = new URL(request.url), joining = ["hero", "final"].includes(cookie(request, JOIN_COOKIE));
  // On failure, say which step failed, and go back to wherever the person started.
  const fail = (why) => {
    const headers = new Headers({ Location: new URL((joining ? "/?signin=" : "/app?signin=") + why + (joining ? "#top" : ""), request.url).toString(), "Cache-Control": "no-store" });
    headers.append("Set-Cookie", stateCookie("", true)); headers.append("Set-Cookie", joinCookie("", true));
    return new Response(null, { status: 302, headers });
  };
  if (!googleEnabled(env) || !env.DB) return fail("google-off");
  if (url.searchParams.get("error")) return fail("google-cancelled");   // e.g. the person pressed Cancel at Google
  const state = url.searchParams.get("state"), code = url.searchParams.get("code"), expected = cookie(request, STATE_COOKIE);
  if (!code || !state || !expected || state !== expected) return fail("google-expired");

  let tokens;
  try {
    const res = await fetch(env.GOOGLE_TOKEN_URL || "https://oauth2.googleapis.com/token", {   // the override is for local tests only

      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ code, client_id: clean(env.GOOGLE_CLIENT_ID, "GOOGLE_CLIENT_ID"), client_secret: clean(env.GOOGLE_CLIENT_SECRET, "GOOGLE_CLIENT_SECRET"), redirect_uri: redirectUri(request), grant_type: "authorization_code" }).toString(),
    });
    if (!res.ok) {
      // Google says why: a wrong client ID or secret, a return address it doesn't know, or a code that was already used or expired.
      let err = ""; try { err = (await res.json()).error || ""; } catch {}
      return fail(err === "invalid_client" || err === "unauthorized_client" ? "google-keys" : err === "redirect_uri_mismatch" ? "google-redirect" : err === "invalid_grant" ? "google-expired" : "google-failed");
    }
    tokens = await res.json();
  } catch { return fail("google-failed"); }

  const email = tokens && tokens.id_token ? readIdToken(tokens.id_token, clean(env.GOOGLE_CLIENT_ID, "GOOGLE_CLIENT_ID")) : null;
  if (!email || email.length > 254) return fail("google-email");

  // Local development only (.dev.vars): new accounts start subscribed.
  const plan = env.DEV_ECHO_LOGIN_LINK === "1" && env.DEV_AUTO_SUBSCRIBE === "1" ? "premium" : "free";
  await env.DB.prepare("INSERT OR IGNORE INTO users (id, email, plan) VALUES (?1, ?2, ?3)").bind(randomToken(12), email, plan).run();
  const user = await env.DB.prepare("SELECT id FROM users WHERE email = ?1").bind(email).first();
  const session = await createSession(env, user.id);
  // Started from the waitlist form: add them to the list with the consent they gave, and send them back to the page.
  const join = cookie(request, JOIN_COOKIE);
  if (join === "hero" || join === "final") {
    await env.DB.prepare("INSERT OR IGNORE INTO waitlist (email, current_method, source, consent, consent_text) VALUES (?1, NULL, ?2, 1, ?3)").bind(email, join, JOIN_CONSENT_TEXT).run();
  }
  const to = join === "hero" || join === "final" ? "/?joined=google#" + (join === "final" ? "join" : "top") : "/app";
  const headers = new Headers({ Location: new URL(to, request.url).toString(), "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" });
  headers.append("Set-Cookie", sessionCookie(session)); headers.append("Set-Cookie", stateCookie("", true)); headers.append("Set-Cookie", joinCookie("", true));
  return new Response(null, { status: 302, headers });
}
