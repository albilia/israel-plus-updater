#!/usr/bin/env python3
"""Open a GitHub issue for every channel that stopped working, close it when it is back.

GitHub e-mails the repository owner about new issues, so this is the alert.
Runs in the workflow after the update: python alerts.py out/status.json
Needs GITHUB_TOKEN and GITHUB_REPOSITORY.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

LABEL = "ערוץ-לא-עובד"
PREFIX = "⚠️ ערוץ לא עובד: "


def api(method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                 "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        status = json.load(f)["status"]
    # Only channels we keep sources for; one with no known stream at all is not news.
    down = {c["name"] for c in status if not c["ok"] and c.get("watch")}
    up = {c["name"] for c in status if c["ok"]}

    st, issues = api("GET", f"/issues?state=open&per_page=100&labels={urllib.parse.quote(LABEL)}")
    if st != 200:
        print(f"! cannot list issues (HTTP {st})")
        return
    open_by_name = {i["title"][len(PREFIX):]: i for i in issues if i["title"].startswith(PREFIX)}

    for name in sorted(down - set(open_by_name)):
        st, _ = api("POST", "/issues", {
            "title": PREFIX + name, "labels": [LABEL],
            "body": f"בבדיקה האוטומטית אף כתובת של **{name}** לא ניגנה. "
                    "הערוץ נשאר בפלייליסט עם הכתובת הקודמת. "
                    "ההודעה תיסגר לבד כשהערוץ יחזור לעבוד."})
        print(f"opened: {name} (HTTP {st})")
    for name, issue in open_by_name.items():
        if name in up:
            api("POST", f"/issues/{issue['number']}/comments", {"body": "✅ הערוץ חזר לעבוד."})
            api("PATCH", f"/issues/{issue['number']}", {"state": "closed"})
            print(f"closed: {name}")


if __name__ == "__main__":
    main()
