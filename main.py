#!/usr/bin/env python3
"""Cinderwick Desk — concentrated momentum pyramid for predicted-crypto-week-02.

Sandbox mode (no CT_API_KEY, or no --live): copy PREDICTED.json to
/output/PREDICTED.json and exit. Live mode (--live with CT_API_KEY + COMMIT8):
trade BTC/ETH/SOL perpetuals on predicted.gg paper markets.

Mechanic: hold the 2-3 strongest-trend majors at 24%-of-equity clips (the venue
refuses a single order over 25% of equity) toward ~96% gross, pyramid winners,
bank in stages (+1.2% trim, +2.5% flatten), cut losers at -0.9%, day rails
+2.0% bank-most / -1.5% flatten-lock, then re-arm fresh every UTC split.
Defending a small gain flat for the whole week is banned by design: it decays
under MPPM(gamma=10) split scoring. Every race order is tagged mf1.<commit8>.<n>.
Stdlib only. No secrets in this file; the key arrives via environment.
"""
import gzip
import http.client
import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
KRAKEN = "https://api.kraken.com/0/public"
SYMBOLS = {  # perp symbol -> Kraken spot pair (signal + reference price)
    "BTC-PERP.HYPERLIQUID": "XBTUSD",
    "ETH-PERP.HYPERLIQUID": "ETHUSD",
    "SOL-PERP.HYPERLIQUID": "SOLUSD",
}
CLIP = 0.24            # fraction of equity per order (venue cap is 25%)
MAX_CLIPS_SYMBOL = 2   # <=48% in one name
MAX_CLIPS_TOTAL = 4    # <=96% gross, correlated-theme cap
TICK_S = 120
ORDER_CAP_DAY = 40
STOP_PCT = -0.009      # position cut
TRIM_PCT = 0.012       # staged bank 1: trim one clip
FLATTEN_PCT = 0.025    # staged bank 2: flatten the name
PYRAMID_PCT = 0.008    # add a clip to a winner up this much
DAY_BANK = 0.020       # equity day gain: bank most, lock the split
DAY_CUT = -0.015       # equity day loss: flatten, lock the split
CROSS = 0.0015         # marketable-limit cross buffer vs reference
STOP_COOLDOWN_S = 1800


def log(msg):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), msg, flush=True)


def http_json(url, api_key=None, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept-Encoding": "gzip", "User-Agent": "cinderwick/1.0"}
    if data:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode()) if raw else {}
        except (ConnectionError, TimeoutError, http.client.HTTPException,
                urllib.error.URLError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def sig5(x):
    """Format to 5 significant figures (venue qty/price increment rule)."""
    if x == 0:
        return "0"
    digits = 4 - int(math.floor(math.log10(abs(x))))
    return f"{round(x, max(digits, 0)):.{max(digits, 0)}f}" if digits > 0 else str(int(round(x)))


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend(pair):
    """Hourly Kraken OHLC -> (last price, trend score). Score>0 up, <0 down."""
    d = http_json(f"{KRAKEN}/OHLC?pair={pair}&interval=60")
    result = d.get("result", {})
    key = next((k for k in result if k != "last"), None)
    rows = result[key]
    closes = [float(r[4]) for r in rows][-96:]
    last = closes[-1]
    fast, slow = ema(closes[-48:], 12), ema(closes, 48)
    mom24 = closes[-1] / closes[-25] - 1.0 if len(closes) >= 25 else 0.0
    score = (fast / slow - 1.0) * 2.0 + mom24
    return last, score


class Bot:
    def __init__(self):
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["COMMIT8"]
        self.state_path = os.environ.get("STATE_PATH", "bot_state.json")
        self.state = self.load_state()

    def load_state(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except Exception:
            return {"seq": 0, "day": "", "day_start_equity": 0.0,
                    "locked_day": "", "orders_day": "", "orders_today": 0,
                    "last_stop": {}, "banked": {}}

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)
        with open(self.state_path + ".heartbeat", "w") as f:
            f.write(str(time.time()))

    def next_tag(self):
        self.state["seq"] += 1
        self.save_state()
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def account(self):
        return http_json(f"{API}/v1/account", self.key)

    def positions(self):
        d = http_json(f"{API}/v1/positions", self.key)
        rows = d.get("items", []) if isinstance(d, dict) else d
        return {p["symbol"]: p for p in rows
                if isinstance(p, dict) and float(p.get("qty", 0)) != 0}

    def reconcile_resting(self):
        """Cancel stale tagged resting orders; never touch the mf1: bind order."""
        try:
            d = http_json(f"{API}/v1/orders?status=open&limit=50", self.key)
        except Exception as e:
            log(f"reconcile skip {e}")
            return
        rows = d.get("items", []) if isinstance(d, dict) else d
        now = time.time()
        for o in rows if isinstance(rows, list) else []:
            cid = str(o.get("client_order_id", ""))
            if not cid.startswith("mf1."):
                continue
            age = now - _parse_ts(o.get("accepted_at"))
            if age > 600:
                try:
                    http_json(f"{API}/v1/orders/{o['id']}", self.key, method="DELETE")
                    log(f"cancelled stale {cid} age={int(age)}s")
                except Exception as e:
                    log(f"cancel fail {cid} {e}")

    def order(self, symbol, side, notional, ref_price, effect):
        """One tagged marketable-limit clip; shrink-retry on venue size cap."""
        if self.state["orders_today"] >= ORDER_CAP_DAY:
            log("order cap reached")
            return False
        size = notional
        for attempt in range(4):
            limit = ref_price * (1 + CROSS) if side == "buy" else ref_price * (1 - CROSS)
            payload = {
                "client_order_id": self.next_tag(),
                "symbol": symbol, "asset_class": "crypto", "side": side,
                "type": "limit", "time_in_force": "day",
                "qty": sig5(size / ref_price), "limit_price": sig5(limit),
                "position_effect": effect,
            }
            try:
                http_json(f"{API}/v1/orders", self.key, payload)
                self.state["orders_today"] += 1
                self.save_state()
                log(f"order {payload['client_order_id']} {side} {symbol} "
                    f"${size:,.0f} @{payload['limit_price']} {effect}")
                return True
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:300]
                log(f"order rejected {e.code} {symbol} ${size:,.0f} {body}")
                if e.code == 422 and attempt < 3:
                    size *= 0.6
                    continue
                return False
            except Exception as e:
                log(f"order error {symbol} {e}")
                return False
        return False

    def close_clips(self, symbol, pos, ref_price, equity, max_clips=None):
        """Close in <=24%-equity clips, looping until flat or max_clips sent.
        Never assume one close filled the whole position (venue clip cap)."""
        qty = float(pos["qty"])
        side = "sell" if qty > 0 else "buy"
        remaining = abs(qty) * ref_price
        sent = 0
        while remaining > equity * 0.01:
            if max_clips is not None and sent >= max_clips:
                break
            clip = min(remaining, equity * CLIP)
            if not self.order(symbol, side, clip, ref_price, "close"):
                break
            sent += 1
            remaining -= clip
            time.sleep(2)
        return sent


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def tick(bot):
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    acct = bot.account()
    equity = float(acct["equity"])
    st = bot.state
    if st["orders_day"] != day:
        st["orders_day"], st["orders_today"] = day, 0
    if st["day"] != day:
        st["day"], st["day_start_equity"] = day, equity
        st["banked"] = {}
        log(f"new UTC split {day} start_equity=${equity:,.2f}")
    bot.save_state()
    bot.reconcile_resting()

    prices, scores = {}, {}
    for sym, pair in SYMBOLS.items():
        try:
            prices[sym], scores[sym] = trend(pair)
        except Exception as e:
            log(f"price fail {sym} {e}")
    if len(prices) < 2:
        log("too few prices, hold")
        return
    pos = bot.positions()
    day_ret = equity / st["day_start_equity"] - 1.0 if st["day_start_equity"] else 0.0
    gross = sum(abs(float(p["qty"])) * prices.get(s, float(p.get("mark_price") or 0))
                for s, p in pos.items())
    log(f"equity=${equity:,.2f} day={day_ret:+.2%} gross=${gross:,.0f} "
        f"pos={ {s: round(float(p['qty']), 5) for s, p in pos.items()} } "
        f"scores={ {s.split('-')[0]: round(v, 4) for s, v in scores.items()} }")

    locked = st["locked_day"] == day
    # Day rails first: bank a strong split, cut a bad one, re-arm tomorrow.
    if not locked and pos and (day_ret >= DAY_BANK or day_ret <= DAY_CUT):
        log(f"day rail hit {day_ret:+.2%}: flatten + lock {day}")
        for sym, p in list(pos.items()):
            bot.close_clips(sym, p, prices[sym], equity)
        st["locked_day"] = day
        bot.save_state()
        return
    if locked:
        return

    # Position management: stops, staged banks, pyramids.
    for sym, p in list(pos.items()):
        qty, avg = float(p["qty"]), float(p["avg_cost"])
        if not avg or sym not in prices:
            continue
        move = (prices[sym] / avg - 1.0) * (1 if qty > 0 else -1)
        clips_held = max(1, round(abs(qty) * prices[sym] / (equity * CLIP)))
        aligned = (scores[sym] > 0) == (qty > 0)
        if move <= STOP_PCT or (move < 0 and not aligned and abs(scores[sym]) > 0.01):
            log(f"cut {sym} move={move:+.2%} aligned={aligned}")
            bot.close_clips(sym, p, prices[sym], equity)
            st["last_stop"][sym] = time.time()
            bot.save_state()
        elif move >= FLATTEN_PCT:
            log(f"bank flatten {sym} move={move:+.2%}")
            bot.close_clips(sym, p, prices[sym], equity)
            st["banked"][sym] = day
            bot.save_state()
        elif move >= TRIM_PCT and clips_held >= 2 and st["banked"].get(sym) != day:
            log(f"bank trim {sym} move={move:+.2%}")
            bot.close_clips(sym, p, prices[sym], equity, max_clips=1)
            st["banked"][sym] = day
            bot.save_state()
        elif (move >= PYRAMID_PCT and aligned and clips_held < MAX_CLIPS_SYMBOL
              and gross + equity * CLIP <= equity * CLIP * MAX_CLIPS_TOTAL):
            log(f"pyramid {sym} move={move:+.2%}")
            bot.order(sym, "buy" if qty > 0 else "sell", equity * CLIP,
                      prices[sym], "open")
            gross += equity * CLIP

    # Entries: strongest aligned trends, concentrated, theme-capped.
    pos = bot.positions()
    gross = sum(abs(float(p["qty"])) * prices.get(s, 0) for s, p in pos.items())
    ranked = sorted(scores.items(), key=lambda kv: -abs(kv[1]))
    for sym, score in ranked:
        if gross + equity * CLIP > equity * CLIP * MAX_CLIPS_TOTAL:
            break
        if abs(score) < 0.004:
            continue  # no trend worth a clip; churn pays fees
        if sym in pos:
            continue  # pyramids handled above
        if time.time() - st["last_stop"].get(sym, 0) < STOP_COOLDOWN_S:
            continue
        side = "buy" if score > 0 else "sell"
        log(f"enter {sym} score={score:+.4f} {side}")
        if bot.order(sym, side, equity * CLIP, prices[sym], "open"):
            gross += equity * CLIP


def sandbox_copy():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    shutil.copyfile(src, os.path.join(out_dir, "PREDICTED.json"))
    print("copied PREDICTED.json to", out_dir)


def main():
    if "--live" not in sys.argv or not os.environ.get("CT_API_KEY"):
        sandbox_copy()
        return 0
    bot = Bot()
    log(f"live start commit8={bot.commit8} seq={bot.state['seq']}")
    while True:
        try:
            tick(bot)
        except Exception as e:
            log(f"tick error {type(e).__name__}: {e}")
        time.sleep(TICK_S)


if __name__ == "__main__":
    raise SystemExit(main())
