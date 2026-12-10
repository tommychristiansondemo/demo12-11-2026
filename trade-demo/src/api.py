"""Public (anonymous) API behind CloudFront. Every safety rule is enforced here, server side."""
import os, re, json, uuid, base64, pathlib
from botocore.exceptions import ClientError
import common as c

ORIGIN_SECRET = os.environ["ORIGIN_SECRET"]
HTML = (pathlib.Path(__file__).parent / "index.html").read_text()
SYM = re.compile(r"^[A-Z]{1,5}$")
SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; img-src data:; base-uri 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store"}


class Err(Exception):
    def __init__(self, status, code, msg):
        self.status, self.code, self.msg = status, code, msg


def resp(status, body, ctype="application/json"):
    h = dict(SEC_HEADERS); h["Content-Type"] = ctype + "; charset=utf-8"
    return {"statusCode": status, "headers": h,
            "body": body if isinstance(body, str) else json.dumps(c.clean(body))}


def suggested_limit(cfg, ask):
    if cfg["mode"] == "demo":
        return round(ask * (1 - float(cfg["demo_discount"])) + 1e-9, 2)
    return round(ask, 2)


# ----------------------------------------------------------------------------- state
def state():
    cfg = c.get_cfg()
    recs = c.clean(c.tbl.get_item(Key={"pk": "RECS", "sk": "current"}, ConsistentRead=True).get("Item", {}))
    dec = {d["sk"]: d for d in c.get_decisions(cfg)}
    ranked = [r for r in recs.get("ranked", []) if r["symbol"] not in dec]
    top = []
    for i, r in enumerate(ranked[:10], 1):
        top.append({"rank": i, "symbol": r["symbol"], "price": r["price"], "ask": r["ask"],
                    "limit": suggested_limit(cfg, r["ask"]), "score": r["score"], "conviction": r.get("conviction"),
                    "thesis": r.get("thesis", ""), "ret5": r["ret5"], "ret20": r["ret20"], "rsi": r["rsi"],
                    "atr_pct": r["atr_pct"], "day_chg": r["day_chg"]})
    orders = [{"order_id": o.get("order_id"), "symbol": o["symbol"], "qty": o["qty"], "limit": o["limit"],
               "status": o["status"], "fill_price": o.get("fill_price"), "created": o["created"],
               "mode": o.get("mode")} for o in c.list_orders(60)]
    rejected = sorted([{"symbol": d["sk"], "ts": d.get("ts")} for d in dec.values() if d.get("state") == "rejected"],
                      key=lambda x: -(x["ts"] or 0))
    return {"ok": True, "mode": cfg["mode"], "orders_enabled": cfg["orders_enabled"],
            "demo_discount": cfg["demo_discount"], "budget": c.budget_state(cfg), "top": top, "orders": orders,
            "rejected": rejected, "updated_at": recs.get("updated_at"), "market_open": recs.get("market_open"),
            "market_view": recs.get("market_view"), "scan_error": recs.get("scan_error"),
            "llm_ok": recs.get("llm_ok"), "universe": [recs.get("universe_ready"), recs.get("universe_total")],
            "server_time": c.now()}


# ----------------------------------------------------------------------------- actions
def _decide(cfg, symbol, new_state, ip, extra=None):
    item = {"pk": c.decision_pk(cfg), "sk": symbol, "state": new_state, "ts": c.now(), "who": c.ip_hash(ip)}
    item.update(extra or {})
    try:
        c.tbl.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        cur = c.tbl.get_item(Key={"pk": item["pk"], "sk": symbol}, ConsistentRead=True).get("Item", {})
        what = {"rejected": "rejected", "accepted": "accepted", "pending": "accepted"}.get(cur.get("state"), "handled")
        verb = "rejected" if what == "rejected" else "accepted"
        raise Err(409, "stale", f"{symbol} was already {verb} by another student, so your "
                                f"{'order was NOT submitted' if new_state != 'rejected' else 'click was ignored'}. "
                                f"Please refresh the page to see the current list.")


def reject(symbol, ip):
    cfg = c.get_cfg()
    _decide(cfg, symbol, "rejected", ip)
    return {"ok": True, "message": f"{symbol} rejected."}


def accept(symbol, ip):
    cfg = c.get_cfg()
    if not cfg["orders_enabled"]:
        raise Err(503, "paused", "Trading is paused by the instructor right now.")
    recs = c.clean(c.tbl.get_item(Key={"pk": "RECS", "sk": "current"}, ConsistentRead=True).get("Item", {}))
    rec = next((r for r in recs.get("ranked", []) if r["symbol"] == symbol), None)
    # a symbol that is no longer ranked AND is already decided gets the better "stale" message below
    _decide(cfg, symbol, "pending", ip) if rec else None
    if not rec:
        cur = c.tbl.get_item(Key={"pk": c.decision_pk(cfg), "sk": symbol}, ConsistentRead=True).get("Item")
        if cur:
            verb = "rejected" if cur.get("state") == "rejected" else "accepted"
            raise Err(409, "stale", f"{symbol} was already {verb} by another student, so your order was NOT "
                                    f"submitted. Please refresh the page to see the current list.")
        raise Err(409, "gone", f"{symbol} is no longer on the recommendation list. Your order was NOT submitted. "
                               f"Please refresh the page.")
    reserved, rate_taken, ledger = 0.0, False, False
    try:
        # ---- fresh quote: "current price"
        st, _, js = c.schwab("marketdata", "GET", "/marketdata/v1/quotes", {"symbols": symbol, "fields": "quote"})
        q = (js or {}).get(symbol, {}).get("quote") if st == 200 and isinstance(js, dict) else None
        if not q:
            raise Err(502, "quote", "Could not get a live quote. Your order was NOT submitted - try again.")
        ask = q.get("askPrice") or q.get("lastPrice")
        if not ask or ask < cfg["min_price"]:
            raise Err(409, "price", "Live price unavailable or too low. Your order was NOT submitted.")
        if ask > float(cfg["max_price"]):
            raise Err(409, "toppricey", f"{symbol} is above the ${float(cfg['max_price']):.0f} per-stock limit right now, "
                                        f"so the order was NOT submitted. Please refresh.")
        if abs(ask / rec["price"] - 1) > float(cfg["max_price_drift"]):
            raise Err(409, "drift", f"{symbol} moved more than {int(cfg['max_price_drift']*100)}% since it was "
                                    f"ranked, so the order was NOT submitted. Please refresh.")
        limit = suggested_limit(cfg, float(ask))
        cost = round(float(ask) * 1, 2)               # reserve at the NATURAL price (conservative in demo mode)
        # ---- rate + budget (atomic)
        if not c.take_rate_slot(cfg):
            raise Err(429, "rate", "Order rate limit reached for this hour. Your order was NOT submitted.")
        rate_taken = True
        if not c.reserve_budget(cfg, cost):
            raise Err(409, "budget", f"Not enough of the ${cfg['budget']} demo budget remains for {symbol} "
                                     f"(${cost:.2f}). Your order was NOT submitted.")
        reserved = cost
        # ---- account + funds sanity
        acct = c.trading_account_hash(cfg)
        st, _, bj = c.schwab("trading", "GET", f"/trader/v1/accounts/{acct}")
        bal = (bj or {}).get("securitiesAccount", {}) if st == 200 and isinstance(bj, dict) else {}
        avail = (bal.get("currentBalances", {}) or {}).get("availableFunds")
        if avail is None or float(avail) < cost:
            raise Err(409, "funds", "The brokerage account does not have enough available cash right now. "
                                    "Your order was NOT submitted.")
        # ---- ledger entry first (so a crash can never orphan an order), then Schwab
        ord_key = f"{c.now():013d}#{uuid.uuid4().hex[:8]}"
        c.tbl.put_item(Item={"pk": "ORD", "sk": ord_key, "symbol": symbol, "qty": 1, "limit": c.D(f"{limit:.2f}"),
                             "natural": c.D(f"{float(ask):.2f}"), "status": "PLACING", "reserved": c.D(cost),
                             "released": False, "mode": cfg["mode"], "created": c.now(), "who": c.ip_hash(ip)})
        ledger = True    # from here on an order MAY exist at Schwab: only sync_orders may release this
        body = {"orderType": "LIMIT", "session": "NORMAL", "duration": "DAY", "price": f"{limit:.2f}",
                "orderStrategyType": "SINGLE",
                "orderLegCollection": [{"instruction": "BUY", "quantity": 1,
                                        "instrument": {"symbol": symbol, "assetType": "EQUITY"}}]}
        st, hd, js = c.schwab("trading", "POST", f"/trader/v1/accounts/{acct}/orders", body=body)
        if st not in (200, 201):
            msg = (js.get("message") if isinstance(js, dict) else str(js))[:160] if js else f"HTTP {st}"
            c.tbl.update_item(Key={"pk": "ORD", "sk": ord_key}, UpdateExpression="SET #s = :s",
                              ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "FAILED"})
            c.release_order({"pk": "ORD", "sk": ord_key, "reserved": cost})
            reserved, ledger = 0.0, False
            raise Err(502, "schwab", f"Schwab did not accept the order ({msg}). Your order was NOT submitted.")
        oid = (hd.get("Location") or "").rsplit("/", 1)[-1]
        c.tbl.update_item(Key={"pk": "ORD", "sk": ord_key}, UpdateExpression="SET #s = :s, order_id = :o, updated = :u",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":s": "OPEN", ":o": oid, ":u": c.now()})
        c.tbl.update_item(Key={"pk": c.decision_pk(cfg), "sk": symbol},
                          UpdateExpression="SET #s = :a, order_id = :o",
                          ExpressionAttributeNames={"#s": "state"},
                          ExpressionAttributeValues={":a": "accepted", ":o": oid})
        note = ""
        if cfg["mode"] == "demo":
            note = f" (demo mode: {round(float(cfg['demo_discount']) * 100)} percent under the ask of ${float(ask):.2f})"
        return {"ok": True, "message": f"Order submitted: BUY 1 {symbol} LIMIT ${limit:.2f}{note}."}
    except Exception:
        if not ledger:      # nothing can have been placed: undo the reservation and free the symbol
            if reserved:
                c.adjust_budget(-reserved)
            try:
                cur = c.tbl.get_item(Key={"pk": c.decision_pk(cfg), "sk": symbol}, ConsistentRead=True).get("Item", {})
                if cur.get("state") == "pending":
                    c.tbl.delete_item(Key={"pk": c.decision_pk(cfg), "sk": symbol})
            except Exception:
                pass
        raise


def cancel(order_id, ip):
    cfg = c.get_cfg()
    if not re.fullmatch(r"\d{1,20}", str(order_id)):
        raise Err(400, "bad", "Bad order id.")
    it = next((o for o in c.list_orders(200) if str(o.get("order_id")) == str(order_id)), None)
    if not it:
        raise Err(404, "nf", "Unknown order. Refresh the page.")
    if it["status"] != "OPEN":
        raise Err(409, "state", f"That order is already {it['status'].lower()}. Refresh the page.")
    acct = c.trading_account_hash(cfg)
    st, _, js = c.schwab("trading", "DELETE", f"/trader/v1/accounts/{acct}/orders/{order_id}")
    if st in (200, 201, 204):
        c.tbl.update_item(Key={"pk": it["pk"], "sk": it["sk"]},
                          UpdateExpression="SET #s = :s, updated = :u, closed_at = :u",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":s": "CANCELED", ":u": c.now()})
        c.release_order(it)
        return {"ok": True, "message": f"Order {order_id} ({it['symbol']}) canceled."}
    try:
        c.sync_orders(cfg)
    except Exception:
        pass
    raise Err(409, "cancel", "Schwab would not cancel that order (it may have just filled). Refresh the page.")


# ----------------------------------------------------------------------------- router
def handler(event, context):
    hdr = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if hdr.get("x-origin-verify") != ORIGIN_SECRET:
        return resp(403, {"ok": False, "error": "forbidden"})
    method = event["requestContext"]["http"]["method"]
    path = event["rawPath"]
    ip = (hdr.get("x-forwarded-for") or "").split(",")[0].strip()
    try:
        if method == "GET" and path == "/":
            return resp(200, HTML, "text/html")
        if method == "GET" and path == "/api/state":
            return resp(200, state())
        if method == "POST" and path in ("/api/accept", "/api/reject", "/api/cancel"):
            raw = event.get("body") or "{}"
            if event.get("isBase64Encoded"):
                raw = base64.b64decode(raw).decode()
            if len(raw) > 2048:
                raise Err(413, "big", "Request too large.")
            try:
                body = json.loads(raw)
            except Exception:
                raise Err(400, "json", "Bad request.")
            if path == "/api/cancel":
                return resp(200, cancel(str(body.get("order_id", "")), ip))
            sym = str(body.get("symbol", "")).upper()
            if not SYM.match(sym):
                raise Err(400, "sym", "Bad symbol.")
            return resp(200, accept(sym, ip) if path == "/api/accept" else reject(sym, ip))
        return resp(404, {"ok": False, "error": "not found"})
    except Err as e:
        return resp(e.status, {"ok": False, "error": e.code, "message": e.msg})
    except c.AuthNeeded:
        return resp(503, {"ok": False, "error": "auth", "message": "The demo is waiting for Schwab "
                                                                  "authorization. No order was submitted."})
    except Exception as e:
        print("API ERROR", path, repr(e))
        return resp(500, {"ok": False, "error": "server", "message": "Something went wrong. "
                                                                   "No order was submitted. Please refresh."})
