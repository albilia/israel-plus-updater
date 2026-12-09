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
import datetime as dt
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
                        "bw": int(attrs.get("BANDWIDTH", "0") or 0)})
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
        return {"ok": ok, "status": sst, "url": url, "height": 0}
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
                return {"ok": True, "status": 200, "url": stable, "height": v["height"]}
        # Otherwise keep the master URL (the player picks the rendition) if it plays.
        sst, ok = media_ok(urllib.parse.urljoin(final, v["uri"]))
        if ok:
            return {"ok": True, "status": 200, "url": url, "height": v["height"]}
    return {"ok": False, "status": st}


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


def pick_epg(sources, candidates):
    """First source (in priority order) that has programmes for one of the candidate ids."""
    for url, progs in sources:
        for cid in candidates:
            if progs.get(cid):
                return url, cid, progs[cid]
    return None, None, []


def build_epg(channels):
    """channels: list of (id, name, logo, [programme elements]) -> gzipped XMLTV bytes."""
    tv = ET.Element("tv", {"generator-info-name": "israel-plus-updater"})
    for cid, name, logo, _ in channels:
        ch = ET.SubElement(tv, "channel", {"id": cid})
        ET.SubElement(ch, "display-name", {"lang": "he"}).text = name
        if logo:
            ET.SubElement(ch, "icon", {"src": logo})
    for cid, _, _, progs in channels:
        for p in sorted(progs, key=lambda e: e.get("start") or ""):
            p.set("channel", cid)
            tv.append(p)
    xml = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    return gzip.compress(xml, mtime=0)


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

def update(text, cfg):
    header, entries = parse_m3u(text)
    group = cfg["group"]
    log(f"Playlist: {len(entries)} entries")

    log("Loading EPG ...")
    epg = load_epg(cfg["epg_sources"])
    log("Loading iptv-org ...")
    iptv = load_iptv_org(cfg["iptv_org_url"])

    israel_idx = [i for i, e in enumerate(entries) if e.attrs.get("group-title") == group]
    israel = [entries[i] for i in israel_idx]
    insert_at = israel_idx[0] if israel_idx else 0

    problems, verified = [], 0
    used = set()
    epg_channels = []
    ordered = []
    final_by_key = {}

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
            name = f"{ch['name']} {quality_label(best['height'])}".strip()
            entry.attrs["tvg-name"], entry.title = name, name
        elif not entry.url:
            log(f"[{ch['key']}] ! no working stream, skipped")
            continue
        else:
            log(f"[{ch['key']}] ! nothing reachable from here, keeping current URL")
            problems.append(ch)

        if ch.get("logo"):
            entry.attrs["tvg-logo"] = ch["logo"]
        # Our own fixed EPG id, so the playlist never changes when an EPG source does.
        sid = f"{ch['key']}.il"
        entry.attrs["tvg-id"] = sid
        src, cid, progs = pick_epg(epg, ch.get("epg", []))
        if progs:
            epg_channels.append((sid, ch["name"], entry.attrs.get("tvg-logo", ""), progs))
            log(f"[{ch['key']}] EPG: {len(progs)} programmes from {cid} ({src})")
        else:
            log(f"[{ch['key']}] ! EPG: no programmes in any source")
        entry.attrs["group-title"] = group
        ordered.append(entry)
        final_by_key[ch["key"]] = (ch, entry)

    # Israeli channels that are not in channels.json: upgrade to FHD when possible
    for e in israel:
        if id(e) in used:
            continue
        r = evaluate(e.url) if e.url.startswith("http") else {"ok": False, "status": 0}
        if r["ok"] and r["height"] and r["url"] != e.url:
            log(f"[other] {e.title}: {r['height']}p -> {r['url']}")
            e.url = r["url"]
        elif not r["ok"]:
            log(f"[other] {e.title}: not playable (HTTP {r['status']}), left as is")
        tid = e.attrs.get("tvg-id", "")
        src, cid, progs = pick_epg(epg, [tid]) if tid else (None, None, [])
        if progs:
            epg_channels.append((tid, e.title, e.attrs.get("tvg-logo", ""), progs))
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
            if best:
                url = best["url"]
                log(f"[split] {key}: {best['height']}p {url}")
            elif full.attrs.get("tvg-id") in old_mv:
                url = old_mv[full.attrs["tvg-id"]].url
                log(f"[split] {key}: ! not reachable, keeping previous URL")
            else:
                log(f"[split] {key}: ! no light rendition found, skipped")
                continue
            e = Entry(f'#EXTINF:-1 tvg-name="{name}" group-title="{mv_group}",{name}', [], url)
            e.attrs = {"tvg-name": name, "tvg-id": full.attrs.get("tvg-id", ""),
                       "tvg-logo": full.attrs.get("tvg-logo", ""), "group-title": mv_group}
            e._orig = None  # always render from attrs
            mv_entries.append(e)

    others = [e for e in entries if e.attrs.get("group-title") not in (group, mv_group)]
    final = others[:insert_at] + ordered + mv_entries + others[insert_at:]

    if len(final) < len(entries) * 0.9:
        raise SystemExit(f"Refusing to write: {len(final)} entries vs {len(entries)} before")

    header = set_header_epg(header, [cfg["epg_public_url"]])
    out = header + "\n" + "\n".join(e.render() for e in final) + "\n"

    # Fail loudly only when a main channel is down and its own URL is really gone (not geo-blocked).
    hard_fail = [ch["key"] for ch in problems if ch.get("priority")
                 and verified > 0]  # other channels worked, so this one is truly broken
    epg_bytes = build_epg(epg_channels) if epg_channels else None
    return out, hard_fail, epg_bytes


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

    new, hard_fail, epg_bytes = update(old, cfg)

    if epg_bytes and args.epg_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.epg_out)), exist_ok=True)
        with open(args.epg_out, "wb") as f:
            f.write(epg_bytes)
        log(f"EPG written: {args.epg_out} ({len(epg_bytes)//1024} KB)")
    elif not epg_bytes:
        log("! No EPG data from any source - the published EPG is left as it was")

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
