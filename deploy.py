#!/usr/bin/env python3
"""Deploy: send the approved changes to GitHub. The cloud updater then runs once at once
(the workflow starts on every push) and updates the playlist in Dropbox.

  python deploy.py ["what changed"]
"""

import json
import subprocess
import sys
import urllib.error
import urllib.request

REPO = "albilia/israel-plus-updater"


def git(*args, check=True):
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout.strip()


def github_token():
    r = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                       capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1]
    return None


def api(method, path, token, body=None):
    req = urllib.request.Request(f"https://api.github.com{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def ensure_pages():
    """The messages video and the status page are served by GitHub Pages (deployed by the workflow)."""
    token = github_token()
    if not token:
        print("! לא נמצאה הרשאת GitHub: לא בדקתי את אתר ההודעות")
        return
    if api("GET", f"/repos/{REPO}/pages", token) == 200:
        return
    st = api("POST", f"/repos/{REPO}/pages", token, {"build_type": "workflow"})
    print("אתר ההודעות והסטטוס הופעל" if st in (201, 409) else f"! הפעלת האתר נכשלה (HTTP {st})")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    note = " ".join(sys.argv[1:]).strip() or "עדכון מהתצוגה המקדימה"
    git("add", "-A")
    if not git("status", "--porcelain"):
        print("אין שינויים חדשים לפרוס. מפעיל רק בדיקה של האתר.")
    else:
        git("commit", "-q", "-m", note)
        print("השינויים נשמרו")
    ensure_pages()  # before the push: the run it starts publishes to the site
    git("pull", "-q", "--rebase", "origin", "main")
    git("push", "-q", "origin", "main")
    print("נשלח לגיטהאב. העדכון בענן מתחיל עכשיו ולוקח כ-3 דקות.")
    print(f"מעקב: https://github.com/{REPO}/actions")
    print("DONE")


if __name__ == "__main__":
    main()
