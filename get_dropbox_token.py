#!/usr/bin/env python3
"""One-time helper: connect the Dropbox app, save the refresh token in GitHub, start a run.

Run:  python get_dropbox_token.py
"""
import base64
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

REPO = "albilia/israel-plus-updater"
DEFAULT_KEY = "aku38ra46xnmri6"
PLAYLIST = "/israel plus.m3u"


def call(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            body = r.read()
            return r.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


key = input(f"App key [{DEFAULT_KEY}]: ").strip() or DEFAULT_KEY
secret = input("App secret: ").strip()

url = ("https://www.dropbox.com/oauth2/authorize?" +
       urllib.parse.urlencode({"client_id": key, "response_type": "code",
                               "token_access_type": "offline"}))
print("\nנפתח דפדפן. אשר את הגישה והעתק את הקוד שדרופבוקס מציג.\n" + url)
webbrowser.open(url)
code = input("\nCode: ").strip()

st, tok = call("https://api.dropboxapi.com/oauth2/token", data=urllib.parse.urlencode(
    {"code": code, "grant_type": "authorization_code",
     "client_id": key, "client_secret": secret}).encode())
if st != 200:
    sys.exit(f"\nשגיאה בקבלת המפתח מדרופבוקס: {st} {tok}")
print("\nהרשאות שהתקבלו:", tok.get("scope", "?"))

# The playlist must be readable and writable, otherwise the token is useless.
st, meta = call("https://api.dropboxapi.com/2/files/get_metadata",
                data=json.dumps({"path": PLAYLIST}).encode(),
                headers={"Authorization": f"Bearer {tok['access_token']}",
                         "Content-Type": "application/json"})
if st != 200 or "files.content.write" not in tok.get("scope", ""):
    sys.exit("\nלמפתח אין הרשאת קריאה/כתיבה לקבצים.\n"
             "בדרופבוקס: Permissions -> סמן files.content.read + files.content.write -> שמירת שינויים,\n"
             f"ואז הרץ את הסקריפט שוב.\n(פרטים: {st} {meta})")
print("OK - נמצא הקובץ:", meta["path_display"])

refresh = tok["refresh_token"]

# Save the token in GitHub with the same login git uses, then start a run.
try:
    out = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                         capture_output=True, text=True, check=True).stdout
    gh = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)["password"]
    from nacl import encoding, public
    H = {"Authorization": f"Bearer {gh}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{REPO}/actions"
    st, pk = call(f"{api}/secrets/public-key", headers=H)
    box = public.SealedBox(public.PublicKey(pk["key"].encode(), encoding.Base64Encoder()))
    enc = base64.b64encode(box.encrypt(refresh.encode())).decode()
    st1, _ = call(f"{api}/secrets/DROPBOX_REFRESH_TOKEN", method="PUT",
                  data=json.dumps({"encrypted_value": enc, "key_id": pk["key_id"]}).encode(), headers=H)
    st2, _ = call(f"{api}/workflows/update.yml/dispatches", method="POST",
                  data=json.dumps({"ref": "main"}).encode(), headers=H)
    if st1 in (201, 204) and st2 == 204:
        print("\nהמפתח נשמר בגיטהאב והרצה חדשה התחילה. אפשר לסגור את החלון.")
        sys.exit(0)
    print(f"\nשמירה אוטומטית בגיטהאב נכשלה ({st1}/{st2}).")
except Exception as e:
    print("\nשמירה אוטומטית בגיטהאב לא הצליחה:", e)

print("\nהעתק את הערך הזה לגיטהאב בשם DROPBOX_REFRESH_TOKEN:\n" + refresh)
