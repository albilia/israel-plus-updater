#!/usr/bin/env python3
"""Preview: run the whole update on this computer and write the result to preview/.

Nothing is uploaded and no file outside preview/ changes. The VS Code button
("תצוגה מקדימה" in the status bar) runs this and shows preview/data.json.

  python preview.py [--playlist "israel plus.m3u"]
"""

import argparse
import json
import os
import sys

import update_playlist as up

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "preview")


def groups_of(text):
    _, entries = up.parse_m3u(text)
    out, idx = [], {}
    for e in entries:
        g = e.attrs.get("group-title", "")
        if g not in idx:
            idx[g] = len(out)
            out.append({"group": g, "channels": []})
        out[idx[g]]["channels"].append({"name": e.title, "logo": e.attrs.get("tvg-logo", ""),
                                        "chno": e.attrs.get("tvg-chno", ""), "id": e.attrs.get("tvg-id", ""),
                                        "radio": e.attrs.get("radio") == "true"})
    return out


def changes(old, new):
    """What a viewer would notice: channels and groups added or removed, renamed URLs aside."""
    o = {(c["name"], g["group"]) for g in groups_of(old) for c in g["channels"]}
    n = {(c["name"], g["group"]) for g in groups_of(new) for c in g["channels"]}
    return {"added": sorted(n - o, key=lambda x: x[1]), "removed": sorted(o - n, key=lambda x: x[1])}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--playlist", default=os.path.join(HERE, "israel plus.m3u"))
    args = ap.parse_args()

    with open(os.path.join(HERE, "channels.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    with open(os.path.join(HERE, "messages.json"), encoding="utf-8") as f:
        msgs = json.load(f)
    with open(args.playlist, encoding="utf-8-sig") as f:
        old = f.read()

    print("PROGRESS בודק ערוצים ולוח שידורים…", flush=True)
    res = up.update(old, cfg, msgs)

    import site_builder
    os.makedirs(OUT, exist_ok=True)
    site = site_builder.build(os.path.join(OUT, "site"), cfg, msgs, res, video=False)
    with open(os.path.join(OUT, "israel plus.m3u"), "w", encoding="utf-8", newline="\n") as f:
        f.write(res["playlist"])
    if res["epg"]:
        with open(os.path.join(OUT, "epg.xml.gz"), "wb") as f:
            f.write(res["epg"])

    data = {
        "site": site,
        "groups": groups_of(res["playlist"]),
        "changes": changes(old, res["playlist"]),
        "hard_fail": res["hard_fail"],
        "messages": msgs,
        "message_png": os.path.join(OUT, "site", "message.png")
        if (msgs.get("channel") or {}).get("enabled") else None,
        "playlist_file": os.path.basename(args.playlist),
        "site_url": cfg.get("site_url"),
        "log": up.log_lines[-400:],
    }
    with open(os.path.join(OUT, "data.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
