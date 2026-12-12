#!/usr/bin/env python3
"""Keep the Israeli channels of an M3U playlist alive, in FHD, with EPG.

For every Israeli channel the script:
  * tries the current URL, the URLs listed in channels.json and the
    iptv-org list, and keeps the first one that really plays in 1080p
    (falling back to the highest resolution that works);
  * points the entry at the 1080p rendition of the stream;
  * gives it a fixed tvg-id of our own and builds a small XMLTV file for
    the Israeli channels from several EPG sources (first source with data
    wins), published at one fixed URL named in the playlist header;
  * if no candidate can be reached at all (for example the runner is
    geo-blocked), leaves the entry exactly as it was.

The rest of the playlist is left untouched.

Modes:
  python update_playlist.py --in a.m3u --out b.m3u   (local files)
  python update_playlist.py --dropbox                (download, update, upload)
Dropbox mode reads DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REFRESH_TOKEN.
Only the standard library is used.
"""

import argparse
import copy
import datetime as dt
import hashlib
import gzip
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TIMEOUT = 15
MESSAGES_ID = "messages.il"
log_lines = []


def log(msg=""):
    print(msg, flush=True)
    log_lines.append(msg)


# --------------------------------------------------------------------- HTTP

def http(url, data=None, headers=None, limit=None, timeout=TIMEOUT):
    """Return (status, final_url, body bytes). status 0 = network error."""
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(limit) if limit else r.read()
            return r.status, r.geturl(), body
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, url, body
    except Exception:
        return 0, url, b""


def is_playlist(body):
    return body.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U")


# ----------------------------------------------------------- stream checking

ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
SESSION_RE = re.compile(r'(?i)(session|token|hdnts|hdntl|hmac|exp=|_uid=|_did=|expires|signature)')


def parse_variants(text):
    out, attrs = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = {k: v.strip('"') for k, v in ATTR_RE.findall(line.split(":", 1)[1])}
        elif attrs is not None and line and not line.startswith("#"):
            res = attrs.get("RESOLUTION", "0x0")
            try:
                height = int(res.lower().split("x")[1])
            except (IndexError, ValueError):
                height = 0
            out.append({"uri": line, "height": height,
                        "bw": int(attrs.get("BANDWIDTH", "0") or 0),
                        "codecs": attrs.get("CODECS", ""), "res": attrs.get("RESOLUTION", ""),
                        "fps": attrs.get("FRAME-RATE", "")})
            attrs = None
    return out


def media_ok(url):
    """A media playlist is OK if it lists segments and one of them downloads."""
    st, final, body = http(url)
    if st != 200 or not is_playlist(body):
        return st, False
    text = body.decode("utf-8", "replace")
    segs = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
    if not segs:
        return st, False
    seg = urllib.parse.urljoin(final, segs[-1])
    sst, _, sbody = http(seg, limit=4096)
    return sst, sst in (200, 206) and len(sbody) > 0


def evaluate(url, target_height=None):
    """Return dict(url, height) for the best playable rendition, or dict(status) on failure.

    Without target_height: prefer 1080p, else the highest resolution.
    With target_height (split screen): the smallest rendition that is at least that tall,
    so each window gets exactly the pixels it shows and nothing more."""
    st, final, body = http(url)
    if st != 200 or not is_playlist(body):
        return {"ok": False, "status": st}
    text = body.decode("utf-8", "replace")
    variants = parse_variants(text)
    if not variants:  # already a media playlist
        sst, ok = media_ok(url)
        return {"ok": ok, "status": sst, "url": url, "height": 0, "kind": "media"}
    if target_height:
        above = sorted((v for v in variants if v["height"] >= target_height),
                       key=lambda v: (v["height"], -v["bw"]))
        below = sorted((v for v in variants if v["height"] < target_height),
                       key=lambda v: (-v["height"], -v["bw"]))
        variants = above + below
    else:
        # prefer exactly 1080p, then the highest resolution; higher bitrate wins ties
        variants.sort(key=lambda v: (v["height"] == 1080, v["height"], v["bw"]), reverse=True)
    for v in variants:
        # Pin the rendition only when its URL is stable: resolved against the entry URL
        # (not the CDN edge node we were redirected to), same host, no session token.
        stable = urllib.parse.urljoin(url, v["uri"])
        if (urllib.parse.urlsplit(stable).netloc == urllib.parse.urlsplit(url).netloc
                and not SESSION_RE.search(stable)):
            sst, ok = media_ok(stable)
            if ok:
                return {"ok": True, "status": 200, "url": stable, "height": v["height"],
                        "kind": "media", "bw": v["bw"], "codecs": v["codecs"], "res": v["res"],
                        "fps": v["fps"]}
        # Otherwise keep the master URL (the player picks the rendition) if it plays.
        sst, ok = media_ok(urllib.parse.urljoin(final, v["uri"]))
        if ok:
            return {"ok": True, "status": 200, "url": url, "height": v["height"], "kind": "master"}
    return {"ok": False, "status": st}


def audio_ok(url):
    """A radio stream is OK if it answers with audio (or an HLS playlist that plays)."""
    if ".m3u8" in url:
        r = evaluate(url)
        return r["ok"], r.get("status", 0)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Icy-MetaData": "0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            data = r.read(2048)
            return (ctype.startswith("audio/") or "mpeg" in ctype or "aac" in ctype) and len(data) > 0, r.status
    except urllib.error.HTTPError as e:
        return False, e.code
    except Exception:
        return False, 0


def quality_label(h):
    return "FHD" if h >= 1080 else "HD" if h >= 720 else ""


# ------------------------------------------------------------------- M3U I/O

# attribute values may contain commas, so consume all key="value" pairs before the title comma
EXTINF_RE = re.compile(r'^#EXTINF:(-?\d+(?:\.\d+)?)((?:\s*[\w-]+="[^"]*")*)\s*,(.*)$')
KV_RE = re.compile(r'([\w-]+)="([^"]*)"')


class Entry:
    def __init__(self, extinf, extras, url):
        m = EXTINF_RE.match(extinf)
        if m:
            self.duration, attr_part, self.title = m.group(1), m.group(2), m.group(3)
            self.attrs = dict(KV_RE.findall(attr_part))
        else:
            self.duration, self.title, self.attrs = "-1", extinf.split(",", 1)[-1], {}
        self.extras, self.url = extras, url
        self.raw = extinf
        self._orig = (self.title, dict(self.attrs))
        self.meta = None  # what the server needs to know about the stream (kind, height, bw)

    def render(self):
        if (self.title, self.attrs) == self._orig:
            line = self.raw  # untouched: write back byte-for-byte
        else:
            a = " ".join(f'{k}="{v}"' for k, v in self.attrs.items())
            line = f"#EXTINF:{self.duration} {a},{self.title}"
        return "\n".join([line, *self.extras, self.url])


def parse_m3u(text):
    lines = text.replace("\r\n", "\n").lstrip("﻿").split("\n")
    header, entries, cur, extras = None, [], None, []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTM3U"):
            header = s
        elif s.startswith("#EXTINF"):
            cur, extras = s, []
        elif s.startswith("#"):
            if cur:
                extras.append(s)
        elif cur:
            entries.append(Entry(cur, extras, s))
            cur = None
    return header or "#EXTM3U", entries


def set_header_epg(header, epg_urls):
    header = re.sub(r'\s+(url-tvg|x-tvg-url|tvg-url)="[^"]*"', "", header)
    joined = ",".join(epg_urls)
    return f'{header} url-tvg="{joined}" x-tvg-url="{joined}"'


# ----------------------------------------------------------------------- EPG

def load_epg(urls):
    """Return one {channel_id: [programme elements]} per source, in source order.

    Only programmes that ended less than 6 hours ago or later are kept.
    """
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6)).strftime("%Y%m%d%H%M%S")
    sources = []
    for u in urls:
        st, _, body = http(u, timeout=90)
        if st != 200:
            log(f"  ! EPG {u} -> HTTP {st}")
            continue
        try:
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            progs = {}
            for _, el in ET.iterparse(io.BytesIO(body), events=("end",)):
                if el.tag == "programme":
                    if (el.get("stop") or "")[:14] >= since:
                        progs.setdefault(el.get("channel"), []).append(el)
                    # keep the element (it is stored or dropped), only detach heavy parents
                elif el.tag == "channel":
                    el.clear()
        except Exception as e:  # broken / partial file: skip this source
            log(f"  ! EPG {u} unreadable: {e}")
            continue
        n = sum(len(v) for v in progs.values())
        log(f"  EPG {u}: {len(progs)} channels, {n} programmes")
        sources.append((u, progs))
    return sources


XMLTV_RE = re.compile(r"^(\d{14})\s*([+-])(\d{2})(\d{2})")


def to_utc(stamp):
    """'20261212200000 +0200' -> '20261212180000 +0000'. Stamps without an offset are left as is."""
    m = XMLTV_RE.match(stamp or "")
    if not m:
        return stamp
    t = dt.datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    off = dt.timedelta(hours=int(m.group(3)), minutes=int(m.group(4)))
    t = t - off if m.group(2) == "+" else t + off
    return t.strftime("%Y%m%d%H%M%S") + " +0000"


def stamp(t):
    return t.strftime("%Y%m%d%H%M%S") + " +0000"


def parse_stamp(s):
    """XMLTV stamp (already UTC) -> aware datetime."""
    return dt.datetime.strptime(to_utc(s)[:14], "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)


def israel_offset(t):
    """Hours Israel is ahead of UTC at the UTC moment t (2 in winter, 3 in summer)."""
    try:
        from zoneinfo import ZoneInfo
        return int(t.astimezone(ZoneInfo("Asia/Jerusalem")).utcoffset().total_seconds() // 3600)
    except Exception:  # no tz database (Windows without tzdata): Israeli law since 2013
        y = t.year
        mar = dt.datetime(y, 3, 31, tzinfo=dt.timezone.utc)
        mar -= dt.timedelta(days=(mar.weekday() + 1) % 7)           # last Sunday of March
        begin = mar - dt.timedelta(days=2)                           # Friday before, 02:00 IST
        octo = dt.datetime(y, 10, 31, tzinfo=dt.timezone.utc)
        octo -= dt.timedelta(days=(octo.weekday() + 1) % 7)          # last Sunday of October
        end = octo - dt.timedelta(hours=1)                           # 02:00 IDT = 23:00 UTC Sat
        return 3 if begin <= t < end else 2


def source_name(url):
    return urllib.parse.urlsplit(url).netloc.replace("www.", "")


def _norm_title(t):
    t = (t or "").split(" - ")[0]
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+(פרק|עונה)\s*\d+.*$", "", t)
    return " ".join(t.split()).lower()


def _same(a, b):
    """Two programmes (start, stop, title) describe the same broadcast: they start within
    5 minutes of each other, and either end within 5 minutes too (one source may name it
    in another language) or have the same name (one may add an episode name or number)."""
    if a is None or b is None:
        return False
    if abs((a[0] - b[0]).total_seconds()) > 300:
        return False
    if abs((a[1] - b[1]).total_seconds()) <= 300:
        return True
    x, y = a[2], b[2]
    return bool(x and y) and (x in y or y in x or x.split()[0] == y.split()[0])


def _timeline(progs):
    out = []
    for p in progs:
        try:
            out.append((parse_stamp(p.get("start")), parse_stamp(p.get("stop")),
                        _norm_title(p.findtext("title"))))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def _at(tl, t):
    for a, b, title in tl:
        if a <= t < b:
            return (a, b, title)
    return None


def pick_epg(sources, candidates, pref=None, now=None):
    """Programmes for one channel, plus a comparison of the sources.

    The sources are compared every 10 minutes over the next 12 hours; the one that agrees
    most with the others is the main one (on a tie, the earlier source in channels.json).
    A source chosen in the dashboard wins while it has data. Other sources only extend the
    main one past its last programme and fill in missing descriptions, so titles never jump
    between sources."""
    now = now or dt.datetime.now(dt.timezone.utc)
    found = []
    for url, progs in sources:
        for cid in candidates:
            if progs.get(cid):
                found.append((url, cid, progs[cid]))
                break
    if not found:
        return None, None, [], None
    tls = [_timeline(f[2]) for f in found]
    times = [now + dt.timedelta(minutes=10 * i) for i in range(72)]
    scores = []
    for i in range(len(found)):
        sc = 0
        for t in times:
            mine = _at(tls[i], t)
            sc += sum(_same(mine, _at(tls[j], t)) for j in range(len(found)) if j != i)
        scores.append(sc)
    auto = max(range(len(found)), key=lambda i: (scores[i], -i))
    chosen = auto
    if pref:
        for i, f in enumerate(found):
            if source_name(f[0]) == pref:
                chosen = i
    # what each source says is on now and next, for the dashboard
    cmp_sources = []
    for i, (url, cid, progs) in enumerate(found):
        items = []
        for p in sorted(progs, key=lambda e: to_utc(e.get("start") or "")):
            try:
                a, b = parse_stamp(p.get("start")), parse_stamp(p.get("stop"))
            except (TypeError, ValueError):
                continue
            if b <= now:
                continue
            items.append({"start": a.isoformat(), "stop": b.isoformat(), "title": p.findtext("title") or ""})
            if len(items) >= 3:
                break
        cmp_sources.append({"source": source_name(url), "score": scores[i], "items": items})
    now_main = _at(tls[chosen], now)
    agree = all(_same(now_main, _at(tls[j], now)) for j in range(len(found)) if j != chosen and _at(tls[j], now))
    compare = {"chosen": source_name(found[chosen][0]), "auto": source_name(found[auto][0]),
               "agree": agree, "sources": cmp_sources}

    url, cid, main = found[chosen]
    main = sorted(main, key=lambda e: to_utc(e.get("start") or ""))
    for k, (_, _, extra) in enumerate(found):
        if k == chosen:
            continue
        by_start = {to_utc(e.get("start") or ""): e for e in extra}
        for p in main:
            if p.find("desc") is None:
                other = by_start.get(to_utc(p.get("start") or ""))
                if other is not None and other.find("desc") is not None:
                    p.append(copy.deepcopy(other.find("desc")))
        last = to_utc(main[-1].get("stop") or "") if main else ""
        main += [e for e in sorted(extra, key=lambda e: to_utc(e.get("start") or ""))
                 if to_utc(e.get("start") or "") >= last]
    return url, cid, main, compare


def build_epg(channels, infobar=None):
    """channels: list of (id, name, logo, [programme elements]) -> gzipped XMLTV bytes.

    Every time is written in UTC (+0000): players convert it to the device clock, so the
    switch between summer and winter time needs no setting anywhere.
    infobar: (text, start, stop) - prefix the titles of programmes on air in that window,
    so the message shows in the info bar that players display when you change channel."""
    tv = ET.Element("tv", {"generator-info-name": "israel-plus-updater"})
    for cid, name, logo, _ in channels:
        ch = ET.SubElement(tv, "channel", {"id": cid})
        ET.SubElement(ch, "display-name", {"lang": "he"}).text = name
        if logo:
            ET.SubElement(ch, "icon", {"src": logo})
    for cid, _, _, progs in channels:
        for p in sorted(progs, key=lambda e: to_utc(e.get("start") or "")):
            p = copy.deepcopy(p)
            p.set("channel", cid)
            p.set("start", to_utc(p.get("start") or ""))
            p.set("stop", to_utc(p.get("stop") or ""))
            if infobar and cid != MESSAGES_ID and p.get("start") < infobar[2] and p.get("stop") > infobar[1]:
                for t in p.findall("title"):
                    t.text = f"📢 {infobar[0]} | {t.text or ''}"
            tv.append(p)
    xml = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    return gzip.compress(xml, mtime=0)


def programme(start, stop, title, desc=""):
    p = ET.Element("programme", {"start": stamp(start), "stop": stamp(stop)})
    ET.SubElement(p, "title", {"lang": "he"}).text = title
    if desc:
        ET.SubElement(p, "desc", {"lang": "he"}).text = desc
    return p


def schedule(progs, now, n=6):
    """The programme on air now and the next ones, for the status page."""
    out = []
    for p in sorted(progs, key=lambda e: to_utc(e.get("start") or "")):
        try:
            a, b = parse_stamp(p.get("start")), parse_stamp(p.get("stop"))
        except (TypeError, ValueError):
            continue
        if b <= now:
            continue
        t = p.find("title")
        out.append({"start": a.isoformat(), "stop": b.isoformat(),
                    "title": (t.text or "") if t is not None else ""})
        if len(out) >= n:
            break
    return out


# -------------------------------------------------------------- iptv-org list

def load_iptv_org(url):
    st, _, body = http(url)
    out = {}
    if st != 200:
        log(f"  ! iptv-org -> HTTP {st}")
        return out
    _, entries = parse_m3u(body.decode("utf-8", "replace"))
    for e in entries:
        tid = e.attrs.get("tvg-id", "").split("@")[0]
        if tid:
            out.setdefault(tid, []).append(e.url)
    return out


# ------------------------------------------------------------------ the work

def israel_end_of_day(day):
    """'2026-12-20' -> the UTC moment that day ends in Israel."""
    d = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc) + dt.timedelta(days=1)
    return d - dt.timedelta(hours=israel_offset(d))


def message_hash(msgs):
    ch = msgs.get("channel") or {}
    # the number changes when the drawing changes, so players fetch the new video
    raw = json.dumps([ch.get("headline", ""), ch.get("text", ""), 2], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def infobar_window(msgs, now):
    ib = msgs.get("infobar") or {}
    if not ib.get("enabled") or not (ib.get("text") or "").strip():
        return None
    try:
        until = israel_end_of_day(ib["until"]) if ib.get("until") else now + dt.timedelta(days=1)
    except ValueError:
        log(f"! infobar: bad date {ib.get('until')!r} (expected YYYY-MM-DD), using 24 hours")
        until = now + dt.timedelta(days=1)
    if until <= now:
        log("infobar: expired, not shown")
        return None
    return ib["text"].strip(), stamp(now - dt.timedelta(hours=6)), stamp(until)


def update(text, cfg, msgs=None, now=None, epg_pref=None):
    """Returns dict(playlist, hard_fail, epg, status)."""
    msgs = msgs or {}
    epg_pref = epg_pref or {}
    epg_compare = []
    now = now or dt.datetime.now(dt.timezone.utc)
    header, entries = parse_m3u(text)
    group = cfg["group"]
    log(f"Playlist: {len(entries)} entries")

    log("Loading EPG ...")
    epg = load_epg(cfg["epg_sources"])
    log("Loading iptv-org ...")
    iptv = load_iptv_org(cfg["iptv_org_url"])

    # the Israeli group, also under a name it had before (renamed groups are taken over)
    israel_groups = {group, *cfg.get("old_groups", [])}
    israel_idx = [i for i, e in enumerate(entries) if e.attrs.get("group-title") in israel_groups]
    israel = [entries[i] for i in israel_idx]
    insert_at = israel_idx[0] if israel_idx else 0

    problems, verified = [], 0
    used = set()
    epg_channels = []
    ordered = []
    final_by_key = {}
    status = []

    for ch in cfg["channels"]:
        pats = [re.compile(p) for p in ch["match"]]
        entry = next((e for e in israel if id(e) not in used and
                      any(p.search(e.attrs.get("tvg-name", "")) or p.search(e.title) for p in pats)), None)
        if entry is None:
            entry = Entry(f'#EXTINF:-1 tvg-name="{ch["name"]}" group-title="{group}",{ch["name"]}', [], "")
            log(f"[{ch['key']}] new entry")
        used.add(id(entry))

        candidates = []
        # Order = preference: known-good sources first, then the current URL, then iptv-org.
        for u in [*ch.get("streams", []), entry.url] + \
                 [u for tid in ch.get("iptv_org", []) for u in iptv.get(tid, [])]:
            if u and u not in candidates:
                candidates.append(u)

        best = None
        for u in candidates:
            r = evaluate(u)
            tag = f"{r['height']}p" if r["ok"] else f"HTTP {r['status']}"
            log(f"[{ch['key']}]   {tag:9} {u}")
            if r["ok"] and (best is None or r["height"] > best["height"]):
                best = r
            if best and best["height"] >= 1080:
                break

        if best:
            verified += 1
            if best["url"] != entry.url:
                log(f"[{ch['key']}] -> {best['url']}")
            entry.url = best["url"]
            entry.meta = best
            name = f"{ch['name']} {quality_label(best['height'])}".strip()
            entry.attrs["tvg-name"], entry.title = name, name
        elif not entry.url:
            log(f"[{ch['key']}] ! no working stream, skipped")
            status.append({"key": ch["key"], "name": ch["name"], "kind": "tv", "ok": False,
                           "missing": True, "priority": bool(ch.get("priority"))})
            continue
        else:
            log(f"[{ch['key']}] ! nothing reachable from here, keeping current URL")
            problems.append(ch)

        if ch.get("logo"):
            entry.attrs["tvg-logo"] = ch["logo"]
        # Our own fixed EPG id, so the playlist never changes when an EPG source does.
        sid = f"{ch['key']}.il"
        entry.attrs["tvg-id"] = sid
        if ch.get("chno"):
            entry.attrs["tvg-chno"] = str(ch["chno"])
        # The EPG is in UTC; tell players that read this attribute not to shift it.
        entry.attrs["tvg-shift"] = "0"
        src, cid, progs, cmp = pick_epg(epg, ch.get("epg", []), epg_pref.get(ch["key"]), now)
        if cmp:
            epg_compare.append({"key": ch["key"], "name": ch["name"], "chno": ch.get("chno"),
                                "pref": epg_pref.get(ch["key"]) or "", **cmp})
        if progs:
            epg_channels.append((sid, ch["name"], entry.attrs.get("tvg-logo", ""), progs))
            log(f"[{ch['key']}] EPG: {len(progs)} programmes from {cid} ({src})"
                + ("" if cmp["agree"] else " ! sources disagree on what is on now"))
        else:
            log(f"[{ch['key']}] ! EPG: no programmes in any source")
        entry.attrs["group-title"] = group
        ordered.append(entry)
        final_by_key[ch["key"]] = (ch, entry)
        status.append({"key": ch["key"], "name": ch["name"], "kind": "tv", "ok": bool(best),
                       "height": best["height"] if best else None, "chno": ch.get("chno"),
                       "logo": entry.attrs.get("tvg-logo", ""), "priority": bool(ch.get("priority")),
                       "epg": len(progs), "schedule": schedule(progs, now),
                       "watch": bool(ch.get("streams"))})

    # Israeli channels that are not in channels.json: upgrade to FHD when possible
    for e in israel:
        if id(e) in used:
            continue
        r = evaluate(e.url) if e.url.startswith("http") else {"ok": False, "status": 0}
        if r["ok"] and r["height"] and r["url"] != e.url:
            log(f"[other] {e.title}: {r['height']}p -> {r['url']}")
            e.url = r["url"]
        if r["ok"]:
            e.meta = r
        else:
            log(f"[other] {e.title}: not playable (HTTP {r['status']}), left as is")
        tid = e.attrs.get("tvg-id", "")
        src, cid, progs, _ = pick_epg(epg, [tid], None, now) if tid else (None, None, [], None)
        if progs:
            epg_channels.append((tid, e.title, e.attrs.get("tvg-logo", ""), progs))
            e.attrs["tvg-shift"] = "0"
        ordered.append(e)

    # Split-screen group: the same channels in a lighter rendition (e.g. 720p), because
    # several FHD streams at once overload the network and the decoder of most devices.
    mv = cfg.get("multiview") or {}
    mv_group = mv.get("group")
    mv_entries = []
    if mv_group:
        old_mv = {e.attrs.get("tvg-id"): e for e in entries if e.attrs.get("group-title") == mv_group}
        for key in mv.get("channels", []):
            if key not in final_by_key:
                continue
            ch, full = final_by_key[key]
            name = f"{ch['name']} | {mv.get('suffix', 'מפוצל')}"
            best = None
            for u in [*ch.get("streams", []), full.url]:
                r = evaluate(u, target_height=mv.get("target_height", 540))
                if r["ok"]:
                    best = r
                    break
            meta = None
            if best:
                url, meta = best["url"], best
                log(f"[split] {key}: {best['height']}p {url}")
            elif full.attrs.get("tvg-id") in old_mv:
                url = old_mv[full.attrs["tvg-id"]].url
                log(f"[split] {key}: ! not reachable, keeping previous URL")
            else:
                log(f"[split] {key}: ! no light rendition found, skipped")
                continue
            e = Entry(f'#EXTINF:-1 tvg-name="{name}" group-title="{mv_group}",{name}', [], url)
            e.attrs = {"tvg-name": name, "tvg-id": full.attrs.get("tvg-id", ""),
                       "tvg-logo": full.attrs.get("tvg-logo", ""), "group-title": mv_group,
                       "tvg-shift": "0"}
            e._orig = None  # always render from attrs
            e.meta = meta
            mv_entries.append(e)

    # Radio group: audio-only stations, checked like the TV channels.
    rd = cfg.get("radio") or {}
    rd_group = rd.get("group")
    rd_entries = []
    if rd_group:
        old_rd = {e.title: e for e in entries if e.attrs.get("group-title") == rd_group}
        for st in rd.get("stations", []):
            url = None
            for u in st.get("streams", []):
                ok, code = audio_ok(u)
                log(f"[radio] {st['key']}: {'OK' if ok else f'HTTP {code}'} {u}")
                if ok:
                    url = u
                    break
            if not url and st["name"] in old_rd:
                url = old_rd[st["name"]].url
                log(f"[radio] {st['key']}: ! not reachable, keeping previous URL")
            status.append({"key": st["key"], "name": st["name"], "kind": "radio", "ok": bool(url),
                           "logo": st.get("logo", ""), "watch": True})
            if not url:
                log(f"[radio] {st['key']}: ! no working stream, skipped")
                continue
            e = Entry(f'#EXTINF:-1 tvg-name="{st["name"]}",{st["name"]}', [], url)
            e.attrs = {"tvg-name": st["name"], "tvg-logo": st.get("logo", ""),
                       "group-title": rd_group, "radio": "true"}
            e._orig = None
            e.meta = {"kind": "other"}
            rd_entries.append(e)

    # Messages channel: first in the list, a still video of the message hosted on the site.
    mc = cfg.get("messages_channel") or {}
    msg_entries = []
    chm = msgs.get("channel") or {}
    if mc and chm.get("enabled"):
        label = (msgs.get("group_label") or "").strip()
        mgroup = f"📢 {label}" if label else mc.get("group", "📢 הודעות")
        url = f"{cfg['site_url'].rstrip('/')}/message.mp4?v={message_hash(msgs)}"
        e = Entry(f'#EXTINF:-1 tvg-name="{mc["name"]}",{mc["name"]}', [], url)
        e.attrs = {"tvg-name": mc["name"], "tvg-id": MESSAGES_ID, "tvg-chno": str(mc.get("chno", 1)),
                   "tvg-logo": mc.get("logo", ""), "group-title": mgroup, "tvg-shift": "0"}
        e._orig = None
        msg_entries.append(e)
        headline = (chm.get("headline") or "").strip() or mc["name"]
        day0 = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=12)
        progs = [programme(day0 + dt.timedelta(hours=6 * i), day0 + dt.timedelta(hours=6 * (i + 1)),
                           headline, (chm.get("text") or "").strip()) for i in range(4 * 15)]
        epg_channels.insert(0, (MESSAGES_ID, mc["name"], mc.get("logo", ""), progs))
        log(f"[messages] {mgroup}: {headline}")

    own_groups = israel_groups | {mv_group, rd_group} | {e.attrs["group-title"] for e in msg_entries}
    old_msg_groups = {e.attrs.get("group-title") for e in entries if e.attrs.get("tvg-id") == MESSAGES_ID}
    others = [e for e in entries if e.attrs.get("group-title") not in own_groups | old_msg_groups]
    final = msg_entries + others[:insert_at] + ordered + mv_entries + rd_entries + others[insert_at:]

    if len(final) < len(entries) * 0.9:
        raise SystemExit(f"Refusing to write: {len(final)} entries vs {len(entries)} before")

    header = set_header_epg(header, [cfg["epg_public_url"]])
    out = header + "\n" + "\n".join(e.render() for e in final) + "\n"

    # Fail loudly only when a main channel is down and its own URL is really gone (not geo-blocked).
    hard_fail = [ch["key"] for ch in problems if ch.get("priority")
                 and verified > 0]  # other channels worked, so this one is truly broken
    ib = infobar_window(msgs, now)
    if ib:
        log(f"[infobar] '{ib[0]}' until {ib[2]}")
    epg_bytes = build_epg(epg_channels, ib) if epg_channels else None
    return {"playlist": out, "hard_fail": hard_fail, "epg": epg_bytes, "status": status,
            "infobar": ib, "updated": now.isoformat(), "epg_compare": epg_compare,
            "entries": [e for e in final if e.attrs.get("tvg-id") != MESSAGES_ID]}


# -------------------------------------------------------------- the server

def github_oidc():
    """A short-lived token that proves to the server this is our GitHub workflow."""
    url, tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not tok:
        return None
    st, _, body = http(url + "&audience=israel-plus", headers={"Authorization": f"Bearer {tok}"})
    return json.loads(body)["value"] if st == 200 else None


def server_call(base, path, payload=None):
    tok = github_oidc()
    if not tok:
        return None
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    h = {"Authorization": f"Bearer {tok}"}
    if data:
        h["Content-Type"] = "application/json"
    st, _, body = http(base.rstrip("/") + path, data=data, headers=h, timeout=60)
    if st != 200:
        log(f"! server {path}: HTTP {st} {body[:200]!r}")
        return None
    return json.loads(body)


def classify(url):
    """master | media | other: how the server should hand this stream to the player."""
    if not url.startswith("http"):
        return {"kind": "other"}
    st, _, body = http(url, limit=16384)
    if st == 200 and is_playlist(body):
        if b"#EXT-X-STREAM-INF" in body:
            return {"kind": "master"}
        if b"#EXTINF" in body:
            return {"kind": "media"}
    return {"kind": "other"}


def server_entries(entries):
    from concurrent.futures import ThreadPoolExecutor
    todo = [e for e in entries if not e.meta]
    with ThreadPoolExecutor(16) as pool:
        for e, meta in zip(todo, pool.map(lambda e: classify(e.url), todo)):
            e.meta = meta
    out = []
    for e in entries:
        key = f"{e.attrs.get('group-title', '')}|{e.title}|{e.attrs.get('tvg-id', '')}"
        m = e.meta or {}
        out.append({"id": hashlib.sha1(key.encode("utf-8")).hexdigest()[:10], "title": e.title,
                    "attrs": e.attrs, "url": e.url, "kind": m.get("kind", "other"),
                    "height": m.get("height") or 0, "bw": m.get("bw") or 0,
                    "codecs": m.get("codecs") or "", "res": m.get("res") or "", "fps": m.get("fps") or ""})
    return out


# ------------------------------------------------------------------- Dropbox

def dropbox_token():
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"],
        "client_id": os.environ["DROPBOX_APP_KEY"],
        "client_secret": os.environ["DROPBOX_APP_SECRET"],
    }).encode()
    st, _, body = http("https://api.dropboxapi.com/oauth2/token", data=data)
    if st != 200:
        raise SystemExit(f"Dropbox login failed: HTTP {st} {body[:300]!r}")
    return json.loads(body)["access_token"]


def dropbox_download(token, path):
    st, _, body = http("https://content.dropboxapi.com/2/files/download", data=b"",
                       headers={"Authorization": f"Bearer {token}",
                                "Dropbox-API-Arg": json.dumps({"path": path}),
                                "Content-Type": "text/plain"}, timeout=60)
    if st != 200:
        raise SystemExit(f"Dropbox download failed: HTTP {st} {body[:300]!r}")
    return body.decode("utf-8-sig")


def dropbox_upload(token, path, text):
    st, _, body = http("https://content.dropboxapi.com/2/files/upload", data=text.encode("utf-8"),
                       headers={"Authorization": f"Bearer {token}",
                                "Dropbox-API-Arg": json.dumps({"path": path, "mode": "overwrite",
                                                               "mute": True}),
                                "Content-Type": "application/octet-stream"}, timeout=60)
    if st != 200:
        raise SystemExit(f"Dropbox upload failed: HTTP {st} {body[:300]!r}")


# ---------------------------------------------------------------------- main

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp")
    ap.add_argument("--out")
    ap.add_argument("--dropbox", action="store_true")
    ap.add_argument("--epg-out", help="where to write the generated epg.xml.gz")
    ap.add_argument("--config", default=os.path.join(HERE, "channels.json"))
    ap.add_argument("--messages", default=os.path.join(HERE, "messages.json"))
    ap.add_argument("--site-out", help="folder for the status page and the messages video")
    ap.add_argument("--no-video", action="store_true", help="skip the messages video (preview)")
    ap.add_argument("--status-out", help="write the channel status (JSON) here")
    ap.add_argument("--server", default=os.environ.get("SERVER_URL"),
                    help="the Cloudflare server that serves personal playlists")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)
    path = os.environ.get("DROPBOX_PATH") or cfg["dropbox_path"]

    if args.dropbox:
        token = dropbox_token()
        old = dropbox_download(token, path)
    else:
        with open(args.inp, encoding="utf-8-sig") as f:
            old = f.read()

    msgs = {}
    if os.path.exists(args.messages):
        with open(args.messages, encoding="utf-8") as f:
            msgs = json.load(f)
    synced = server_call(args.server, "/api/sync") if args.server else None
    epg_pref = {}
    if synced:  # the dashboard decides the infobar, the message for everyone and EPG sources
        msgs = {"channel": synced["channel"], "infobar": synced["infobar"], "group_label": ""}
        epg_pref = synced.get("epg_pref") or {}
        log(f"Server settings: {synced['hash']}" + (f", EPG sources chosen: {epg_pref}" if epg_pref else ""))
    res = update(old, cfg, msgs, epg_pref=epg_pref)
    new, hard_fail, epg_bytes = res["playlist"], res["hard_fail"], res["epg"]

    if epg_bytes and args.epg_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.epg_out)), exist_ok=True)
        with open(args.epg_out, "wb") as f:
            f.write(epg_bytes)
        log(f"EPG written: {args.epg_out} ({len(epg_bytes)//1024} KB)")
    elif not epg_bytes:
        log("! No EPG data from any source - the published EPG is left as it was")

    if args.status_out:  # for alerts.py (kept out of the published site)
        with open(args.status_out, "w", encoding="utf-8") as f:
            json.dump({"status": res["status"], "updated": res["updated"]}, f, ensure_ascii=False)

    if args.server:
        r = server_call(args.server, "/api/ingest", {
            "entries": server_entries(res["entries"]), "status": res["status"],
            "epg_url": cfg["epg_public_url"], "messages_channel": cfg.get("messages_channel"),
            "updated": res["updated"], "built_hash": synced["hash"] if synced else None,
            "infobar": res["infobar"], "epg_compare": res["epg_compare"]})
        log(f"Server updated: {r}" if r else "! Server not updated")

    if args.site_out:
        import site_builder  # needs Pillow (and ffmpeg for the video)
        site_builder.build(args.site_out, cfg, msgs, res, video=not args.no_video)
        log(f"Site written: {args.site_out}")

    if new.strip() == old.replace("\r\n", "\n").strip():
        log("No changes.")
    elif args.dropbox:
        dropbox_upload(token, path, new)
        log(f"Uploaded new version to Dropbox: {path}")
    else:
        with open(args.out or args.inp, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)
        log(f"Wrote {args.out or args.inp}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(log_lines) + "\n```\n")

    if hard_fail:
        log(f"FAILED: no working stream found for {', '.join(hard_fail)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
