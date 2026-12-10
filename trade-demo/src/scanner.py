"""Runs every minute. Pulls live Schwab quotes, scores a stock universe with transparent
quantitative features, asks a Bedrock model to rank the best swing candidates for a
"buy now, sell at a profit by Friday" trade, stores the ranked list, and reconciles orders."""
import os, json, math, time, statistics, datetime as dt
import boto3
from botocore.exceptions import ClientError
import common as c

MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-west-2"))

UNIVERSE = """AAPL MSFT NVDA AMZN GOOGL META AVGO TSLA JPM V UNH XOM MA HD PG JNJ ABBV WMT NFLX BAC CRM ORCL CVX KO MRK
AMD PEP TMO ADBE CSCO ACN MCD ABT WFC DIS TXN INTU QCOM VZ CAT IBM GE AMGN NOW PM ISRG SPGI CMCSA AXP UBER PFE T LOW
NEE HON RTX GS MS BLK UNP SYK TJX PGR DE ETN LMT COP VRTX C MDT ADP BA MU PLTR PANW ANET SBUX GILD AMAT INTC BMY CB SO
MO F GM SOFI HOOD SNAP RIVN CCL AAL DAL UAL WBD PYPL LYFT DKNG COIN RBLX SHOP SQ ABNB DASH NKE TGT CVS MRNA PINS ROKU
ZM DOCU OKTA NET CRWD DDOG SNOW MDB TWLO PATH U AFRM UPST CHWY ETSY PLTR HPQ DELL WDC STX KHC KMI OXY SLB HAL DVN FCX
NEM X CLF AA VALE BABA JD NIO XPEV LI""".split()
UNIVERSE = list(dict.fromkeys(UNIVERSE))
HIST_PER_RUN = 40


# ----------------------------------------------------------------------------- indicators
def sma(a, n):
    return sum(a[-n:]) / n


def rsi(cl, n=14):
    gains, losses = [], []
    for i in range(1, len(cl)):
        d = cl[i] - cl[i - 1]
        gains.append(max(d, 0)); losses.append(max(-d, 0))
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr_pct(h, l, cl, n=14):
    trs = [max(h[i] - l[i], abs(h[i] - cl[i - 1]), abs(l[i] - cl[i - 1])) for i in range(1, len(cl))]
    return statistics.mean(trs[-n:]) / cl[-1]


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def quant_score(f, spy_ret20):
    trend = 1.0 if f["price"] > f["sma50"] else 0.0
    s_rsi = clamp(1 - abs(f["rsi"] - 47) / 25)                  # pulled back but not broken
    room = clamp(f["atr_pct"] / 0.025)                          # enough daily range to make a move by Friday
    dist = clamp(1 - abs(f["dist20"] + 0.01) / 0.06)            # at / just under the 20-day mean
    rel = clamp((f["ret20"] - spy_ret20) / 0.10 + 0.5)          # relative strength vs SPY
    return round(100 * (0.30 * trend + 0.25 * s_rsi + 0.15 * room + 0.15 * dist + 0.15 * rel), 1)


# ----------------------------------------------------------------------------- data
def today_et():
    return dt.datetime.now(c.ET).date()


def load_hist(sym):
    it = c.tbl.get_item(Key={"pk": "HIST", "sk": sym}).get("Item")
    return json.loads(it["blob"]) if it else None


def fetch_hist(sym):
    st, _, js = c.schwab("marketdata", "GET", "/marketdata/v1/pricehistory", {
        "symbol": sym, "periodType": "month", "period": 6, "frequencyType": "daily", "frequency": 1,
        "needExtendedHoursData": "false"})
    if st != 200 or not isinstance(js, dict) or not js.get("candles"):
        return None
    cs, td = [], today_et()
    for k in js["candles"]:
        d = dt.datetime.fromtimestamp(k["datetime"] / 1000, c.ET).date()
        if d < td:                      # today's partial candle is replaced by the live quote
            cs.append(k)
    if len(cs) < 60:
        return None
    blob = {"asof": str(td), "c": [k["close"] for k in cs], "h": [k["high"] for k in cs],
            "l": [k["low"] for k in cs], "v": [k["volume"] for k in cs]}
    c.tbl.put_item(Item={"pk": "HIST", "sk": sym, "asof": str(td), "blob": json.dumps(blob)})
    return blob


def quotes(symbols):
    out = {}
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i + 100]
        st, _, js = c.schwab("marketdata", "GET", "/marketdata/v1/quotes",
                             {"symbols": ",".join(chunk), "fields": "quote"})
        if st != 200 or not isinstance(js, dict):
            raise RuntimeError(f"quotes HTTP {st}")
        for sym, v in js.items():
            if isinstance(v, dict) and "quote" in v:
                out[sym] = v["quote"]
    return out


def market_open():
    try:
        st, _, js = c.schwab("marketdata", "GET", "/marketdata/v1/markets", {"markets": "equity"})
        if st == 200:
            stack = [js]
            while stack:
                x = stack.pop()
                if isinstance(x, dict):
                    if "isOpen" in x:
                        return bool(x["isOpen"])
                    stack += list(x.values())
    except Exception:
        pass
    return None


# ----------------------------------------------------------------------------- LLM ranking
def llm_rank(cands, ctx):
    rows = [{"symbol": x["symbol"], "price": x["price"], "ret5_pct": x["ret5"], "ret20_pct": x["ret20"],
             "rsi14": x["rsi"], "atr_pct": x["atr_pct"], "dist_sma20_pct": x["dist20"],
             "day_chg_pct": x["day_chg"], "quant_score": x["qscore"]} for x in cands]
    prompt = (
        "You are the ranking engine for a classroom stock-trading demo. Market context: "
        + json.dumps(ctx) + "\n\nCandidates (JSON, all numeric, percentages already x100):\n" + json.dumps(rows) +
        "\n\nTask: choose and rank up to 15 candidates that offer the best chance of a PROFITABLE SALE within "
        "the next few trading days (by this Friday's close) if bought now with a limit order. Weigh the "
        "quant_score, pullback quality, volatility available to produce a gain, and current market conditions. "
        "Respond with ONLY a JSON object: {\"market_view\": \"<=200 chars\", \"picks\": [{\"symbol\": \"...\", "
        "\"conviction\": 0-100, \"thesis\": \"<=140 chars\"}]} ordered best first. Use only symbols from the list.")
    r = bedrock.converse(modelId=MODEL_ID, messages=[{"role": "user", "content": [{"text": prompt}]}],
                         inferenceConfig={"maxTokens": 2000, "temperature": 0.2})
    txt = r["output"]["message"]["content"][0]["text"]
    js = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
    valid = {x["symbol"] for x in cands}
    picks = []
    for p in js.get("picks", []):
        if p.get("symbol") in valid and isinstance(p.get("conviction"), (int, float)):
            picks.append({"symbol": p["symbol"], "conviction": clamp(float(p["conviction"]), 0, 100),
                          "thesis": str(p.get("thesis", ""))[:160]})
    return str(js.get("market_view", ""))[:240], picks


# ----------------------------------------------------------------------------- main
def lock():
    try:
        c.tbl.put_item(Item={"pk": "LOCK", "sk": "scan", "ttl": c.now() + 55},
                       ConditionExpression="attribute_not_exists(pk) OR #t < :n",
                       ExpressionAttributeNames={"#t": "ttl"}, ExpressionAttributeValues={":n": c.now()})
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def save_state(**kw):
    prev = c.tbl.get_item(Key={"pk": "RECS", "sk": "current"}, ConsistentRead=True).get("Item", {})
    item = dict(prev)
    item.update({"pk": "RECS", "sk": "current", "updated_at": c.now()})
    for k, v in kw.items():
        item[k] = json.loads(json.dumps(v), parse_float=c.D)
    c.tbl.put_item(Item=item)


def run():
    cfg = c.get_cfg()
    if not c.token_status()["marketdata"]["authorized"]:
        save_state(scan_error="Waiting for Schwab authorization", authorized=False)
        return
    try:
        c.access_token("marketdata")
    except c.AuthNeeded as e:
        save_state(scan_error="Schwab authorization expired - re-authorization needed", authorized=False)
        print("AUTH", e)
        return
    decided = {d["sk"] for d in c.get_decisions(cfg)}
    is_open = market_open()

    # historical bars: fill in progressively, HIST_PER_RUN per minute
    hist, todo = {}, []
    for s in UNIVERSE:
        h = load_hist(s)
        if h and h["asof"] == str(today_et()):
            hist[s] = h
        else:
            todo.append(s)
    for s in todo[:HIST_PER_RUN]:
        try:
            h = fetch_hist(s)
        except c.AuthNeeded:
            raise
        except Exception as e:
            print("hist fail", s, e); h = None
        if h:
            hist[s] = h
        else:
            hist[s] = hist.get(s)  # leave missing
    hist = {k: v for k, v in hist.items() if v}

    ctx_syms = ["SPY", "QQQ", "$VIX"]
    q = quotes(list(hist.keys()) + ctx_syms)
    spy = q.get("SPY", {})
    ctx = {"SPY_day_pct": round(spy.get("netPercentChange", 0), 2),
           "QQQ_day_pct": round(q.get("QQQ", {}).get("netPercentChange", 0), 2),
           "VIX": q.get("$VIX", {}).get("lastPrice"), "market_open": is_open}
    spy_h = load_hist("SPY") or fetch_hist("SPY")
    spy_ret20 = (spy.get("lastPrice", 0) / spy_h["c"][-20] - 1) if spy_h and spy.get("lastPrice") else 0.0

    feats = []
    for s, h in hist.items():
        qq = q.get(s)
        if not qq:
            continue
        px = qq.get("lastPrice") or qq.get("mark")
        bid, ask = qq.get("bidPrice") or 0, qq.get("askPrice") or 0
        if not px or px < cfg["min_price"] or px > min(cfg["budget"], cfg["max_price"]):
            continue
        if s in decided:
            continue
        if bid and ask and (ask - bid) / ((ask + bid) / 2) > 0.0015:   # spread > 15 bp: skip
            continue
        cl = h["c"] + [px]
        avg_dollar_vol = statistics.mean(h["v"][-20:]) * px
        if avg_dollar_vol < 20e6:
            continue
        f = {"symbol": s, "price": round(px, 2), "ask": round(ask or px, 2),
             "sma50": sma(cl, 50), "rsi": rsi(cl), "atr_pct": atr_pct(h["h"] + [px], h["l"] + [px], cl),
             "dist20": px / sma(cl, 20) - 1, "ret5": cl[-1] / cl[-6] - 1, "ret20": cl[-1] / cl[-21] - 1,
             "day_chg": (qq.get("netPercentChange") or 0)}
        f["qscore"] = quant_score(f, spy_ret20)
        feats.append(f)
    feats.sort(key=lambda x: -x["qscore"])
    top = feats[:30]
    for f in top:   # percentages for display
        f["ret5"] = round(f["ret5"] * 100, 2); f["ret20"] = round(f["ret20"] * 100, 2)
        f["atr_pct"] = round(f["atr_pct"] * 100, 2); f["dist20"] = round(f["dist20"] * 100, 2)
        f["rsi"] = round(f["rsi"], 1); f["day_chg"] = round(f["day_chg"], 2); f["sma50"] = round(f["sma50"], 2)

    market_view, picks, llm_ok = "", [], True
    try:
        market_view, picks = llm_rank(top, ctx)
    except Exception as e:
        llm_ok = False
        print("LLM fail", repr(e))
        market_view = "AI ranking unavailable this minute - showing quantitative ranking only."
    pk = {p["symbol"]: p for p in picks}
    ranked = []
    for f in top:
        p = pk.get(f["symbol"])
        final = 0.5 * f["qscore"] + 0.5 * p["conviction"] if p else 0.5 * f["qscore"]
        ranked.append({**f, "conviction": p["conviction"] if p else None,
                       "thesis": p["thesis"] if p else "Quantitative screen only.", "score": round(final, 1)})
    ranked.sort(key=lambda x: -x["score"])
    save_state(ranked=ranked, market_view=market_view, market_open=is_open, scan_error=None, authorized=True,
               llm_ok=llm_ok, universe_ready=len(hist), universe_total=len(UNIVERSE), context=ctx)

    # reconcile orders with Schwab
    try:
        c.sync_orders(cfg)
    except Exception as e:
        print("sync fail", repr(e))


def handler(event, context):
    if not lock():
        return {"skipped": "locked"}
    try:
        run()
    except c.AuthNeeded as e:
        save_state(scan_error="Schwab authorization expired - re-authorization needed", authorized=False)
        print("AUTH", e)
    except Exception as e:
        print("SCAN ERROR", repr(e))
        save_state(scan_error="Market data temporarily unavailable")
        raise
    finally:
        try:
            c.tbl.delete_item(Key={"pk": "LOCK", "sk": "scan"})
        except Exception:
            pass
    return {"ok": True}
