"""Experimental XAUT M10 61.8% limit. Telegram only. All times are UTC milliseconds."""
import math

from smc_m10_data import TEN, SOURCE
from smc_m10_shadow import MINUTE, Tape, MissingMinute, touched

TTL = 48 * 60 * MINUTE
RATIO = .618
TP_R = 4
LABEL = '🧪 Auto Fib M10 · 61.8%'
METHOD = 'fib_m10_t'
KEY = 'XAUUSD|10m'


def legs(bars):
    """Use raw XAUT prices for ATR/close and turn detection, then freeze the spot adjustment at issue."""
    turns = []
    atr = 0.
    prev = None
    raw = []
    for i, bar in enumerate(bars):
        off = bar['_basis']
        end = bar['ct'] + 1
        if (bar['_source'] != SOURCE or end % TEN or bar['_snapshot_at'] < end
                or (i and end <= bars[i-1]['ct'] + 1)):
            raise ValueError('unconfirmed M10')
        h, l, c = (round(bar[k] + off, 8) for k in ('h', 'l', 'c'))
        if not (0 < l <= c <= h and math.isfinite(h)):
            raise ValueError('bad XAUT candle')
        raw.append((h, l))
        pc = c if prev is None else prev
        prev = c
        atr += (max(h, pc) - min(l, pc) - atr) / min(i + 1, 10)
        if i < 10:
            continue
        j = i - 5
        choices = []
        for d, col in ((1, 0), (-1, 1)):
            value = raw[j][col]
            if (all(d * value > d * b[col] for b in raw[j-5:j])
                    and all(d * value >= d * b[col] for b in raw[j+1:i+1])):
                choices.append((d, value))
        if len(choices) != 1:
            continue
        d, value = choices[0]
        if turns and turns[-1][0] == d:
            if d * (value - turns[-1][1]) <= 0:
                continue
            turns[-1] = (d, value)
        else:
            if turns and d * (value - turns[-1][1]) / turns[-1][1] < 3 * atr / c:
                continue
            turns.append((d, value))
        if len(turns) < 2:
            continue
        start = turns[-2][1]
        trend = len(turns) >= 4 and all(d * (turns[k][1] - turns[k-2][1]) > 0 for k in (-1, -2))
        level = value + RATIO * (start - value)
        prior = min(b[1] for b in raw[j+1:i+1]) if d == 1 else max(b[0] for b in raw[j+1:i+1])
        entry, sl, impulse_end = (round(x - off, 2) for x in (level, start, value))
        tp = round(entry + TP_R * (entry - sl), 2)
        clean = d * (prior - level) > 0 and d * (prior - off - entry) > 0
        eligible = trend and clean and 0 < min(sl, tp) and d * sl < d * entry < d * impulse_end
        yield dict(time=end, dir=d, entry=entry, sl=sl, tp=tp, expires=end + TTL,
                   eligible=eligible, impulse_end=impulse_end, tp_r=TP_R, _basis=off, _source=SOURCE)


def extended(p, low, high):
    # Pre-3R plans stored their impulse endpoint in tp.
    impulse_end = p.get('impulse_end', p['tp'])
    return high > impulse_end if p['dir'] == 1 else low < impulse_end


def advance(p, tape, replacement):
    """Consume closed minutes only. Resolve a touch before a later replacement, never after."""
    u = p['next_minute']
    stop_at = min(p['expires'], replacement or p['expires'])
    while u < tape.current:
        if p['status'] == 'pending' and u >= stop_at:
            break
        if tape.market_open(u):
            try:
                opening, low, high = tape.prices(u, p['_basis'])
            except MissingMinute:
                # An unavailable current snapshot is retryable. A hole in closed history is not a fill.
                return 'data_gap'
            if p['status'] == 'pending':
                hit = touched(p, low, high)
                if extended(p, low, high):
                    return 'uncertain' if hit else 'extended'
                if hit:
                    if u < (p['observed_at'] if p.get('shadow') else p['sent_at']):
                        return 'uncertain'
                    p.update(status='filled', fill_bar=u)
            if p['status'] == 'filled':
                buy = p['dir'] == 1
                stop = low <= p['sl'] if buy else high >= p['sl']
                take = high >= p['tp'] if buy else low <= p['tp']
                if stop or (take and u > p['fill_bar']):
                    px = (min(p['sl'], opening) if buy else max(p['sl'], opening)) if stop else p['tp']
                    gain = p['dir'] * (px - p['entry'])
                    risk = abs(p['entry'] - p['sl'])
                    p.update(exit_bar=u, exit_price=px, gross_r=gain / risk, net_r=(gain - .60) / risk)
                    return 'sl' if stop else 'tp'
        u += MINUTE
        p['next_minute'] = u
    if p['status'] == 'pending' and tape.current >= stop_at:
        return 'expired' if stop_at == p['expires'] else 'replaced'
    return None


def target_text(p):
    suffix = f" ({p['tp_r']:g}R)" if 'tp_r' in p else ''
    return f"TP {p['tp']:.2f}{suffix}"


def status(journal, fmt):
    p = journal.get('active')
    if p:
        side = 'BUY' if p['dir'] == 1 else 'SELL'
        stage = ('Limit хүлээж байна · ' + fmt(p['expires']) + ' УБ хүртэл'
                 if p['status'] == 'pending' else 'Limit хүрсэн (тооцоолсон)')
        text = f"{LABEL} · {side} · {stage}\nEntry {p['entry']:.2f} · SL {p['sl']:.2f} · {target_text(p)}"
    else:
        text = f'{LABEL} · Шинэ дохионы TP {TP_R}R · Идэвхтэй дохио алга.'
    if journal.get('error'):
        text += ' ⚠️ Өгөгдлийг дахин шалгаж байна.'
    return text


def entry_text(p, fmt, lot_line):
    side = 'BUY' if p['dir'] == 1 else 'SELL'
    return (f"⚡ {LABEL} · XAU/USD\n{side} LIMIT {p['entry']:.2f}\n"
            f"SL {p['sl']:.2f} · {target_text(p)}\n"
            f"{lot_line(p['lots'], p['entry'], p['sl'])}\n"
            f"Биелээгүй бол {fmt(p['expires'])} УБ хүртэл эсвэл цуцлах мэдэгдэл иртэл хүчинтэй.\n"
            "XAUT-аас тооцсон жишиг үнэ · Туршилтын дохио.")


def exit_text(p, reason):
    if reason in ('tp', 'sl'):
        detail = f"{reason.upper()} {p['exit_price']:.2f} · {p['gross_r']:+.2f}R (зардлын өмнө)"
    else:
        detail = {'expired': 'Хугацаа дууслаа. Хүлээгдэж буй limit-ийг цуцална уу.',
                  'replaced': 'Шинэ эргэлт батлагдлаа. Өмнөх limit-ийг цуцална уу.',
                  'extended': 'Үнэ өмнөх туйлыг давлаа. Limit-ийг цуцална уу.',
                  'uncertain': 'Биелсэн эсэх тодорхойгүй. Захиалгаа шалгаж, биелээгүй бол цуцална уу.',
                  'data_gap': 'Ханш тасарлаа. Захиалгаа шалгаж, биелээгүй бол цуцална уу.'}[reason]
    return f"{LABEL} · XAU/USD · {'BUY' if p['dir']==1 else 'SELL'} {p['entry']:.2f}\n{detail}\nXAUT жишиг тооцоо."


def poll(j, enabled, basis_record, market_open, load_ten, load_minute, clock, lots,
         recipients, deliver, persist, record, fmt, lot_line, *, shadow=False):
    """One independent lane. Never post an old setup, even when Actions restarts."""
    now = clock()
    close = now // TEN * TEN
    if not j:
        j.update(started_at=now, checked_close=close, records=[], active=None)
    j['enabled'] = enabled
    j['new_signal_tp_r'] = TP_R
    j['shadow'] = shadow
    recipients = set() if shadow else set(recipients)
    def flush():
        for item in list(j.get('outbox', [])):
            cid = item['chat']
            if cid not in recipients or deliver(cid, item['text']) is not None:
                j['outbox'].remove(item)
                persist()
    flush()
    p = j.get('active')
    new = None
    replacement = None
    evaluated = False
    basis = basis_record.get('XAUTUSDT')
    fresh_basis = (isinstance(basis, (int, float)) and math.isfinite(basis)
                   and 0 <= now // MINUTE - basis_record.get('minute', -1000) <= 15)
    if p and p['status'] == 'filled':
        # A new pivot cannot replace a filled position. M10 outages must not delay exits.
        j['checked_close'] = max(j['checked_close'], close)
    elif (enabled or p) and close > j['checked_close'] and market_open(close-1):
        if not fresh_basis and not p:
            j['error'] = 'basis'
            return
        bars = load_ten(basis if fresh_basis else p['_basis'])
        if not bars or bars[-1]['ct'] + 1 != close:
            raise ValueError('stale M10')
        for leg in legs(bars):
            if leg['time'] <= j['checked_close']:
                continue
            if replacement is None:
                replacement = leg['time']
            if leg['time'] == close and leg['eligible']:
                new = leg
        evaluated = True
    if p or new:
        minute = load_minute()
        now = clock()
        tape = Tape(minute, now, market_open)
        if market_open(now) and (not minute or minute[-1].get('_source') != SOURCE
                                 or minute[-1].get('_snapshot_at', 0) < tape.current):
            raise MissingMinute('no current XAUT quotes')
        if p:
            if j.get('error') == 'MissingMinute':
                j.pop('error')
            prior = p['status']
            reason = advance(p, tape, replacement)
            if reason:
                p.update(status=reason, decided_at=now)
                if reason in ('sl', 'tp'):
                    record("fib_m10_shadow_t" if p.get("shadow") else METHOD, KEY, p['gross_r'], dict(p, time=p['fill_bar']), p['exit_price'], reason)
                j['records'].append(p)
                del j['records'][:-250]
                j['active'] = None
                message = exit_text(p, reason)
            elif prior != p['status']:
                message = f"{LABEL} · XAU/USD · {'BUY' if p['dir']==1 else 'SELL'} {p['entry']:.2f}\nLimit хүрсэн · XAUT жишиг тооцоо."
            else:
                message = None
            if message:
                for cid in p['chats']:
                    j.setdefault('outbox', []).append(dict(chat=cid, text=message))
                persist()
                flush()
            if p.get('exit_bar', -1) >= close or reason in ('uncertain','data_gap'):
                new = None
    if evaluated:
        j['checked_close'] = close
        j.pop('error', None)
    if (not new or not enabled or not fresh_basis or j['active'] or j.get('outbox')
            or (not recipients and not shadow) or not market_open(now) or not 0 <= now-close < 90_000):
        return
    for u in range(close, tape.current+1, MINUTE):
        _, low, high = tape.prices(u, new['_basis'])
        if touched(new, low, high) or extended(new, low, high):
            return
    new.update(lots=lots, status='pending', chats=[], next_minute=tape.current)
    if shadow:
        new.update(shadow=True, observed_at=now)
        j['active'] = new
        persist()
        return
    message = entry_text(new, fmt, lot_line)
    # Persist the opportunity watermark first. An unacknowledged request is never retried as a new entry.
    persist()
    for cid in sorted(recipients):
        if clock()-close >= 90_000 or clock() - minute[-1]['_snapshot_at'] > 15_000:
            break
        if deliver(cid, message) is True:
            new['chats'].append(cid)
            new.setdefault('sent_at', clock())
            j['active'] = new
            persist()
    if not new['chats']:
        j['last_unconfirmed'] = close
