#!/usr/bin/env python3
"""Build the public site: the messages channel (image + video) and the status page.

Used by update_playlist.py --site-out <folder>. Needs Pillow and python-bidi; the video
also needs ffmpeg (on the GitHub runner). The status page is plain HTML with the data
embedded, so it works on any static host (GitHub Pages).

  python site_builder.py logos     # (re)draw the radio and messages logos in logos/
"""

import json
import os
import re
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

try:
    from bidi import get_display
except ImportError:  # python-bidi < 0.5
    from bidi.algorithm import get_display

MIRROR = str.maketrans("()[]{}<>", ")(][}{><")


def visual(text):
    """Logical Hebrew text -> the order Pillow draws it in. python-bidi does not mirror
    brackets, and in a right-to-left paragraph they always need it."""
    return get_display(text, base_dir="R").translate(MIRROR)


HERE = os.path.dirname(os.path.abspath(__file__))
FONT = os.path.join(HERE, "assets", "fonts", "Rubik.ttf")
W, H = 1920, 1080

# Emoji and pictographs: the font has no glyphs for them, so they are left out of images.
EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF☀-➿️‍⬀-⯿]")


def font(size, weight="Regular"):
    # BASIC layout everywhere: with libraqm (as on the GitHub runner) Pillow would reorder the
    # Hebrew itself, on top of python-bidi, and the text would come out reversed.
    f = ImageFont.truetype(FONT, size, layout_engine=ImageFont.Layout.BASIC)
    try:
        f.set_variation_by_name(weight)
    except Exception:
        pass
    return f


def clean(text):
    return re.sub(r"[ \t]+", " ", EMOJI_RE.sub("", text or "")).strip()


def wrap(draw, text, f, width):
    """Split logical (not reversed) text into lines that fit width when displayed."""
    lines = []
    for para in clean(text).split("\n"):
        para = para.strip()
        if not para:
            lines.append("")
            continue
        cur = ""
        for word in para.split(" "):
            test = f"{cur} {word}".strip()
            if cur and draw.textlength(visual(test), font=f) > width:
                lines.append(cur)
                cur = word
            else:
                cur = test
        lines.append(cur)
    return lines


def rtl(draw, y, text, f, fill, right):
    vis = visual(text)
    draw.text((right - draw.textlength(vis, font=f), y), vis, font=f, fill=fill)


def message_image(path, msgs, cfg):
    ch = msgs.get("channel") or {}
    img = Image.new("RGB", (W, H))
    top, bottom = (9, 26, 52), (18, 58, 107)
    px = img.load()
    for y in range(H):
        t = y / (H - 1)
        row = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        for x in range(W):
            px[x, y] = row
    d = ImageDraw.Draw(img)
    right, left = W - 140, 140
    # header strip
    d.rounded_rectangle((right - 26, 118, right, 210), 8, fill=(79, 172, 255))
    rtl(d, 128, "הודעה", font(64, "Bold"), (140, 200, 255), right - 50)
    y = 280
    hf = font(96, "Bold")
    for line in wrap(d, ch.get("headline") or cfg.get("messages_channel", {}).get("name", ""), hf, right - left):
        rtl(d, y, line, hf, (255, 255, 255), right)
        y += 124
    y += 30
    bf = font(56, "Regular")
    for line in wrap(d, ch.get("text") or "", bf, right - left):
        if y > H - 150:
            rtl(d, y, "…", bf, (220, 232, 248), right)
            break
        rtl(d, y, line, bf, (220, 232, 248), right)
        y += 84
    d.line((left, H - 110, right, H - 110), fill=(60, 100, 150), width=2)
    rtl(d, H - 90, "עידן פלוס", font(40, "Medium"), (140, 170, 210), right)
    img.save(path, optimize=True)


def message_video(png, mp4, seconds=600):
    """A still video of the image with a silent audio track (some players need one)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found: cannot build the messages video")
    subprocess.run([ffmpeg, "-y", "-loglevel", "error",
                    "-loop", "1", "-framerate", "25", "-i", png,
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast",
                    "-tune", "stillimage", "-pix_fmt", "yuv420p", "-g", "250",
                    "-c:a", "aac", "-b:a", "48k", "-shortest", "-movflags", "+faststart", mp4],
                   check=True)


def logo(text, path, size=512):
    """White text on transparent, like the other channel logos."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    words = text.split(" ")
    lines = [text] if len(words) == 1 or len(text) <= 7 else [" ".join(words[:len(words) // 2]),
                                                               " ".join(words[len(words) // 2:])]
    fs = 260
    while fs > 40:
        f = font(fs, "Bold")
        widest = max(d.textlength(visual(l), font=f) for l in lines)
        if widest <= size * 0.86 and fs * 1.15 * len(lines) <= size * 0.8:
            break
        fs -= 6
    f = font(fs, "Bold")
    lh = fs * 1.15
    y = (size - lh * len(lines)) / 2
    for l in lines:
        vis = visual(l)
        w = d.textlength(vis, font=f)
        d.text(((size - w) / 2, y), vis, font=f, fill=(255, 255, 255, 255))
        y += lh
    img.save(path, optimize=True)


def messages_logo(path, size=512):
    """A simple megaphone, drawn so it needs no emoji font."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)
    d.polygon([(150, 200), (330, 110), (330, 400), (150, 310)], fill=white)
    d.rounded_rectangle((90, 195, 165, 315), 14, fill=white)
    d.polygon([(165, 300), (215, 300), (250, 420), (200, 420)], fill=white)
    for r in (60, 110):
        d.arc((330 - r + 40, 255 - r, 330 + r + 40, 255 + r), -45, 45, fill=white, width=22)
    img.save(path, optimize=True)


PAGE = """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>עידן פלוס · מצב הערוצים</title>
<style>
:root { --bg:#0b1220; --card:#131c2e; --line:#22304a; --text:#e8eef8; --dim:#93a3bd; --ok:#3ecf8e; --bad:#ff6b6b; --acc:#4fa8ff; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:16px/1.5 system-ui,"Segoe UI",Arial,sans-serif; }
main { max-width:980px; margin:0 auto; padding:28px 18px 60px; }
h1 { font-size:26px; margin:0 0 4px; }
.sub { color:var(--dim); margin:0 0 24px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 20px; margin-bottom:18px; }
.msg h2 { margin:0 0 6px; font-size:20px; }
.msg p { margin:0; white-space:pre-line; color:#cdd8ea; }
.bar { border-color:#7a5b12; background:#2a210d; }
h3 { font-size:15px; color:var(--dim); font-weight:600; margin:26px 0 10px; }
table { width:100%; border-collapse:collapse; }
td { padding:10px 8px; border-top:1px solid var(--line); vertical-align:middle; }
tr:first-child td { border-top:0; }
.no { color:var(--dim); width:36px; font-variant-numeric:tabular-nums; }
.logo { width:44px; } .logo img { width:36px; height:36px; object-fit:contain; background:#1d2940; border-radius:8px; padding:4px; }
.name { font-weight:600; white-space:nowrap; }
.q { font-size:12px; color:var(--acc); border:1px solid #2b4a75; border-radius:6px; padding:1px 6px; margin-inline-start:6px; }
.dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin-inline-end:6px; }
.ok { background:var(--ok); } .bad { background:var(--bad); }
.now { color:#cdd8ea; } .next { color:var(--dim); font-size:13px; }
.time { font-variant-numeric:tabular-nums; color:var(--dim); margin-inline-end:6px; }
.radio { display:grid; grid-template-columns:repeat(auto-fill,minmax(200px,1fr)); gap:8px; }
.radio div { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 12px; }
footer { color:var(--dim); font-size:13px; margin-top:30px; }
</style>
</head>
<body>
<main>
<h1>עידן פלוס · מצב הערוצים</h1>
<p class="sub" id="updated"></p>
<div id="msg"></div>
<h3>ערוצי טלוויזיה</h3>
<div class="card"><table id="tv"></table></div>
<h3>רדיו</h3>
<div class="radio" id="radio"></div>
<footer>הדף מתעדכן אוטומטית בכל בדיקה (כל 3 שעות). הזמנים מוצגים בשעון ישראל.</footer>
</main>
<script>
const DATA = __DATA__;
const tz = { timeZone: "Asia/Jerusalem" };
const hm = s => new Date(s).toLocaleTimeString("he-IL", { ...tz, hour: "2-digit", minute: "2-digit" });
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
document.getElementById("updated").textContent = "עודכן: " +
  new Date(DATA.updated).toLocaleString("he-IL", { ...tz, dateStyle: "full", timeStyle: "short" });
let m = "";
if (DATA.message) m += `<div class="card msg"><h2>📢 ${esc(DATA.message.headline)}</h2><p>${esc(DATA.message.text)}</p></div>`;
if (DATA.infobar) m += `<div class="card bar">📢 ${esc(DATA.infobar.text)} <span class="next">(עד ${new Date(DATA.infobar.until).toLocaleString("he-IL", { ...tz, dateStyle: "short", timeStyle: "short" })})</span></div>`;
document.getElementById("msg").innerHTML = m;
const now = Date.now();
document.getElementById("tv").innerHTML = DATA.status.filter(c => c.kind === "tv" && !c.missing).map(c => {
  const sch = (c.schedule || []).filter(p => new Date(p.stop) > now);
  const cur = sch[0], nxt = sch[1];
  const q = c.height >= 1080 ? "FHD" : c.height >= 720 ? "HD" : "";
  return `<tr><td class="no">${c.chno ?? ""}</td>
    <td class="logo">${c.logo ? `<img src="${esc(c.logo)}" alt="">` : ""}</td>
    <td class="name"><span class="dot ${c.ok ? "ok" : "bad"}"></span>${esc(c.name)}${q ? `<span class="q">${q}</span>` : ""}</td>
    <td>${cur ? `<div class="now"><span class="time">${hm(cur.start)}</span>${esc(cur.title)}</div>` : `<div class="next">אין לוח שידורים</div>`}
        ${nxt ? `<div class="next"><span class="time">${hm(nxt.start)}</span>${esc(nxt.title)}</div>` : ""}</td></tr>`;
}).join("");
document.getElementById("radio").innerHTML = DATA.status.filter(c => c.kind === "radio").map(c =>
  `<div><span class="dot ${c.ok ? "ok" : "bad"}"></span>${esc(c.name)}</div>`).join("");
</script>
</body>
</html>
"""


def site_data(cfg, msgs, res):
    ch = msgs.get("channel") or {}
    data = {"updated": res["updated"], "status": res["status"], "message": None, "infobar": None}
    if ch.get("enabled"):
        data["message"] = {"headline": ch.get("headline", ""), "text": ch.get("text", "")}
    if res.get("infobar"):
        text, _, until = res["infobar"]
        u = until[:14]
        data["infobar"] = {"text": text,
                           "until": f"{u[:4]}-{u[4:6]}-{u[6:8]}T{u[8:10]}:{u[10:12]}:00Z"}
    return data


def build(out, cfg, msgs, res, video=True):
    os.makedirs(out, exist_ok=True)
    data = site_data(cfg, msgs, res)
    with open(os.path.join(out, "status.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    page = PAGE.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    open(os.path.join(out, ".nojekyll"), "w").close()
    # the page for writing messages from any device (sends through a GitHub issue)
    shutil.copy(os.path.join(HERE, "assets", "send.html"), os.path.join(out, "send.html"))
    if (msgs.get("channel") or {}).get("enabled"):
        png = os.path.join(out, "message.png")
        message_image(png, msgs, cfg)
        if video:
            message_video(png, os.path.join(out, "message.mp4"))
    return data


if __name__ == "__main__":
    if sys.argv[1:] == ["logos"]:
        with open(os.path.join(HERE, "channels.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        for st in cfg["radio"]["stations"]:
            logo(st.get("logo_text", st["name"]), os.path.join(HERE, "logos", f"radio_{st['key']}.png"))
        messages_logo(os.path.join(HERE, "logos", "messages.png"))
        print("logos written")
    else:
        print(__doc__)
