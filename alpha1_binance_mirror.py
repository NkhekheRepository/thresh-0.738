#!/usr/bin/env python3
"""Alpha1 -> Binance USDT-M futures live mirror.

Cloned from the Alpha4->Bybit mirror pattern and its LIVE effective params
(operator 2026-12-09): TP +6% / SL -2.5%, leverage 20x, fixed $3.125 margin
per leg + $0.30 buffer, $500 max total notional. Follows an Alpha1 signal
ledger (default: the isolated alpha1_live_signal_state.json written by
alpha1_live_signal_runner.py, the exact clone of alpha4_live_signal_runner)
and brackets every live leg with conditional closePosition orders.

Binance venue notes (learned 2026-12-09, venue errors verbatim):
* STOP_MARKET/TAKE_PROFIT_MARKET via /fapi/v1/order are rejected with
  -4120 "Order type not supported for this endpoint. Please use the Algo
  Order API endpoints instead." Brackets therefore go through
  POST /fapi/v1/algoOrder (algoType=CONDITIONAL), presence is read from
  GET /fapi/v1/openAlgoOrders, and cancels use DELETE /fapi/v1/algoOrder.
* Flooring quantity to LOT_SIZE step can drop a $62.50 ticket below a
  symbol's MIN_NOTIONAL (e.g. BTCUSDT $50) and the order is rejected.
  Quantity is bumped up to the venue minimum when needed (logged).

Credentials come from live.env (BINANCE_API_KEY/SECRET) and are never logged.
Orders are placed only when ALPHA1_BINANCE_AUTOTRADE=true.
"""
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "dry_data"
BASE = "https://fapi.binance.com"

SIGNAL_STATE = Path(os.getenv("ALPHA1_BINANCE_SIGNAL_STATE", str(DATA_DIR / "alpha1_live_signal_state.json")))
ENV_FILE = Path(os.getenv("ALPHA1_BINANCE_ENV_FILE", str(ROOT / "live.env")))
STATE_FILE = DATA_DIR / "alpha1_binance_mirror_state.json"
LOCK_FILE = DATA_DIR / "alpha1_binance_mirror.lock"
LOG_FILE = DATA_DIR / "alpha1_binance_mirror.log"
LOCK_STALE_SECONDS = 120

AUTOTRADE = os.getenv("ALPHA1_BINANCE_AUTOTRADE", "false").strip().lower() in ("1", "true", "yes", "on")
TP_PCT = float(os.getenv("ALPHA1_BINANCE_TP_PCT", "0.06"))
SL_PCT = float(os.getenv("ALPHA1_BINANCE_SL_PCT", "0.025"))
LEVERAGE = int(float(os.getenv("ALPHA1_BINANCE_LEVERAGE", "20")))
MARGIN_PER_LEG = float(os.getenv("ALPHA1_BINANCE_MARGIN_PER_LEG", "3.125"))
MARGIN_BUFFER = float(os.getenv("ALPHA1_BINANCE_MARGIN_BUFFER", "0.30"))
MAX_TOTAL_NOTIONAL = float(os.getenv("ALPHA1_BINANCE_MAX_TOTAL_NOTIONAL", "500"))
DD_HALT_PCT = float(os.getenv("ALPHA1_BINANCE_DD_HALT_PCT", "1000000"))  # >=1000 = disabled (no-halt directive)
POLL_S = float(os.getenv("ALPHA1_BINANCE_POLL_S", "5"))


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


class VenueError(Exception):
    pass


def _load_creds():
    key = sec = ""
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            raw = raw.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            k, v = raw.split("=", 1)
            if k.strip() == "BINANCE_API_KEY":
                key = v.strip()
            elif k.strip() == "BINANCE_API_SECRET":
                sec = v.strip()
    except OSError:
        pass
    return (os.environ.get("BINANCE_API_KEY") or key, os.environ.get("BINANCE_API_SECRET") or sec)


API_KEY, API_SECRET = _load_creds()


def _signed(method, path, params=None):
    params = dict(params or {})
    params["timestamp"] = int(time.time() * 1000)
    params["recvWindow"] = 10000
    qs = urllib.parse.urlencode(params)
    sig = hmac.new(API_SECRET.encode(), qs.encode(), hashlib.sha256).hexdigest()
    url = BASE + path + "?" + qs + "&signature=" + sig
    req = urllib.request.Request(url, method=method, headers={"X-MBX-APIKEY": API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            err = json.loads(body)
            raise VenueError("%s %s" % (err.get("code"), err.get("msg")))
        except json.JSONDecodeError:
            raise VenueError("HTTP %s %s" % (e.code, body[:200]))


def _public(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    req = urllib.request.Request(BASE + path + ("?" + qs if qs else ""))
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _fmt_dec(d):
    s = format(Decimal(d), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def _floor_step(qty, step):
    step_d = Decimal(str(step))
    return (Decimal(str(qty)) // step_d) * step_d


def _ceil_step(qty, step):
    step_d = Decimal(str(step))
    return (Decimal(str(qty)) / step_d).quantize(Decimal("1"), rounding=ROUND_CEILING) * step_d


def _round_tick(price, tick):
    tick_d = Decimal(str(tick))
    return (Decimal(str(price)) / tick_d).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick_d


def acquire_lock():
    try:
        if LOCK_FILE.exists():
            age = time.time() - LOCK_FILE.stat().st_mtime
            if age < LOCK_STALE_SECONDS:
                return False
    except OSError:
        pass
    LOCK_FILE.write_text(str(os.getpid()))
    return True


def heartbeat():
    try:
        LOCK_FILE.write_text(str(os.getpid()))
    except OSError:
        pass


_filters = {"t": 0.0, "data": {}}


def get_filters():
    now = time.time()
    if _filters["data"] and now - _filters["t"] < 3600:
        return _filters["data"]
    info = _public("/fapi/v1/exchangeInfo")
    out = {}
    for s in info.get("symbols", []):
        if s.get("contractType") not in ("PERPETUAL", None):
            continue
        f = {"status": s.get("status"), "qty_prec": s.get("quantityPrecision")}
        for flt in s.get("filters", []):
            if flt["filterType"] == "LOT_SIZE":
                f["step"] = flt["stepSize"]
                f["min_qty"] = flt["minQty"]
                f["max_qty"] = flt["maxQty"]
            elif flt["filterType"] == "PRICE_FILTER":
                f["tick"] = flt["tickSize"]
            elif flt["filterType"] in ("MIN_NOTIONAL", "NOTIONAL"):
                f["min_notional"] = flt.get("notional")
        if "step" in f and "tick" in f:
            out[s["symbol"]] = f
    _filters["data"] = out
    _filters["t"] = now
    return out


def load_paper_positions():
    try:
        with open(SIGNAL_STATE, "r") as f:
            st = json.load(f)
    except Exception:
        return {}
    out = {}
    for sym, pos in (st.get("open_positions") or {}).items():
        if not isinstance(pos, dict):
            continue
        d = str(pos.get("direction") or "").strip().lower()
        if d.startswith("long") or d.startswith("buy"):
            direction = "long"
        elif d.startswith("short") or d.startswith("sell"):
            direction = "short"
        else:
            continue
        try:
            entry = float(pos.get("entry_price") or 0)
        except (TypeError, ValueError):
            entry = 0.0
        out[sym] = {"direction": direction, "entry_price": entry}
    return out


def bracket_prices(entry, direction, tick):
    if direction == "long":
        tp = entry * (1.0 + TP_PCT)
        sl = entry * (1.0 - SL_PCT)
    else:
        tp = entry * (1.0 - TP_PCT)
        sl = entry * (1.0 + SL_PCT)
    return float(_round_tick(tp, tick)), float(_round_tick(sl, tick))


def _place_algo(symbol, side, order_type, stop_price):
    return _signed("POST", "/fapi/v1/algoOrder", {
        "algoType": "CONDITIONAL", "symbol": symbol, "side": side,
        "type": order_type, "triggerPrice": _fmt_dec(stop_price),
        "closePosition": "true", "workingType": "MARK_PRICE"})


def place_bracket(symbol, direction, entry, filt, have_types):
    """Ensure TP+SL closePosition algo brackets exist. Returns (tp, sl)."""
    tp, sl = bracket_prices(entry, direction, filt["tick"])
    opp = "SELL" if direction == "long" else "BUY"
    if "STOP_MARKET" not in have_types:
        if AUTOTRADE:
            r = _place_algo(symbol, opp, "STOP_MARKET", sl)
            log("BRACKET %s %s SL=%s (-%s%%) algoId=%s" % (symbol, direction, _fmt_dec(sl), SL_PCT * 100, r.get("algoId")))
        else:
            log("BRACKET %s %s SL=%s (-%s%%) (autotrade off)" % (symbol, direction, _fmt_dec(sl), SL_PCT * 100))
    if "TAKE_PROFIT_MARKET" not in have_types:
        if AUTOTRADE:
            r = _place_algo(symbol, opp, "TAKE_PROFIT_MARKET", tp)
            log("BRACKET %s %s TP=%s (+%s%%) algoId=%s" % (symbol, direction, _fmt_dec(tp), TP_PCT * 100, r.get("algoId")))
        else:
            log("BRACKET %s %s TP=%s (+%s%%) (autotrade off)" % (symbol, direction, _fmt_dec(tp), TP_PCT * 100))
    return tp, sl


def cancel_symbol_orders(symbol):
    try:
        _signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
    except Exception:
        pass
    try:
        algos = _signed("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol})
    except Exception:
        algos = []
    for a in algos or []:
        aid = a.get("algoId")
        if aid is None:
            continue
        try:
            _signed("DELETE", "/fapi/v1/algoOrder", {"algoId": aid})
        except Exception:
            pass


def cycle(state):
    heartbeat()
    paper = load_paper_positions()
    filters = get_filters()
    acc = _signed("GET", "/fapi/v2/account")
    equity = float(acc.get("totalMarginBalance") or 0)
    avail = float(acc.get("availableBalance") or 0)
    wallet = float(acc.get("totalWalletBalance") or 0)
    unreal = float(acc.get("totalUnrealizedProfit") or 0)

    orders_by_sym = {}
    for o in _signed("GET", "/fapi/v1/openOrders") or []:
        orders_by_sym.setdefault(o.get("symbol"), set()).add(o.get("type"))
    try:
        for o in _signed("GET", "/fapi/v1/openAlgoOrders") or []:
            orders_by_sym.setdefault(o.get("symbol"), set()).add(o.get("type"))
    except Exception:
        pass

    live = {}
    for p in acc.get("positions", []):
        amt = float(p.get("positionAmt") or 0)
        if amt == 0:
            continue
        sym = p.get("symbol")
        entry = float(p.get("entryPrice") or 0)
        upnl = float(p.get("unRealizedProfit") or 0)
        live[sym] = {
            "direction": "long" if amt > 0 else "short",
            "size": abs(amt),
            "entry_price": entry,
            "mark_price": entry + (upnl / amt if amt else 0),
            "unrealized_pnl": upnl,
            "leverage": LEVERAGE,
        }

    halted = bool(state.get("halted"))
    if equity > 0:
        state["peak"] = max(float(state.get("peak") or 0), equity)
    if DD_HALT_PCT < 1000 and state.get("peak", 0) > 0 and equity > 0:
        dd = (state["peak"] - equity) / state["peak"] * 100.0
        if dd >= DD_HALT_PCT and not halted:
            halted = True
            state["halted"] = True
            log("DD HALT engaged: dd=%.2f%% >= %g%% - closing all live legs" % (dd, DD_HALT_PCT))
            for sym, lp in list(live.items()):
                side = "SELL" if lp["direction"] == "long" else "BUY"
                if AUTOTRADE:
                    _signed("POST", "/fapi/v1/order", {
                        "symbol": sym, "side": side, "type": "MARKET",
                        "quantity": _fmt_dec(lp["size"]), "reduceOnly": "true"})
                    cancel_symbol_orders(sym)
                log("CLOSED (dd halt) %s %s qty=%s" % (sym, lp["direction"], lp["size"]))
            live = {}

    skipped = []
    book_notional = sum(lp["size"] * lp["entry_price"] for lp in live.values())

    for sym, lp in list(live.items()):
        if sym not in paper:
            side = "SELL" if lp["direction"] == "long" else "BUY"
            if AUTOTRADE:
                _signed("POST", "/fapi/v1/order", {
                    "symbol": sym, "side": side, "type": "MARKET",
                    "quantity": _fmt_dec(lp["size"]), "reduceOnly": "true"})
                cancel_symbol_orders(sym)
            log("CLOSED %s %s qty=%s (paper flat)" % (sym, lp["direction"], lp["size"]))
            book_notional -= lp["size"] * lp["entry_price"]
            del live[sym]
            continue
        filt = filters.get(sym)
        if filt:
            have = orders_by_sym.get(sym, set())
            tp, sl = place_bracket(sym, lp["direction"], lp["entry_price"], filt, have)
            lp["tp"] = tp
            lp["sl"] = sl

    for sym, pp in paper.items():
        if sym in live or halted:
            continue
        filt = filters.get(sym)
        if not filt or filt.get("status") != "TRADING":
            skipped.append("%s: not_trading_or_unknown" % sym)
            continue
        if avail < MARGIN_PER_LEG + MARGIN_BUFFER:
            msg = ("%s: free margin $%.2f cannot fund fixed $%.2f + $%.2f buffer "
                   "(book %d legs)" % (sym, avail, MARGIN_PER_LEG, MARGIN_BUFFER, len(live)))
            skipped.append(msg)
            log(msg + "; skip")
            continue
        ref = pp["entry_price"]
        try:
            prem = _public("/fapi/v1/premiumIndex", {"symbol": sym})
            ref = float(prem.get("markPrice") or ref)
        except Exception:
            pass
        if ref <= 0:
            skipped.append("%s: no_ref_price" % sym)
            continue
        notional = MARGIN_PER_LEG * LEVERAGE
        qty = _floor_step(notional / ref, filt["step"])
        _qp = filt.get("qty_prec")
        _quantum = Decimal(1).scaleb(-int(_qp)) if _qp is not None else None
        if _quantum is not None:
            # Venue rejects quantities with more decimals than quantityPrecision (-1111).
            qty = qty.quantize(_quantum, rounding=ROUND_DOWN)
        min_notional = filt.get("min_notional")
        if min_notional and qty * Decimal(str(ref)) < Decimal(str(min_notional)):
            qty = _ceil_step(Decimal(str(min_notional)) / Decimal(str(ref)), filt["step"])
            if _quantum is not None:
                qty = qty.quantize(_quantum, rounding=ROUND_DOWN)
                while qty * Decimal(str(ref)) < Decimal(str(min_notional)):
                    qty += _quantum
            log("%s: qty bumped to venue MIN_NOTIONAL %s (qty=%s)" % (sym, min_notional, _fmt_dec(qty)))
        if qty < Decimal(str(filt["min_qty"])):
            skipped.append("%s: cannot size (below minQty)" % sym)
            log("%s: cannot size (qty %s < minQty %s); skip" % (sym, qty, filt["min_qty"]))
            continue
        eff_notional = float(qty) * ref
        eff_margin = eff_notional / LEVERAGE
        if avail < eff_margin + MARGIN_BUFFER:
            msg = ("%s: free margin $%.2f cannot fund effective margin $%.2f + $%.2f buffer; skip"
                   % (sym, avail, eff_margin, MARGIN_BUFFER))
            skipped.append(msg)
            log(msg)
            continue
        if book_notional + eff_notional > MAX_TOTAL_NOTIONAL:
            skipped.append("%s: max_total_notional" % sym)
            log("%s: max total notional $%g would be exceeded; skip" % (sym, MAX_TOTAL_NOTIONAL))
            continue
        side = "BUY" if pp["direction"] == "long" else "SELL"
        if not AUTOTRADE:
            log("WOULD_OPEN %s %s qty=%s margin=$%.3f (autotrade off)" % (sym, pp["direction"], _fmt_dec(qty), eff_margin))
            skipped.append("%s: autotrade_off" % sym)
            continue
        try:
            _signed("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": LEVERAGE})
        except VenueError as e:
            if "-4028" not in str(e):
                raise
        resp = _signed("POST", "/fapi/v1/order", {
            "symbol": sym, "side": side, "type": "MARKET", "quantity": _fmt_dec(qty)})
        fill = float(resp.get("avgPrice") or 0) or ref
        have = orders_by_sym.get(sym, set())
        tp, sl = place_bracket(sym, pp["direction"], fill, filt, have)
        log("OPENED %s %s qty=%s @ ~%s TP=%s (+%s%%) SL=%s (-%s%%) margin=$%.2f"
            % (sym, pp["direction"], _fmt_dec(qty), fill, _fmt_dec(tp), TP_PCT * 100, _fmt_dec(sl), SL_PCT * 100, eff_margin))
        live[sym] = {"direction": pp["direction"], "size": float(qty),
                     "entry_price": fill, "mark_price": fill, "unrealized_pnl": 0.0,
                     "leverage": LEVERAGE, "tp": tp, "sl": sl}
        avail -= eff_margin + MARGIN_BUFFER
        book_notional += eff_notional

    out = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "env": "mainnet",
        "autotrade": AUTOTRADE,
        "tp_pct": TP_PCT,
        "sl_pct": SL_PCT,
        "leverage": LEVERAGE,
        "margin_per_leg": MARGIN_PER_LEG,
        "margin_buffer": MARGIN_BUFFER,
        "max_total_notional": MAX_TOTAL_NOTIONAL,
        "halted": halted,
        "paper_positions": {s: p["direction"] for s, p in paper.items()},
        "live_positions": live,
        "skipped": skipped,
        "account": {"equity": equity, "available": avail, "wallet": wallet, "unrealized": unreal},
    }
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2))
    os.replace(tmp, STATE_FILE)
    return out


def main():
    if not API_KEY or not API_SECRET:
        log("FATAL: Binance credentials missing in %s" % ENV_FILE)
        return 1
    if not acquire_lock():
        log("another live alpha1 binance mirror holds the lock; exiting")
        return 0
    log("alpha1 binance mirror starting: env=mainnet base=%s autotrade=%s leverage=%s "
        "margin_per_leg=%s margin_buffer=%s tp=%s sl=%s signal=%s brackets=algoOrder"
        % (BASE, AUTOTRADE, LEVERAGE, MARGIN_PER_LEG, MARGIN_BUFFER, TP_PCT, SL_PCT, SIGNAL_STATE))
    state = {}
    try:
        if STATE_FILE.exists():
            state = json.loads(STATE_FILE.read_text())
    except Exception:
        state = {}
    try:
        while True:
            try:
                cycle(state)
            except VenueError as e:
                log("venue error: %s" % e)
                time.sleep(max(POLL_S * 4, 20))
                continue
            except Exception as e:
                log("cycle error: %s: %s" % (type(e).__name__, e))
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        log("stopped by operator")
    finally:
        try:
            if LOCK_FILE.read_text().strip() == str(os.getpid()):
                LOCK_FILE.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
