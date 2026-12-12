// Israel Plus server (Cloudflare Worker).
//
// Viewers:  /p/<token>.m3u       personal playlist
//           /c/<token>/<id>      a channel: logs the tune, then sends the player to the stream
//           /m/<token>.mp4       the message video meant for this viewer
// GitHub:   /api/ingest          the 3-hourly check uploads the playlist and channel status
//           /api/sync            infobar + message headline for the EPG it builds
//           /api/dirty           public yes/no: did the EPG settings change since the last build
// Admin:    /admin/              the dashboard (static files in public/admin)
//           /admin/api/...       its API, behind the password login
//
// Storage: D1 (viewers, events, messages, settings) and KV (playlist, status, message videos).

const REPO = "albilia/israel-plus-updater";
const OIDC_AUD = "israel-plus";
const SESSION_DAYS = 30;
const DEDUPE_SECONDS = 60;

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const p = url.pathname;
    try {
      let m;
      if ((m = p.match(/^\/p\/([A-Za-z0-9]+)(?:\.m3u8?)?$/))) return await playlist(req, env, ctx, m[1]);
      if ((m = p.match(/^\/c\/([A-Za-z0-9]+)\/([a-f0-9]+)$/))) return await channel(req, env, ctx, m[1], m[2]);
      if ((m = p.match(/^\/m\/([A-Za-z0-9]+)\.mp4$/))) return await messageVideo(req, env, ctx, m[1]);
      if (p === "/api/ingest" && req.method === "POST") return await ingest(req, env);
      if (p === "/api/sync") return await sync(req, env);
      if (p === "/api/dirty") return json({ dirty: await isDirty(env) });
      if (p === "/admin/login" && req.method === "POST") return await login(req, env);
      if (p === "/admin/logout") return logout();
      if (p.startsWith("/admin/api/")) {
        if (!(await authed(req, env))) return json({ error: "login" }, 401);
        return await adminApi(req, env, p.slice("/admin/api/".length));
      }
      if (p === "/" || p === "/admin") return Response.redirect(url.origin + "/admin/", 302);
      return new Response("Not found", { status: 404 });
    } catch (e) {
      console.error(e && e.stack || e);
      return new Response("Server error", { status: 500 });
    }
  },
};

// ------------------------------------------------------------------ helpers

const json = (data, status = 200, headers = {}) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json; charset=utf-8", ...headers } });

const now = () => Math.floor(Date.now() / 1000);

function randomToken(n = 10) {
  const abc = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const b = crypto.getRandomValues(new Uint8Array(n));
  return Array.from(b, x => abc[x % abc.length]).join("");
}

const enc = new TextEncoder();
const b64url = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const fromB64url = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), c => c.charCodeAt(0));

async function sha256hex(s) {
  const d = await crypto.subtle.digest("SHA-256", enc.encode(s));
  return Array.from(new Uint8Array(d), b => b.toString(16).padStart(2, "0")).join("");
}

// Base playlist and status from the last check, cached in memory for a minute.
let baseCache = { at: 0, data: null };
async function getBase(env) {
  if (Date.now() - baseCache.at < 60000 && baseCache.data) return baseCache.data;
  const data = await env.KV.get("base", "json");
  baseCache = { at: Date.now(), data };
  return data;
}

async function getViewer(env, token) {
  const v = await env.DB.prepare("SELECT * FROM viewers WHERE id = ?").bind(token).first();
  if (!v) return { v: null, ok: false, why: "unknown" };
  if (v.revoked) return { v, ok: false, why: "revoked" };
  if (v.expires_at && v.expires_at < now()) return { v, ok: false, why: "expired" };
  return { v, ok: true };
}

function clientInfo(req) {
  const cf = req.cf || {};
  return {
    ip: req.headers.get("cf-connecting-ip") || "",
    place: [cf.city, cf.country].filter(Boolean).join(", "),
    ua: (req.headers.get("user-agent") || "").slice(0, 200),
  };
}

// One row per tune; repeated hits on the same thing within a minute are not logged again.
async function logEvent(env, req, v, kind, channel = "") {
  const t = now();
  if (v.last_seen && t - v.last_seen < DEDUPE_SECONDS && (v.last_kind || "") === kind && (v.last_channel || "") === channel) return;
  const c = clientInfo(req);
  await env.DB.batch([
    env.DB.prepare("INSERT INTO events (viewer_id, ts, kind, channel, ip, place, ua) VALUES (?, ?, ?, ?, ?, ?, ?)")
      .bind(v.id, t, kind, channel, c.ip, c.place, c.ua),
    env.DB.prepare("UPDATE viewers SET last_seen = ?, last_kind = ?, last_channel = ?, last_ip = ?, last_place = ?, last_ua = ? WHERE id = ?")
      .bind(t, kind, channel, c.ip, c.place, c.ua, v.id),
  ]);
}

function denied(why) {
  const text = why === "expired" ? "The link has expired" : "This link is not active";
  return new Response(text, { status: 403, headers: { "content-type": "text/plain; charset=utf-8" } });
}

// The newest message meant for this viewer (sent to them, or to everyone).
async function messageFor(env, viewerId) {
  return await env.DB.prepare(
    `SELECT m.* FROM messages m
     WHERE m.active = 1 AND (m.expires_at IS NULL OR m.expires_at > ?)
       AND (m.target = 'all' OR EXISTS (SELECT 1 FROM message_targets t WHERE t.message_id = m.id AND t.viewer_id = ?))
     ORDER BY m.created_at DESC LIMIT 1`).bind(now(), viewerId).first();
}

// ------------------------------------------------------------------ viewers

async function playlist(req, env, ctx, token) {
  const { v, ok, why } = await getViewer(env, token);
  if (!ok) return denied(why);
  const base = await getBase(env);
  if (!base) return new Response("#EXTM3U\n", { headers: { "content-type": "audio/x-mpegurl; charset=utf-8" } });
  const origin = new URL(req.url).origin;
  const lines = [`#EXTM3U url-tvg="${base.epg_url}" x-tvg-url="${base.epg_url}"`];

  const msg = await messageFor(env, token);
  if (msg) {
    const mc = base.messages_channel || {};
    const group = msg.group_label ? `📢 ${msg.group_label}` : (mc.group || "📢 הודעות");
    lines.push(`#EXTINF:-1 tvg-name="${mc.name || "הודעות"}" tvg-id="messages.il" tvg-chno="${mc.chno || 1}" ` +
      `tvg-logo="${mc.logo || ""}" group-title="${group}" tvg-shift="0",${mc.name || "הודעות"}`);
    lines.push(`${origin}/m/${token}.mp4?v=${msg.id}`);
  }
  for (const e of base.entries) {
    const attrs = Object.entries(e.attrs).map(([k, val]) => `${k}="${val}"`).join(" ");
    lines.push(`#EXTINF:-1 ${attrs},${e.title}`);
    lines.push(`${origin}/c/${token}/${e.id}`);
  }
  ctx.waitUntil(logEvent(env, req, v, "playlist"));
  return new Response(lines.join("\n") + "\n", {
    headers: { "content-type": "audio/x-mpegurl; charset=utf-8", "cache-control": "no-store" },
  });
}

async function channel(req, env, ctx, token, id) {
  const { v, ok, why } = await getViewer(env, token);
  if (!ok) return denied(why);
  const base = await getBase(env);
  const e = base && base.entries.find(x => x.id === id);
  if (!e) return new Response("Channel not found", { status: 404 });
  ctx.waitUntil(logEvent(env, req, v, "channel", e.title));
  if (e.kind === "media") {
    // A one-line master playlist: the player fetches it once from here, then refreshes the
    // stream straight from its CDN, so this server is not in the way while watching.
    const res = e.height ? `,RESOLUTION=${Math.round(e.height * 16 / 9)}x${e.height}` : "";
    const body = `#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=${e.bw || 3000000}${res}\n${e.url}\n`;
    return new Response(body, { headers: { "content-type": "application/vnd.apple.mpegurl", "cache-control": "no-store" } });
  }
  return new Response(null, { status: 302, headers: { location: e.url, "cache-control": "no-store" } });
}

async function messageVideo(req, env, ctx, token) {
  const { v, ok, why } = await getViewer(env, token);
  if (!ok) return denied(why);
  const msg = await messageFor(env, token);
  if (!msg) return new Response("No message", { status: 404 });
  const buf = await env.KV.get(`video:${msg.id}`, "arrayBuffer");
  if (!buf) return new Response("No video", { status: 404 });
  if (req.method !== "HEAD") ctx.waitUntil(logEvent(env, req, v, "message", msg.headline || ""));
  return ranged(req, buf, "video/mp4");
}

function ranged(req, buf, type) {
  const size = buf.byteLength;
  const h = { "content-type": type, "accept-ranges": "bytes", "cache-control": "no-store" };
  const r = (req.headers.get("range") || "").match(/^bytes=(\d*)-(\d*)$/);
  if (!r) return new Response(req.method === "HEAD" ? null : buf, { headers: { ...h, "content-length": String(size) } });
  let start = r[1] === "" ? size - Number(r[2]) : Number(r[1]);
  let end = r[1] === "" || r[2] === "" ? size - 1 : Math.min(Number(r[2]), size - 1);
  if (start < 0) start = 0;
  if (start > end || start >= size) return new Response(null, { status: 416, headers: { "content-range": `bytes */${size}` } });
  return new Response(req.method === "HEAD" ? null : buf.slice(start, end + 1), {
    status: 206, headers: { ...h, "content-range": `bytes ${start}-${end}/${size}`, "content-length": String(end - start + 1) },
  });
}

// ------------------------------------------------------------------ GitHub

// The GitHub workflow proves who it is with a GitHub OIDC token: no shared secret to keep.
let jwksCache = { at: 0, keys: null };
async function verifyGithub(req) {
  const m = (req.headers.get("authorization") || "").match(/^Bearer (.+)$/);
  if (!m) return false;
  const [h, pl, sig] = m[1].split(".");
  if (!sig) return false;
  const header = JSON.parse(new TextDecoder().decode(fromB64url(h)));
  const claims = JSON.parse(new TextDecoder().decode(fromB64url(pl)));
  if (claims.iss !== "https://token.actions.githubusercontent.com" || claims.aud !== OIDC_AUD ||
      claims.repository !== REPO || claims.exp < now()) return false;
  if (Date.now() - jwksCache.at > 3600000 || !jwksCache.keys) {
    const r = await fetch("https://token.actions.githubusercontent.com/.well-known/jwks");
    jwksCache = { at: Date.now(), keys: (await r.json()).keys };
  }
  const jwk = jwksCache.keys.find(k => k.kid === header.kid);
  if (!jwk) return false;
  const key = await crypto.subtle.importKey("jwk", jwk, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
  return await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, fromB64url(sig), enc.encode(`${h}.${pl}`));
}

async function settings(env) {
  const rows = (await env.DB.prepare("SELECT key, value FROM settings").all()).results;
  return Object.fromEntries(rows.map(r => [r.key, r.value]));
}

// What the EPG built on GitHub depends on: the infobar and the message for everyone.
async function epgInputs(env) {
  const s = await settings(env);
  const all = await env.DB.prepare(
    "SELECT headline, text FROM messages WHERE active = 1 AND target = 'all' AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT 1")
    .bind(now()).first();
  const data = {
    infobar: { enabled: s.infobar_enabled === "1", text: s.infobar_text || "", until: s.infobar_until || "" },
    channel: all ? { enabled: true, headline: all.headline, text: all.text } : { enabled: false },
  };
  data.hash = (await sha256hex(JSON.stringify([data.infobar, data.channel]))).slice(0, 16);
  return data;
}

async function sync(req, env) {
  if (!(await verifyGithub(req))) return json({ error: "unauthorized" }, 401);
  return json(await epgInputs(env));
}

async function isDirty(env) {
  const built = await env.KV.get("built_hash");
  return built !== (await epgInputs(env)).hash;
}

async function ingest(req, env) {
  if (!(await verifyGithub(req))) return json({ error: "unauthorized" }, 401);
  const body = await req.json();
  if (!Array.isArray(body.entries) || body.entries.length < 10) return json({ error: "bad payload" }, 400);
  await env.KV.put("base", JSON.stringify({
    entries: body.entries, epg_url: body.epg_url, messages_channel: body.messages_channel, updated: body.updated,
  }));
  await env.KV.put("status", JSON.stringify({ status: body.status, updated: body.updated, infobar: body.infobar || null }));
  if (body.built_hash) await env.KV.put("built_hash", body.built_hash);
  // keep 30 days of activity
  await env.DB.prepare("DELETE FROM events WHERE ts < ?").bind(now() - 30 * 86400).run();
  baseCache = { at: 0, data: null };
  return json({ ok: true, entries: body.entries.length });
}

// ------------------------------------------------------------------ admin

async function sign(env, payload) {
  const key = await crypto.subtle.importKey("raw", enc.encode(env.SESSION_KEY), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(await crypto.subtle.sign("HMAC", key, enc.encode(payload)));
}

async function authed(req, env) {
  const c = (req.headers.get("cookie") || "").match(/(?:^|;\s*)ip_session=([^;]+)/);
  if (!c) return false;
  const [exp, sig] = c[1].split(".");
  if (!exp || Number(exp) < now()) return false;
  return sig === (await sign(env, exp));
}

async function login(req, env) {
  const { password } = await req.json().catch(() => ({}));
  const ok = password && (await sha256hex(env.ADMIN_SALT + password)) === env.ADMIN_HASH;
  if (!ok) {
    await new Promise(r => setTimeout(r, 800));
    return json({ error: "wrong password" }, 401);
  }
  const exp = String(now() + SESSION_DAYS * 86400);
  const cookie = `ip_session=${exp}.${await sign(env, exp)}; Path=/admin; HttpOnly; Secure; SameSite=Strict; Max-Age=${SESSION_DAYS * 86400}`;
  return json({ ok: true }, 200, { "set-cookie": cookie });
}

function logout() {
  return new Response(null, { status: 302, headers: {
    location: "/admin/", "set-cookie": "ip_session=; Path=/admin; HttpOnly; Secure; SameSite=Strict; Max-Age=0" } });
}

async function adminApi(req, env, path) {
  const method = req.method;
  let m;

  if (path === "state" && method === "GET") {
    const [status, viewers, messages, targets, s, base] = await Promise.all([
      env.KV.get("status", "json"),
      env.DB.prepare("SELECT * FROM viewers ORDER BY created_at DESC").all(),
      env.DB.prepare("SELECT id, created_at, target, headline, text, group_label, expires_at, active FROM messages WHERE active = 1 ORDER BY created_at DESC").all(),
      env.DB.prepare("SELECT message_id, viewer_id FROM message_targets").all(),
      settings(env),
      getBase(env),
    ]);
    return json({
      now: now(), status, settings: s, viewers: viewers.results,
      messages: messages.results.map(x => ({ ...x, viewers: targets.results.filter(t => t.message_id === x.id).map(t => t.viewer_id) })),
      dirty: await isDirty(env), playlist_updated: base && base.updated,
    });
  }

  if (path === "events" && method === "GET") {
    const id = new URL(req.url).searchParams.get("viewer");
    const rows = await env.DB.prepare("SELECT ts, kind, channel, place, ip, ua FROM events WHERE viewer_id = ? ORDER BY ts DESC LIMIT 100").bind(id).all();
    return json(rows.results);
  }

  if (path === "viewers" && method === "POST") {
    const b = await req.json();
    const id = randomToken();
    await env.DB.prepare("INSERT INTO viewers (id, name, note, created_at, expires_at, revoked) VALUES (?, ?, ?, ?, ?, 0)")
      .bind(id, (b.name || "").slice(0, 60) || "צופה", (b.note || "").slice(0, 200), now(), b.expires_at || null).run();
    return json({ id });
  }
  if ((m = path.match(/^viewers\/([A-Za-z0-9]+)$/))) {
    if (method === "PATCH") {
      const b = await req.json();
      const v = await env.DB.prepare("SELECT * FROM viewers WHERE id = ?").bind(m[1]).first();
      if (!v) return json({ error: "not found" }, 404);
      await env.DB.prepare("UPDATE viewers SET name = ?, note = ?, expires_at = ?, revoked = ? WHERE id = ?").bind(
        b.name !== undefined ? String(b.name).slice(0, 60) : v.name,
        b.note !== undefined ? String(b.note).slice(0, 200) : v.note,
        b.expires_at !== undefined ? b.expires_at : v.expires_at,
        b.revoked !== undefined ? (b.revoked ? 1 : 0) : v.revoked, m[1]).run();
      return json({ ok: true });
    }
    if (method === "DELETE") {
      await env.DB.batch([
        env.DB.prepare("DELETE FROM events WHERE viewer_id = ?").bind(m[1]),
        env.DB.prepare("DELETE FROM message_targets WHERE viewer_id = ?").bind(m[1]),
        env.DB.prepare("DELETE FROM viewers WHERE id = ?").bind(m[1]),
      ]);
      return json({ ok: true });
    }
  }

  if (path === "messages" && method === "POST") {
    // multipart: "meta" (JSON) + "video" (the MP4 the dashboard rendered in the browser)
    const form = await req.formData();
    const meta = JSON.parse(form.get("meta"));
    const video = form.get("video");
    if (!video || !video.size) return json({ error: "no video" }, 400);
    const target = meta.target === "all" ? "all" : "some";
    const ids = target === "some" ? (meta.viewers || []).filter(x => /^[A-Za-z0-9]+$/.test(x)) : [];
    if (target === "some" && !ids.length) return json({ error: "no viewers" }, 400);
    const r = await env.DB.prepare(
      "INSERT INTO messages (created_at, target, headline, text, group_label, expires_at, active) VALUES (?, ?, ?, ?, ?, ?, 1) RETURNING id")
      .bind(now(), target, String(meta.headline || "").slice(0, 80), String(meta.text || "").slice(0, 1200),
        String(meta.group_label || "").slice(0, 40), meta.expires_at || null).first();
    await env.KV.put(`video:${r.id}`, await video.arrayBuffer());
    if (ids.length) await env.DB.batch(ids.map(v => env.DB.prepare("INSERT INTO message_targets (message_id, viewer_id) VALUES (?, ?)").bind(r.id, v)));
    return json({ id: r.id });
  }
  if ((m = path.match(/^messages\/(\d+)$/)) && method === "DELETE") {
    await env.DB.prepare("UPDATE messages SET active = 0 WHERE id = ?").bind(Number(m[1])).run();
    await env.KV.delete(`video:${m[1]}`);
    return json({ ok: true });
  }

  if (path === "settings" && method === "POST") {
    const b = await req.json();
    const keep = ["infobar_enabled", "infobar_text", "infobar_until"];
    await env.DB.batch(keep.filter(k => k in b).map(k =>
      env.DB.prepare("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        .bind(k, String(b[k]).slice(0, 120))));
    return json({ ok: true, dirty: await isDirty(env) });
  }

  return json({ error: "not found" }, 404);
}
