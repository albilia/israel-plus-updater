// Israel Plus server (Cloudflare Worker).
//
// Viewers:  /p/<token>.m3u       personal playlist
//           /c/<token>/<id>      a channel: logs the tune, then sends the player to the stream,
//                                with a subtitle track that carries messages over the picture
//           /s/<token>/<id>.m3u8 that subtitle track (live, mirrors the video playlist)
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
// Cloudflare's free plan allows 100,000 requests a day. Past this many, the server stops
// adding the subtitle track (its refreshes are most of the traffic) so channels keep working.
const DAILY_BUDGET = 85000;

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const p = url.pathname;
    countRequest(env, ctx);
    try {
      let m;
      if ((m = p.match(/^\/p\/([A-Za-z0-9]+)(?:\.m3u8?)?$/))) return await playlist(req, env, ctx, m[1]);
      if ((m = p.match(/^\/c\/([A-Za-z0-9]+)\/([a-f0-9]+)$/))) return await channel(req, env, ctx, m[1], m[2]);
      if ((m = p.match(/^\/e\/([A-Za-z0-9]+)\.xml(\.gz)?$/))) return await guide(req, env, ctx, m[1]);
      if ((m = p.match(/^\/m\/([A-Za-z0-9]+)\.mp4$/))) return await messageVideo(req, env, ctx, m[1]);
      if ((m = p.match(/^\/s\/([A-Za-z0-9]+)\/([a-f0-9]+)\.m3u8$/))) return await subPlaylist(req, env, ctx, m[1], m[2]);
      if ((m = p.match(/^\/s\/([A-Za-z0-9]+)\/([a-f0-9]+)\/(\d+)\.vtt$/))) return await subSegment(req, env, m[1], m[2], Number(m[3]));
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

// Viewer rows are kept in memory for 30 seconds, so a channel switch does not wait for the database.
const viewerCache = new Map();
async function getViewer(env, token) {
  const c = viewerCache.get(token);
  let v;
  if (c && Date.now() - c.at < 30000) v = c.v;
  else {
    v = await env.DB.prepare("SELECT * FROM viewers WHERE id = ?").bind(token).first();
    if (viewerCache.size > 500) viewerCache.clear();
    viewerCache.set(token, { at: Date.now(), v });
  }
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
  Object.assign(v, { last_seen: t, last_kind: kind, last_channel: channel });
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
  // The guide comes through here too, so the dashboard shows when each TV last downloaded it.
  const epg = `${origin}/e/${token}.xml.gz`;
  const lines = [`#EXTM3U url-tvg="${epg}" x-tvg-url="${epg}"`];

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
  warmLists(base, ctx);
  return new Response(lines.join("\n") + "\n", {
    headers: { "content-type": "audio/x-mpegurl; charset=utf-8", "cache-control": "no-store" },
  });
}

async function channel(req, env, ctx, token, id) {
  const [{ v, ok, why }, base, over] = await Promise.all([getViewer(env, token), getBase(env), overBudget(env)]);
  if (!ok) return denied(why);
  const e = base && base.entries.find(x => x.id === id);
  if (!e) return new Response("Channel not found", { status: 404 });
  ctx.waitUntil(logEvent(env, req, v, "channel", e.title));
  const hls = { headers: { "content-type": "application/vnd.apple.mpegurl", "cache-control": "no-store" } };
  const subs = !over;
  // Start reading the channel's segment list now, so the subtitle track the player asks
  // for next is answered at once.
  if (subs) {
    ctx.waitUntil(mediaUrl(e).then(u => u && cachedText(u, LIST_TTL)).catch(() => {}));
    warmLists(base, ctx);
  }
  const origin = new URL(req.url).origin;
  // Not marked default or forced: iSTB then still shows the stream's info (button I) when no
  // message is on screen, and shows a message as soon as one arrives (tested on the TV).
  const media = `#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="msg",NAME="הודעות",LANGUAGE="he",DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,URI="${origin}/s/${token}/${id}.m3u8"`;
  if (e.kind === "media") {
    // A one-line master playlist: the player fetches it once from here, then reads the
    // video straight from its CDN. Only the small subtitle track comes from this server.
    // The same details the channel's own master gives (codecs, size, frame rate), so the
    // player knows the stream before it starts and shows its info as before.
    const res = /^\d+x\d+$/.test(e.res || "") ? `,RESOLUTION=${e.res}`
      : e.height ? `,RESOLUTION=${Math.round(e.height * 16 / 9)}x${e.height}` : "";
    const codecs = /^[\w.,]+$/.test(e.codecs || "") ? `,CODECS="${e.codecs}"` : "";
    const fps = /^[\d.]+$/.test(e.fps || "") ? `,FRAME-RATE=${e.fps}` : "";
    const lines = ["#EXTM3U", subs ? "#EXT-X-VERSION:4" : "#EXT-X-VERSION:3"];
    if (subs) lines.push(media);
    lines.push(`#EXT-X-STREAM-INF:BANDWIDTH=${e.bw || 3000000}${codecs}${res}${fps}${subs ? ',SUBTITLES="msg"' : ""},CLOSED-CAPTIONS=NONE`, e.url, "");
    return new Response(lines.join("\n"), hls);
  }
  if (e.kind === "master" && subs) {
    // The channel's own master playlist, with our subtitle track added to every rendition.
    const up = await cachedText(e.url, 60000);
    if (up && up.text.includes("#EXT-X-STREAM-INF") && !up.text.includes('TYPE=SUBTITLES')) {
      const out = [];
      let added = false;
      for (const raw of up.text.split(/\r?\n/)) {
        const line = raw.trim();
        if (!line) continue;
        if (line.startsWith("#EXT-X-STREAM-INF:")) {
          if (!added) { out.push(media); added = true; }
          out.push(line + ',SUBTITLES="msg"');
        } else if (line.startsWith("#EXT-X-MEDIA:") || line.startsWith("#EXT-X-I-FRAME-STREAM-INF:")) {
          out.push(line.replace(/URI="([^"]+)"/, (_, u) => `URI="${new URL(u, up.url)}"`));
        } else if (line.startsWith("#")) {
          out.push(line.startsWith("#EXT-X-VERSION:") ? "#EXT-X-VERSION:" + Math.max(4, Number(line.slice(15)) || 0) : line);
        } else out.push(new URL(line, up.url).toString());
      }
      return new Response(out.join("\n") + "\n", hls);
    }
  }
  return new Response(null, { status: 302, headers: { location: e.url, "cache-control": "no-store" } });
}

// The programme guide built on GitHub, through this server. Kept in memory for 2 minutes.
let guideCache = { at: 0, url: "", body: null };
async function guide(req, env, ctx, token) {
  const [{ v, ok, why }, base] = await Promise.all([getViewer(env, token), getBase(env)]);
  if (!ok) return denied(why);
  if (!base || !base.epg_url) return new Response("No guide yet", { status: 503 });
  if (!guideCache.body || guideCache.url !== base.epg_url || Date.now() - guideCache.at > 120000) {
    const r = await fetch(base.epg_url, { headers: { "user-agent": "Mozilla/5.0" }, cf: { cacheTtl: 60 } });
    if (!r.ok) {
      if (!guideCache.body) return new Response(null, { status: 302, headers: { location: base.epg_url } });
    } else guideCache = { at: Date.now(), url: base.epg_url, body: await r.arrayBuffer() };
  }
  if (req.method !== "HEAD" && (!v.epg_at || now() - v.epg_at > 60)) {
    v.epg_at = now();
    ctx.waitUntil(env.DB.prepare("UPDATE viewers SET epg_at = ? WHERE id = ?").bind(v.epg_at, v.id).run().catch(() => {}));
  }
  return new Response(req.method === "HEAD" ? null : guideCache.body, {
    headers: { "content-type": "application/gzip", "cache-control": "no-store" } });
}

async function fetchText(url) {
  try {
    const r = await fetch(url, { headers: { "user-agent": "Mozilla/5.0" }, cf: { cacheTtl: 0 } });
    if (!r.ok) return null;
    return { url: r.url, text: await r.text() };
  } catch { return null; }
}

// Upstream lists shared by all viewers of a channel: one fetch serves everyone for a short
// time, requests in flight are shared, and if the channel's server fails to answer the last
// good copy is used, so the subtitle track never ends in the middle of watching.
const LIST_TTL = 1500;
const upCache = new Map();
function cachedText(url, ttlMs) {
  let c = upCache.get(url);
  if (!c) {
    if (upCache.size > 400) upCache.clear();
    c = { at: 0, p: null, good: null, goodAt: 0 };
    upCache.set(url, c);
  }
  if (c.p && Date.now() - c.at < ttlMs) return c.p;
  c.at = Date.now();
  c.p = fetchText(url).then(r => {
    if (r) { c.good = r; c.goodAt = Date.now(); return r; }
    c.at = 0;
    return c.good && Date.now() - c.goodAt < 60000 ? c.good : null;
  });
  return c.p;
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

// ------------------------------------------------------------------ messages over the picture
// The subtitle track mirrors the video's media playlist segment by segment. A segment
// that falls inside a message's time window points to a WebVTT file made here, which
// carries the MPEG-TS time of its video segment so the text shows exactly then. All other
// segments point to a static empty file, which Cloudflare serves without counting it.

let overlayCache = { at: 0, rows: [] };
async function activeOverlays(env) {
  if (Date.now() - overlayCache.at < 5000) return overlayCache.rows;
  const t = now();
  const rows = (await env.DB.prepare("SELECT * FROM overlays WHERE active = 1 AND ends_at > ? ORDER BY created_at DESC").bind(t - 120).all()).results;
  const targets = rows.length ? (await env.DB.prepare(
    `SELECT overlay_id, viewer_id FROM overlay_targets WHERE overlay_id IN (${rows.map(() => "?").join(",")})`).bind(...rows.map(r => r.id)).all()).results : [];
  for (const r of rows) r.viewers = new Set(targets.filter(x => x.overlay_id === r.id).map(x => x.viewer_id));
  overlayCache = { at: Date.now(), rows };
  return rows;
}
const overlayFor = (rows, token, a, b) =>
  rows.find(o => (o.target === "all" || o.viewers.has(token)) && o.starts_at < b && o.ends_at > a);

const mediaCache = new Map();   // channel id -> its first rendition's media playlist (for masters)
async function mediaUrl(e) {
  if (e.kind === "media") return e.url;
  const hit = mediaCache.get(e.id);
  if (hit && Date.now() - hit.at < 600000) return hit.url;
  const up = await cachedText(e.url, 60000);
  if (!up) return null;
  const lines = up.text.split(/\r?\n/).map(l => l.trim());
  const i = lines.findIndex(l => l.startsWith("#EXT-X-STREAM-INF"));
  const u = i >= 0 ? lines.slice(i + 1).find(l => l && !l.startsWith("#")) : null;
  const url = u ? new URL(u, up.url).toString() : null;
  mediaCache.set(e.id, { at: Date.now(), url });
  return url;
}

const seenWatch = new Map();    // "viewer|channel" -> last logged (seconds), to write at most once a minute
function emptySubs(origin) {
  return new Response(`#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:10,\n${origin}/sub/empty.vtt\n#EXT-X-ENDLIST\n`,
    { headers: { "content-type": "application/vnd.apple.mpegurl", "cache-control": "no-store" } });
}

// A channel list read a little while ago, moved forward by the segments that have appeared
// since (rounded down, so it is never ahead of the video). Only for lists whose segments all
// have the same length and no breaks, and only when no message on screen falls inside it:
// a message needs the real video segment addresses, so those requests read a fresh list.
function moveForward(text, fetchedAtMs, origin, rows, token) {
  const lines = text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  const head = [];
  let seq = 0, pdt = null, extinf = null, d = null, n = 0, seenSeg = false;
  for (const l of lines) {
    if (l.startsWith("#EXT-X-ENDLIST") || l === "#EXT-X-DISCONTINUITY" || l.startsWith("#EXT-X-GAP")) return null;
    if (l.startsWith("#EXT-X-MEDIA-SEQUENCE:")) seq = Number(l.slice(22)) || 0;
    else if (l.startsWith("#EXT-X-PROGRAM-DATE-TIME:")) { if (pdt === null && !seenSeg) pdt = Date.parse(l.slice(25)) / 1000; }
    else if (l.startsWith("#EXTINF:")) {
      const v = parseFloat(l.slice(8));
      if (!(v > 0)) return null;
      if (d === null) { d = v; extinf = l; } else if (Math.abs(v - d) > 0.001) return null;
      seenSeg = true;
    } else if (!l.startsWith("#")) n++;
    else if (!seenSeg && /^#EXT-X-(VERSION|TARGETDURATION|DISCONTINUITY-SEQUENCE|PLAYLIST-TYPE):/.test(l)) head.push(l);
  }
  if (!n || d === null) return null;
  const age = (Date.now() - fetchedAtMs) / 1000;
  const k = Math.floor(age / d);
  const start = (pdt !== null ? pdt : fetchedAtMs / 1000 - n * d) + k * d;
  if (overlayFor(rows, token, start - 60, start + n * d + 60)) return null;
  const out = ["#EXTM3U", ...head, `#EXT-X-MEDIA-SEQUENCE:${seq + k}`];
  if (pdt !== null) out.push(`#EXT-X-PROGRAM-DATE-TIME:${new Date(start * 1000).toISOString()}`);
  for (let i = 0; i < n; i++) out.push(extinf, `${origin}/sub/empty.vtt`);
  return out.join("\n") + "\n";
}

// Keeps the lists of the first channels in the list (the Israeli ones) read, so that switching
// to any of them is answered without waiting for the channel's server. At most every 20 seconds.
let warmedAt = 0;
function warmLists(base, ctx) {
  if (!base || Date.now() - warmedAt < 20000) return;
  warmedAt = Date.now();
  const list = base.entries.filter(x => x.kind === "media" || x.kind === "master").slice(0, 20);
  ctx.waitUntil(Promise.all(list.map(async x => {
    const u = await mediaUrl(x);
    const c = u && upCache.get(u);
    if (u && !(c && c.good && Date.now() - c.goodAt < 30000)) await cachedText(u, LIST_TTL);
  })).catch(() => {}));
}

async function subPlaylist(req, env, ctx, token, id) {
  const tStart = Date.now();
  const origin = new URL(req.url).origin;
  const [{ v, ok }, over, base] = await Promise.all([getViewer(env, token), overBudget(env), getBase(env)]);
  if (!ok || over) return emptySubs(origin);   // ends the track; the video goes on
  const e = base && base.entries.find(x => x.id === id);
  if (!e) return emptySubs(origin);
  const t = now(), key = `${token}|${id}`;
  if (!seenWatch.has(key) || t - seenWatch.get(key) >= DEDUPE_SECONDS) {
    seenWatch.set(key, t);
    ctx.waitUntil(logEvent(env, req, { ...v, last_seen: 0 }, "watch", e.title));
  }
  warmLists(base, ctx);
  const t0 = Date.now();
  const src = await mediaUrl(e);

  // A copy of the channel's list from the last few seconds is moved forward in time and
  // answered at once; a fresh copy is read in the background for the next request.
  const snap = src && upCache.get(src);
  if (snap && snap.good && Date.now() - snap.goodAt > LIST_TTL && Date.now() - snap.goodAt < 90000) {
    const ahead = moveForward(snap.good.text, snap.goodAt, origin, await activeOverlays(env), token);
    if (ahead) {
      ctx.waitUntil(cachedText(src, LIST_TTL).catch(() => {}));
      return new Response(ahead, { headers: { "content-type": "application/vnd.apple.mpegurl", "cache-control": "no-store", "server-timing": `ahead;dur=${Date.now() - tStart}` } });
    }
  }
  const t1 = Date.now();
  const up = src && await cachedText(src, LIST_TTL);
  const timing = `lookup;dur=${t0 - tStart}, list;dur=${Date.now() - t1}`;
  if (!up || !up.text.includes("#EXTINF")) return emptySubs(origin);

  const lines = up.text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  // Wall-clock time of each segment: from PROGRAM-DATE-TIME, or counted back from now.
  const segs = [];
  let dur = 0, pdt = null;
  for (const l of lines) {
    if (l.startsWith("#EXT-X-PROGRAM-DATE-TIME:")) pdt = Date.parse(l.slice(25)) / 1000;
    else if (l.startsWith("#EXTINF:")) dur = parseFloat(l.slice(8)) || 0;
    else if (!l.startsWith("#")) { segs.push({ uri: new URL(l, up.url).toString(), dur, pdt }); if (pdt !== null) pdt += dur; }
  }
  if (segs.length && segs[0].pdt === null) {
    let end = t;
    for (let i = segs.length - 1; i >= 0; i--) { end -= segs[i].dur; segs[i].pdt = end; }
  }
  const rows = await activeOverlays(env);
  const out = [];
  let i = 0;
  for (const l of lines) {
    if (l.startsWith("#EXT-X-KEY") || l.startsWith("#EXT-X-MAP") || l.startsWith("#EXT-X-INDEPENDENT") ||
        l.startsWith("#EXT-X-BYTERANGE")) continue;
    if (l.startsWith("#")) { out.push(l); continue; }
    const sg = segs[i++];
    const o = overlayFor(rows, token, sg.pdt, sg.pdt + sg.dur);
    out.push(o ? `${origin}/s/${token}/${id}/${o.id}.vtt?d=${sg.dur}&a=${Math.round((o.starts_at - sg.pdt) * 1000)}&b=${Math.round((o.ends_at - sg.pdt) * 1000)}&u=${encodeURIComponent(sg.uri)}`
               : `${origin}/sub/empty.vtt`);
  }
  return new Response(out.join("\n") + "\n", { headers: { "content-type": "application/vnd.apple.mpegurl", "cache-control": "no-store", "server-timing": timing } });
}

// The PTS (90 kHz) of the first PES packet in an MPEG-TS segment.
function firstPts(buf) {
  const b = new Uint8Array(buf);
  for (let i = 0; i + 188 <= b.length; i += 188) {
    if (b[i] !== 0x47 || !(b[i + 1] & 0x40)) continue;           // sync byte, payload unit start
    const afc = (b[i + 3] >> 4) & 3;
    let o = i + 4;
    if (afc === 2) continue;
    if (afc === 3) o += 1 + b[o];
    if (b[o] !== 0 || b[o + 1] !== 0 || b[o + 2] !== 1) continue;  // PES start code
    const sid = b[o + 3];
    if (!((sid >= 0xc0 && sid <= 0xef) || sid === 0xbd)) continue; // audio/video
    if (!(b[o + 7] & 0x80)) continue;                              // has PTS
    const p = o + 9;
    return ((b[p] >> 1) & 7) * 2 ** 30 + (b[p + 1] << 22 | (b[p + 2] >> 1) << 15 | b[p + 3] << 7 | b[p + 4] >> 1);
  }
  return null;
}

const vttTime = s => {
  s = Math.max(0, s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = (s % 60).toFixed(3);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${sec.padStart(6, "0")}`;
};
const vttEscape = s => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\s*\n\s*/g, " ");

const ptsCache = new Map();   // video segment URL -> its first PTS
async function subSegment(req, env, token, id, overlayId) {
  const empty = new Response("WEBVTT\n\n", { headers: { "content-type": "text/vtt; charset=utf-8", "cache-control": "no-store" } });
  const { ok } = await getViewer(env, token);
  if (!ok) return empty;
  const q = new URL(req.url).searchParams;
  const o = (await activeOverlays(env)).find(x => x.id === overlayId);
  if (!o) return empty;
  const d = Math.min(Math.max(parseFloat(q.get("d")) || 4, 0.5), 30);
  const from = Math.max(0, (Number(q.get("a")) || 0) / 1000), to = Math.min(d, (Number(q.get("b")) || d * 1000) / 1000);
  if (to <= from) return empty;
  const u = q.get("u");
  let pts = ptsCache.get(u) ?? null;
  if (pts === null) {
    try {
      const r = await fetch(u, { headers: { range: "bytes=0-37599", "user-agent": "Mozilla/5.0" } });
      if (r.ok) pts = firstPts(await r.arrayBuffer());
    } catch {}
    if (pts !== null) { if (ptsCache.size > 2000) ptsCache.clear(); ptsCache.set(u, pts); }
  }
  const text = `<b>${o.label ? vttEscape(o.label) + " | " : ""}${vttEscape(o.text)}</b>`;
  const body = ["WEBVTT", pts !== null ? `X-TIMESTAMP-MAP=MPEGTS:${pts},LOCAL:00:00:00.000` : null, "",
    "STYLE\n::cue { font-size: 95%; }\n",
    `${vttTime(from)} --> ${vttTime(to)} line:6% align:center size:90%`, text, ""].filter(l => l !== null).join("\n");
  return new Response(body, { headers: { "content-type": "text/vtt; charset=utf-8", "cache-control": "no-store" } });
}

// ------------------------------------------------------------------ usage
// Requests that reach this code, counted in memory and added to D1 in batches.
const usage = { pending: 0, flushedAt: 0, total: null, readAt: 0 };
const utcDay = () => new Date().toISOString().slice(0, 10);
function countRequest(env, ctx) {
  usage.pending++;
  if (usage.pending >= 25 || Date.now() - usage.flushedAt > 30000) {
    const n = usage.pending;
    usage.pending = 0; usage.flushedAt = Date.now();
    ctx.waitUntil(env.DB.prepare("INSERT INTO usage (day, requests) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET requests = requests + excluded.requests")
      .bind(utcDay(), n).run().catch(() => {}));
  }
}
async function usageToday(env) {
  if (usage.total !== null && Date.now() - usage.readAt < 30000) return usage.total;
  const r = await env.DB.prepare("SELECT requests FROM usage WHERE day = ?").bind(utcDay()).first();
  usage.total = (r && r.requests) || 0; usage.readAt = Date.now();
  return usage.total;
}
const overBudget = async env => (await usageToday(env)) > DAILY_BUDGET;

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
  let pref = {};
  try { pref = JSON.parse(s.epg_pref || "{}") || {}; } catch {}
  const data = {
    infobar: { enabled: s.infobar_enabled === "1", text: s.infobar_text || "", until: s.infobar_until || "" },
    channel: all ? { enabled: true, headline: all.headline, text: all.text } : { enabled: false },
    epg_pref: pref,
  };
  // An EPG source choice only counts once one is made, so older builds are not "dirty".
  const parts = [data.infobar, data.channel];
  if (Object.keys(pref).length) parts.push(pref);
  data.hash = (await sha256hex(JSON.stringify(parts))).slice(0, 20);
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
  if (Array.isArray(body.epg_compare)) await env.KV.put("epgcmp", JSON.stringify({ updated: body.updated, channels: body.epg_compare }));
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
    const [status, viewers, messages, targets, s, base, epgcmp] = await Promise.all([
      env.KV.get("status", "json"),
      env.DB.prepare("SELECT * FROM viewers ORDER BY created_at DESC").all(),
      env.DB.prepare("SELECT id, created_at, target, headline, text, group_label, expires_at, active FROM messages WHERE active = 1 ORDER BY created_at DESC").all(),
      env.DB.prepare("SELECT message_id, viewer_id FROM message_targets").all(),
      settings(env),
      getBase(env),
      env.KV.get("epgcmp", "json"),
    ]);
    return json({
      now: now(), status, settings: s, viewers: viewers.results, epgcmp,
      messages: messages.results.map(x => ({ ...x, viewers: targets.results.filter(t => t.message_id === x.id).map(t => t.viewer_id) })),
      dirty: await isDirty(env), playlist_updated: base && base.updated,
      overlays: (await activeOverlays(env)).filter(o => o.ends_at > now()).map(o => ({ ...o, viewers: [...o.viewers] })),
      usage: { today: await usageToday(env), budget: DAILY_BUDGET, limit: 100000 },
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
    viewerCache.delete(m[1]);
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

  if (path === "overlays" && method === "POST") {
    const b = await req.json();
    const target = b.target === "all" ? "all" : "some";
    const ids = target === "some" ? (b.viewers || []).filter(x => /^[A-Za-z0-9]+$/.test(x)) : [];
    if (target === "some" && !ids.length) return json({ error: "no viewers" }, 400);
    const text = String(b.text || "").trim().slice(0, 160);
    if (!text) return json({ error: "no text" }, 400);
    const secs = Math.min(Math.max(Number(b.seconds) || 30, 5), 24 * 3600);
    const t = now();
    const r = await env.DB.prepare("INSERT INTO overlays (created_at, starts_at, ends_at, target, label, text, active) VALUES (?, ?, ?, ?, ?, ?, 1) RETURNING id")
      .bind(t, t, t + secs, target, String(b.label || "").trim().slice(0, 20), text).first();
    if (ids.length) await env.DB.batch(ids.map(v => env.DB.prepare("INSERT INTO overlay_targets (overlay_id, viewer_id) VALUES (?, ?)").bind(r.id, v)));
    overlayCache.at = 0;
    return json({ id: r.id });
  }
  if ((m = path.match(/^overlays\/(\d+)$/)) && method === "DELETE") {
    await env.DB.prepare("UPDATE overlays SET active = 0, ends_at = MIN(ends_at, ?) WHERE id = ?").bind(now(), Number(m[1])).run();
    overlayCache.at = 0;
    return json({ ok: true });
  }

  if (path === "settings" && method === "POST") {
    const b = await req.json();
    const keep = ["infobar_enabled", "infobar_text", "infobar_until", "epg_pref"];
    if ("epg_pref" in b) {
      const clean = {};
      for (const [k, val] of Object.entries(b.epg_pref || {}))
        if (/^[a-z0-9_]{1,30}$/.test(k) && /^[a-z0-9.-]{1,60}$/.test(String(val))) clean[k] = String(val);
      b.epg_pref = JSON.stringify(clean);
    }
    await env.DB.batch(keep.filter(k => k in b).map(k =>
      env.DB.prepare("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        .bind(k, String(b[k]).slice(0, k === "epg_pref" ? 2000 : 120))));
    return json({ ok: true, dirty: await isDirty(env) });
  }

  return json({ error: "not found" }, 404);
}
