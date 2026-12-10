"""Shared helpers for the trade demo: config, Schwab client (token refresh), DynamoDB ledger.

Safety model (enforced HERE, server side, never trusting the browser):
  * orders only ever go to the account whose number ends with cfg.account_suffix
  * total committed spend is an ATOMIC counter capped at cfg.budget
  * orders/hour is an atomic counter capped at cfg.max_orders_per_hour
  * quantity is always 1, side is always BUY, type is always LIMIT
  * cfg.orders_enabled = False is a kill switch checked on every accept
"""
import os, json, time, base64, decimal, hashlib, datetime as dt
import urllib.request, urllib.parse, urllib.error
import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

TABLE = os.environ["TABLE"]
SECRET_PREFIX = os.environ.get("SECRET_PREFIX", "trade-demo")
API = "https://api.schwabapi.com"
ET = dt.timezone(dt.timedelta(hours=-5))  # only used as fallback; zoneinfo preferred
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    pass

_ddb = boto3.resource("dynamodb")
tbl = _ddb.Table(TABLE)
_client = _ddb.meta.client
_sm = boto3.client("secretsmanager")
_ser = TypeSerializer()


def now():
    return int(time.time())


def D(x):
    return decimal.Decimal(str(x))


def clean(o):
    """DynamoDB Decimals -> int/float so json.dumps works."""
    if isinstance(o, decimal.Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(v) for v in o]
    return o


# ----------------------------------------------------------------------------- config
DEFAULT_CFG = {
    "mode": "demo",              # demo = limit 10% under suggested price; live = at suggested price
    "orders_enabled": True,      # kill switch
    "budget": 1000,              # dollars, total across all students
    "demo_discount": 0.10,
    "max_orders_per_hour": 30,
    "epoch": 1,                  # bump to forget all accept/reject decisions (new class)
    "account_suffix": "941",     # the Roth. Orders to any other account are refused.
    "min_price": 5.0,
    "max_price": 300.0,          # per-stock ceiling: nothing priced above this is shown or orderable
    "max_price_drift": 0.05,     # refuse if live ask differs >5% from the scanned price
}


def get_cfg():
    r = tbl.get_item(Key={"pk": "CONFIG", "sk": "main"}, ConsistentRead=True).get("Item", {})
    cfg = dict(DEFAULT_CFG)
    cfg.update({k: v for k, v in clean(r).items() if k not in ("pk", "sk")})
    return cfg


# ----------------------------------------------------------------------------- Schwab auth
class AuthNeeded(Exception):
    pass


_tok_cache = {}


def _secret_id(app):
    return f"{SECRET_PREFIX}/schwab-{app}"


def load_app(app):
    return json.loads(_sm.get_secret_value(SecretId=_secret_id(app))["SecretString"])


def _basic(d):
    return base64.b64encode(f"{d['app_key']}:{d['app_secret']}".encode()).decode()


def _refresh(app, d):
    """Mint a new ACCESS token. Refresh does not rotate the refresh token (measured by owner).
    Re-read the secret before writing so we never clobber a fresher browser re-auth."""
    body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": d["refresh_token"]}).encode()
    req = urllib.request.Request(API + "/v1/oauth/token", data=body, method="POST", headers={
        "Authorization": "Basic " + _basic(d), "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            new = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise AuthNeeded(f"{app}: refresh failed HTTP {e.code} (re-authorization needed)")
    fresh = load_app(app)
    if fresh.get("refresh_token") != d["refresh_token"]:
        return fresh  # someone re-authorized in the meantime; use theirs
    fresh["access_token"] = new["access_token"]
    fresh["access_expires_at"] = now() + int(new.get("expires_in", 1800)) - 30
    if new.get("refresh_token"):
        fresh["refresh_token"] = new["refresh_token"]
    _sm.put_secret_value(SecretId=_secret_id(app), SecretString=json.dumps(fresh))
    return fresh


def access_token(app, force=False):
    d = _tok_cache.get(app)
    if not d or force or now() >= d.get("access_expires_at", 0) - 120:
        d = load_app(app)
        if "refresh_token" not in d:
            raise AuthNeeded(f"{app}: not authorized yet")
        if force or now() >= d.get("access_expires_at", 0) - 120:
            d = _refresh(app, d)
        _tok_cache[app] = d
    return d["access_token"]


def token_status():
    out = {}
    for app in ("marketdata", "trading"):
        try:
            d = load_app(app)
            out[app] = {"authorized": "refresh_token" in d,
                        "refresh_expires_at": d.get("refresh_expires_at")}
        except Exception as e:
            out[app] = {"authorized": False, "error": type(e).__name__}
    return out


def schwab(app, method, path, params=None, body=None):
    """Returns (status, headers, parsed_json_or_text). Retries once on 401 with a forced refresh."""
    for attempt in (0, 1):
        tok = access_token(app, force=bool(attempt))
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        hdrs_out = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
        if data is not None:    # Schwab 400s a GET/DELETE that carries a Content-Type
            hdrs_out["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs_out)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                status, hdrs, raw = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, raw = e.code, e.headers, e.read()
        if status == 401 and attempt == 0:
            continue
        try:
            parsed = json.loads(raw) if raw else None
        except Exception:
            parsed = raw.decode("utf-8", "replace")[:500]
        return status, hdrs, parsed
    return status, hdrs, parsed


def trading_account_hash(cfg):
    """Hash of the ONE account we may trade (number ends with cfg.account_suffix)."""
    cached = tbl.get_item(Key={"pk": "CONFIG", "sk": "account"}, ConsistentRead=True).get("Item")
    if cached and cached.get("suffix") == cfg["account_suffix"]:
        return cached["hash"]
    st, _, js = schwab("trading", "GET", "/trader/v1/accounts/accountNumbers")
    if st != 200 or not isinstance(js, list):
        raise RuntimeError(f"accountNumbers HTTP {st}")
    match = [a for a in js if str(a.get("accountNumber", "")).endswith(cfg["account_suffix"])]
    if len(match) != 1:
        raise RuntimeError("the authorized Schwab token does not include the expected account")
    tbl.put_item(Item={"pk": "CONFIG", "sk": "account", "suffix": cfg["account_suffix"],
                       "hash": match[0]["hashValue"], "visible_accounts": len(js)})
    return match[0]["hashValue"]


# ----------------------------------------------------------------------------- budget / rate
def budget_state(cfg):
    it = tbl.get_item(Key={"pk": "BUDGET", "sk": "main"}, ConsistentRead=True).get("Item", {})
    committed = float(it.get("committed", 0))
    return {"total": float(cfg["budget"]), "committed": round(committed, 2),
            "remaining": round(float(cfg["budget"]) - committed, 2)}


def reserve_budget(cfg, cost):
    """Atomically add `cost` to committed spend iff it stays within budget."""
    limit = D(cfg["budget"]) - D(cost)
    try:
        tbl.update_item(Key={"pk": "BUDGET", "sk": "main"},
                        UpdateExpression="SET committed = if_not_exists(committed, :z) + :c",
                        ConditionExpression="attribute_not_exists(committed) OR committed <= :lim",
                        ExpressionAttributeValues={":z": D(0), ":c": D(cost), ":lim": limit})
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def adjust_budget(delta):
    tbl.update_item(Key={"pk": "BUDGET", "sk": "main"},
                    UpdateExpression="SET committed = if_not_exists(committed, :z) + :d",
                    ExpressionAttributeValues={":z": D(0), ":d": D(delta)})


def take_rate_slot(cfg):
    hour = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H")
    try:
        tbl.update_item(Key={"pk": "RATE", "sk": hour},
                        UpdateExpression="SET n = if_not_exists(n, :z) + :one, #t = :ttl",
                        ConditionExpression="attribute_not_exists(n) OR n < :mx",
                        ExpressionAttributeNames={"#t": "ttl"},
                        ExpressionAttributeValues={":z": 0, ":one": 1, ":mx": int(cfg["max_orders_per_hour"]),
                                                   ":ttl": now() + 7200})
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


# ----------------------------------------------------------------------------- decisions
def decision_pk(cfg):
    return f"DEC#{cfg['epoch']}"


def get_decisions(cfg):
    out, kwargs = [], dict(KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": decision_pk(cfg)},
                           ConsistentRead=True)
    while True:
        r = tbl.query(**kwargs)
        out += clean(r["Items"])
        if "LastEvaluatedKey" not in r:
            return out
        kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]


# ----------------------------------------------------------------------------- orders
OPEN, FILLED, CLOSED_STATES = "OPEN", "FILLED", ("CANCELED", "REJECTED", "EXPIRED", "FAILED")


def map_status(s):
    s = (s or "").upper()
    if s == "FILLED":
        return FILLED
    if s in ("CANCELED", "REPLACED"):
        return "CANCELED"
    if s in ("EXPIRED", "REJECTED"):
        return s
    return OPEN  # ACCEPTED/QUEUED/WORKING/NEW/PENDING_*/AWAITING_* all mean "still live"


def list_orders(limit=80):
    r = tbl.query(KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": "ORD"},
                  ScanIndexForward=False, Limit=limit, ConsistentRead=True)
    return clean(r["Items"])


def release_order(item):
    """Give an order's reservation back to the budget, exactly once."""
    try:
        tbl.update_item(Key={"pk": item["pk"], "sk": item["sk"]},
                        UpdateExpression="SET released = :t",
                        ConditionExpression="released = :f",
                        ExpressionAttributeValues={":t": True, ":f": False})
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return
        raise
    adjust_budget(-float(item["reserved"]))


def sync_orders(cfg):
    """Reconcile our ledger with Schwab. Idempotent; safe to call from scanner and api."""
    items = [o for o in list_orders(200) if o["status"] in (OPEN, "PLACING")]
    if not items:
        return
    acct = trading_account_hash(cfg)
    frm = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).strftime("%Y-%m-%dT00:00:00.000Z")
    to = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000Z")
    st, _, js = schwab("trading", "GET", f"/trader/v1/accounts/{acct}/orders",
                       {"fromEnteredTime": frm, "toEnteredTime": to})
    if st != 200 or not isinstance(js, list):
        return
    by_id = {str(o.get("orderId")): o for o in js}
    for it in items:
        if it["status"] == "PLACING":
            if now() - int(it["created"]) < 180:
                continue
            m = [o for o in js if o["orderLegCollection"][0]["instrument"]["symbol"] == it["symbol"]
                 and abs(float(o.get("price", 0)) - float(it["limit"])) < 0.005
                 and o.get("orderLegCollection", [{}])[0].get("instruction") == "BUY"
                 and o.get("enteredTime", "") >= dt.datetime.fromtimestamp(int(it["created"]) - 60, dt.timezone.utc)
                 .strftime("%Y-%m-%dT%H:%M:%S")]
            if m:
                by_id[str(m[0]["orderId"])] = m[0]
                tbl.update_item(Key={"pk": it["pk"], "sk": it["sk"]},
                                UpdateExpression="SET order_id = :o", ExpressionAttributeValues={":o": str(m[0]["orderId"])})
                it["order_id"] = str(m[0]["orderId"])
            else:
                tbl.update_item(Key={"pk": it["pk"], "sk": it["sk"]},
                                UpdateExpression="SET #s = :s, updated = :u",
                                ExpressionAttributeNames={"#s": "status"},
                                ExpressionAttributeValues={":s": "FAILED", ":u": now()})
                release_order(it)
                continue
        o = by_id.get(str(it.get("order_id")))
        if not o:
            continue
        new = map_status(o.get("status"))
        if new == it["status"]:
            continue
        sets = {"#s": new, "u": now(), "ss": o.get("status")}
        expr = "SET #s = :s, updated = :u, schwab_status = :ss"
        vals = {":s": new, ":u": now(), ":ss": o.get("status")}
        if new == FILLED:
            px = None
            for act in o.get("orderActivityCollection", []) or []:
                for leg in act.get("executionLegs", []) or []:
                    px = leg.get("price", px)
            px = float(px if px is not None else it["limit"])
            expr += ", fill_price = :fp, closed_at = :u"
            vals[":fp"] = D(px)
        elif new in CLOSED_STATES:
            expr += ", closed_at = :u"
        tbl.update_item(Key={"pk": it["pk"], "sk": it["sk"]}, UpdateExpression=expr,
                        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues=vals)
        if new == FILLED:
            # replace the conservative reservation with the true cost
            true_cost = round(px * int(it["qty"]), 2)
            adjust_budget(true_cost - float(it["reserved"]))
            tbl.update_item(Key={"pk": it["pk"], "sk": it["sk"]},
                            UpdateExpression="SET reserved = :r", ExpressionAttributeValues={":r": D(true_cost)})
        elif new in CLOSED_STATES:
            release_order(it)


def ip_hash(ip):
    return hashlib.sha256(("trade-demo|" + (ip or "")).encode()).hexdigest()[:10]
