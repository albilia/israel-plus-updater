#!/usr/bin/env python3
"""One-time helper: connect a Dropbox app and print the refresh token for GitHub.

Run:  python get_dropbox_token.py
"""
import json
import urllib.parse
import urllib.request
import webbrowser

key = input("App key: ").strip()
secret = input("App secret: ").strip()

url = ("https://www.dropbox.com/oauth2/authorize?" +
       urllib.parse.urlencode({"client_id": key, "response_type": "code",
                               "token_access_type": "offline"}))
print("\nA browser window opens. Approve access, then copy the code Dropbox shows.\n" + url)
webbrowser.open(url)
code = input("\nCode: ").strip()

data = urllib.parse.urlencode({"code": code, "grant_type": "authorization_code",
                               "client_id": key, "client_secret": secret}).encode()
with urllib.request.urlopen("https://api.dropboxapi.com/oauth2/token", data=data) as r:
    tok = json.load(r)

# quick check that the playlist can be seen
req = urllib.request.Request(
    "https://api.dropboxapi.com/2/files/get_metadata",
    data=json.dumps({"path": "/israel plus.m3u"}).encode(),
    headers={"Authorization": f"Bearer {tok['access_token']}", "Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req) as r:
        print("\nOK - found:", json.load(r)["path_display"])
except Exception as e:
    print("\nWarning: could not see /israel plus.m3u:", e)

print("\nDROPBOX_REFRESH_TOKEN =", tok["refresh_token"])
print("Copy it into GitHub -> Settings -> Secrets and variables -> Actions.")
