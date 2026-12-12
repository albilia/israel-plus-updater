#!/usr/bin/env python3
"""Apply a message sent from the web page (send.html) as a GitHub issue.

The page opens a new issue whose body carries the message as JSON inside an HTML comment.
The messages workflow runs this only for issues opened by the repository owner; it writes
messages.json, and the workflow then commits it and starts the update.

  python apply_message.py <event.json>      (GITHUB_EVENT_PATH)
"""

import json
import re
import sys

MARK = re.compile(r"<!--\s*israel-plus-message\s*(\{.*?\})\s*-->", re.S)
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def text(v, limit):
    v = v if isinstance(v, str) else ""
    return v.replace("\r\n", "\n").strip()[:limit]


def parse(body):
    m = MARK.search(body or "")
    if not m:
        raise ValueError("לא נמצאה הודעה בגוף ה-Issue. יש לשלוח מדף ההודעות.")
    raw = json.loads(m.group(1))
    ch, ib = raw.get("channel") or {}, raw.get("infobar") or {}
    until = text(ib.get("until"), 10)
    if until and not DATE.match(until):
        raise ValueError(f"תאריך לא תקין: {until}")
    msgs = {
        "channel": {"enabled": bool(ch.get("enabled")),
                    "headline": text(ch.get("headline"), 80),
                    "text": text(ch.get("text"), 1200)},
        "infobar": {"enabled": bool(ib.get("enabled")),
                    "text": text(ib.get("text"), 80),
                    "until": until},
        "group_label": text(raw.get("group_label"), 40),
    }
    if msgs["infobar"]["enabled"] and not msgs["infobar"]["text"]:
        raise ValueError("הודעה בפס המידע סומנה, אבל בלי טקסט.")
    return msgs


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        event = json.load(f)
    try:
        msgs = parse(event["issue"]["body"])
    except (ValueError, json.JSONDecodeError) as e:
        with open("apply_error.txt", "w", encoding="utf-8") as f:
            f.write(str(e))
        print(f"! {e}")
        sys.exit(1)
    with open("messages.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(msgs, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(msgs, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
