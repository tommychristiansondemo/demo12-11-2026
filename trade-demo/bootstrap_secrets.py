"""Create the two Secrets Manager secrets (us-west-2) holding Schwab app creds. Tokens come later."""
import json, boto3, pathlib
env = {}
for ln in pathlib.Path("/home/tommy/Option/.secrets/schwab.env").read_text().splitlines():
    ln = ln.strip()
    if ln and not ln.startswith("#") and "=" in ln:
        k, v = ln.split("=", 1); env[k.strip()] = v.strip()
sm = boto3.client("secretsmanager", region_name="us-west-2")
for app, pfx in (("marketdata", "MARKETDATA"), ("trading", "TRADING")):
    d = {"app_key": env[f"{pfx}_APP_KEY"], "app_secret": env[f"{pfx}_APP_SECRET"],
         "callback_url": env.get(f"{pfx}_CALLBACK_URL") or env["SCHWAB_CALLBACK_URL"]}
    name = f"trade-demo/schwab-{app}"
    try:
        sm.create_secret(Name=name, SecretString=json.dumps(d), Description="Schwab app creds + tokens for trade.awsteach.com demo")
        print("created", name)
    except sm.exceptions.ResourceExistsException:
        print("exists ", name)
