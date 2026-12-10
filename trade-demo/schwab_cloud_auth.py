"""Authorize the trade-demo's Schwab tokens (stored in Secrets Manager, us-west-2).
  python3 -I schwab_cloud_auth.py url <marketdata|trading>
  python3 -I schwab_cloud_auth.py exchange <marketdata|trading> "<pasted callback URL>"
  python3 -I schwab_cloud_auth.py status
"""
import sys, json, time, base64, urllib.parse, urllib.request, urllib.error, boto3
sm = boto3.client("secretsmanager", region_name="us-west-2")
def load(app): return json.loads(sm.get_secret_value(SecretId=f"trade-demo/schwab-{app}")["SecretString"])
def save(app, d): sm.put_secret_value(SecretId=f"trade-demo/schwab-{app}", SecretString=json.dumps(d))
def code_from(s):
    s = s.strip()
    if "code=" in s:
        c = urllib.parse.parse_qs(urllib.parse.urlparse(s).query or s.lstrip("?")).get("code", [None])[0]
        if c: return c
    return urllib.parse.unquote(s)
a = sys.argv
if a[1] == "url":
    d = load(a[2])
    print("https://api.schwabapi.com/v1/oauth/authorize?" + urllib.parse.urlencode(
        {"client_id": d["app_key"], "redirect_uri": d["callback_url"], "response_type": "code", "state": a[2]}))
elif a[1] == "exchange":
    if a[2] == "auto":   # app is named by the echoed OAuth state
        st = urllib.parse.parse_qs(urllib.parse.urlparse(a[3].strip()).query).get("state", [""])[0]
        if st not in ("marketdata", "trading"): sys.exit("callback has no recognizable state; refusing to guess")
        a[2] = st
    d = load(a[2])
    body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code_from(a[3]),
                                   "redirect_uri": d["callback_url"]}).encode()
    req = urllib.request.Request("https://api.schwabapi.com/v1/oauth/token", data=body, method="POST", headers={
        "Authorization": "Basic " + base64.b64encode(f"{d['app_key']}:{d['app_secret']}".encode()).decode(),
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        t = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        sys.exit(f"exchange FAILED {e.code}: {e.read()[:200]!r}")
    now = int(time.time())
    d.update(refresh_token=t["refresh_token"], access_token=t["access_token"],
             access_expires_at=now + int(t.get("expires_in", 1800)) - 30, refresh_expires_at=now + 7 * 86400)
    save(a[2], d)
    print("tokens stored in Secrets Manager; refresh valid until", time.strftime("%a %Y-%m-%d %H:%M", time.localtime(d["refresh_expires_at"])))
elif a[1] == "status":
    for app in ("marketdata", "trading"):
        d = load(app); r = d.get("refresh_expires_at")
        print(app, "AUTHORIZED, refresh until " + time.strftime("%a %m-%d %H:%M", time.localtime(r)) if "refresh_token" in d else "not authorized")
