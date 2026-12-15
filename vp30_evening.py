"""Frozen VP30 evening forward study. Raw PAXG only. All times UTC milliseconds."""
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

M = 60000
H = 60*M
NY = ZoneInfo("America/New_York")


def local(t):
    return datetime.fromtimestamp(t/1000, timezone.utc).astimezone(NY).replace(tzinfo=None) + timedelta(hours=7)


def session(t):
    x = local(t)
    return x.weekday() < 5 and x.hour >= 1


def read(http, hosts, interval, n, end):
    for host in hosts:
        try:
            rows = http(f"{host}/api/v3/klines?symbol=PAXGUSDT&interval={interval}&limit={n}&endTime={end}", timeout=5)
            bars = [dict(t=int(r[0]), o=float(r[1]), h=float(r[2]), l=float(r[3]),
                         c=float(r[4]), v=float(r[5])) for r in rows]
            step = {"1m": M, "30m": 30*M, "1h": H}[interval]
            if len(bars) == n and all(b["t"] == (end+1)//step*step - (n-i)*step
                                       for i,b in enumerate(bars)):
                return bars
        except Exception:
            continue
    raise ValueError("incomplete PAXG " + interval)


def profile(s, t, fetch, area):
    day = local(t).date().isoformat()
    if s.get("day") == day:
        return
    closes = dict(s.get("daily", {}))
    groups = {}
    end = t//H*H-1
    for _ in range(8):
        bars = fetch("1h", 1000, end)
        for b in bars:
            k = local(b["t"]).date().isoformat()
            if k < day and session(b["t"]):
                groups.setdefault(k, []).append(b)
        for k, g in groups.items():
            if len(g) == 23:
                closes[k] = max(g, key=lambda b:b["t"])["c"]
        if len(closes) >= 200 and min(groups) <= min(closes):
            break
        if len(closes) >= 200 and s.get("day") and min(groups) < s["day"]:
            break
        end = bars[0]["t"]-1
    keys = sorted(closes)[-200:]
    if len(keys) != 200 or keys[-1] != max(groups):
        raise ValueError("incomplete daily history")
    avg = sum(closes[k] for k in keys)/200
    c = closes[keys[-1]]
    va = area(sorted(groups[keys[-1]], key=lambda b:b["t"]), step=1.0)
    s.update(day=day, daily={k:closes[k] for k in keys}, trend=(c>avg)-(c<avg),
             val=va["val"], vah=va["vah"])


def find(s, t, bars):
    armed = False
    prev = num = count = 0
    last = atr = None
    for b in bars:
        if not session(b["t"]):
            continue
        c = b["c"]
        if last is not None:
            tr = max(b["h"], last)-min(b["l"], last)
            atr = tr if atr is None else atr+(tr-atr)/14
        last = c
        if local(b["t"]).date() != local(t).date():
            continue
        if s["val"] < c < s["vah"]:
            armed, count = True, 0
        elif armed:
            d = 1 if c >= s["vah"] else -1
            count = count+1 if prev == d else 1
            prev = d
            if count == 2:
                armed = False
                num += 1
                if b["t"]+30*M == t and num <= 2 and d == s["trend"] and atr:
                    return dict(signal=t, side=d, sl=c-d*1.5*atr, tp=c+d*1.5*atr,
                                close=c, ordinal=num, val=s["val"], vah=s["vah"])


def settle(s, bars):
    p = s["active"]
    d = p["side"]
    for b in bars:
        t = b["t"]
        if t < p["cursor"]:
            continue
        if t != p["cursor"]:
            raise ValueError("M1 gap")
        p["cursor"] += M
        if not session(t):
            continue
        if t%H == H-M:
            p["hours"] += 1
        if (b["l"] <= p["sl"] if d>0 else b["h"] >= p["sl"]):
            why, price = "sl", d*min(d*p["sl"], d*b["o"])
        elif (b["h"] >= p["tp"] if d>0 else b["l"] <= p["tp"]):
            why, price = "tp", p["tp"]
        elif p["hours"] >= 24:
            why, price = "time", b["c"]
        else:
            continue
        risk = abs(p["entry"]-p["sl"])
        gross = d*(price-p["entry"])/risk
        p.update(exit=t+M, price=price, reason=why, gross=gross,
                 net=gross-.30/risk, stress=gross-.60/risk)
        s.setdefault("closed", []).append(s.pop("active"))
        return


def tick(state, now, http, hosts, area):
    s = state.setdefault("vp30_evening_v1", {})
    s.setdefault("start", now)
    s.setdefault("scalp_since", now)
    s.update(mode="scalp", feed="PAXGUSDT")
    def fetch(tf, n, end):
        return read(http, hosts, tf, n, end)
    minute = now//M*M
    if s.get("active"):
        cursor = s["active"]["cursor"]
        n = min(1000, (minute-cursor)//M)
        if n > 0:
            settle(s, fetch("1m", n, cursor+n*M-1))
    t = now//(30*M)*(30*M)
    if (not session(t) or local(t).hour < 16 or t < s["start"]
            or t <= s.get("checked", 0)):
        return
    profile(s, t, fetch, area)
    p = find(s, t, fetch("30m", 500, t-1))
    if p:
        now = max(now, int(time.time()*1000))
        minute = now//M*M
        lag = (minute-t)//M
        if lag > 2 or s.get("active"):
            p["skip"] = "busy" if s.get("active") else "late"
        else:
            bars = fetch("1m", lag+1, minute+M-1)
            e, d = bars[-1]["o"], p["side"]
            lo, hi = sorted((p["sl"],p["tp"]))
            if any(b["l"] <= lo or b["h"] >= hi for b in bars) or d*(e-p["sl"])<=.05 or d*(p["tp"]-e)<=0:
                p["skip"] = "crossed"
            else:
                legacy = state.get("vp", {}).get("XAUUSD|1h") or {}
                p.update(entry=e, cursor=minute, hours=0, lag=lag, observed=now,
                         vp_h1_open=legacy.get("status")=="open")
                s["active"] = p
        if "skip" in p:
            s.setdefault("skipped", []).append(p)
    s["checked"] = t


def notify(s, now, chats, roles, send, persist, stamp, basis):
    for p in s.get("closed", []):
        for cid, mid in p.get("receipts", {}).items():
            if cid not in chats or roles.get(cid) != "scalp":
                continue
            status = p.setdefault("close_delivery", {})
            if cid in status:
                continue
            reason = {"sl":"SL", "tp":"TP", "time":"24 H1 лаа дууслаа"}[p["reason"]]
            msg = (f"🧪 VP M30 Evening · {reason} · {stamp(p['exit'])}\n"
                   f"PAXGUSDT {p['price']:,.2f} · Загварын дүн {p['net']:+.2f}R")
            status[cid] = "pending"
            persist()
            status[cid] = "sent" if send(cid, msg, mid) else "unconfirmed"
            persist()

    p = s.get("active")
    if not p or p["signal"] < s["scalp_since"] or not 0 <= now-p["signal"] < 3*M:
        return
    side = "BUY 🟢" if p["side"] == 1 else "SELL 🔴"
    msg = (f"🧪 VP M30 Evening · {side} · {stamp(p['signal'])}\n"
           f"PAXGUSDT · Оролтын жишиг {p['entry']:,.2f}\n"
           f"SL {p['sl']:,.2f} · TP {p['tp']:,.2f}\n")
    off = basis.get("PAXGUSDT")
    if off is not None and 0 <= now//M-basis.get("minute", -100000) <= 15:
        msg += (f"XAU/USD ойролцоогоор {p['entry']-off:,.2f}\n"
                f"SL {p['sl']-off:,.2f} · TP {p['tp']-off:,.2f}\n")
    msg += "Хаалтыг PAXG үнээр тооцно. Брокерын үнэ зөрж болно."
    attempts = p.setdefault("delivery", {})
    for cid in chats:
        if roles.get(cid) != "scalp" or cid in attempts:
            continue
        attempts[cid] = "pending"
        persist()
        mid = send(cid, msg, None)
        if type(mid) is int and mid > 0:
            p.setdefault("receipts", {})[cid] = mid
            attempts[cid] = "sent"
        else:
            attempts[cid] = "unconfirmed"
        persist()
