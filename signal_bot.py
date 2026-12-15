"""Дохио шалгагч Telegram бот.

Аргууд (config.json-д хослол бүрт асаана):
  st  = Supertrend (10, 3) + 200 өдрийн чиг (NASDAQ 100, 5 минут): чиг эргэхэд орно, эсрэг эргэхэд гарна
  dtc = 🧪 DTC 6 EMA тууз + ATR + 200 өдрийн чиг (туршилт)
  vp  = Volume Profile + 200 өдрийн чиг (зөвхөн алт, 1 цаг): өмнөх өдрийн Value Area-гаас гарч тогтоход орно
  smc = SMC: BOS-ийн дараа Order Block дээр limit
  ema = доорх EMA дүрэм

buy-sell.html хуудастай яг ижил дүрмээр ажиллана:
  BUY  = EMA20 нь EMA50-ыг доороос дээш огтлох + RSI(14) > 50 + үнэ EMA200-аас дээр + MACD шугам дохионы шугамаас дээр
  SELL = эсрэгээрээ
  SL   = оролт ∓ ATR(14) × 1.5,  TP = 2R
Дохио "шинэ" байх үед (3 лаа дотор, үнэ оролтоос 0.5 ATR-аас хол яваагүй) л Telegram руу мэдэгдэнэ.
Нэг дохиог нэг л удаа илгээнэ (state.json-д тэмдэглэнэ).
Гадны сан шаардлагагүй, зөвхөн Python 3-ын стандарт сан.
"""

import bisect
from auction_admission import check_entry, GATES_ENTRY
from smc_frozen import freeze as freeze_smc, select as select_smc
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from movement_watch import run_watch, active_recipients
from entry_live import run_entry
from smc_m10_data import TEN as M10_MS, fetch_closed_xaut_m10
from smc_m10_shadow import tick as tick_m10_shadow
import fib_m10

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
CONFIG_FILE = os.path.join(HERE, "config.json")
FETCH_FILE = os.path.join(HERE, "last_fetch.json")  # commit хийгддэггүй, зөвхөн тухайн ажлын дотор
TD_EVERY_MIN = 5  # Twelve Data-ийн хослолыг 5 минут тутам (02, 07, 12, ... минутад) татна
UB = timezone(timedelta(hours=8))  # Улаанбаатарын цаг

RULES = {
    "fast": 20, "slow": 50, "trend": 200, "rsi": 14, "atr": 14,
    "sl_mult": 1.5, "tp_r": 2, "max_bars": 3, "chase_atr": 0.5,
    # Limit захиалга: дохионы хаалтаас ATR × 0.5 буцаж ухрахад орно, 4 лааны дотор биелэхгүй бол цуцална
    "limit_atr": 0.5, "limit_bars": 4,
}

# SMC (Smart Money Concepts) тохиргоо
SMC = {
    "swing": 5,          # оргил/ёроолыг баталгаажуулах лаа (зүүн ба баруун тал)
    "ob_max_atr": 1.5,   # Order Block үүнээс өндөр бол оролтыг OB-ийн дундаас авна
    "sl_buf_atr": 0.2,   # SL-ийг OB-ийн цаана тавих нэмэлт зай
    "min_risk_atr": 0.3, # хэт ойрхон SL-тэй санааг алгасна
    "max_risk_atr": 3.0, # хэт хол SL-тэй санааг алгасна
    "tp_r": 2.0,         # TP = эрсдэл × 2
    "valid_bars": 24,    # биелэхгүй бол 24 лааны дараа цуцална (15 минутад 6 цаг)
}
# config-д хослол дээр "smc_hours_utc": [7, 21] гэвэл зөвхөн эвдрэлийн лаа нь UTC 07:00–21:00-д (УБ 15:00–05:00)
# хаагдсан бүтцийг авна. Шөнийн эвдрэлийг огт тооцохгүй тул өмнө илгээсэн, хүлээгдэж буй санааг ч солихгүй.
# 2025-12 – 2026-11 Binance XAUUSDT perpetual дээр (BOS + 1ц бүтэц + 200 өдөр, $0.60 зардал): шүүлтүүргүй
# +10.4R / 94 арилжаа; шүүлтүүртэй +21.6R / 42, гурван хэсэгт гуравт нь ашигтай. Шөнийн дохио 2 хэсэгт алдагдалтай.
# Цагийн хүрээг өгөгдлөө харсны дараа сонгосон тул хэт тааруулсан байж болно; унтраах бол мөрийг config-оос хасна.


def smc_hours_ok(t_ms, hours):
    """t_ms (UTC) нь [эхлэх, дуусах) цагийн хүрээнд багтах эсэх. Эхлэх > дуусах бол шөнө дамнасан хүрээ.
    hours буруу хэлбэртэй бол шүүлтүүр унтраалттай гэж үзнэ (True)."""
    try:
        start, end = float(hours[0]), float(hours[1])
    except (TypeError, ValueError, IndexError):
        return True
    if not (0 <= start <= 24 and 0 <= end <= 24) or start == end:
        return True
    h = (t_ms % 86400000) / 3600000
    return start <= h < end if start < end else (h >= start or h < end)

# Volume Profile + 200 өдрийн чиг. 3 жилийн туршилтаар алтны 1 цагт хамгийн тогтвортой гарсан арга
# (12 аргаас; 6 хагас жил бүгдэд ашигтай, параметр өөрчлөхөд ч тогтвортой).
#   1) Өмнөх арилжааны өдрийн (22:00 UTC-ээс) 1 цагийн лаанаас эзэлхүүний профайл → Value Area (70%)
#   2) Өнөөдөр үнэ VA дотор байснаа гарч, 2 лаа дараалан гадна хаагдвал тэр чиглэлд Market
#   3) Зөвхөн 200 өдрийн SMA-ийн чигийн дагуу (үнэ SMA-аас дээр бол зөвхөн BUY, доор бол зөвхөн SELL)
#   4) SL = 1.5 ATR(14), TP = 2R, 24 лааны дотор хүрэхгүй бол хаана. Өдөрт ганц (эхний) дохио.
# Эзэлхүүнийг PAXGUSDT-аас авна: туршилтаар XAUT-ийн эзэлхүүн ажиллаагүй, PAXG-ийнх ажилласан.
# Алтны VP-ийн TP (чигийн дагуух дохио): 3R. 2023-10 – 2026-11-д IC MT5 XAUUSD ба PAXG дээр 2R-аас
# 2023-24, 2025-26.4, 2026-05…11 гурван хэсэгт гурвууландаа дээр гарсан (BOSFib docs/research/gold-vp-tuning-20261121).
# Бусад хос ба чигийн эсрэг VP нь "tp_r" (2R) хэвээр.
VP = {"sym": "PAXGUSDT", "step": 1.0, "va": 0.70, "need": 2, "sl_atr": 1.5, "tp_r": 2.0, "tp_r_gold": 3.0, "hold": 24,
      "sma": 200, "fresh_bars": 2}

# Supertrend (10, 3) + 200 өдрийн чиг. NASDAQ 100-ийн 5 минутын 3 жилийн туршилтаар хамгийн тогтвортой гарсан
# (+106R / 789 арилжаа, 6 хагас жилийн 5-д ашигтай, зардал 3 дахин нэмэхэд ч ашигтай).
#   Чиг эргэх лаа хаагдахад, зөвхөн 200 өдрийн SMA-ийн чиглэлд орно. SL = тэр үеийн Supertrend шугам.
#   Supertrend эсрэг эргэхэд (аль ч чиглэлд) гарна. 240 лаанаас удаан бол хаана.
ST = {"atr": 10, "factor": 3.0, "hold": 240, "fresh_bars": 2}
# 🧪 config-д "st_trend": "4h_ema50" гэвэл 200 өдрийн оронд 4 цагийн чигийг ашиглана: хамгийн сүүлд хаагдсан
# 4 цагийн лааны хаалт EMA50-аас дээр бол зөвхөн BUY, доор бол зөвхөн SELL. BTC/ETH-ийн 15 минутад 2.5 жилд
# 200 өдрийн шүүлтүүрээс илүү гарсан (BTC +72R 6/6 үе, ETH +104R 5/6), гэхдээ спред/шимтгэлд маш мэдрэмтгий.
H4_EMA = 50

# 📅 Day арилжаа (config-д хослол дээр "day": true, одоогоор зөвхөн алт). Swing дохиог өөрчлөхгүй: IC Markets-ийн
# алтны сесс (серверийн цаг 01:02–23:59, сервер = GMT+2, АНУ-ын зуны цагаар GMT+3) дотор, серверийн 23:00-аас өмнө
# гарсан SMC / VP / Supertrend дохиог «day-д тохиромжтой» гэж тэмдэглээд, серверийн 23:45 (өдрийн хаалт, swap-аас
# өмнө) хүртэл хаагдаагүй бол «📅 Day хаах» мэдэгдэл илгээнэ. Үр дүнг "_d" нэрээр тусад нь тоолно.
DAY = {"open_srv": 1.05, "last_entry_srv": 23.0, "close_srv": 23.75}

# ⚡ Scalp · AMD (Consolidation → Manipulation → Distribution, ICT Power of 3) — алт, 5 минут, 🧪 туршилт.
# KhulegScalp чатад (/scalp үүрэгтэй) л илгээнэ. Нью-Йоркийн цагаар:
#   1) Consolidation: 02:00–07:00-ийн 5 минутын лаануудын дээд/доод цэг (хүрээ)
#   2) Manipulation: 07:00–11:00-д үнэ хүрээний нэг талыг цоолоод (sweep) 5 минутын лаа буцаж хүрээн дотор хаагдвал
#   3) Эсрэг тийш Market, зөвхөн 200 өдрийн чигийн дагуу. SL = цоолсон оргил + 0.1 ATR, TP = хүрээний дунд (≤ 2R).
#   Өдөрт ганц (эхний) боломж. 6 цагт эсвэл IC-ийн өдрийн хаалтад (аль түрүүлэх) хүрэхгүй бол хаана.
# Шинэ хувилбар: sweep/reclaim дараа 3 хаагдсан M5 лаанд чиглэлийн баталгаа хүлээнэ.
# Баталгааны close шинэ Entry; анхны SL, хугацаа хэвээр; TP зай дээд тал нь $6.
# Алтны AMD нь Telegram-д илгээхгүй, зөвхөн shadow бүртгэлд (2026-11-21): IC MT5-ийн 38 сарын replay-д
# зардлын дараа −5R…−50R, жил бүр сөрөг; 39 зах зээлийн 38-д сөрөг. Буцааж асаахад "telegram": True.
# 2026-12-05: хэрэглэгчийн хүсэлтээр Scalp чатад дахин илгээв (shadow 4/4 TP, 0.01 лотоор +$22).
# Shadow болгох бол "telegram": False.
AMD = {"telegram": True, "rng": (2, 7), "man": (7, 11), "sl_buf_atr": 0.1, "max_r_atr": 6.0, "min_tp_r": 0.5, "tp_cap_r": 2.0,
       "hold": 72, "fresh_bars": 2}


# 🧪 VA 80% (Market Profile-ийн «80%-ийн дүрэм») — алт, 15 минут, туршилт. Хоёр чиглэлд (200 өдрийн шүүлтүүргүй).
#   1) Өмнөх арилжааны өдрийн (22:00 UTC-ээс) PAXG 1 цагийн лаанаас Value Area (VP-тэй ижил value_area)
#   2) Өнөөдөр 15 минутын лаа VA-гаас гадна хаагдсаны дараа буцаж 2 лаа дараалан VA дотор хаагдвал эсрэг тийш Market
#   3) SL = гадагш гарсан хамгийн хол цэг + 0.1 ATR(14), TP = VA-ийн нөгөө ирмэг (доороос орвол VAH, дээрээс бол VAL)
#   4) Эрсдэл ≤ 3 ATR, TP ≥ 0.5R. Өдөрт ганц (эхний) боломж. Арилжааны өдрийн төгсгөл / IC-ийн өдрийн хаалтаар хаана.
# 2021-04 – 2026-10 PAXG (1 минутын дарааллаар, IC Raw зардлаар): +14R / 687 арилжаа; 2021–2023 −17R, 2023-10-аас +31R,
# сүүлийн 12 сар +37R / 88. Чиг сул, савлагаатай зах зээлд ажилладаг (VP-ийн эсрэг горим).
VA80_STEP_MS = 15 * 60_000
VA80 = {"need": 2, "sl_buf_atr": 0.1, "max_r_atr": 3.0, "min_tp_r": 0.5, "fresh_bars": 2,
        "early_fresh_ms": 120_000}


_NY_TZ = None


def ny_time(t_ms):
    global _NY_TZ
    if _NY_TZ is None:
        from zoneinfo import ZoneInfo
        _NY_TZ = ZoneInfo("America/New_York")
    return datetime.fromtimestamp(t_ms / 1000, _NY_TZ)


def srv_offset_ms(t_ms):
    """IC Markets серверийн цагийн UTC-ээс зөрүү: Нью-Йорк + 7 цаг (GMT+2 өвөл / GMT+3 зун)."""
    try:
        from zoneinfo import ZoneInfo
        ny = datetime.fromtimestamp(t_ms / 1000, ZoneInfo("America/New_York")).utcoffset().total_seconds()
        return int((ny + 7 * 3600) * 1000)
    except Exception:  # noqa: BLE001
        return 2 * 3600000


def day_cut(t_ms):
    """Дохионы цаг day цонхонд багтвал тэр серверийн өдрийн хаах мөчийг (ms), үгүй бол None буцаана."""
    off = srv_offset_ms(t_ms)
    ts = t_ms + off
    day0 = ts // 86400000 * 86400000
    hr = (ts - day0) / 3600000
    if DAY["open_srv"] <= hr < DAY["last_entry_srv"]:
        return day0 - off + int(DAY["close_srv"] * 3600000)
    return None


def add_day_line(msg, cut, limit=False, scalp=False):
    """Дохионы мэдэгдэлд 📅 Day (scalp=True бол ⚡ Scalp) мөрийг (график холбоосын өмнө) нэмнэ."""
    lines = msg.split("\n")
    if scalp:
        note = (f"⚡ Scalp: {fmt_time(cut)[-5:]} (IC Markets-ийн өдрийн хаалт) хүртэл TP/SL-д хүрэхгүй бол бот "
                "«Scalp хаах» мэдэгдэл илгээнэ.")
    else:
        note = (f"📅 Day арилжаа: {fmt_time(cut)[-5:]} (IC Markets-ийн өдрийн хаалт, swap-аас өмнө) хүртэл хаагдаагүй бол "
                "бот «Day хаах» мэдэгдэл илгээнэ. Swing-ээр барих бол үргэлжлүүлж болно.")
    if limit:
        note += " Limit тэр хүртэл биелэхгүй бол цуцална." if scalp else " Limit тэр хүртэл биелэхгүй бол day-д цуцална."
    return "\n".join(lines[:-3] + [note] + lines[-3:])

# 🧪 DTC (DTC Trading Club индикаторын нийтэлсэн тайлбараар хуулбарласан) — туршилтын дохио.
#   EMA 30/35/40/45/50/60 бүгд дарааллаар жагсахад (саармаг/эсрэгээс) орно.
#   ATR(14) нь өмнөх 50 лааны дунджаас бага бол алгасна. Зөвхөн 200 өдрийн чигийн дагуу.
#   SL = сүүлийн 10 лааны хамгийн нам/өндөр цэг, TP = 2R. Алтны 15 минутад 3 жилд +27R (159 арилжаа).
DTC = {"emas": (30, 35, 40, 45, 50, 60), "atr_avg": 50, "atr_mult": 1.0, "sl_bars": 10, "tp_r": 2.0,
       "min_risk_atr": 0.2, "hold": 500, "fresh_bars": 2}

# ⚠️ Чигийн эсрэг дохио (config: "counter_trend": true). Хэрэглэгчийн хүсэлтээр VP, SMC, DTC, Supertrend-ийн
# 200 өдрийн чигийн ЭСРЭГ дохиог тусад нь тэмдэглэж илгээнэ. 3 жилийн туршилтаар 5 арга бүгдэд алдагдалтай
# гарсан (ялалт 27–34%) тул үр дүнг тайланд тусад нь тоолж, бодит байдлаар шалгана.
CT_HEAD = "⚠️ ЧИГИЙН ЭСРЭГ · туршилт"
CT_NOTE = ("⚠️ 200 өдрийн чигийн эсрэг дохио. 3 жилийн туршилтаар энэ төрлийн дохио алдагдалтай гарсан "
           "(ялалт ~30%). Мөнгө тавихгүйгээр ажиглана уу.")
# 2026-12-08: алтны VP-ийн эсрэг дохиог TP 3R-ээр (үндсэн VP-тэй ижил) Scalp чатад туршина ("vp_ct_scalp").
# BOSFib docs/research/gold-vp-tuning-20261121: 200 өдрийн шүүлтүүргүй 3R-д нэмэгдсэн эсрэг арилжаа ≈ +0.05R.
CT_NOTE_VP = ("⚠️ 200 өдрийн чигийн эсрэг VP. 3 жилийн туршилтаар ийм дохио дунджаар ≈ 0R гарсан "
              "(ашиг ч, алдагдал ч бараг үгүй). Мөнгө тавихгүйгээр ажиглана уу.")



# XAUUSD sizing convention: 100 oz per lot.
DEFAULT_GOLD_LOTS = 0.01
GOLD_LOTS = DEFAULT_GOLD_LOTS


def lot_size(pair_key, entry, sl):
    if pair_key == "XAUUSD" and entry is not None and sl is not None and entry != sl:
        return GOLD_LOTS
    return None


def gold_lot_line(lots, entry, sl):
    loss = lots * 100 * abs(entry - sl)
    return f"💵 {lots:.2f} лот · SL хүрвэл ≈ −${loss:.2f} (зардлын өмнө)"


def lot_lines(pair_key, entry, sl):
    lots = lot_size(pair_key, entry, sl)
    return [gold_lot_line(lots, entry, sl)] if lots is not None else []


def trend_line(d, ct=False, kind="sma"):
    t = -d if ct else d
    name = f"4 цагийн чиг (EMA{H4_EMA})" if kind == "4h_ema50" else "200 өдрийн чиг"
    return f"{name}: {'өсөх ↑' if t == 1 else 'буурах ↓'}" + (" · дохио ЭСРЭГ чиглэлд" if ct else "")

# src: "bn" = Binance (түлхүүргүй), "td" = Twelve Data. td_alt = Binance ажиллахгүй үед нөөц.
PAIRS = {
    # weekend_closed: Binance-ийн XAUT амралтаар ч арилждаг тул брокерын алтны графиктай тааруулж амралтын лааг хасна
    "XAUUSD": {"name": "Алт XAU/USD", "src": "bn", "sym": "XAUTUSDT", "td_alt": "XAU/USD", "tv": "OANDA:XAUUSD", "dec": 2,
               "weekend_closed": True},
    "EURUSD": {"name": "EUR/USD", "src": "td", "sym": "EUR/USD", "tv": "OANDA:EURUSD", "dec": 5},
    "USDJPY": {"name": "USD/JPY", "src": "td", "sym": "USD/JPY", "tv": "OANDA:USDJPY", "dec": 3},
    "AUDUSD": {"name": "AUD/USD", "src": "td", "sym": "AUD/USD", "tv": "OANDA:AUDUSD", "dec": 5},
    "AUDCAD": {"name": "AUD/CAD", "src": "td", "sym": "AUD/CAD", "tv": "OANDA:AUDCAD", "dec": 5},
    "CADJPY": {"name": "CAD/JPY", "src": "td", "sym": "CAD/JPY", "tv": "OANDA:CADJPY", "dec": 3},
    # NASDAQ 100: QQQ ETF-ийн үнээр тооцно (Twelve Data). Брокерын NAS100-ийн нэгж өөр тул SL-ийг хувиар өгнө.
    "NAS100": {"name": "NASDAQ 100", "src": "td", "sym": "QQQ", "tv": "NASDAQ:QQQ", "dec": 2, "pct": True,
               "us_hours": True},
    # Мөнгө: Twelve Data-ийн үнэгүй багцад түүхий эд байхгүй тул Yahoo-ийн мөнгөний фьючерс (SI=F)-ээс 15 минут тутам татна.
    # quiet: туршилтын хослол тул үнэ татаж чадахгүй бол Telegram-аар анхааруулахгүй (логт л бичнэ)
    "XAGUSD": {"name": "Мөнгө XAG/USD", "src": "yf", "sym": "SI=F", "tv": "OANDA:XAGUSD", "dec": 3, "td_every": 15,
               "quiet": True},
    # Solana: Binance (24/7). Volume Profile-ийн үнийн алхам тогтмол 0.04$ (туршилттай ижил) (үнээс хамаарч хөдөлбөл Value Area
    # шалгалт бүрт бага зэрэг өөрчлөгдөж, нэг өдөрт хоёр дохио гарах алдаа гарсан)
    "SOLUSD": {"name": "Solana SOL/USD", "src": "bn", "sym": "SOLUSDT", "tv": "BINANCE:SOLUSDT", "dec": 2,
               "vp_step": 0.04},
    "ETHUSD": {"name": "ETH/USD", "src": "bn", "sym": "ETHUSDT", "td_alt": "ETH/USD", "tv": "BINANCE:ETHUSDT", "dec": 2},
    "BTCUSD": {"name": "Bitcoin BTC/USD", "src": "bn", "sym": "BTCUSDT", "tv": "BINANCE:BTCUSDT", "dec": 2},
    # USD/CAD: Yahoo (CAD=X), Twelve Data-ийн лимит хэрэглэхгүй. 🧪 туршилт тул алдааг Telegram-аар мэдэгдэхгүй.
    "USDCAD": {"name": "USD/CAD", "src": "yf", "sym": "CAD=X", "tv": "OANDA:USDCAD", "dec": 5, "td_every": 5,
               "quiet": True},
}

# (секунд, Binance, Twelve Data, TradingView, монгол нэр)
TF = {
    "1m": (60, "1m", "1min", "1", "1 минут"),
    "5m": (300, "5m", "5min", "5", "5 минут"),
    "15m": (900, "15m", "15min", "15", "15 минут"),
    "30m": (1800, "30m", "30min", "30", "30 минут"),
    "1h": (3600, "1h", "1h", "60", "1 цаг"),
    "4h": (14400, "4h", "4h", "240", "4 цаг"),
    "1d": (86400, "1d", "1day", "D", "1 өдөр"),
}

BN_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]
NAN = float("nan")


class DataError(Exception):
    pass


# ---------------------------------------------------------------- HTTP

def http_json(url, data=None, timeout=20):
    body = None
    headers = {"User-Agent": "signal-bot/1.0"}
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


# ---------------------------------------------------------------- Өгөгдөл

# Binance-ийн алтны токен (XAUT, PAXG) брокерын XAU/USD-ээс хэдэн доллараар зөрдөг (2026-10-30: XAUT ≈ +2…5$).
# Twelve Data-ийн XAU/USD спот үнээр зөрүүг 10 минут тутам хэмжээд лааны үнээс хасна → дохионы түвшин IC-ийн үнэтэй таарна.
BASIS = {}


def stamp_basis(P, bars):
    """Дохионы түвшинг (entry/SL/TP) аль basis-ээр тооцсоныг дохион дээр хадгална. SMC (smc_frozen), AMD-тэй ижил
    зарчим: зөрүү дараа нь өөрчлөгдөхөд хадгалсан түвшинтэй харьцуулах лааг тэр үеийн basis руу буцааж шилжүүлнэ."""
    last = bars[-1] if bars else {}
    pb = last.get("_basis")
    if P is not None and last.get("_source") and isinstance(pb, (int, float)) and math.isfinite(pb):
        P["_source"], P["_basis"] = last["_source"], pb
    return P


def rebase(bars, P):
    """Хадгалсан дохионы түвшинтэй харьцуулахын тулд лааг дохио гарах үеийн basis руу шилжүүлнэ.
    _basis-гүй хуучин бичлэг, эсвэл өөр эх үүсвэрийн лаа (жишээ нь Twelve Data-ийн нөөц — аль хэдийн спот үнэ)-г
    өөрчлөхгүй буцаана."""
    pb = (P or {}).get("_basis")
    if not isinstance(pb, (int, float)) or not math.isfinite(pb):
        return bars
    out = []
    for b in bars:
        bb = b.get("_basis")
        if (b.get("_source") != P.get("_source") or not isinstance(bb, (int, float)) or not math.isfinite(bb)
                or bb == pb):
            out.append(b)
            continue
        x = dict(b)
        for k in ("o", "h", "l", "c"):
            if k in x:
                x[k] = b[k] + bb - pb
        out.append(x)
    return out


BASIS_KEYS = ("_source", "_basis")


def fetch_binance(sym, tf):
    last_err = None
    off = BASIS.get(sym, 0.0)
    for host in BN_HOSTS:
        try:
            snapshot_at = int(time.time() * 1000)
            rows = http_json(f"{host}/api/v3/klines?symbol={sym}&interval={TF[tf][1]}&limit=1000")
            return [{"h": float(r[2]) - off, "l": float(r[3]) - off, "c": float(r[4]) - off, "ct": int(r[6]),
                     "v": float(r[5]), "o": float(r[1]) - off,
                     "_taker_buy": r[9] if len(r) > 9 else None,
                     "_source": f"binance:{sym}", "_basis": off, "_snapshot_at": snapshot_at} for r in rows]
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise DataError(f"Binance {sym}: {last_err}")


def gold_basis(last_fetch, minute, td_key):
    """XAUT, PAXG − спот XAU/USD зөрүү ($). 10 минут тутам хэмжиж, хуучинтайгаа дундажлана. Алдаа гарвал хуучныг хэрэглэнэ."""
    hit = last_fetch.get("gold_basis")
    if hit and minute - hit["minute"] < 10:
        return hit
    if not td_key:
        return hit or {}
    try:
        spot = float(http_json(f"https://api.twelvedata.com/price?symbol=XAU/USD&apikey={td_key}")["price"])
        new = {"minute": minute, "spot": spot}
        for sym in ("XAUTUSDT", "PAXGUSDT"):
            px = None
            for host in BN_HOSTS:
                try:
                    px = float(http_json(f"{host}/api/v3/ticker/price?symbol={sym}")["price"])
                    break
                except Exception:  # noqa: BLE001
                    continue
            if px is None:
                continue
            b = px - spot
            if abs(b) > spot * 0.01:   # 1%-иас их зөрүү = буруу хэмжилт
                continue
            old = (hit or {}).get(sym)
            new[sym] = round(b if old is None else 0.5 * old + 0.5 * b, 2)
        print(f"Алтны зөрүү (Binance − спот {spot:.2f}): XAUT {new.get('XAUTUSDT')} · PAXG {new.get('PAXGUSDT')}")
        last_fetch["gold_basis"] = new
        return new
    except Exception as e:  # noqa: BLE001
        print("Алтны зөрүү: хэмжиж чадсангүй", e)
        return hit or {}


def fetch_twelve(sym, tf, key):
    if not key:
        raise DataError(f"{sym}: TWELVEDATA_KEY secret алга")
    q = urllib.parse.urlencode({
        "symbol": sym, "interval": TF[tf][2], "outputsize": 1000,
        "timezone": "UTC", "order": "asc", "apikey": key,
    })
    for attempt in range(2):
        try:
            j = http_json("https://api.twelvedata.com/time_series?" + q)
        except Exception as e:  # noqa: BLE001
            raise DataError(f"Twelve Data {sym}: {e}")
        if isinstance(j, dict) and j.get("status") == "error":
            if j.get("code") == 429 and attempt == 0:
                time.sleep(61)  # минутын лимит, нэг удаа дахин оролдоно
                continue
            raise DataError(f"Twelve Data {sym}: {j.get('message', 'алдаа')}")
        step_ms = TF[tf][0] * 1000
        out = []
        for v in j.get("values", []):
            s = v["datetime"]  # "2026-10-26 12:45:00" эсвэл өдрийн лаанд "2026-10-26"
            t = datetime.strptime(s, "%Y-%m-%d %H:%M:%S" if " " in s else "%Y-%m-%d").replace(tzinfo=timezone.utc)
            open_ms = int(t.timestamp() * 1000)
            out.append({"h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"]), "ct": open_ms + step_ms - 1,
                        "o": float(v["open"])})
        return out
    raise DataError(f"Twelve Data {sym}: лимит")


def fetch_yahoo(sym, tf):
    """Yahoo Finance-ийн цагийн/өдрийн лаа (ct = лаа хаагдах мөч)."""
    rng = {"1h": "60d", "1d": "2y"}.get(tf)
    if not rng:
        raise DataError(f"Yahoo {sym}: {tf} дэмжигдэхгүй")
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?interval={tf}&range={rng}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (signal-bot)"})
        with urllib.request.urlopen(req, timeout=20) as res:
            j = json.loads(res.read().decode())
        r = j["chart"]["result"][0]
        q, ts = r["indicators"]["quote"][0], r["timestamp"]
    except Exception as e:  # noqa: BLE001
        raise DataError(f"Yahoo {sym}: {e}")
    step = TF[tf][0] * 1000
    out = []
    for i, t in enumerate(ts):
        h, l, c = q["high"][i], q["low"][i], q["close"][i]
        if h is None or l is None or c is None or not h > l:
            continue
        o = q["open"][i] if q.get("open") and q["open"][i] is not None else c
        out.append({"h": h, "l": l, "c": c, "ct": t * 1000 + step - 1, "v": float(q["volume"][i] or 0), "o": o})
    return out


def market_open(open_ms):
    """Алт, валютын зах зээл: Нью-Йоркийн цагаар Баасан 17:00-ээс Ням 18:00 хүртэл хаалттай.
    UTC-ээр өвөл Баасан 22:00 – Ням 23:00, зун Баасан 21:00 – Ням 22:00 (АНУ-ын цагийн шилжилтийг автоматаар тусгана).
    Өмнө нь UTC-ийн тогтмол цаг (зуны хуваарь) ашигладаг байсан тул өвөл Баасан гарагийн сүүлийн жинхэнэ цагийг хасаж,
    Ням 22–23 UTC-ийн амралтын өдрийн Binance лааг Даваа гарагийн эхэнд оруулдаг байв."""
    t = ny_time(open_ms)
    wd, hr = t.weekday(), t.hour  # 0 = Даваа
    return not (wd == 5 or (wd == 4 and hr >= 17) or (wd == 6 and hr < 18))


def fetch_bars(pair_key, tf, td_key):
    p = PAIRS[pair_key]
    if p["src"] == "bn":
        try:
            bars = fetch_binance(p["sym"], tf)
        except DataError:
            if p.get("td_alt") and td_key:
                return fetch_twelve(p["td_alt"], tf, td_key)
            raise
        if p.get("weekend_closed") and TF[tf][0] < 86400:
            step = TF[tf][0] * 1000
            bars = [b for b in bars if market_open(b["ct"] + 1 - step)]
        return bars
    if p["src"] == "yf":
        return fetch_yahoo(p["sym"], tf)
    return fetch_twelve(p["sym"], tf, td_key)


def aggregate(bars, step_ms, tf):
    """Жижиг лааг том хугацааны лаа болгон нэгтгэнэ (UTC-ээр зэрэгцүүлнэ). Эхний бүтэн биш лааг хаяна."""
    big = TF[tf][0] * 1000
    out = []
    for b in bars:
        start = (b["ct"] + 1 - step_ms) // big * big
        if out and out[-1]["start"] == start:
            o = out[-1]
            o["h"], o["l"], o["c"] = max(o["h"], b["h"]), min(o["l"], b["l"]), b["c"]
            o["n"] += 1
        else:
            out.append({"start": start, "h": b["h"], "l": b["l"], "c": b["c"], "ct": start + big - 1, "n": 1})
    if out and out[0]["n"] < big // step_ms:
        out = out[1:]
    return [{"h": o["h"], "l": o["l"], "c": o["c"], "ct": o["ct"]} for o in out]


# ---------------------------------------------------------------- Индикатор (TradingView-ийн томьёо)

def ema(src, length):
    out = [NAN] * len(src)
    a = 2 / (length + 1)
    start = next((i for i, v in enumerate(src) if not math.isnan(v)), None)
    if start is None:
        return out
    s = 0.0
    for i in range(start, len(src)):
        k = i - start
        if k < length - 1:
            s += src[i]
        elif k == length - 1:
            s += src[i]
            out[i] = s / length
        else:
            out[i] = a * src[i] + (1 - a) * out[i - 1]
    return out


def rma(src, length):
    out = [NAN] * len(src)
    start = next((i for i, v in enumerate(src) if not math.isnan(v)), None)
    if start is None:
        return out
    s = 0.0
    for i in range(start, len(src)):
        k = i - start
        if k < length - 1:
            s += src[i]
        elif k == length - 1:
            s += src[i]
            out[i] = s / length
        else:
            out[i] = (out[i - 1] * (length - 1) + src[i]) / length
    return out


def rsi(c, length):
    up = [NAN] + [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    dn = [NAN] + [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    u, d = rma(up, length), rma(dn, length)
    out = []
    for uv, dv in zip(u, d):
        if math.isnan(uv):
            out.append(NAN)
        elif dv == 0:
            out.append(100.0)
        elif uv == 0:
            out.append(0.0)
        else:
            out.append(100 - 100 / (1 + uv / dv))
    return out


def atr(bars, length):
    tr = []
    for i, b in enumerate(bars):
        if i == 0:
            tr.append(b["h"] - b["l"])
        else:
            pc = bars[i - 1]["c"]
            tr.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
    return rma(tr, length)


def macd(c):
    e12, e26 = ema(c, 12), ema(c, 26)
    line = [a - b for a, b in zip(e12, e26)]
    return line, ema(line, 9)


# ---------------------------------------------------------------- Дохио

def analyze(bars, now_ms):
    n = len(bars)
    c = [b["c"] for b in bars]
    eF, eS, eT = ema(c, RULES["fast"]), ema(c, RULES["slow"]), ema(c, RULES["trend"])
    r, a = rsi(c, RULES["rsi"]), atr(bars, RULES["atr"])
    mline, msig = macd(c)
    last_closed = n - 1 if bars[-1]["ct"] < now_ms else n - 2
    tr = None
    for i in range(1, n):
        sig = 0
        vals = (eF[i], eS[i], eT[i], r[i], a[i], eF[i - 1], eS[i - 1], mline[i], msig[i])
        if i <= last_closed and not any(math.isnan(v) for v in vals):
            if eF[i] > eS[i] and eF[i - 1] <= eS[i - 1] and r[i] > 50 and c[i] > eT[i] and mline[i] > msig[i]:
                sig = 1
            elif eF[i] < eS[i] and eF[i - 1] >= eS[i - 1] and r[i] < 50 and c[i] < eT[i] and mline[i] < msig[i]:
                sig = -1
        if sig:
            risk = a[i] * RULES["sl_mult"]
            tr = {
                "dir": sig, "idx": i, "time": bars[i]["ct"] + 1, "entry": c[i], "atr": a[i],
                "sl": c[i] - sig * risk, "tp1": c[i] + sig * risk,
                "tp": c[i] + sig * risk * RULES["tp_r"], "tp3": c[i] + sig * risk * 3,
                "hit_tp1": False, "result": "open",
            }
        elif tr and tr["result"] == "open":
            b, d = bars[i], tr["dir"]
            if (b["h"] >= tr["tp1"]) if d == 1 else (b["l"] <= tr["tp1"]):
                tr["hit_tp1"] = True
            if (b["l"] <= tr["sl"]) if d == 1 else (b["h"] >= tr["sl"]):
                tr["result"] = "sl"
            elif (b["h"] >= tr["tp3"]) if d == 1 else (b["l"] <= tr["tp3"]):
                tr["result"] = "tp3"

    price, atr_now = c[-1], a[-1]
    if not tr:
        return {"action": "wait", "price": price, "last": None}
    move = (price - tr["entry"]) * tr["dir"] / atr_now if atr_now > 0 else 0.0
    bars_since = (n - 1) - tr["idx"]
    fresh = (tr["result"] == "open" and not tr["hit_tp1"] and abs(move) <= RULES["chase_atr"]
             and bars_since <= RULES["max_bars"])
    action = ("buy" if tr["dir"] == 1 else "sell") if fresh else "wait"
    return {"action": action, "price": price, "last": tr}


# ---------------------------------------------------------------- Limit захиалга

def limit_order(bars, tr, now_ms, step_ms):
    """Дохионоос Limit захиалга тооцоолж, одоогийн төлөвийг буцаана.

    status: pending (хүлээгдэж буй), filled (биелсэн), expired (хугацаа дууссан),
            tp (TP хүрсэн), sl (SL цохисон)
    """
    d, risk_atr = tr["dir"], tr["atr"]
    limit = tr["entry"] - d * risk_atr * RULES["limit_atr"]
    sl = limit - d * risk_atr * RULES["sl_mult"]
    tp = limit + d * risk_atr * RULES["sl_mult"] * RULES["tp_r"]
    expires = tr["time"] + RULES["limit_bars"] * step_ms
    order = {"limit": limit, "sl": sl, "tp": tp, "expires": expires,
             "status": "pending", "fill_time": None, "close_time": None}

    i0 = tr["idx"] + 1
    for i in range(i0, len(bars)):
        b = bars[i]
        bar_open = b["ct"] + 1 - step_ms
        if order["status"] == "pending":
            if bar_open >= expires:
                order["status"] = "expired"
                break
            touched = b["l"] <= limit if d == 1 else b["h"] >= limit
            if not touched:
                continue
            order["status"] = "filled"
            order["fill_time"] = max(bar_open, tr["time"])
        # биелсэн лаанаас эхлэн SL/TP шалгана (нэг лаанд хоёулаа бол SL гэж үзнэ)
        hit_sl = b["l"] <= sl if d == 1 else b["h"] >= sl
        hit_tp = b["h"] >= tp if d == 1 else b["l"] <= tp
        if hit_sl:
            order["status"], order["close_time"] = "sl", b["ct"] + 1
            break
        if hit_tp:
            order["status"], order["close_time"] = "tp", b["ct"] + 1
            break
    if order["status"] == "pending" and now_ms >= expires:
        order["status"] = "expired"
    return order


# ---------------------------------------------------------------- SMC

def smc_structure(bars, last_closed):
    """Swing high/low-ийг тодорхойлж бүх бүтцийн эвдрэлийг (BOS/CHoCH) болон лаа бүрийн чигийг буцаана."""
    k = SMC["swing"]
    sh = sl_ = None          # {"price", "idx", "broken"}
    trend, events, trends = 0, [], [0] * len(bars)
    for i in range(last_closed + 1):
        j = i - k
        if j >= k:
            hj, lj = bars[j]["h"], bars[j]["l"]
            win = bars[j - k:i + 1]
            if hj >= max(b["h"] for b in win):
                sh = {"price": hj, "idx": j, "broken": False}
            if lj <= min(b["l"] for b in win):
                sl_ = {"price": lj, "idx": j, "broken": False}
        c = bars[i]["c"]
        if sh and not sh["broken"] and c > sh["price"]:
            kind = "CHoCH" if trend == -1 else "BOS"
            seg = range(sh["idx"] + 1, i + 1)
            ob = min(seg, key=lambda x: bars[x]["l"])
            events.append({"dir": 1, "kind": kind, "idx": i, "level": sh["price"], "level_idx": sh["idx"], "ob": ob})
            sh["broken"], trend = True, 1
        elif sl_ and not sl_["broken"] and c < sl_["price"]:
            kind = "CHoCH" if trend == 1 else "BOS"
            seg = range(sl_["idx"] + 1, i + 1)
            ob = max(seg, key=lambda x: bars[x]["h"])
            events.append({"dir": -1, "kind": kind, "idx": i, "level": sl_["price"], "level_idx": sl_["idx"], "ob": ob})
            sl_["broken"], trend = True, -1
        trends[i] = trend
    return events, trends


def htf_trend_fn(htf_bars, now_ms):
    """Том хугацааны бүтцийн чигийг t мөчид (тэр үед хаагдсан сүүлийн лаагаар) буцаах функц."""
    n = len(htf_bars)
    last_closed = n - 1 if htf_bars[-1]["ct"] < now_ms else n - 2
    _, trends = smc_structure(htf_bars, last_closed)
    closes = [b["ct"] for b in htf_bars[:last_closed + 1]]

    def at(t):
        lo, hi = 0, len(closes)
        while lo < hi:
            mid = (lo + hi) // 2
            if closes[mid] < t:
                lo = mid + 1
            else:
                hi = mid
        return trends[lo - 1] if lo > 0 else 0
    return at


def smc_setup(bars, now_ms, step_ms, kinds=("BOS", "CHoCH"), htf=None, min_risk=0.0, hours=None):
    """Шүүлтүүрт таарсан хамгийн сүүлийн бүтцийн эвдрэлээс SMC оролтын санаа гаргаж, төлөвийг нь буцаана.

    Өсөх эвдрэл: хаалт сүүлийн swing high-аас дээш гарна. Order Block = swing high-аас эвдрэл хүртэлх
    хамгийн нам ёроолтой лаа. Limit оролт = OB-ийн дээд хил (OB өндөр бол дунд), SL = OB-ийн доор.
    Буурах эвдрэл нь эсрэгээрээ. kinds: аль төрлийн эвдрэлийг авах; htf: том хугацааны чигийн функц;
    hours: [эхлэх, дуусах) UTC цаг — эвдрэлийн лаа энэ хүрээнээс гадуур хаагдсан бол тэр бүтцийг алгасна.
    """
    n = len(bars)
    a = atr(bars, RULES["atr"])
    last_closed = n - 1 if bars[-1]["ct"] < now_ms else n - 2
    events, _ = smc_structure(bars, last_closed)
    event = None
    for ev in reversed(events):
        if ev["kind"] not in kinds:
            continue
        if htf and htf(bars[ev["idx"]]["ct"] + 1) != ev["dir"]:
            continue
        if hours and not smc_hours_ok(bars[ev["idx"]]["ct"] + 1, hours):
            continue
        event = ev
        break
    if not event or math.isnan(a[event["idx"]]):
        return None

    d, ob, ev_atr = event["dir"], bars[event["ob"]], a[event["idx"]]
    ob_lo, ob_hi = ob["l"], ob["h"]
    tall = (ob_hi - ob_lo) > SMC["ob_max_atr"] * ev_atr
    if d == 1:
        entry = (ob_lo + ob_hi) / 2 if tall else ob_hi
        stop = ob_lo - SMC["sl_buf_atr"] * ev_atr
    else:
        entry = (ob_lo + ob_hi) / 2 if tall else ob_lo
        stop = ob_hi + SMC["sl_buf_atr"] * ev_atr
    risk = abs(entry - stop)
    target = entry + d * risk * SMC["tp_r"]

    # Үнэ дүүргээгүй хамгийн сүүлийн FVG (эвдрэлийн хөл дотор)
    fvg = None
    for x in range(max(2, event["ob"]), event["idx"] + 1):
        if d == 1 and bars[x]["l"] > bars[x - 2]["h"]:
            fvg = (bars[x - 2]["h"], bars[x]["l"])
        if d == -1 and bars[x]["h"] < bars[x - 2]["l"]:
            fvg = (bars[x]["h"], bars[x - 2]["l"])

    setup = {
        "dir": d, "kind": event["kind"], "time": bars[event["idx"]]["ct"] + 1,
        "level": event["level"], "level_time": bars[event["level_idx"]]["ct"] + 1,
        "ob": (ob_lo, ob_hi), "ob_mid": tall, "fvg": fvg, "ob_time": ob["ct"] + 1,
        "entry": entry, "sl": stop, "tp": target,
        "expires": bars[event["idx"]]["ct"] + 1 + SMC["valid_bars"] * step_ms,
        "status": "pending", "fill_time": None, "close_time": None,
    }
    # min_risk (үнийн нэгжээр): 5 минутад SL хэт ойр бол спред/шимтгэл ашгийг иднэ (туршилтаар алтанд $4)
    if not (SMC["min_risk_atr"] * ev_atr <= risk <= SMC["max_risk_atr"] * ev_atr) or risk < min_risk:
        setup["status"] = "skip"
        return setup

    for i in range(event["idx"] + 1, n):
        b = bars[i]
        bar_open = b["ct"] + 1 - step_ms
        if setup["status"] == "pending":
            if bar_open >= setup["expires"]:
                setup["status"] = "expired"
                break
            if not (b["l"] <= entry if d == 1 else b["h"] >= entry):
                continue
            setup["status"], setup["fill_time"] = "filled", bar_open
            # Биелсэн лаанд зөвхөн SL-ийг шалгана: OHLC-оос TP нь оролтын өмнө үү, дараа уу гэдгийг мэдэх боломжгүй
            # (жишээ нь эхлээд TP хүртэл өсөөд дараа нь оролт руу буусан бол позиц нээлттэй хэвээр). TP-г дараагийн лаанаас.
            if b["l"] <= stop if d == 1 else b["h"] >= stop:
                setup["status"], setup["close_time"] = "sl", b["ct"] + 1
                break
            continue
        if b["l"] <= stop if d == 1 else b["h"] >= stop:
            setup["status"], setup["close_time"] = "sl", b["ct"] + 1
            break
        if b["h"] >= target if d == 1 else b["l"] <= target:
            setup["status"], setup["close_time"] = "tp", b["ct"] + 1
            break
    if setup["status"] == "pending" and now_ms >= setup["expires"]:
        setup["status"] = "expired"
    return setup


# ---------------------------------------------------------------- Volume Profile + 200 өдрийн чиг

def day_key(b, step_ms):
    """Арилжааны өдөр 22:00 UTC (Монголын 06:00)-д солигдоно."""
    return (b["ct"] + 1 - step_ms + 2 * 3600000) // 86400000


def value_area(bars, step=None):
    """Эзэлхүүний профайл → POC, Value Area (VP['va'] хувь)."""
    step, vol = (step or VP["step"]), {}
    for b in bars:
        lo, hi = math.floor(b["l"] / step), math.floor(b["h"] / step)
        for k in range(lo, hi + 1):
            vol[k] = vol.get(k, 0) + b.get("v", 1.0) / (hi - lo + 1)
    if not vol:
        return None
    keys = sorted(vol)
    poc = max(keys, key=vol.get)
    total = sum(vol.values())
    lo = hi = keys.index(poc)
    acc = vol[poc]
    while acc < VP["va"] * total and (lo > 0 or hi < len(keys) - 1):
        up = vol[keys[hi + 1]] if hi < len(keys) - 1 else -1
        dn = vol[keys[lo - 1]] if lo > 0 else -1
        if up >= dn:
            hi += 1
            acc += up
        else:
            lo -= 1
            acc += dn
    return {"poc": (poc + 0.5) * step, "vah": (keys[hi] + 1) * step, "val": keys[lo] * step}


def sma_trend_fn(daily):
    """t хугацаанаас өмнө хаагдсан өдрүүдийн хаалтыг SMA200-тай харьцуулна: +1 дээр, -1 доор, 0 мэдээлэл дутуу."""
    n = VP["sma"]
    cts = [b["ct"] for b in daily]
    sig = []
    for i, b in enumerate(daily):
        if i < n - 1:
            sig.append(0)
            continue
        m = sum(x["c"] for x in daily[i - n + 1:i + 1]) / n
        sig.append(1 if b["c"] > m else -1)

    def f(t):
        k = bisect.bisect_left(cts, t) - 1
        return sig[k] if k >= 0 else 0
    return f


def vp_signal(bars, daily, now_ms, step_ms, side=1, step=None, tp_r=None):
    """Сүүлийн 2 арилжааны өдрийн VP дохионоос хамгийн сүүлийнхийг буцаана (өдөрт зөвхөн эхний эвдрэл).
    side=1: 200 өдрийн чигийн дагуух, side=-1: чигийн эсрэг дохио."""
    tp_r = VP["tp_r"] if tp_r is None else tp_r
    closed = [b for b in bars if b["ct"] < now_ms]
    a = atr(closed, RULES["atr"])
    trend = sma_trend_fn(daily)
    days = {}
    for i, b in enumerate(closed):
        days.setdefault(day_key(b, step_ms), []).append(i)
    ks = sorted(days)
    found = None
    for p, q in zip(ks[-3:-1], ks[-2:]):
        va = value_area([closed[i] for i in days[p]], step)
        if not va:
            continue
        was_in, cnt, cd = False, 0, 0
        for i in days[q]:
            c = closed[i]["c"]
            if va["val"] < c < va["vah"]:
                was_in, cnt = True, 0
                continue
            if not was_in or math.isnan(a[i]):
                continue
            d = 1 if c >= va["vah"] else -1
            cnt = cnt + 1 if d == cd else 1
            cd = d
            if cnt == VP["need"]:
                t = closed[i]["ct"] + 1
                tr = trend(t)
                if tr == d * side:
                    risk = VP["sl_atr"] * a[i]
                    found = {"dir": d, "time": t, "entry": c, "sl": c - d * risk, "tp": c + d * tp_r * risk,
                             "va": va, "age": len(closed) - 1 - i}
                elif side == 1:
                    print(f"  VP: {'BUY' if d == 1 else 'SELL'} эвдрэл {fmt_time(t)} — 200 өдрийн чигийн эсрэг тул алгасав")
                break
    return found


def vp_outcome(bars, S, now_ms):
    """Оролтын дараах лаагаар (хаагдаагүй одоогийн лааг оруулан) SL / TP / хугацаа дууссан эсэх."""
    d = S["dir"]
    n = 0
    for b in bars:
        if b["ct"] < S["time"]:
            continue
        n += 1
        if (b["l"] <= S["sl"]) if d == 1 else (b["h"] >= S["sl"]):
            return "sl", min(b["ct"], now_ms), S["sl"]
        if (b["h"] >= S["tp"]) if d == 1 else (b["l"] <= S["tp"]):
            return "tp", min(b["ct"], now_ms), S["tp"]
        if n >= VP["hold"] and b["ct"] < now_ms:
            return "time", b["ct"], b["c"]
    return "open", None, None


# ---------------------------------------------------------------- Supertrend + 200 өдрийн чиг

def supertrend(bars):
    """TradingView ta.supertrend(10, 3)-тай ижил. Буцаах: [(чиглэл 1/-1/0, шугам), ...]."""
    a = atr(bars, ST["atr"])
    up = dn = NAN
    dirn = 1
    out = []
    for i, b in enumerate(bars):
        if math.isnan(a[i]):
            out.append((0, NAN))
            continue
        mid = (b["h"] + b["l"]) / 2
        bu, bl = mid + ST["factor"] * a[i], mid - ST["factor"] * a[i]
        pc = bars[i - 1]["c"] if i else b["c"]
        up = bu if (math.isnan(up) or bu < up or pc > up) else up
        dn = bl if (math.isnan(dn) or bl > dn or pc < dn) else dn
        dirn = 1 if b["c"] > up else -1 if b["c"] < dn else dirn
        out.append((dirn, dn if dirn == 1 else up))
    return out


def ema_trend_fn(htf_bars, now_ms, n=H4_EMA):
    """t мөчөөс өмнө хаагдсан сүүлийн том лааны хаалтыг EMA(n)-тай харьцуулна: +1 дээр, -1 доор, 0 мэдээлэл дутуу."""
    closed = [b for b in htf_bars if b["ct"] < now_ms]
    e = ema([b["c"] for b in closed], n)
    cts = [b["ct"] for b in closed]
    sig = [0 if math.isnan(e[i]) else (1 if b["c"] > e[i] else -1) for i, b in enumerate(closed)]

    def f(t):
        k = bisect.bisect_left(cts, t) - 1
        return sig[k] if k >= 0 else 0
    return f


def st_signal(bars, daily, now_ms, side=1, trend=None):
    """200 өдрийн чигийн дагуух (side=-1 бол эсрэг) хамгийн сүүлийн Supertrend эргэлт ба түүний одоогийн төлөв.
    trend өгвөл 200 өдрийн оронд түүгээр шүүнэ (жишээ нь 4 цагийн EMA50)."""
    closed = [b for b in bars if b["ct"] < now_ms]
    st = supertrend(closed)
    trend = trend or sma_trend_fn(daily)
    for i in range(len(st) - 1, 30, -1):
        d = st[i][0]
        if d and st[i - 1][0] and d != st[i - 1][0] and trend(closed[i]["ct"] + 1) == d * side:
            break
    else:
        return None
    P = {"dir": d, "time": closed[i]["ct"] + 1, "entry": closed[i]["c"], "sl": st[i][1],
         "age": len(closed) - 1 - i, "status": "open"}
    P.update(st_outcome(bars, st, P, now_ms))
    return P


def st_outcome(bars, st, P, now_ms):
    """Оролтын дараа: SL (одоогийн хаагдаагүй лааг оруулан), Supertrend эсрэг эргэх, эсвэл хугацаа."""
    d = P["dir"]
    n = 0
    for j, b in enumerate(bars):
        if b["ct"] < P["time"]:
            continue
        n += 1
        if (b["l"] <= P["sl"]) if d == 1 else (b["h"] >= P["sl"]):
            return {"status": "sl", "close_time": min(b["ct"], now_ms), "exit": P["sl"]}
        if b["ct"] >= now_ms:
            break
        if j < len(st) and st[j][0] and st[j][0] != d:
            return {"status": "exit", "close_time": b["ct"] + 1, "exit": b["c"]}
        if n >= ST["hold"]:
            return {"status": "time", "close_time": b["ct"] + 1, "exit": b["c"]}
    return {}


# ---------------------------------------------------------------- ⚡ Scalp · AMD

def amd_signal(bars, daily, now_ms, step_ms=300000):
    """Хаагдсан 5 минутын лаан дээрх хамгийн сүүлийн AMD дохио (200 өдрийн чигийн дагуу) эсвэл None."""
    closed = [b for b in bars if b["ct"] < now_ms]
    if len(closed) < 100:
        return None
    a = atr(closed, 14)
    trend = sma_trend_fn(daily)
    ny = [ny_time(b["ct"] + 1 - step_ms) for b in closed]
    hrs = [t.hour + t.minute / 60 for t in ny]
    (r0, r1), (m0, m1) = AMD["rng"], AMD["man"]
    best = None
    for D in sorted({t.date() for t in ny}):
        R = [i for i in range(len(closed)) if ny[i].date() == D and r0 <= hrs[i] < r1]
        M = [i for i in range(len(closed)) if ny[i].date() == D and m0 <= hrs[i] < m1]
        if len(R) < (r1 - r0) * 12 * 0.8 or not M:
            continue
        hi, lo = max(closed[i]["h"] for i in R), min(closed[i]["l"] for i in R)
        side, ext, ext_t = 0, None, None
        for k in M:
            b = closed[k]
            if side == 0:
                if b["h"] > hi:
                    side, ext, ext_t = 1, b["h"], b["ct"] + 1
                elif b["l"] < lo:
                    side, ext, ext_t = -1, b["l"], b["ct"] + 1
            if not side:
                continue
            if (b["h"] > ext) if side == 1 else (b["l"] < ext):
                ext, ext_t = (b["h"] if side == 1 else b["l"]), b["ct"] + 1
            if (b["c"] - (hi if side == 1 else lo)) * side >= 0:
                continue
            # буцаж хүрээнд хаагдлаа → эсрэг тийш (өдрийн эхний боломж, шүүлтүүрт тэнцэхгүй бол тэр өдөр алгасна)
            d, e, at = -side, b["c"], a[k]
            sl = ext + side * AMD["sl_buf_atr"] * at
            risk, mid = abs(sl - e), (hi + lo) / 2
            if (not math.isnan(at) and 0 < risk <= AMD["max_r_atr"] * at and (mid - e) * d > AMD["min_tp_r"] * risk
                    and trend(b["ct"] + 1) == d):
                t = b["ct"] + 1
                cut = day_cut(t)
                best = {"dir": d, "time": t, "entry": e, "sl": sl, "tp": e + d * min(abs(mid - e), AMD["tp_cap_r"] * risk),
                        "hi": hi, "lo": lo, "ext": ext, "ext_time": ext_t,
                        "r_start": closed[R[0]]["ct"] + 1 - step_ms, "r_end": closed[R[-1]]["ct"] + 1,
                        "limit_time": min(t + AMD["hold"] * step_ms, cut or 10 ** 15),
                        "age": len(closed) - 1 - k, "status": "open", "atr": at}
            break
    if best is None:
        return None
    from amd_confirmation import confirmed_plan
    original_time = best['time']
    plan = dict(best, id=f'amd:{original_time}', direction=best['dir'])
    confirmed, reason = confirmed_plan(plan, closed, [b['ct'] + 1 - step_ms for b in closed])
    if confirmed is None:
        return None
    confirmed['tp'] = confirmed['dir'] * min(confirmed['dir'] * confirmed['tp'], confirmed['dir'] * confirmed['entry'] + 6)
    confirmed['age'] = sum(b['ct'] + 1 > confirmed['time'] for b in closed)
    confirmed['confirmation_version'] = 1
    confirmed['setup_time'] = original_time
    # Save the price frame used for published levels; later basis updates must not move the stop.
    if bars[-1].get('_source') == 'binance:XAUTUSDT':
        confirmed['_source'] = bars[-1]['_source']
        confirmed['_basis'] = bars[-1]['_basis']
    return confirmed


def amd_outcome(bars, P, now_ms):
    """Оролтын дараа: SL, TP (одоогийн хаагдаагүй лааг оруулан), эсвэл хугацаа/өдрийн хаалт."""
    if P.get('confirmation_version') and '_basis' in P:
        adjusted = []
        for b in bars:
            if b.get('_source') != P['_source'] or not math.isfinite(b.get('_basis', float('nan'))):
                raise DataError('AMD tracking source/basis unavailable')
            x = dict(b)
            for k in ('o', 'h', 'l', 'c'):
                x[k] = b[k] + b['_basis'] - P['_basis']
            adjusted.append(x)
        bars = adjusted
    d = P["dir"]
    for b in bars:
        if b["ct"] + 1 <= P["time"]:
            continue
        if (b["l"] <= P["sl"]) if d == 1 else (b["h"] >= P["sl"]):
            return {"status": "sl", "close_time": min(b["ct"], now_ms), "exit": P["sl"]}
        if (b["h"] >= P["tp"]) if d == 1 else (b["l"] <= P["tp"]):
            return {"status": "tp", "close_time": min(b["ct"], now_ms), "exit": P["tp"]}
        if b["ct"] >= now_ms:
            break
        if b["ct"] + 1 >= P["limit_time"]:
            return {"status": "time", "close_time": b["ct"] + 1, "exit": b["c"]}
    return {}


RETEST_MINUTE = 60_000
RETEST_STEP = 5 * RETEST_MINUTE
RETEST_WINDOW = 30 * RETEST_MINUTE
RETEST_HOLD = 6 * 60 * RETEST_MINUTE
RETEST_SOURCE = "binance:XAUTUSDT"


def smc_retest_plan(m15, m5, h1, daily, now_ms, hours):
    """First countertrend M15 BOS after CHoCH and a shallow, closed M5 retest."""
    closed = [b for b in m15 if b["ct"] < now_ms]
    if len(closed) < 60 or not h1 or not m5:
        return None
    if any(series[-1].get("_source") != RETEST_SOURCE for series in (m15, m5, h1)):
        return None
    events, _ = smc_structure(closed, len(closed) - 1)
    if len(events) < 2:
        return None
    prior, event = events[-2:]
    direction = event["dir"]
    bos_time = closed[event["idx"]]["ct"] + 1
    if (event["kind"] != "BOS" or prior["kind"] != "CHoCH" or prior["dir"] != direction
            or not 0 <= now_ms - bos_time < RETEST_WINDOW + 2 * RETEST_MINUTE
            or not smc_hours_ok(bos_time, hours)):
        return None
    if htf_trend_fn(h1, now_ms)(bos_time) != -direction or sma_trend_fn(daily)(bos_time) != -direction:
        return None
    size = atr(closed, RULES["atr"])[event["idx"]]
    if not math.isfinite(size) or size <= 0:
        return None
    level = event["level"]
    expected = bos_time + RETEST_STEP
    for bar in m5:
        t = bar["ct"] + 1
        if t <= bos_time:
            continue
        if t > min(now_ms, bos_time + RETEST_WINDOW):
            break
        if t != expected or bar.get("_snapshot_at", now_ms) < t:
            return None
        expected += RETEST_STEP
        close = bar["c"]
        if direction * (close - level) <= 0:
            return None
        extreme = bar["l"] if direction == 1 else bar["h"]
        if direction * (extreme - level) > 0.25 * size:
            continue
        if not RETEST_MINUTE <= now_ms - t < 2 * RETEST_MINUTE:
            return None
        stop = direction * min(direction * level, direction * extreme) - direction * 0.1 * size
        end = bos_time + RETEST_HOLD
        return stamp_basis({"dir": direction, "bos_time": bos_time, "level": level,
                            "level_time": closed[event["level_idx"]]["ct"] + 1,
                            "time": t, "fill_time": t + RETEST_MINUTE, "sl": stop,
                            "tp": close + 2 * (close - stop), "end": min(end, day_cut(t) or end)}, [bar])
    return None


def smc_retest_entry(plan, minute_bars, now_ms):
    """Reference entry at the next full M1 open, with levels frozen at confirmation."""
    watch = [b for b in minute_bars if plan["time"] <= b["ct"] + 1 - RETEST_MINUTE <= now_ms]
    if len(watch) != 2 or now_ms >= plan["end"]:
        return None
    if any(b.get("_source") != plan.get("_source") or "_basis" not in b for b in watch):
        return None
    confirm, latest = rebase(watch, plan)
    if confirm["ct"] + 1 != plan["fill_time"] or latest["ct"] + 1 - RETEST_MINUTE != plan["fill_time"]:
        return None
    low, high = sorted((plan["sl"], plan["tp"]))
    price = round(latest["o"], PAIRS["XAUUSD"]["dec"])
    if (not round(low, 2) < price < round(high, 2)
            or any(b["l"] <= low or b["h"] >= high for b in (confirm, latest))):
        return None
    return dict(plan, entry=price, status="open")


def smc_retest_outcome(plan, minute_bars, now_ms):
    expected = plan["fill_time"] + RETEST_MINUTE
    for b in rebase(minute_bars, plan):
        close = b["ct"] + 1
        if close < expected:
            continue
        if (close != expected or close > plan["end"] or b.get("_source") != plan.get("_source")
                or "_basis" not in b):
            break
        d = plan["dir"]
        stop = b["l"] <= plan["sl"] if d == 1 else b["h"] >= plan["sl"]
        target = b["h"] >= plan["tp"] if d == 1 else b["l"] <= plan["tp"]
        if stop:
            price = d * min(d * b["o"], d * plan["sl"])
            return {"status": "sl", "exit": price, "close_time": min(now_ms, close)}
        if target:
            return {"status": "tp", "exit": plan["tp"], "close_time": min(now_ms, close)}
        if close == plan["end"] and now_ms >= close and b.get("_snapshot_at", now_ms) >= close:
            return {"status": "time", "exit": b["c"], "close_time": close}
        expected += RETEST_MINUTE
    if now_ms >= plan["end"] + RETEST_MINUTE:
        return {"status": "data_gap", "close_time": plan["end"]}
    return None


def va80_delta(bar):
    """Signed taker volume from this Binance spot kline, in base units."""
    try:
        buy, total = float(bar.get("_taker_buy")), float(bar.get("v"))
    except (TypeError, ValueError):
        return 0.0
    return round(2 * buy - total, 8) if 0 <= buy <= total and math.isfinite(total) else 0.0


def scalp_entry_bound(plan):
    """Last gold price that leaves 1.5R before costs, rounded towards the safe side."""
    stop, target = (Decimal(str(plan[key])) for key in ("sl", "tp"))
    limit = (2 * target + 3 * stop) / 5
    rounding = ROUND_FLOOR if plan["dir"] == 1 else ROUND_CEILING
    return float(limit.quantize(Decimal("0.01"), rounding=rounding))


def scalp_bound_line(plan):
    label = "BUY дээд үнэ" if plan["dir"] == 1 else "SELL доод үнэ"
    bound = scalp_entry_bound(plan)
    line = f"{label} {bound:,.2f} · 1.5R хязгаар (зардлын өмнө)"
    if plan["dir"] * (plan["entry"] - bound) > 0:
        remaining = (plan["tp"] - plan["entry"]) / (plan["entry"] - plan["sl"])
        line += f"\nЖишиг Entry хязгаараас давсан · {remaining:.2f}R үлдсэн."
    return line


def flow_continuation_plan(bars, now_ms):
    """14 prior ranges, an impulse, three inside minutes, a signed breakout and a live quote."""
    if len(bars) < 20:
        return None
    window = bars[-20:]
    prior, impulse, pause, breakout, quote = window[:14], window[14], window[15:18], window[18], window[19]
    trigger = breakout["ct"] + 1
    snapshot = quote.get("_snapshot_at", 0)
    if not (trigger <= snapshot <= now_ms < trigger + RETEST_MINUTE and now_ms - snapshot <= 15_000):
        return None
    basis = quote.get("_basis")
    if not isinstance(basis, (int, float)) or not math.isfinite(basis):
        return None
    for index, b in enumerate(window):
        close = trigger + (index - 18) * RETEST_MINUTE
        if (b["ct"] + 1 != close or b.get("_source") != RETEST_SOURCE or b.get("_basis") != basis
                or (index < 19 and b.get("_snapshot_at", 0) < close)
                or not all(math.isfinite(b[k]) for k in ("o", "h", "l", "c"))
                or not b["l"] <= min(b["o"], b["c"]) <= max(b["o"], b["c"]) <= b["h"]):
            return None
    body = impulse["c"] - impulse["o"]
    if not body or abs(body) < sum(b["h"] - b["l"] for b in prior) / len(prior):
        return None
    low, high = min(b["l"] for b in pause), max(b["h"] for b in pause)
    if low < impulse["l"] or high > impulse["h"] or low >= high:
        return None
    direction = 1 if body > 0 else -1
    edge = high if direction == 1 else low
    delta = va80_delta(breakout)
    if direction * (breakout["c"] - edge) <= 0 or direction * delta <= 0:
        return None
    stop = round(low - .01 if direction == 1 else high + .01, 2)
    target = round(breakout["c"] + 2 * (breakout["c"] - stop), 2)
    lower, upper = sorted((stop, target))
    entry = round(quote["c"], 2)
    if not (lower < quote["l"] <= quote["h"] < upper and lower < entry < upper):
        return None
    end = trigger + 60 * RETEST_MINUTE
    end = min(end, day_cut(trigger) or end)
    if not market_open(now_ms) or not market_open(end - 1):
        return None
    plan = stamp_basis({"dir": direction, "time": trigger, "fill_time": trigger, "observed_at": snapshot,
                        "status": "open", "entry": entry, "sl": stop, "tp": target, "end": end,
                        "delta": delta, "range_low": low, "range_high": high}, [quote])
    return plan if direction * (entry - scalp_entry_bound(plan)) <= 0 else None


def va80_session(signal_time):
    return day_key({"ct": signal_time - 1}, VA80_STEP_MS)


def va80_signal(hbars, qbars, now_ms, step_ms=VA80_STEP_MS, *, early_delta=False):
    """Өнөөдрийн (арилжааны өдөр) хамгийн эхний VA re-entry дохио эсвэл None. hbars = 1 цаг (VA), qbars = 15 минут."""
    closed = [b for b in qbars if b["ct"] < now_ms]
    if len(closed) < 60:
        return None
    a = atr(closed, 14)
    q = day_key(closed[-1], step_ms)
    prev = {}
    for b in hbars:
        k = day_key(b, 3600000)
        if k < q and b["ct"] < now_ms:
            prev.setdefault(k, []).append(b)
    if not prev:
        return None
    va = value_area(prev[max(prev)])
    if not va:
        return None
    end = (q + 1) * 86400000 - 2 * 3600000
    side, ext, cnt = 0, None, 0
    saw_reentry = False
    for i in range(len(closed)):
        b = closed[i]
        if day_key(b, step_ms) != q:
            continue
        c = b["c"]
        if c < va["val"]:
            side, ext, cnt = -1, (min(ext, b["l"]) if side == -1 else b["l"]), 0
            continue
        if c > va["vah"]:
            side, ext, cnt = 1, (max(ext, b["h"]) if side == 1 else b["h"]), 0
            continue
        if side == 0:
            continue
        ext = min(ext, b["l"]) if side == -1 else max(ext, b["h"])
        cnt += 1
        d, e, at, t = -side, c, a[i], b["ct"] + 1
        delta = 0.0
        if not saw_reentry:
            saw_reentry = True
            # A stale first re-entry falls back to the ordinary two-close rule.
            if (early_delta and i == len(closed) - 1 and now_ms - t < VA80["early_fresh_ms"]
                    and t <= b.get("_snapshot_at", now_ms)):
                observed = va80_delta(b)
                if d * observed > 0:
                    delta = observed
        if not delta and cnt < VA80["need"]:
            continue
        if math.isnan(at):
            return None
        sl = ext + side * VA80["sl_buf_atr"] * at
        risk = abs(e - sl)
        tp = va["vah"] if d == 1 else va["val"]
        if risk <= 0 or risk > VA80["max_r_atr"] * at or (tp - e) * d < VA80["min_tp_r"] * risk:
            if delta and cnt < VA80["need"]:
                continue
            return None
        cut = day_cut(t)
        plan = {"dir": d, "time": t, "entry": e, "sl": sl, "tp": tp, "va": va, "ext": ext,
                "end": min(end, cut or end), "age": len(closed) - 1 - i, "status": "open"}
        if delta:
            if now_ms >= plan["end"]:
                continue
            plan["early_delta"] = delta
        return plan
    return None


def va80_outcome(bars, P, now_ms):
    """SL / TP (одоогийн хаагдаагүй лааг оруулан), эсвэл өдрийн төгсгөлд хаана."""
    d = P["dir"]
    for b in bars:
        if b["ct"] + 1 <= P["time"]:
            continue
        if (b["l"] <= P["sl"]) if d == 1 else (b["h"] >= P["sl"]):
            return {"status": "sl", "close_time": min(b["ct"], now_ms), "exit": P["sl"]}
        if (b["h"] >= P["tp"]) if d == 1 else (b["l"] <= P["tp"]):
            return {"status": "tp", "close_time": min(b["ct"], now_ms), "exit": P["tp"]}
        if b["ct"] >= now_ms:
            break
        if b["ct"] + 1 >= P["end"]:
            return {"status": "time", "close_time": b["ct"] + 1, "exit": b["c"]}
    return {}


# ---------------------------------------------------------------- 🧪 DTC

def dtc_signal(bars, daily, now_ms, side=1):
    """Хаагдсан лаан дээрх хамгийн сүүлийн DTC дохио (бүх шүүлтүүрийг давсан) ба түүний төлөв."""
    closed = [b for b in bars if b["ct"] < now_ms]
    c = [b["c"] for b in closed]
    E = [ema(c, p) for p in DTC["emas"]]
    a = atr(closed, RULES["atr"])
    trend = sma_trend_fn(daily)
    n = DTC["atr_avg"]

    def align(i):
        v = [e[i] for e in E]
        if any(math.isnan(x) for x in v):
            return 0
        if all(v[k] > v[k + 1] for k in range(len(v) - 1)):
            return 1
        if all(v[k] < v[k + 1] for k in range(len(v) - 1)):
            return -1
        return 0
    for i in range(len(closed) - 1, n, -1):
        d = align(i)
        if not d or align(i - 1) == d or math.isnan(a[i]):
            continue
        if a[i] < DTC["atr_mult"] * sum(a[i - n:i]) / n or trend(closed[i]["ct"] + 1) != d * side:
            continue
        w = closed[i - DTC["sl_bars"] + 1:i + 1]
        e = c[i]
        sl = min(b["l"] for b in w) if d == 1 else max(b["h"] for b in w)
        r = abs(e - sl)
        if r < DTC["min_risk_atr"] * a[i]:
            continue
        S = {"dir": d, "time": closed[i]["ct"] + 1, "entry": e, "sl": sl, "tp": e + d * DTC["tp_r"] * r,
             "age": len(closed) - 1 - i, "status": "open"}
        S.update(dtc_outcome(bars, S, now_ms))
        return S
    return None


def dtc_stale(S, now_ms, step_ms):
    """Дохио шинэ биш: дохионы лаанаас хойш DTC['fresh_bars'] ба түүнээс олон лаа хаагдсан, эсвэл тэр хэмжээний цаг өнгөрсөн."""
    return S["age"] >= DTC["fresh_bars"] or now_ms - S["time"] > DTC["fresh_bars"] * step_ms


def dtc_outcome(bars, S, now_ms):
    d, n = S["dir"], 0
    for b in bars:
        if b["ct"] < S["time"]:
            continue
        n += 1
        if (b["l"] <= S["sl"]) if d == 1 else (b["h"] >= S["sl"]):
            return {"status": "sl", "close_time": min(b["ct"], now_ms), "exit": S["sl"]}
        if (b["h"] >= S["tp"]) if d == 1 else (b["l"] <= S["tp"]):
            return {"status": "tp", "close_time": min(b["ct"], now_ms), "exit": S["tp"]}
        if n >= DTC["hold"] and b["ct"] < now_ms:
            return {"status": "time", "close_time": b["ct"] + 1, "exit": b["c"]}
    return {}


# ---------------------------------------------------------------- Telegram

def tg(token, method, **params):
    return http_json(f"https://api.telegram.org/bot{token}/{method}", data=params)


WELCOME = ("👋 Сайн байна уу! Энэ чатад алтны 📦 VP, 🧠 SMC, NASDAQ-ийн 📈 Supertrend дохио ирнэ.\n"
           "Одоогийн төлөв: /update\n"
           "Мэдэгдэл зогсоох бол /stop гэж бичнэ үү.")


def chat_name(chat):
    if chat.get("title"):
        return chat["title"]
    return " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or str(chat["id"])


ROLE_TEXT = {
    "/swing": "✅ Энэ чат: 📈 Swing. Бүх дохио ирнэ (📅 Day мөр, «Day хаах» мэдэгдэлгүй).",
    "/day": "✅ Энэ чат: 📅 Day арилжаа. Зөвхөн алтны day дохио, тэдгээрийн хаах мэдэгдэл ирнэ.",
    "/scalp": ("✅ Энэ чат: ⚡ Scalp. Алтны богино хугацааны 3 төрлийн дохио (бүгд 200 өдрийн чигийн дагуу, "
               "IC Markets-ийн өдрийн хаалтаас өмнө хаана), долоо хоногт нийт ~5:\n"
               "• ⚡ AMD 5 минут (🧪): Нью-Йоркийн 02:00–07:00-ийн хүрээ (Монголын 14:00–19:00) → 07:00–11:00-д нэг талыг "
               "нь цоолоод буцаж хүрээнд хаагдвал эсрэг тийш. SL цоолсон оргилын цаана, TP хүрээний дунд (≤ 2R). "
               "~1.5/долоо хоног\n"
               "• 🧠 SMC 15 минут: Day группийнхтэй ижил дохио (BOS → Order Block limit). ~1.8/долоо хоног\n"
               "• 🧪 SMC 5 минут: BOS + 1 цагийн бүтэц, SL ≥ $4. ~1.7/долоо хоног, тайланд тусад нь тоолно\n"
               "Позиц ихэвчлэн 20–60 минутад хаагдана. 11/2-ноос цаг 1 цагаар хойшилно."),
    "/all": "✅ Энэ чат бүх дохиог (Swing + Day) авна.",
    "/off": "🔕 Энэ чатад дохио илгээхгүй. Дахин авах бол /all, /swing, /day эсвэл /scalp гэж бичнэ үү.",
}


def sync_chats(token, state):
    """Telegram-ийн шинэ үйлдлүүдийг боловсруулна.

    Шинэ хүн Start дарах эсвэл ботыг группт нэмэхэд эзэмшигчид "Зөвшөөрөх / Татгалзах" товчтой
    хүсэлт очно. Зөвхөн эзэмшигчийн зөвшөөрсөн чатууд дохио авна. /stop бичсэн чат хасагдана.
    Эзэмшигчийн командууд: /list, /remove <id>, /approve <id>, /deny <id>, /report
    """
    chats = state.setdefault("chat_ids", [])
    if state.get("chat_id") and state["chat_id"] not in chats:
        chats.insert(0, state["chat_id"])
    state.pop("chat_id", None)
    if not state.get("owner") and chats:
        state["owner"] = chats[0]
    pending = state.setdefault("pending", {})
    names = state.setdefault("names", {})
    try:
        upd = tg(token, "getUpdates", offset=state.get("update_offset", 0), timeout=0)
    except Exception as e:  # noqa: BLE001
        print("Telegram getUpdates алдаа:", e)
        return

    def owner_msg(text, buttons=None):
        if not state.get("owner"):
            return
        params = {}
        if buttons:
            params["reply_markup"] = json.dumps({"inline_keyboard": [buttons]})
        try:
            tg(token, "sendMessage", chat_id=state["owner"], text=text, **params)
        except Exception as e:  # noqa: BLE001
            print("Эзэмшигчид илгээж чадсангүй:", e)

    def decide(act, cid):
        name = pending.pop(cid, None) or names.get(cid, cid)
        if act == "approve":
            if cid in chats:
                owner_msg(f"ℹ️ {name} аль хэдийн нэмэгдсэн байна.")
            elif try_send(token, cid, WELCOME):
                chats.append(cid)
                owner_msg(f"✅ {name} зөвшөөрөгдлөө. Одоогоос дохио авна.")
            else:
                owner_msg(f"⚠️ {name} руу бичиж чадсангүй (ботыг блоклосон байж магадгүй).")
        elif act == "deny":
            try_send(token, cid, "🚫 Таны хүсэлтийг зөвшөөрсөнгүй.")
            owner_msg(f"❌ {name}-ийн хүсэлтийг татгалзлаа.")
        elif act == "remove":
            if cid in chats and cid != state.get("owner"):
                chats.remove(cid)
                try_send(token, cid, "🔕 Таныг дохио хүлээн авагчдаас хаслаа.")
                owner_msg(f"➖ {name} хасагдлаа.")
            else:
                owner_msg("Ийм хүлээн авагч алга.")

    for u in upd.get("result", []):
        state["update_offset"] = u["update_id"] + 1

        cq = u.get("callback_query")
        if cq:
            try:
                tg(token, "answerCallbackQuery", callback_query_id=cq["id"])
            except Exception:  # noqa: BLE001
                pass  # хуучирсан товч, асуудалгүй
            data = cq.get("data") or ""
            if str(cq["from"]["id"]) == state.get("owner") and ":" in data:
                act, cid = data.split(":", 1)
                decide(act, cid)
            continue

        m = u.get("message") or u.get("channel_post")
        mcm = u.get("my_chat_member")
        chat, joined, left, by_owner = None, False, False, False
        if m:
            chat = m["chat"]
            text = (m.get("text") or "").strip()
            cid = str(chat["id"])
            sender = str((m.get("from") or {}).get("id", ""))
            p0 = text.split()[0].split("@")[0] if text else ""
            if p0 == "/update":
                if cid in chats or cid == state.get("owner"):
                    requests = state.setdefault("update_requests", [])
                    if cid not in requests:
                        requests.append(cid)
                else:
                    try_send(token, cid, "🔒 /update: эзэмшигчийн зөвшөөрсөн чатад ашиглана. /start гэж хүсэлт илгээнэ үү.")
                continue
            if sender == state.get("owner") and p0 in ROLE_TEXT:
                # Эзэмшигч тухайн чатын үүргийг тохируулна (Swing / Day групп)
                roles = state.setdefault("chat_roles", {})
                if p0 == "/all":
                    roles.pop(cid, None)
                else:
                    roles[cid] = p0[1:]
                if cid not in chats:
                    chats.append(cid)
                    pending.pop(cid, None)
                names[cid] = chat_name(chat)
                try_send(token, cid, ROLE_TEXT[p0])
                continue
            if cid == state.get("owner"):
                parts = text.split()
                cmd = parts[0].split("@")[0] if parts else ""
                if cmd == "/list":
                    rl = state.get("chat_roles", {})
                    others = [f"{names.get(c, c)} (id {c})" + (f" · {rl[c]}" if c in rl else "") for c in chats if c != cid]
                    owner_msg("📋 Хүлээн авагчид:\n" + ("\n".join(others) if others else "Зөвхөн та.")
                              + ("\n\n⏳ Хүлээгдэж буй: " + ", ".join(f"{v} (id {k})" for k, v in pending.items())
                                 if pending else ""))
                elif cmd in ("/approve", "/deny", "/remove") and len(parts) > 1:
                    decide(cmd[1:], parts[1])
                elif cmd == "/report":
                    owner_msg(report_text(state, int(time.time() * 1000)))
                continue
            if text.startswith("/stop"):
                left = True
            else:
                joined = True
        elif mcm:
            chat = mcm["chat"]
            st = mcm["new_chat_member"]["status"]
            joined = st in ("member", "administrator")
            left = st in ("left", "kicked")
            by_owner = str(mcm.get("from", {}).get("id")) == state.get("owner")
        if not chat:
            continue
        cid = str(chat["id"])
        name = chat_name(chat)
        names[cid] = name

        if left:
            pending.pop(cid, None)
            if cid in chats:
                chats.remove(cid)
                if mcm is None:
                    try_send(token, cid, "🔕 Мэдэгдэл зогслоо. Дахин авах бол /start гэж бичнэ үү.")
                owner_msg(f"➖ {name} дохио авахаа больсон.")
            continue
        if not joined or cid in chats:
            continue
        if not state.get("owner"):
            # хамгийн анхны хэрэглэгч эзэмшигч болно
            state["owner"] = cid
            if try_send(token, cid, WELCOME):
                chats.append(cid)
            continue
        if by_owner:
            decide("approve", cid)
            continue
        if cid in pending:
            continue
        pending[cid] = name
        try_send(token, cid, "⏳ Хүсэлтийг илгээлээ. Эзэмшигч зөвшөөрсний дараа дохио ирж эхэлнэ.")
        kind = "групп" if chat.get("type") in ("group", "supergroup", "channel") else "хүн"
        owner_msg(f"🙋 Шинэ хүсэлт ({kind}): {name}\nid: {cid}\nДохио авахыг зөвшөөрөх үү?",
                  [{"text": "✅ Зөвшөөрөх", "callback_data": f"approve:{cid}"},
                   {"text": "❌ Татгалзах", "callback_data": f"deny:{cid}"}])
        print("Шинэ хүсэлт:", name)


def telegram_ack(response, chat_id, return_id):
    """A reply target must be a real message in the requested chat, never a boolean."""
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    if not return_id:
        return True
    message = response.get("result")
    if not isinstance(message, dict) or not isinstance(message.get("chat"), dict):
        return None
    mid = message.get("message_id")
    if str(message["chat"].get("id")) == str(chat_id) and type(mid) is int and mid > 0:
        return mid
    return None


def try_send(token, chat_id, text, *, require_ack=False, return_id=False, reply_to=None):
    """With require_ack, None means Telegram did not confirm delivery."""
    require_ack = require_ack or return_id or reply_to is not None
    options = {}
    if reply_to is not None:
        options["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": False})
    try:
        response = tg(token, "sendMessage", chat_id=chat_id, text=text, disable_web_page_preview="true", **options)
        if require_ack:
            return telegram_ack(response, chat_id, return_id)
        return True
    except urllib.error.HTTPError as e:
        print("Илгээж чадсангүй", "VA80" if return_id else chat_id, e.code)
        if require_ack and e.code not in (400, 403):
            return None
        return e.code not in (400, 403)
    except Exception as e:  # noqa: BLE001
        print("Илгээж чадсангүй", "VA80" if return_id else chat_id, type(e).__name__ if require_ack else e)
        return None if require_ack else True


def try_send_photo(token, chat_id, png, caption, *, require_ack=False, return_id=False):
    """Зурагтай мэдэгдэл (multipart). Тайлбар 1024 тэмдэгтээс урт бол зургийг богино тайлбартай, текстийг тусад нь."""
    require_ack = require_ack or return_id
    if require_ack and len(caption) > 1024:
        return try_send(token, chat_id, caption, require_ack=True, return_id=return_id)
    short = caption if len(caption) <= 1024 else caption.split("\n")[0]
    boundary = "----signalbot" + str(int(time.time() * 1000))
    parts = []
    for k, v in (("chat_id", str(chat_id)), ("caption", short)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                 f"Content-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            body = res.read()
        if require_ack:
            return telegram_ack(json.loads(body), chat_id, return_id)
    except urllib.error.HTTPError as e:
        print("Зураг илгээж чадсангүй", "VA80" if return_id else chat_id, e.code)
        if require_ack:
            if e.code == 400:  # Telegram explicitly rejected the photo, so a text fallback is safe.
                return try_send(token, chat_id, caption, require_ack=True, return_id=return_id)
            return False if e.code == 403 else None
        return None if e.code == 400 else e.code != 403   # 400 → текстээр илгээнэ
    except Exception as e:  # noqa: BLE001
        print("Зураг илгээж чадсангүй", "VA80" if return_id else chat_id, type(e).__name__ if require_ack else e)
        return None
    if short != caption:
        return try_send(token, chat_id, caption)
    return True


_PLT = None


def _plt():
    """matplotlib-ийг хэрэгтэй үед л ачаална (байхгүй бол нэг удаа суулгана)."""
    global _PLT
    if _PLT is None:
        try:
            import matplotlib
        except ImportError:
            import subprocess
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "matplotlib"], timeout=180, check=False)
            import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        _PLT = plt
    return _PLT


def render_chart(bars, step_ms, title, P, kind, extra=None, n_before=60, n_after=None):
    """Дохионы жижиг график (PNG bytes). P: dir, time, entry, sl, tp (байхгүй байж болно).
    kind: "st" (Supertrend шугам), "vp" (Value Area), "smc" (эвдэрсэн түвшин, OB, FVG), "dtc" (6 EMA тууз).
    Алдаа гарвал None (тэгвэл зөвхөн текст илгээнэ)."""
    try:
        plt = _plt()
        import io
        extra = extra or {}
        cts = [b["ct"] for b in bars]
        si = next((i for i, b in enumerate(bars) if b["ct"] + 1 >= P["time"]), len(bars) - 1)
        a0 = max(0, si - n_before)
        if kind == "smc" and extra.get("level_time"):
            li = next((i for i, b in enumerate(bars) if b["ct"] + 1 >= extra["level_time"]), si)
            a0 = max(0, min(a0, li - 8))
        if kind == "vp" and extra.get("day_start"):
            di = next((i for i, b in enumerate(bars) if b["ct"] + 1 > extra["day_start"]), si)
            a0 = max(0, min(a0, di - 24))
        if kind == "amd" and extra.get("r_start"):
            ri = next((i for i, b in enumerate(bars) if b["ct"] + 1 > extra["r_start"]), si)
            a0 = max(0, min(a0, ri - 6))
        a1 = len(bars) if n_after is None else min(len(bars), si + 1 + n_after)
        W = bars[a0:a1]
        x = list(range(len(W)))
        fig, ax = plt.subplots(figsize=(8, 4.4), dpi=110)
        up_c, dn_c = "#26a69a", "#ef5350"
        for i, b in enumerate(W):
            o = b.get("o", W[i - 1]["c"] if i else b["c"])
            col = up_c if b["c"] >= o else dn_c
            ax.vlines(i, b["l"], b["h"], color=col, linewidth=0.8)
            ax.add_patch(plt.Rectangle((i - 0.35, min(o, b["c"])), 0.7, max(abs(b["c"] - o), 1e-9),
                                       color=col, linewidth=0))
        s = si - a0
        # аргын тусгай давхарга
        if kind == "st" and extra.get("line"):
            ln = extra["line"][a0:a1]
            for d, colr in ((1, up_c), (-1, dn_c)):
                ys = [v if (dd == d and v == v) else float("nan") for dd, v in ln]
                ax.plot(x[:len(ys)], ys, color=colr, linewidth=1.4)
        if kind == "dtc":
            cl = [b["c"] for b in bars[:a1]]
            for k, p in enumerate(DTC["emas"]):
                e = ema(cl, p)[a0:a1]
                ax.plot(x[:len(e)], e, color=plt.cm.viridis(k / 6), linewidth=0.9)
        if kind == "vp" and extra.get("va"):
            va = extra["va"]
            di = next((i for i, b in enumerate(W) if b["ct"] + 1 > extra.get("day_start", 0)), 0)
            ax.axhspan(va["val"], va["vah"], xmin=di / max(len(W), 1), color="#ffb300", alpha=0.15)
            ax.axhline(va["poc"], color="#ff8f00", linewidth=0.8, linestyle=":")
            ax.text(di, va["vah"], " Өмнөх өдрийн Value Area", fontsize=7, color="#e65100", va="bottom")
        if kind == "smc":
            if extra.get("level") is not None:
                li = next((i for i, b in enumerate(W) if b["ct"] + 1 >= extra.get("level_time", 0)), 0)
                ax.hlines(extra["level"], li, s, color="#555", linewidth=1, linestyle="--")
                ax.text(s, extra["level"], f" {extra.get('label', 'BOS')}", fontsize=7, color="#333", va="bottom")
            if extra.get("ob"):
                oi = next((i for i, b in enumerate(W) if b["ct"] + 1 >= extra.get("ob_time", 0)), s)
                ax.add_patch(plt.Rectangle((oi - 0.5, extra["ob"][0]), len(W) - oi, extra["ob"][1] - extra["ob"][0],
                                           color="#7e57c2", alpha=0.18, linewidth=0))
                ax.text(oi, extra["ob"][1], " Order Block", fontsize=7, color="#5e35b1", va="bottom")
            if extra.get("fvg"):
                ax.add_patch(plt.Rectangle((s - 3, extra["fvg"][0]), len(W) - s + 3, extra["fvg"][1] - extra["fvg"][0],
                                           color="#29b6f6", alpha=0.15, linewidth=0))
        if kind == "amd" and extra.get("r_start"):
            hi, lo = extra["hi"], extra["lo"]
            r0i = next((i for i, b in enumerate(W) if b["ct"] + 1 > extra["r_start"]), 0)
            r1i = next((i for i, b in enumerate(W) if b["ct"] + 1 > extra["r_end"]), s)
            ax.add_patch(plt.Rectangle((r0i - 0.5, lo), r1i - r0i, hi - lo, color="#ffb300", alpha=0.18, linewidth=0))
            ax.hlines([hi, lo], r0i - 0.5, len(W), colors="#e65100", linewidth=0.8, linestyles=":")
            ax.hlines((hi + lo) / 2, r1i, len(W), colors="#ff8f00", linewidth=0.7, linestyles="--")
            ax.text(r1i + 1, (hi + lo) / 2, "хүрээний дунд", fontsize=6.5, color="#ef6c00", va="bottom")
            ax.text(r0i, hi, " Consolidation", fontsize=7, color="#e65100", va="bottom")
            ei = next((i for i, b in enumerate(W) if b["ct"] + 1 >= extra.get("ext_time", 0)), s)
            ax.scatter([ei], [extra["ext"]], marker="x", color="#6a1b9a", s=30, zorder=5)
            ax.text(ei - 1, extra["ext"], "Manipulation ", fontsize=7, color="#6a1b9a", ha="right",
                    va="center")
        # оролт / SL / TP
        dec = extra.get("dec", 2)
        for key, colr, name in (("entry", "#1e88e5", "Entry"), ("sl", "#e53935", "SL"), ("tp", "#43a047", "TP")):
            v = P.get(key)
            if v is None:
                continue
            ax.axhline(v, color=colr, linewidth=1.1, linestyle="-" if key == "entry" else "--")
            ax.text(len(W) + 0.5, v, f"{name} {v:,.{dec}f}", color=colr, fontsize=8, va="center",
                    ha="left", fontweight="bold", bbox=dict(facecolor="white", edgecolor="none", pad=1, alpha=0.9))
        # дохионы лаа
        sb = W[s]
        d = P["dir"]
        ax.axvline(s, color="#999", linewidth=0.7, linestyle=":")
        rng = max(b["h"] for b in W) - min(b["l"] for b in W)
        ax.annotate("BUY" if d == 1 else "SELL", xy=(s, sb["l"] if d == 1 else sb["h"]),
                    xytext=(s - 2.5, (sb["l"] - rng * 0.10) if d == 1 else (sb["h"] + rng * 0.10)),
                    ha="center", fontsize=8, fontweight="bold", color=up_c if d == 1 else dn_c,
                    arrowprops=dict(arrowstyle="->", color=up_c if d == 1 else dn_c))
        # тэнхлэг, цаг (Улаанбаатар)
        ticks = list(range(0, len(W), max(1, len(W) // 7)))
        ax.set_xticks(ticks)
        ax.set_xticklabels([datetime.fromtimestamp((W[i]["ct"] + 1) / 1000, UB).strftime("%m/%d\n%H:%M") for i in ticks],
                           fontsize=7)
        ax.tick_params(axis="y", labelsize=7)
        ax.set_xlim(-1, len(W) + 10)
        ax.grid(alpha=0.15)
        ax.set_title(title, fontsize=10, loc="left")
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        print("График зурж чадсангүй:", e)
        return None


def fmt_p(x, dec):
    return f"{x:,.{dec}f}"


def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000, UB).strftime("%m/%d %H:%M")


def chart_link(pair_key, tf):
    p = PAIRS[pair_key]
    return "https://www.tradingview.com/chart/?" + urllib.parse.urlencode({"symbol": p["tv"], "interval": TF[tf][3]})


def head(pair_key, tf, d):
    return f"{PAIRS[pair_key]['name']} · {TF[tf][4]} · {'BUY' if d == 1 else 'SELL'}"


def order_message(pair_key, tf, L, order, price, market_ok, cancel_prev=None):
    dec = PAIRS[pair_key]["dec"]
    word = "🟢 BUY" if L["dir"] == 1 else "🔴 SELL"
    lines = [
        f"📊 EMA дохио · {word}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"Дохио гарсан: {fmt_time(L['time'])}",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
        "",
        "▶️ Шууд орох (Market)",
    ]
    if market_ok:
        lines += [
            f"Оролт: {fmt_p(L['entry'], dec)}",
            f"SL: {fmt_p(L['sl'], dec)}",
            f"TP: {fmt_p(L['tp'], dec)}",
        ]
    else:
        lines.append("Үнэ дохионоос хол явсан тул шууд орохгүй. Limit-ээр л ор.")
    lines += [
        "",
        "⏳ Limit захиалга",
        f"Limit үнэ: {fmt_p(order['limit'], dec)}",
        f"SL: {fmt_p(order['sl'], dec)}",
        f"TP: {fmt_p(order['tp'], dec)}",
        f"Хүчинтэй: {fmt_time(order['expires'])[-5:]} хүртэл",
    ]
    if order["status"] == "filled":
        lines.append(f"⚠️ Үнэ {fmt_time(order['fill_time'])[-5:]}-д limit-д аль хэдийн хүрсэн.")
    if cancel_prev:
        lines.append(f"↩️ Өмнөх {cancel_prev} limit захиалгаа цуцална уу.")
    lines += lot_lines(pair_key, order['limit'], order['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def transition_message(pair_key, tf, L, order, prev):
    dec, d, st = PAIRS[pair_key]["dec"], L["dir"], order["status"]
    h = head(pair_key, tf, d)
    lim = fmt_p(order["limit"], dec)
    if st == "filled":
        return (f"📊 ✅ Limit биелсэн · {h}\nОролт: {lim} ({fmt_time(order['fill_time'])[-5:]})\n"
                f"SL: {fmt_p(order['sl'], dec)} · TP: {fmt_p(order['tp'], dec)}")
    if st == "expired":
        return f"📊 ⌛ Limit биелээгүй · {h}\nХугацаа дууссан. {lim} дээрх захиалгаа цуцална уу."
    filled_note = f"Limit {lim} биелсэн, " if prev == "pending" else ""
    if st == "tp":
        return f"📊 🎯 TP хүрсэн · {h}\n{filled_note}TP {fmt_p(order['tp'], dec)} ({fmt_time(order['close_time'])[-5:]}). Ашиг ≈ +{RULES['tp_r']}R"
    if st == "sl":
        return f"📊 🛑 SL цохисон · {h}\n{filled_note}SL {fmt_p(order['sl'], dec)} ({fmt_time(order['close_time'])[-5:]}). Алдагдал ≈ −1R"
    return None


def smc_message(pair_key, tf, S, price, cancel_prev=None):
    dec = PAIRS[pair_key]["dec"]
    word = "🟢 BUY санаа" if S["dir"] == 1 else "🔴 SELL санаа"
    kind = "CHoCH · чиг эргэлт" if S["kind"] == "CHoCH" else "BOS · чиг үргэлжилж байна"
    ob_name = "Order Block (дунд)" if S["ob_mid"] else "Order Block"
    lines = [
        f"🧠 SMC · {word}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"Бүтэц: {kind}",
        f"Эвдэрсэн түвшин: {fmt_p(S['level'], dec)}",
        f"Эвдэрсэн цаг: {fmt_time(S['time'])}",
        f"{ob_name}: {fmt_p(S['ob'][0], dec)} – {fmt_p(S['ob'][1], dec)}",
    ]
    if S.get("htf_tf"):
        lines.append(f"Том хугацааны чиг: {TF[S['htf_tf']][4]} · {'өсөх ↑' if S['dir'] == 1 else 'буурах ↓'}")
    if S.get("sma"):
        lines.append(trend_line(S["dir"], S.get("ct")))
    if S.get("ct"):
        lines.insert(0, CT_HEAD)
    if S["fvg"]:
        lines.append(f"FVG: {fmt_p(S['fvg'][0], dec)} – {fmt_p(S['fvg'][1], dec)}")
    lines += [
        "",
        f"Limit оролт: {fmt_p(S['entry'], dec)}",
        f"SL: {fmt_p(S['sl'], dec)}",
        f"TP: {fmt_p(S['tp'], dec)}",
        f"Хүчинтэй: {fmt_time(S['expires'])} хүртэл",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
    ]
    if S["status"] == "filled":
        lines.append(f"⚠️ Үнэ {fmt_time(S['fill_time'])[-5:]}-д оролтод аль хэдийн хүрсэн.")
    if cancel_prev:
        lines.append(f"↩️ Өмнөх SMC {cancel_prev} санааны захиалгаа цуцална уу.")
    if S.get("test"):
        lines.append("🧪 Туршилтын санаа: бодит үр дүнг 1 сар ажиглана. Мөнгө тавихгүйгээр дагаж үзээрэй.")
    if S.get("ct"):
        lines.append(CT_NOTE)
    lines += lot_lines(pair_key, S['entry'], S['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник санаа. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def smc_transition(pair_key, tf, S, prev):
    dec, st = PAIRS[pair_key]["dec"], S["status"]
    h = head(pair_key, tf, S["dir"])
    ent = fmt_p(S["entry"], dec)
    if st == "filled":
        return (f"🧠 ✅ SMC оролт биелсэн · {h}\nОролт: {ent} ({fmt_time(S['fill_time'])[-5:]})\n"
                f"SL: {fmt_p(S['sl'], dec)} · TP: {fmt_p(S['tp'], dec)}")
    if st == "expired":
        return f"🧠 ⌛ SMC санаа биелээгүй · {h}\nХугацаа дууссан. {ent} дээрх захиалгаа цуцална уу."
    note = f"Оролт {ent} биелсэн, " if prev == "pending" else ""
    if st == "tp":
        return f"🧠 🎯 SMC TP хүрсэн · {h}\n{note}TP {fmt_p(S['tp'], dec)} ({fmt_time(S['close_time'])[-5:]}). Ашиг ≈ +{SMC['tp_r']:g}R"
    if st == "sl":
        return f"🧠 🛑 SMC SL цохисон · {h}\n{note}SL {fmt_p(S['sl'], dec)} ({fmt_time(S['close_time'])[-5:]}). Алдагдал ≈ −1R"
    return None


def vp_message(pair_key, tf, S, price, prev=None, ct=False):
    paxg = pair_key == "XAUUSD"
    dec = PAIRS[pair_key]["dec"]
    d = S["dir"]
    va = S["va"]
    risk = abs(S["entry"] - S["sl"])
    lines = []
    if prev:
        lines += [prev, ""]
    if ct:
        lines.append(CT_HEAD)
    lines += [
        f"📦 Volume Profile · {'🟢 BUY' if d == 1 else '🔴 SELL'}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"Өмнөх өдрийн Value Area: {fmt_p(va['val'], dec)} – {fmt_p(va['vah'], dec)} (POC {fmt_p(va['poc'], dec)})",
        f"Үнэ VA-гаас {'дээш' if d == 1 else 'доош'} гарч {VP['need']} лаа тогтлоо · {fmt_time(S['time'])}",
        trend_line(d, ct),
        "",
        f"Оролт (Market): {fmt_p(S['entry'], dec)}",
        f"SL: {fmt_p(S['sl'], dec)}  ({'−' if d == 1 else '+'}{fmt_p(risk, dec)})",
        f"TP: {fmt_p(S['tp'], dec)}  ({'+' if d == 1 else '−'}{fmt_p(abs(S['tp'] - S['entry']), dec)})",
        f"Хугацаа: {VP['hold']} цагт TP/SL-д хүрэхгүй бол {fmt_time(S['time'] + VP['hold'] * 3600000)}-д хаана.",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
    ]
    if paxg:
        lines.append("ℹ️ Үнэ PAXG-аас тул брокерын үнээс бага зэрэг зөрнө. SL/TP-г хаалтанд буй зайгаар тавина уу.")
    if S["age"] >= VP["fresh_bars"]:
        lines.append(f"⚠️ Дохио {S['age']} лааны өмнө гарсан. Үнэ хол явсан бол хожуу орох эрсдэлтэй.")
    if ct:
        lines.append(CT_NOTE_VP if paxg else CT_NOTE)
    lines += lot_lines(pair_key, S['entry'], S['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def vp_close_text(pair_key, tf, rec, status, t_ms, price):
    dec = PAIRS[pair_key]["dec"]
    h = head(pair_key, tf, rec["dir"])
    if status == "tp":
        tp_r = abs(rec["tp"] - rec["entry"]) / abs(rec["entry"] - rec["sl"])
        return f"📦 🎯 VP TP хүрсэн · {h}\nTP {fmt_p(price, dec)} ({fmt_time(t_ms)[-5:]}). Ашиг ≈ +{round(tp_r, 1):g}R"
    if status == "sl":
        return f"📦 🛑 VP SL цохисон · {h}\nSL {fmt_p(price, dec)} ({fmt_time(t_ms)[-5:]}). Алдагдал ≈ −1R"
    r = (price - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
    return f"📦 ⌛ VP хугацаа дууслаа · {h}\n{VP['hold']} цаг өнгөрсөн тул {fmt_p(price, dec)}-д хаана уу ({fmt_time(t_ms)[-5:]}). Үр дүн ≈ {r:+.1f}R"


def pct_text(entry, price):
    return f"{(price - entry) / entry * 100:+.2f}%"


def st_message(pair_key, tf, P, price, prev=None, ct=False, test=False, trend_kind="sma"):
    p = PAIRS[pair_key]
    dec, d = p["dec"], P["dir"]
    lines = []
    if prev:
        lines += [prev, ""]
    if ct:
        lines.append(CT_HEAD)
    lines += [
        f"📈 Supertrend · {'🟢 BUY' if d == 1 else '🔴 SELL'}",
        f"{p['name']} · {TF[tf][4]}",
        f"Дохио гарсан: {fmt_time(P['time'])}",
        trend_line(d, ct, trend_kind),
        "",
        f"Оролт (Market): {fmt_p(P['entry'], dec)}" + (f" ({p['sym']})" if p.get("pct") else ""),
        f"SL: {fmt_p(P['sl'], dec)}  ({pct_text(P['entry'], P['sl'])})",
        "TP: тогтмол биш. Supertrend эсрэг эргэхэд бот хаах мэдэгдэл илгээнэ.",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
    ]
    if p.get("pct"):
        lines.append(f"ℹ️ Брокерын {pair_key} дээр SL-ийг оролтоос {pct_text(P['entry'], P['sl'])} зайд тавина уу.")
    if P["age"] >= ST["fresh_bars"]:
        lines.append(f"⚠️ Дохио {P['age']} лааны өмнө гарсан. Үнэ хол явсан бол хожуу орох эрсдэлтэй.")
    if test:
        lines.append("🧪 Туршилтын дохио: бодит үр дүнг 1 сар ажиглана. Мөнгө тавихгүйгээр дагаж үзээрэй.")
    if ct:
        lines.append(CT_NOTE)
    lines += lot_lines(pair_key, P['entry'], P['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def st_close_text(pair_key, tf, rec, out):
    dec = PAIRS[pair_key]["dec"]
    h = head(pair_key, tf, rec["dir"])
    r = (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
    t = fmt_time(out["close_time"])[-5:]
    if out["status"] == "sl":
        return f"📈 🛑 Supertrend SL цохисон · {h}\nSL {fmt_p(out['exit'], dec)} ({t}). Алдагдал ≈ −1R"
    if out["status"] == "time":
        return f"📈 ⌛ Supertrend хугацаа дууслаа · {h}\n{fmt_p(out['exit'], dec)}-д хаана уу ({t}). Үр дүн ≈ {r:+.1f}R"
    return (f"📈 🏁 Supertrend эргэлээ · {h} хаах\nГарах үнэ: {fmt_p(out['exit'], dec)} ({t}) · "
            f"{pct_text(rec['entry'], out['exit'])} · Үр дүн ≈ {r:+.1f}R")


def dtc_message(pair_key, tf, S, price, ct=False):
    dec = PAIRS[pair_key]["dec"]
    d = S["dir"]
    r = abs(S["entry"] - S["sl"])
    lines = [CT_HEAD] if ct else []
    lines += [
        f"🧪 DTC туршилт · {'🟢 BUY' if d == 1 else '🔴 SELL'}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"6 EMA тууз {'өсөх' if d == 1 else 'буурах'} дарааллаар жагслаа · {fmt_time(S['time'])}",
        trend_line(d, ct),
        "",
        f"Оролт (Market): {fmt_p(S['entry'], dec)}",
        f"SL: {fmt_p(S['sl'], dec)}  ({'−' if d == 1 else '+'}{fmt_p(r, dec)})",
        f"TP: {fmt_p(S['tp'], dec)}  ({'+' if d == 1 else '−'}{fmt_p(r * DTC['tp_r'], dec)})",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
        "🧪 Туршилтын дохио: бодит үр дүнг 1 сар ажиглана. Мөнгө тавихгүйгээр дагаж үзээрэй.",
    ]
    if S["age"] >= DTC["fresh_bars"]:
        lines.append(f"⚠️ Дохио {S['age']} лааны өмнө гарсан. Үнэ хол явсан бол хожуу орох эрсдэлтэй.")
    if ct:
        lines.append(CT_NOTE)
    lines += lot_lines(pair_key, S['entry'], S['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def amd_message(pair_key, tf, P, price):
    dec, d = PAIRS[pair_key]["dec"], P["dir"]
    risk = abs(P["entry"] - P["sl"])
    rr = abs(P["tp"] - P["entry"]) / risk
    swept = "дээд" if d == -1 else "доод"
    lines = [
        f"⚡ Scalp · AMD · {'🟢 BUY' if d == 1 else '🔴 SELL'}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"Consolidation ({fmt_time(P['r_start'])[-5:]}–{fmt_time(P['r_end'])[-5:]}): "
        f"{fmt_p(P['lo'], dec)} – {fmt_p(P['hi'], dec)}",
        f"Manipulation: хүрээний {swept} талыг {fmt_p(P['ext'], dec)} хүртэл цоолоод буцаж хүрээнд хаагдлаа · "
        f"{fmt_time(P.get('setup_time', P['time']))}",
        f"Баталгаа: 5м лаа дохионы лааны {'доод' if d == -1 else 'дээд'} цэгийг давж хаагдсан · {fmt_time(P['time'])}",
        trend_line(d),
        "",
        f"Оролт (Market): {fmt_p(P['entry'], dec)}",
        f"SL: {fmt_p(P['sl'], dec)}  ({'−' if d == 1 else '+'}{fmt_p(risk, dec)})",
        f"TP: {fmt_p(P['tp'], dec)}  ({'+' if d == 1 else '−'}{fmt_p(abs(P['tp'] - P['entry']), dec)} · {rr:.1f}R)"
        + " · TP зай дээд тал нь $6",
        f"Хугацаа: TP/SL-д хүрэхгүй бол {fmt_time(P['limit_time'])[-5:]}-д хаана.",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
        "ℹ️ Үнэ Binance XAUT-аас тул брокерын үнээс бага зэрэг зөрнө. SL/TP-г хаалтанд буй зайгаар тавина уу.",
        "🧪 AMD баталгаатай оролтын шинэ хувилбар. Түүхэн туршилт нь бодит гүйцэтгэлийн баталгаа биш.",
    ]
    if P["age"] >= AMD["fresh_bars"]:
        lines.append(f"⚠️ Дохио {P['age']} лааны өмнө гарсан. Үнэ хол явсан бол хожуу орох эрсдэлтэй.")
    lines += lot_lines(pair_key, P['entry'], P['sl'])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def amd_close_text(pair_key, tf, rec, out, r):
    dec = PAIRS[pair_key]["dec"]
    h = head(pair_key, tf, rec["dir"])
    t = fmt_time(out["close_time"])[-5:]
    if out["status"] == "tp":
        return f"⚡ 🎯 Scalp TP хүрсэн · {h}\nTP {fmt_p(out['exit'], dec)} ({t}). Ашиг ≈ {r:+.1f}R"
    if out["status"] == "sl":
        return f"⚡ 🛑 Scalp SL цохисон · {h}\nSL {fmt_p(out['exit'], dec)} ({t}). Алдагдал ≈ −1R"
    return (f"⚡ ⌛ Scalp хугацаа дууслаа · {h}\nTP/SL-д хүрсэнгүй. {fmt_p(out['exit'], dec)} орчимд хаана уу ({t}). "
            f"Үр дүн ≈ {r:+.1f}R")


def va80_message(pair_key, tf, P, price):
    dec = PAIRS[pair_key]["dec"]
    d, va = P["dir"], P["va"]
    risk = abs(P["entry"] - P["sl"])
    rr = abs(P["tp"] - P["entry"]) / risk if risk else 0
    delta = P.get("early_delta")
    confirmation = (f"эхний M15 лаа VA дотор хаагдлаа · Эрт оролт · PAXG Delta {delta:+.2f}"
                    if delta is not None else f"дараалан {VA80['need']} M15 лаа VA дотор хаагдлаа")
    lines = [
        f"🧪 VA 80% · {'🟢 BUY' if d == 1 else '🔴 SELL'} · {fmt_p(P['entry'], dec)} · {fmt_time(P['time'])[-5:]}",
        f"{PAIRS[pair_key]['name']} · {TF[tf][4]}",
        f"Өмнөх өдрийн Value Area: VAL {fmt_p(va['val'], dec)} · POC {fmt_p(va['poc'], dec)} · VAH {fmt_p(va['vah'], dec)}",
        f"Үнэ VA-гаас {'доош' if d == 1 else 'дээш'} гарч ({fmt_p(P['ext'], dec)} хүрээд) буцаж "
        f"{confirmation} · {fmt_time(P['time'])}",
        "",
        f"Оролт (Market): {fmt_p(P['entry'], dec)}",
        f"SL: {fmt_p(P['sl'], dec)}  ({'−' if d == 1 else '+'}{fmt_p(risk, dec)})",
        f"TP ({'VAH' if d == 1 else 'VAL'}): {fmt_p(P['tp'], dec)}  ({'+' if d == 1 else '−'}{fmt_p(abs(P['tp'] - P['entry']), dec)} · {rr:.1f}R)",
        f"Хаах: TP/SL-д хүрэхгүй бол {fmt_time(P['end'])}-д (өдрийн хаалт) хаана.",
        f"Одоогийн үнэ: {fmt_p(price, dec)}",
        ("🧪 VA80 Delta-тай эрт оролтын туршилтын дохио." if delta is not None else
         "🧪 Туршилт: савлагаатай зах зээлд зориулсан, 200 өдрийн чигээс үл хамааран BUY/SELL хоёуланд гарна. "
         "5.5 жилд нийт ≈ +14R (2021–2023 алдагдалтай, сүүлийн 12 сар +37R). Бодит үр дүнг 1 сар ажиглана."),
    ]
    lines += lot_lines(pair_key, P["entry"], P["sl"])
    lines += ["", chart_link(pair_key, tf), "Автомат техник дохио. Санхүүгийн зөвлөгөө биш."]
    return "\n".join(lines)


def va80_close_text(pair_key, tf, rec, out, r):
    dec = PAIRS[pair_key]["dec"]
    h = (f"{head(pair_key, tf, rec['dir'])}\n"
         f"Оролт {fmt_p(rec['entry'], dec)} · {fmt_time(rec['time'])} (УБ)")
    t = fmt_time(out["close_time"])[-5:]
    if out["status"] == "tp":
        return f"🧪 🎯 VA 80% TP хүрсэн · {h}\nTP {fmt_p(out['exit'], dec)} ({t}). Ашиг ≈ {r:+.1f}R"
    if out["status"] == "sl":
        return f"🧪 🛑 VA 80% SL цохисон · {h}\nSL {fmt_p(out['exit'], dec)} ({t}). Алдагдал ≈ −1R"
    return (f"🧪 ⌛ VA 80% хаах · {h}\nӨдрийн хаалт ойртлоо, TP/SL-д хүрээгүй тул {fmt_p(out['exit'], dec)} орчимд "
            f"хаана уу ({t}). Үр дүн ≈ {r:+.1f}R")


def dtc_close_text(pair_key, tf, rec, out):
    dec = PAIRS[pair_key]["dec"]
    h = head(pair_key, tf, rec["dir"])
    t = fmt_time(out["close_time"])[-5:]
    if out["status"] == "tp":
        return f"🧪 🎯 DTC TP хүрсэн · {h}\nTP {fmt_p(out['exit'], dec)} ({t}). Ашиг ≈ +{DTC['tp_r']:g}R"
    if out["status"] == "sl":
        return f"🧪 🛑 DTC SL цохисон · {h}\nSL {fmt_p(out['exit'], dec)} ({t}). Алдагдал ≈ −1R"
    r = (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
    return f"🧪 ⌛ DTC хугацаа дууслаа · {h}\n{fmt_p(out['exit'], dec)}-д хаана уу ({t}). Үр дүн ≈ {r:+.1f}R"


# ---------------------------------------------------------------- Тайлан (арилжаа бүрийн R-ийг тоолно)

METHOD_NAMES = {"smc_shadow_t": "🧪 SMC shadow", "fib_m10_shadow_t": "🧪 Auto Fib M10 shadow",
                "smc_retest_shadow_t": "🧪 SMC M5 shadow", fib_m10.METHOD: fib_m10.LABEL, "ema": "📊 EMA", "smc": "🧠 SMC", "vp": "📦 VP", "st": "📈 Supertrend", "dtc": "🧪 DTC",
                "smc_ct": "⚠️ SMC эсрэг", "vp_ct": "⚠️ VP эсрэг", "st_ct": "⚠️ Supertrend эсрэг",
                "dtc_ct": "⚠️ DTC эсрэг", "st_t": "🧪 Supertrend", "smc_t": "🧪 SMC",
                "smc_d": "📅 SMC day", "vp_d": "📅 VP day", "st_d": "📅 Supertrend day", "amd_s": "⚡ AMD scalp",
                "smc_s": "🧪 SMC scalp", "va_t": "🧪 VA 80%", "amd_t": "🧪 AMD shadow",
                "smc_retest_t": "🧪 SMC M5 ретест", "flow_continuation_t": "🧪 M1 үргэлжлэл",
                "flow_continuation_shadow_t": "🧪 M1 үргэлжлэл · Shadow"}
# "_t" төгсгөлтэй арга = 🧪 туршилтын хослол (config-д "test": true), "_s" = ⚡ Scalp. Тайланд тусад нь тоолно.


def ct_tag(msg, ct):
    """Чигийн эсрэг позицийн мэдэгдлийг ялгаж тэмдэглэнэ."""
    return ("⚠️ Эсрэг · " + msg) if (ct and msg) else msg


# Пипийн хэмжээ (арилжааны түүхэнд): алт 0.1$, мөнгө 0.01$, валют 0.0001 (JPY 0.01), BTC/ETH 1$, SOL 0.01$.
# NASDAQ 100-ийг QQQ-ийн үнээр тооцдог тул пипийн оронд хувиар (%) бичнэ.
PIP = {"XAUUSD": 0.1, "XAGUSD": 0.01, "EURUSD": 0.0001, "AUDUSD": 0.0001, "AUDCAD": 0.0001, "USDCAD": 0.0001,
       "USDJPY": 0.01, "CADJPY": 0.01, "BTCUSD": 1.0, "ETHUSD": 1.0, "SOLUSD": 0.01}
HOW = {"tp": "TP", "sl": "SL", "day": "Өдрийн хаалт", "exit": "Дохиогоор хаасан", "time": "Хугацаа дууссан"}


def record(state, method, key, r, pos=None, exit_px=None, how=None):
    """Илгээсэн дохионы хаагдсан үр дүнг (R, спредгүй) бүртгэнэ.
    pos (dir/entry/sl/time) ба exit_px өгвөл арилжааны түүхэнд (state["history"]) дэлгэрэнгүйг нь бичнэ."""
    now = int(time.time() * 1000)
    led = state.setdefault("ledger", [])
    led.append({"m": method, "k": key, "r": round(r, 2), "t": now})
    del led[:-2000]
    state.setdefault("ledger_start", led[0]["t"])
    if not pos or exit_px is None or pos.get("entry") is None:
        return
    pair = key.split("|")[0]
    dec = PAIRS.get(pair, {}).get("dec", 5)
    d, e = pos["dir"], pos["entry"]
    move = (exit_px - e) * d
    h = {"t": now, "m": method, "k": key, "dir": "BUY" if d == 1 else "SELL", "open": pos.get("time"),
         "entry": round(e, dec), "sl": round(pos["sl"], dec) if pos.get("sl") is not None else None,
         "exit": round(exit_px, dec), "r": round(r, 2), "how": HOW.get(how, how or "")}
    if "early_delta" in pos:
        h["early_delta"] = pos["early_delta"]
    if pair in PIP:
        h["pips"] = round(move / PIP[pair], 1)
    elif e:
        h["pct"] = round(move / e * 100, 2)
    hist = state.setdefault("history", [])
    hist.append(h)
    del hist[:-2000]


FEED_NAMES = {"smc": "🧠 SMC", "vp": "📦 VP", "amd": "⚡ AMD", "va": "🧪 VA 80%"}
FEED_ACTIVE = ("pending", "filled", "open")


def reconcile_smc_feed(state, now_ms, replaced=None):
    """Retire pending feed rows without changing the tracked trade or its realized result."""
    feed = state.get("feed")
    if not isinstance(feed, dict):
        return
    tracked = state.get("smc", {})
    for item in feed.get("signals", []):
        if item.get("method") != "smc" or item.get("status") != "pending":
            continue
        key = f"{item['pair']}|{item['tf']}"
        signal_time = item.get("signal_time")
        deadline = item.get("expires")
        expired = type(deadline) is int and 0 < deadline <= now_ms
        current = tracked.get(key, {})
        if replaced == (key, signal_time):
            item.update(status="expired" if expired else "cancelled", updated=now_ms)
        elif expired and (signal_time != current.get("time") or current.get("status") == "expired"):
            # A pending row stops being usable after the deadline if no active
            # tracker owns it. Do not infer a fill or P&L.
            item.update(status="expired", updated=now_ms)


def feed_put(state, method, key, P, status, order="market", chat="swing", now_ms=None, exit_px=None, close_time=None):
    """BOSFib-д зориулсан цэвэр дохионы урсгал (state["feed"]["signals"]). Зөвхөн үйл явдлын үед өөрчлөгдөнө
    (минут тутам commit үүсгэхгүйн тулд хугацааны тэмдэг зөвхөн өөрчлөлт гарах үед шинэчлэгдэнэ)."""
    pair, tf = key.split("|")
    dec = PAIRS.get(pair, {}).get("dec", 5)
    rnd = (lambda x: None if x is None else round(x, dec))
    feed = state.setdefault("feed", {"v": 1, "signals": []})
    sid = f"{method}|{key}|{P['time']}"
    item = next((x for x in feed["signals"] if x["id"] == sid), None)
    if item is None:
        lots = P.get("lots")
        if lots is None and status in ("open", "pending"):
            lots = lot_size(pair, P["entry"], P["sl"])
        item = {"id": sid, "method": method, "name": FEED_NAMES.get(method, method), "pair": pair, "tf": tf,
                "dir": "BUY" if P["dir"] == 1 else "SELL", "order": order, "chat": chat,
                "signal_time": P["time"], "entry": rnd(P["entry"]), "sl": rnd(P["sl"]), "tp": rnd(P.get("tp")),
                "lots": lots, "expires": P.get("expires") or P.get("limit_time")}
        if "early_delta" in P:
            item["early_delta"] = P["early_delta"]
        feed["signals"].append(item)
    if item.get("status") == status and exit_px is None:
        return
    item["status"] = status
    item["updated"] = now_ms or int(time.time() * 1000)
    if exit_px is not None:
        item["exit"], item["close_time"] = rnd(exit_px), close_time or item["updated"]
        risk = abs(P["entry"] - P["sl"])
        if risk:
            item["r"] = round((exit_px - P["entry"]) * P["dir"] / risk, 2)
    # Идэвхтэй бүгд + сүүлийн 48 цагт хаагдсан, нийт ≤ 60
    cut = item["updated"] - 48 * 3600000
    feed["signals"] = [x for x in feed["signals"] if x["status"] in FEED_ACTIVE or x.get("updated", 0) >= cut][-60:]


def sync_vp_scalp(state, enabled, now_ms, deliver, persist):
    """Mirror the H1 gold VP lifecycle, with a Telegram receipt per Scalp chat."""
    if not enabled and "vp_scalp" not in state:
        return
    route = state.setdefault("vp_scalp", {"receipts": {}})
    if enabled:
        route.setdefault("since", now_ms // 60_000 * 60_000)
    else:
        route.pop("since", None)
    receipts = route["receipts"]
    signals = {s["id"]: s for s in state.get("feed", {}).get("signals", [])
               if (s.get("method"), s.get("pair"), s.get("tf")) == ("vp", "XAUUSD", "1h")}
    for sid in receipts.keys() - signals.keys():
        del receipts[sid]
    roles = state.get("chat_roles", {})
    allowed = {str(cid) for cid in state.get("chat_ids", []) if roles.get(str(cid)) == "scalp"}
    for sid, s in signals.items():
        t, status = s["signal_time"], s["status"]
        if status == "open":
            if not enabled or t < route["since"] or not 0 <= now_ms - t < 5 * 60_000:
                continue
            chat_states = receipts.setdefault(sid, {cid: "pending" for cid in sorted(allowed)})
            expected = "pending"
            text = (f"📦 Volume Profile · {s['dir']} · Алт H1 · {fmt_time(t)} (УБ)\n"
                    f"Entry {s['entry']:,.2f} · SL {s['sl']:,.2f} · TP {s['tp']:,.2f}\n"
                    f"PAXG-аар тооцсон жишиг үнэ · Зорилт {VP['tp_r_gold']:g}R")
            if s.get("lots") is not None:
                text += "\n" + gold_lot_line(s["lots"], s["entry"], s["sl"])
        elif status in ("tp", "sl", "time"):
            chat_states = receipts.get(sid, {})
            if "open" not in chat_states.values():
                continue
            expected = "open"
            reason = {"tp": "TP", "sl": "SL", "time": "Хугацааны хаалт"}[status]
            text = (f"📦 VP {s['dir']} · {reason} · Алт H1 · {fmt_time(s['close_time'])} (УБ)\n"
                    f"Дохио {fmt_time(t)} · Хаалтын үнэ {s['exit']:,.2f} · {s['r']:+.2f}R (ботын тооцоо)")
        else:
            continue
        for cid in chat_states:
            if cid in allowed and chat_states[cid] == expected and deliver(cid, text):
                chat_states[cid] = status
                persist()


def report_text(state, now_ms, days=7):
    led = state.get("ledger", [])
    since = now_ms - days * 86400000

    def block(rows):
        groups = {}
        for x in rows:
            groups.setdefault((x["m"], x["k"]), []).append(x["r"])
        lines, total = [], 0.0
        for (m, k), rs in sorted(groups.items(), key=lambda kv: -sum(kv[1])):
            pair, tf = k.split("|")
            name = f"{METHOD_NAMES.get(m, m)} · {PAIRS[pair]['name'] if pair in PAIRS else pair} {TF[tf][4] if tf in TF else tf}"
            w = sum(1 for r in rs if r > 0)
            lines.append(f"{name}: {len(rs)} арилжаа · {w} ашигтай / {len(rs) - w} алдагдал · {sum(rs):+.1f}R")
            total += sum(rs)
        return lines, total
    is_ct = lambda x: "_ct" in x["m"]  # noqa: E731
    is_t = lambda x: x["m"].endswith("_t") and not is_ct(x)  # noqa: E731
    is_d = lambda x: x["m"].endswith("_d")  # noqa: E731
    is_s = lambda x: x["m"].endswith("_s")  # noqa: E731
    main_led = [x for x in led if not is_ct(x) and not is_t(x) and not is_d(x) and not is_s(x)]
    s_led = [x for x in led if is_s(x)]
    ct_led = [x for x in led if is_ct(x)]
    t_led = [x for x in led if is_t(x)]
    d_led = [x for x in led if is_d(x)]
    week, wt = block([x for x in main_led if x["t"] >= since])
    allr, at = block(main_led)
    start = fmt_time(state.get("ledger_start", now_ms))[:5] if led else fmt_time(now_ms)[:5]
    out = [f"📋 Тайлан · сүүлийн {days} хоног ({fmt_time(since)[:5]} – {fmt_time(now_ms)[:5]})"]
    out += week if week else ["Энэ хугацаанд хаагдсан арилжаа алга."]
    if week:
        out.append(f"Нийт: {wt:+.1f}R")
    out += ["", f"📈 Эхэлснээс хойш ({start}-аас)"]
    out += allr if allr else ["Одоогоор хаагдсан арилжаа алга."]
    if allr:
        out.append(f"Нийт: {at:+.1f}R")
    if ct_led:
        cw, cwt = block([x for x in ct_led if x["t"] >= since])
        _, cat = block(ct_led)
        out += ["", f"⚠️ Чигийн эсрэг (туршилт, дээрх дүнд ороогүй)",
                f"Сүүлийн {days} хоног: " + (f"{cwt:+.1f}R" if cw else "хаагдсан арилжаа алга")]
        out += cw
        out += [f"Эхэлснээс хойш: {cat:+.1f}R"]
    if d_led:
        dw, dwt = block([x for x in d_led if x["t"] >= since])
        _, dat = block(d_led)
        out += ["", "📅 Day арилжаа (ижил дохиог өдрийн хаалтаас өмнө хаасан бол, дээрх дүнд ороогүй)",
                f"Сүүлийн {days} хоног: " + (f"{dwt:+.1f}R" if dw else "хаагдсан арилжаа алга")]
        out += dw
        out += [f"Эхэлснээс хойш: {dat:+.1f}R"]
    if t_led:
        tw, twt = block([x for x in t_led if x["t"] >= since])
        _, tat = block(t_led)
        out += ["", "🧪 Туршилтын хослол (дээрх дүнд ороогүй)",
                f"Сүүлийн {days} хоног: " + (f"{twt:+.1f}R" if tw else "хаагдсан арилжаа алга")]
        out += tw
        out += [f"Эхэлснээс хойш: {tat:+.1f}R"]
    if s_led:
        sw, swt = block([x for x in s_led if x["t"] >= since])
        _, sat = block(s_led)
        out += ["", "⚡ Scalp (KhulegScalp, туршилт, дээрх дүнд ороогүй)",
                f"Сүүлийн {days} хоног: " + (f"{swt:+.1f}R" if sw else "хаагдсан арилжаа алга")]
        out += sw
        out += [f"Эхэлснээс хойш: {sat:+.1f}R"]
    out += ["", "R = нэг арилжааны эрсдэл. Спред, шимтгэлийг тооцоогүй. Limit биелээгүй дохиог тоолоогүй."]
    return "\n".join(out)


# ---------------------------------------------------------------- Үндсэн

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def movement_message(event):
    direction = event['direction']
    trend = event.get('daily_direction')
    daily = 'өсөх ↑' if trend == 1 else 'буурах ↓' if trend == -1 else 'өгөгдөл хүрэлцэхгүй'
    agreement = ' — ойрын хөдөлгөөнтэй зөрж байна' if trend in (-1, 1) and trend != direction else ''
    return (f"👀 ХӨДӨЛГӨӨНИЙ МЭДЭГДЭЛ · Алт · 15 минут\n"
            f"{'⬆️ Өсөх' if direction == 1 else '⬇️ Буурах'} бүтэц · {event['kind']}\n"
            f"Баталгаажсан лаа: {fmt_time(event['time'])} (УБ)\n"
            f"Лааны хаалтын үнэ ≈ {fmt_p(event['reference'], 2)}\n"
            f"200 өдрийн чиг: {daily}{agreement}\n\n"
            "Энэ нь ойрын хөдөлгөөний мэдэгдэл. Оролт, SL/TP баталгаажаагүй; шууд оролтын заавар биш.")


def movement_status(state, key):
    slot = state.get('movement_watch', {}).get(key)
    if not slot:
        return '👀 Хөдөлгөөний хяналт: асаалттай · анхны шалгалт хүлээж байна.'
    labels = {'initialized': 'шинэ хаагдсан лаа хүлээж байна', 'no_break': 'шинэ бүтцийн эвдрэл алга',
              'weak_break': 'эвдрэл гарсан ч хүчний нөхцөл бүрдээгүй', 'cooldown': 'ижил чиглэлийн давталтыг хязгаарлав',
              'stale_bar': 'лааны өгөгдөл хоцорсон', 'queued': 'хөдөлгөөн илэрсэн', 'no_recipients': 'идэвхтэй хүлээн авагч алга'}
    text = f"👀 Хөдөлгөөний хяналт: {labels.get(slot.get('status'), 'шалгаж байна')}"
    text += f" · сүүлийн лаа {fmt_time(slot['watermark'])} (УБ)."
    last = slot.get('last_alert')
    if last:
        text += (f"\n• Сүүлийн мэдэгдэл: {fmt_time(last['time'])} · {'өсөх' if last['direction'] == 1 else 'буурах'}"
                 f" · хүргэлтийн баталгаа {last['acknowledged']}/{last['recipients']} чат.")
    if slot.get('pending'):
        text += '\n• Хүргээгүй чатад хугацааны хязгаарт дахин оролдож байна.'
    return text


def entry_message(kind, plan):
    side = 'BUY STOP' if plan['direction'] == 1 else 'SELL STOP'
    title = f"🧪 XAUUSD · 15м · {side} · Breakout v1"
    levels = f"Entry: {plan['entry']:.2f}\nSL: {plan['sl']:.2f}\nTP: {plan['tp']:.2f} (2R)"
    if kind == 'setup':
        daily = plan.get('daily_direction')
        context = ('\n⚠️ Өдрийн чигийн эсрэг богино хугацааны дохио.'
                   if daily in (-1, 1) and daily != plan['direction'] else '')
        return (f"{title}\n{levels}\n"
                f"Лот: {plan['lots']:.2f} · SL + тооцсон зардал ≈ ${plan['modeled_risk_usd']:.2f}\n"
                f"Идэвхжих: {fmt_time(plan['publish_at'])} (УБ)\n"
                f"Оролт хүчинтэй: {fmt_time(plan['expires'])} хүртэл (УБ)\n"
                "Идэвхжихээс өмнө Entry эсвэл SL-д хүрвэл хүчингүй. Идэвхжсэний дараа Entry-ээс өмнө SL-д хүрвэл цуцална.\n"
                "Оролт хүрснээс хойш дээд тал нь 6 цаг; захын амралтаас өмнө хаана. Хоцорсон оролтыг бүү хөө."
                f"{context}\nҮнийн эх: XAUT → спотын зөрүүгээр зассан; брокерын үнэ зөрж болно.\n"
                "Туршилтын дохио. Лотын тооцоо 100 унц/лот, $0.60/унц зардалтай; гулсалт нэмэгдэж болно.\n"
                f"ID: {plan['id']}")
    if kind == 'filled':
        return (f"{title}\n🟢 Үнэ оролтын түвшинд хүрсэн (ботын өгөгдлөөр).\n{levels}\n"
                f"Тооцоолсон оролт: {plan['fill']:.2f}\n"
                f"Хугацаагаар хаах: {fmt_time(plan['hold_until'])} (УБ), эсвэл захын амралтаас өмнө.\n"
                f"Энэ нь брокерын fill баталгаа биш.\nID: {plan['id']}")
    labels = {'tp': '✅ TP түвшинд хүрсэн', 'sl': '🔴 SL түвшинд хүрсэн',
              'time_exit': '⏰ Хугацаагаар хаах', 'expired': '⌛ Оролтын хугацаа дууссан — цуцлах',
              'cancelled': '❌ Entry-ээс өмнө SL хүрсэн — цуцлах',
              'crossed_before_publication': '❌ Идэвхжихээс өмнө түвшин хүрсэн — дохио хүчингүй',
              'cancelled_market_close': '❌ Захын амралт — хүлээгдэж буй оролтыг цуцлах',
              'market_closed': '⚠️ Зах хаалттай — брокерын төлөвийг шалгах',
              'data_gap': '⚠️ Өгөгдөл тасарсан — SL/TP дарааллыг батлах боломжгүй, брокерын төлөвийг шалгах',
              'ambiguous_entry_sl': '⚠️ Entry ба SL нэг минутанд хүрсэн — дараалал тодорхойгүй',
              'ambiguous_sl_tp': '⚠️ SL ба TP нэг минутанд хүрсэн — дараалал тодорхойгүй'}
    extra = (f"\nГарах үнэ: {plan['exit']:.2f} · зардлын өмнөх хөдөлгөөн {plan['gross_pips']:+.1f} pip"
             if 'exit' in plan else '')
    return (f"{title}\n{labels.get(plan['status'], plan['status'])}\n{levels}{extra}\n"
            f"Үнийн өгөгдлөөр тооцсон; брокерын бодит гүйцэтгэл биш.\nID: {plan['id']}")


def entry_status(slot, now_ms):
    if not slot:
        return '🧪 Breakout Entry/SL/TP: анхны шалгалт хүлээж байна.'
    labels = {'initialized': 'шинэ дохио хүлээж байна', 'no_break': 'бүтцийн шинэ сэтлэлт алга',
              'weak_break': 'сэтлэлтийн хүч хүрээгүй', 'cooldown': 'ижил чигийн завсарлага',
              'basis_stale': 'спот үнийн зөрүү хуучирсан тул шинэ дохиог түр зогсоосон',
              'late_detection': 'шинэ дохиог цагт нь илгээх цонх өнгөрсөн',
              'risk_distance': 'SL-ийн зай тохироогүй', 'minimum_lot_over_budget': 'хамгийн бага лот эрсдэлийн төсвөөс их',
              'fixed_lot_over_budget': 'тогтмол лотын эрсдэл төсвөөс их',
              'crossed_before_publication': 'илгээхээс өмнө Entry/SL хүрсэн',
              'missing_current_quote': 'одоогийн минутын үнэ баталгаажаагүй', 'disabled': 'унтраалттай'}
    plan = slot.get('active')
    text = f"🧪 Breakout Entry/SL/TP: {labels.get(slot.get('status'), slot.get('status', 'шалгаж байна'))}"
    if now_ms - slot.get('evaluated_at', slot.get('initialized_at', 0)) > 180000:
        text += '\n⚠️ Шалгалтын төлөв хуучирсан.'
    if slot.get('last_error', {}).get('at', 0) >= slot.get('evaluated_at', 0):
        text += '\n⚠️ Сүүлийн шалгалт алдаатай.'
    if plan:
        text += (f"\n{'BUY STOP' if plan['direction'] == 1 else 'SELL STOP'} · {plan['status']}"
                 f"\nEntry {plan['entry']:.2f} · SL {plan['sl']:.2f} · TP {plan['tp']:.2f}"
                 f"\nTelegram баталгаажсан: {len(plan.get('delivered_to', {}))} чат"
                 f"\nОролтын хугацаа: {fmt_time(plan['expires'])} (УБ)")
    return text


def update_text(config, state, now_ms, inspect, *, recipient=None):
    """Хүсэлт гарсан үеийн өгөгдлөөр төлөвийг тайлбарлана; дохио илгээх/төлөв солихгүй."""
    names = {"smc": "🧠 SMC", "smc_retest": "🧪 SMC M5 ретест", "vp": "📦 Volume Profile", "amd": "⚡ AMD", "va80": "🧪 VA 80%",
             "ema": "📊 EMA", "st": "📈 Supertrend", "dtc": "🧪 DTC", "flow_continuation": "🧪 M1 үргэлжлэл"}
    labels = {"pending": "⏳ Limit хүлээгдэж байна", "filled": "🟢 Limit хүрсэн (тооцоолсон)",
              "open": "🟢 Дохио нээлттэй (тооцоолсон)", "tp": "өмнөх дохио TP хүрсэн",
              "sl": "өмнөх дохио SL хүрсэн", "expired": "өмнөх Limit-ийн хугацаа дууссан",
              "skip": "SL-ийн зайн шүүлтүүрт тэнцээгүй", "time": "өмнөх дохионы хугацаа дууссан",
              "data_gap": "Үнийн өгөгдөл тасарсан тул хаалт тодорхойгүй"}
    out = [f"📍 Одоогийн төлөв · {fmt_time(now_ms)} (УБ)"]
    if config.get("fib_m10") or state.get("fib_m10", {}).get("active"):
        out.append("Auto Fib M10 · Shadow" if config.get("fib_m10_shadow") else
                   fib_m10.status(state.get("fib_m10", {}), fmt_time))
    if "gold_lots" in state:
        out.append(f"Алтны шинэ дохионы хэмжээ · {state['gold_lots']:.2f} лот")
    for w in config.get("watch", []):
        if w.get("pair") not in PAIRS or w.get("tf") not in TF:
            continue
        pair, tf = w["pair"], w["tf"]
        out += ["", f"{PAIRS[pair]['name']} · {TF[tf][4]}"]
        if w.get('movement_watch') and pair == 'XAUUSD' and tf == '15m':
            out.append(movement_status(state, f'{pair}|{tf}'))
        if w.get('entry_plan') and pair == 'XAUUSD' and tf == '15m':
            out.append(entry_status(state.get('entry_plans', {}).get(f'{pair}|{tf}', {}), now_ms))
        if PAIRS[pair].get("weekend_closed") and not market_open(now_ms):
            out.append("ℹ️ Зах зээлийн амралтын цаг. Шинэ брокерын лаа хүлээж байна.")
        methods = [m for m in names if w.get(m, m in ("ema", "smc"))]
        for method in methods:
            if method in ("smc", "smc_retest") and config.get("smc_shadow"):
                out.append(f"{names[method]} · Shadow")
                continue
            if method == "flow_continuation" and w.get("flow_continuation_shadow"):
                out.append(f"{names[method]} · Shadow горим · Үр дүнг бүртгэж байна.")
                continue
            try:
                bars, P, direction = inspect(w, method)
                if not bars:
                    raise DataError("лааны өгөгдөл алга")
                bar = bars[-1]
                if now_ms - bar["ct"] > 2 * TF[tf][0] * 1000:
                    out.append(f"{names[method]}: ⚠️ Өгөгдөл хуучирсан · сүүлийн лаа {fmt_time(bar['ct'])}. Одоогийн дохиог батлахгүй.")
                    continue
                out.append(f"{names[method]} · үнэ ≈ {fmt_p(bar['c'], PAIRS[pair]['dec'])}")
                closed = [b for b in bars if b["ct"] < now_ms]
                if closed:
                    out.append(f"• Сүүлийн хаагдсан лаа: {fmt_time(closed[-1]['ct'] + 1)} (УБ)")
                if direction is not None:
                    out.append("• 200 өдрийн чиг: " + ("өсөх ↑" if direction == 1 else "буурах ↓" if direction == -1 else "өгөгдөл хүрэлцэхгүй"))
                if not P:
                    out.append("• Шинэ дохио гараагүй — аргын оролтын нөхцөл, чигийн шүүлтүүр бүрдээгүй.")
                    continue
                status = P.get("status", "open")
                if method == "va80" and state.get("chat_roles", {}).get(str(recipient)) == "scalp":
                    prior = state.get("va", {}).get(f"{pair}|{tf}", {})
                    if prior.get("time") != P["time"] or str(recipient) not in prior.get("entry_ids", {}):
                        out.append(f"• {fmt_time(P['time'])} · Энэ чатад оролтын мэдэгдэл баталгаажаагүй.")
                        continue
                if pair == 'XAUUSD' and method in ('smc', 'vp', 'amd', 'va80', 'dtc') and status in ('open', 'filled', 'pending'):
                    bucket = {'amd': 'scalp', 'va80': 'va'}.get(method, method)
                    prior = state.get(bucket, {}).get(f'{pair}|{tf}', {})
                    decision = state.get('auction_v1', {}).get(f"{method}|{pair}|{tf}|{P['time']}|{P['dir']}", {})
                    if GATES_ENTRY and not (prior.get('sent') and prior.get('time') == P['time']) and decision.get('verdict') != 'allow':
                        reason = {'block': 'эсрэг хөдөлгөөн батлагдсан', 'expired': 'хугацаа дууссан'}.get(decision.get('verdict'), 'өгөгдөл хүлээж байна')
                        out.append(f'• Автомат оролт зөвшөөрөгдөөгүй · order flow · {reason}.')
                        continue
                if method == "amd" and pair == "XAUUSD" and not AMD.get("telegram", True):
                    out.append("• 🧪 Shadow: алтны AMD-ийг арилжаанд санал болгохгүй, зөвхөн бүртгэнэ.")
                    continue
                if method in ("vp", "amd", "va80") and P.get("age", 0) > 2 and status == "open":
                    out.append(f"• Өмнөх боломж: {fmt_time(P['time'])}. Шинэ дохио биш; одоо оролт санал болгохгүй.")
                    continue
                out.append(f"• {labels.get(status, status)} · {'BUY' if P['dir'] == 1 else 'SELL'} · {fmt_time(P['time'])}")
                if method == "va80" and "early_delta" in P:
                    out.append(f"• Delta-тай эрт оролт · PAXG Delta {P['early_delta']:+.2f}")
                if status in ("open", "filled", "pending"):
                    out.append("• Entry {0} · SL {1} · TP {2}".format(
                        *(fmt_p(P.get(k), PAIRS[pair]['dec']) if P.get(k) is not None else "—" for k in ("entry", "sl", "tp"))))
                    if method in ("smc_retest", "flow_continuation"):
                        out.append("• " + scalp_bound_line(P))
                else:
                    out.append("• Одоогоор шинэ идэвхтэй дохио алга.")
            except Exception as e:  # noqa: BLE001
                print("UPDATE АЛДАА", pair, tf, method, type(e).__name__)
                out.append(f"{names[method]}: ⚠️ Өгөгдөл/тооцооллын алдаа. Энэ аргын төлөвийг баталж чадсангүй.")
    out += ["", "Энэ нь үнийн өгөгдлөөр тооцсон төлөв; MT5-ийн бодит захиалга, fill биш."]
    return "\n".join(out)


def observe_m10_shadow(journal, watch, primary, trend, poll_ms, basis_record, five_minute_bars):
    """Observe a fresh M10 BOS after the public M15 signal pass, in its own paper journal."""
    now = int(time.time() * 1000)
    if 'started_at' not in journal:
        tick_m10_shadow(journal, None, [], now, 'unknown', market_open)
    close = now // M10_MS * M10_MS
    if now // 900_000 != poll_ms // 900_000 or now - poll_ms > 90_000:
        primary = 'unknown'
    candidate = None
    evaluated = False
    error = None
    if (watch.get('smc_m10_shadow') and close > journal.get('checked_close', 0) and market_open(close - 1)
            and smc_hours_ok(close, watch.get('smc_hours_utc'))):
        basis = basis_record.get('XAUTUSDT')
        if primary == 'unknown' or trend is None or close > poll_ms:
            error = 'primary_unavailable'
        elif basis is None or not 0 <= now // 60_000 - basis_record.get('minute', -100000) <= 15:
            error = 'basis_unavailable'
        else:
            try:
                bars = fetch_closed_xaut_m10(now, http_json=http_json, hosts=BN_HOSTS, basis=basis,
                                             market_open=market_open, five_minute_bars=five_minute_bars)
                if bars[-1]['ct'] + 1 != close:
                    raise ValueError('Latest M10 candle unavailable')
                setup = smc_setup(bars, now, M10_MS, tuple(watch['smc_kinds']), trend,
                                  float(watch.get('smc_min_risk', 0)), watch.get('smc_hours_utc'))
                if (setup and setup['status'] == 'pending' and setup['time'] == close
                        and close > journal['started_at']):
                    candidate = freeze_smc(setup, bars, PAIRS['XAUUSD']['dec'])
                    candidate['expires'] = close + 6 * 3_600_000
                evaluated = True
            except Exception as exc:
                error = 'structure_' + type(exc).__name__
    if candidate or journal.get('active'):
        try:
            fine = fetch_binance('XAUTUSDT', '1m')
            observed = int(time.time() * 1000)
            if observed // 900_000 != poll_ms // 900_000 or observed - poll_ms > 90_000:
                primary = 'unknown'
            if candidate and observed >= close + M10_MS:
                candidate = None
            tick_m10_shadow(journal, candidate, fine, observed, primary, market_open)
        except Exception as exc:
            error = 'minute_' + type(exc).__name__
            evaluated = False
    if evaluated:
        journal['checked_close'] = close
        if error is None:
            journal.pop('observation_error', None)
    if error:
        journal['observation_error'] = {'close': close, 'reason': error}
        print('SMC M10 shadow:', error)


def main():
    global GOLD_LOTS
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    td_key = os.environ.get("TWELVEDATA_KEY", "").strip()
    if not token:
        print("TELEGRAM_TOKEN secret тохируулаагүй байна.")
        return 1

    config = load_json(CONFIG_FILE, {"watch": [{"pair": "XAUUSD", "tf": "1h"}]})
    state = load_json(STATE_FILE, {})
    state.setdefault("orders", {})
    state.setdefault("smc", {})
    state.setdefault("vp", {})
    state.setdefault("st", {})
    state.setdefault("dtc", {})
    state['auction_policy'] = {'version': 'xau-auction-v1', 'source': 'PAXGUSDT', 'methods': ['smc', 'vp', 'amd', 'va80', 'dtc']}
    smc_shadow = config.get("smc_shadow") is True
    state["smc_shadow"] = smc_shadow
    state.pop("sent", None)

    sync_chats(token, state)
    update_requests = state.pop("update_requests", [])
    chats = state["chat_ids"]
    if not chats:
        print("Хүлээн авагч алга. Telegram дээр ботдоо /start гэж бичээд дахин ажиллуулна уу.")
        save_state(state)
        return 1

    watch = [w for w in config.get("watch", []) if w.get("pair") in PAIRS and w.get("tf") in TF]
    GOLD_LOTS = config.get("gold_lots", DEFAULT_GOLD_LOTS)
    if (type(GOLD_LOTS) not in (int, float) or not math.isfinite(GOLD_LOTS)
            or GOLD_LOTS < 0.01 or round(GOLD_LOTS, 2) != GOLD_LOTS):
        raise ValueError("gold_lots must be positive in steps of 0.01")
    state["gold_lots"] = GOLD_LOTS
    m1_watch = next((w for w in watch if (w["pair"], w["tf"]) == ("XAUUSD", "1m")), {})
    m1_mode = "off"
    if m1_watch.get("flow_continuation"):
        m1_mode = "shadow" if m1_watch.get("flow_continuation_shadow") else "telegram"
    state["flow_continuation_mode"] = m1_mode

    if not state.get("started"):
        names = ", ".join(f"{PAIRS[w['pair']]['name']} ({TF[w['tf']][4]})" for w in watch)
        try_send(token, chats[0], "✅ Дохионы бот ажиллаж эхэллээ.\nХянаж буй: " + names +
                 "\n📊 EMA дохио ба 🧠 SMC санааг тус тусад нь энд мэдэгдэнэ.")
        state["started"] = True

    roles = state.setdefault("chat_roles", {})

    def send(text, kind="all", swing_text=None, photo=None, also_scalp=False, require_ack=False):
        """kind: "all" = бүх чат, "swing" = Day чатад илгээхгүй, "day" = Swing чатад илгээхгүй,
        "scalp" = зөвхөн ⚡ Scalp чатад (Scalp чат өөр юу ч авахгүй; 7 хоногийн тайланг тусад нь илгээнэ).
        Чатын үүрэг (эзэмшигч группт /swing, /day, /scalp, /all, /off гэж тохируулна): тохируулаагүй чат scalp-аас
        бусдыг авна. swing_text: Swing чатад өөр (📅 мөргүй) хувилбар илгээх бол.
        also_scalp: Scalp чатад ч давхар илгээнэ (config-д "scalp_copy": true — алтны 15 минутын SMC day дохио)."""
        delivered = False
        delivery_options = {"require_ack": True} if require_ack else {}
        for cid in list(chats):
            role = roles.get(cid)
            if role == "off" or (role == "day" and kind == "swing") or (role == "swing" and kind == "day"):
                continue
            if (kind == "scalp") != (role == "scalp") and not (also_scalp and role == "scalp"):
                continue
            t = swing_text if (role == "swing" and swing_text) else text
            ok = (try_send_photo(token, cid, photo, t, **delivery_options)
                  if photo else try_send(token, cid, t, **delivery_options))
            if photo and ok is None and not require_ack:
                ok = try_send(token, cid, t)
            if ok:
                delivered = True
            elif ok is False:
                chats.remove(cid)  # ботыг блоклосон эсвэл группээс хасагдсан
                print("Хүлээн авагч хасагдлаа:", cid)
        return delivered

    if not state.get("smc_announced"):
        send("🧠 SMC санаа нэмэгдлээ.\nОдоогоос 📊 EMA дохио ба 🧠 SMC санаа тус тусдаа ирнэ. "
             "SMC санаа нь бүтцийн эвдрэл (BOS/CHoCH)-ийн дараа Order Block дээр Limit оролт санал болгоно.")
        state["smc_announced"] = True

    if not state.get("dtc_announced") and any(w.get("dtc") for w in watch):
        send("🧪 Туршилтын дохио нэмэгдлээ: DTC (алт, 15 минут)\n"
             "DTC Trading Club индикаторын 6 EMA туузны дүрмийг хуулбарласан. 3 жилийн туршилтаар ATR ба 200 өдрийн "
             "шүүлтүүртэйгээр бага зэрэг ашигтай гарсан (+27R / 159 арилжаа), гэхдээ одоогийн аргуудаас сул.\n"
             "• 🧪 тэмдэгтэй дохиог 1 сар мөнгө тавихгүйгээр дагаж, бодит үр дүнг харна\n"
             "• SL = сүүлийн 10 лааны хэт цэг, TP = 2R")
        state["dtc_announced"] = True

    if not state.get("st_announced") and any(w.get("st") for w in watch):
        send("📈 Шинэ: NASDAQ 100 · 5 минут · Supertrend + 200 өдрийн чиг\n"
             "3 жилийн 5 минутын өгөгдөл дээр 11 аргыг туршихад NASDAQ-д хамгийн тогтвортой нь энэ гарлаа.\n"
             "• Supertrend (10, 3) чиг эргэх 5 минутын лаа хаагдахад орно, зөвхөн 200 өдрийн чигийн дагуу\n"
             "• SL = Supertrend шугам (хувиар өгнө), Supertrend эсрэг эргэхэд хаах мэдэгдэл ирнэ\n"
             "• Үнийг QQQ ETF-ээр тооцно, брокерын NAS100 дээр SL-ийг хувиар тавина уу\n"
             "• Зөвхөн АНУ-ын биржийн цагаар (Монголын ~21:30–04:00), өдөрт ~1 дохио")
        state["st_announced"] = True

    if not state.get("vp_announced") and any(w.get("vp") for w in watch):
        send("📦 Шинэ арга: Volume Profile + 200 өдрийн чиг (алт, 1 цаг)\n"
             "3 жилийн өгөгдөл дээр 12 аргыг туршихад алтны 1 цагт хамгийн тогтвортой нь энэ гарлаа "
             "(6 хагас жил бүгдэд ашигтай). Иймд алтны 1 цагийн 📊 EMA, 🧠 SMC дохиог үүгээр солив. 15 минутын SMC хэвээр.\n"
             "• Өмнөх өдрийн арилжааны 70% явагдсан муж (Value Area)-аас үнэ гарч 2 цаг тогтвол орно\n"
             "• Зөвхөн 200 өдрийн чигийн дагуу: үнэ 200 өдрийн дунджаас дээр бол зөвхөн BUY, доор бол зөвхөн SELL\n"
             "• SL 1.5 ATR, TP 2R, 24 цагт хүрэхгүй бол хаана. Өдөрт хамгийн ихдээ 1 дохио.")
        state["vp_announced"] = True

    if not state.get("mk2_announced") and any(w.get("pair") in ("SOLUSD", "XAGUSD") for w in watch):
        send("🆕 Шинэ дохио нэмэгдлээ (13 захыг туршсаны дараа)\n"
             "• 📈 Алт · 1 цаг · Supertrend + 200 өдрийн чиг — 3 жилд +52R / 156 арилжаа, 6 хагас жилийн 5-д ашигтай, "
             "параметрийг өөрчлөхөд ч тогтвортой. NASDAQ-тай ижил дүрэм (эргэлтээр орно, SL = шугам, эсрэг эргэхэд гарна)\n"
             "• 📦 Solana SOL/USD · 1 цаг · Volume Profile + 200 өдрийн чиг — 3 жилд +43R / 287 арилжаа, 5/6 хэсэгт ашигтай\n"
             "• 🧪 Мөнгө XAG/USD · 1 цаг · Supertrend — 2 жилд +31R, гэхдээ ашгийн ихэнх нь 2025 оны өсөлтөөс тул туршилтаар\n"
             "S&P 500, Dow, DAX, газрын тос, Bitcoin зэрэг нь туршилтад тэнцээгүй.")
        state["mk2_announced"] = True

    if not state.get("mk3_announced") and any(w.get("pair") in ("BTCUSD", "USDCAD") for w in watch):
        send("🧪 Шинэ туршилтын дохио нэмэгдлээ\n"
             "• 📈 Bitcoin, ETH · 15 минут · Supertrend + 4 цагийн чиг (EMA50) — 4 цагийн лаа EMA50-аас дээр бол "
             "зөвхөн BUY, доор бол зөвхөн SELL. 2.5 жилд BTC +72R (6/6 хэсэгт ашигтай), ETH +104R (5/6), "
             "долоо хоногт тус бүр ~6–7 дохио. Спред/шимтгэлд маш мэдрэмтгий: нэг арилжааны зардал үнийн "
             "~0.06%-аас (BTC) их бол ашиг алга болно\n"
             "• 🧠 USD/CAD · 1 цаг · SMC BOS + 4 цагийн бүтэц + 200 өдрийн чиг — 2 жилд +24R / 56 арилжаа, "
             "ялалт 50%, гэхдээ жишээ цөөн\n"
             "EUR/USD, USD/JPY (15 мин, 3 жил), AUD/USD (1 цаг) туршилтад тэнцээгүй. 🧪 дохиог тайланд тусад нь тоолно.")
        state["mk3_announced"] = True

    if not state.get("day_announced") and any(w.get("day") for w in watch):
        send("📅 Шинэ: Day арилжаа (зөвхөн алт)\n"
             "Одоогийн swing дохио хэвээр. Харин IC Markets-ийн алтны сессийн дотор гарсан 🧠 SMC 15м, 📦 VP 1ц, "
             "📈 Supertrend 1ц дохион дээр «📅 Day арилжаа» гэсэн мөр нэмэгдэнэ.\n"
             "• Позиц IC Markets-ийн өдрийн хаалт (серверийн 23:45, Улаанбаатарын ~04:45, 11/1-ээс ~05:45) хүртэл "
             "хаагдаагүй бол бот «📅 Day хаах» мэдэгдэл илгээнэ — swap төлөхгүй\n"
             "• Day-ээр дагах бол тэр мэдэгдлээр хаана, swing-ээр бол үндсэн хаах мэдэгдлийг хүлээнэ\n"
             "• Day-ийн үр дүнг /report тайланд тусад нь тоолно")
        state["day_announced"] = True

    if not state.get("ct_announced") and config.get("counter_trend"):
        send("⚠️ Шинэ: чигийн ЭСРЭГ дохио (туршилт)\n"
             "Одоогоос VP, SMC, DTC, Supertrend аргууд 200 өдрийн чигийн эсрэг BUY/SELL дохиог ч илгээнэ. "
             "Эдгээр нь «⚠️ ЧИГИЙН ЭСРЭГ» гэсэн тэмдэгтэй ирнэ.\n"
             "• 3 жилийн туршилтаар чигийн эсрэг дохио 5 аргад бүгдэд нь алдагдалтай гарсан (ялалт 27–34%)\n"
             "• Үр дүнг /report тайланд тусад нь тоолно, үндсэн дүнд оруулахгүй\n"
             "• Мөнгө тавихгүйгээр 1 сар ажиглаад бодит үр дүнгээр нь шийдье")
        state["ct_announced"] = True

    if (not state.get("vp_ct_announced") and config.get("counter_trend")
            and any(w.get("vp") and w.get("vp_ct_scalp") and w.get("ct", True) for w in watch)):
        send("⚠️ Туршилт нэмэгдлээ: VP чигийн ЭСРЭГ (алт, 1 цаг)\n"
             "Үнэ өмнөх өдрийн Value Area-аас 200 өдрийн чигийн эсрэг тийш гарч 2 лаа тогтвол "
             "«⚠️ ЧИГИЙН ЭСРЭГ» гэсэн тэмдэгтэй дохио ирнэ.\n"
             "• SL 1.5 ATR, TP 3R, 24 цаг: үндсэн VP-тэй ижил дүрэм\n"
             "• 3 жилийн туршилтаар ийм дохио дунджаар ≈ 0R, сард ~5–6 удаа\n"
             "• Үндсэн VP позиц нээлттэй үед ирэхгүй\n"
             "• Мөнгө тавихгүйгээр ажиглана уу. Үр дүнг 7 хоногийн тайланд тусад нь тоолно", "scalp")
        state["vp_ct_announced"] = True

    # ---- 📅 Day арилжааны туслахууд (swing дохиог өөрчлөхгүй, ижил дохиог 24:00-д хаасан мэтээр хянана)
    days = state.setdefault("day", {})

    def day_msg(w, m, key, msg, P, limit=False):
        """Дохио илгээхийн өмнө: day-д тохирвол мөр нэмж, бүртгэнэ."""
        scalp = bool(w.get("scalp"))
        cut = day_cut(P["time"]) if (w.get("day") or scalp) else None
        if not cut or now_ms >= cut:
            return msg
        days[f"{m}|{key}"] = {"time": P["time"], "dir": P["dir"], "entry": P["entry"], "sl": P["sl"], "cut": cut,
                              "status": "pending" if limit else "open", "pair": w["pair"], "tf": w["tf"],
                              # алтны VP-ийн оролт PAXG-ийн үнээр тул хаах үнийг ч PAXG-аас авна
                              "px": VP["sym"] if (m == "vp" and w["pair"] == "XAUUSD") else None,
                              # ⚡ Scalp хослол: зөвхөн Scalp чатад, үр дүн "_s"; scalp_copy: Day дохиог Scalp чатад ч
                              "kind": "scalp" if scalp else "day", "led": m + ("_s" if scalp else "_d"),
                              "copy": bool(w.get("scalp_copy")) and not scalp,
                              # оролт/SL-ийг тооцсон basis — хаах үнийг ижил basis-ээр авна
                              **{k: P[k] for k in BASIS_KEYS if k in P}}
        return add_day_line(msg, cut, limit, scalp)

    def day_open(m, key, t):
        d = days.get(f"{m}|{key}")
        return d if d and d["time"] == t and d["status"] in ("open", "pending") else None

    def kind_for(m, key, t):
        """Позицийн мэдэгдэл: day-ээр нээлттэй бол хоёр чатад, үгүй бол зөвхөн Swing чатад."""
        return "all" if day_open(m, key, t) else "swing"

    def send_signal(msg, dmsg, photo=None, copy=False):
        """Шинэ дохио: day-д тохирвол хоёр чатад (Swing чатад 📅 мөргүй), үгүй бол зөвхөн Swing чатад.
        copy: day-д тохирсон бол Scalp чатад ч (📅 мөртэй хувилбар)."""
        if dmsg != msg:
            send(dmsg, "all", swing_text=msg, photo=photo, also_scalp=copy)
        else:
            send(msg, "swing", photo=photo)

    def flow_line(method, key, signal):
        row = state.get('auction_v1', {}).get(f"{method}|{key}|{signal['time']}|{signal['dir']}", {})
        labels = {'neutral': 'саармаг', 'acceptance': 'түвшний гадна тогтсон', 'reclaim': 'түвшнээ буцааж авсан'}
        if row.get('verdict') not in ('allow', 'block') or row.get('pattern') not in labels:
            return ''
        label = labels[row['pattern']] + (' · эсрэг' if row['verdict'] == 'block' else '')
        return f'\nOrder flow (бүртгэл, оролтыг шүүхгүй) · PAXGUSDT · {label}'

    def chart_title(w, method, d):
        return f"{PAIRS[w['pair']]['name']} · {TF[w['tf']][4]} · {method} {'BUY' if d == 1 else 'SELL'}"

    def day_result(m, key, t, r, exit_px=None, how=None):
        """Үндсэн позиц хаалтаас өмнө хаагдвал day-ийн үр дүн ижил."""
        d = day_open(m, key, t)
        if d:
            record(state, d.get("led", m + "_d"), key, r, d, exit_px, how)
            d["status"] = "done"

    def day_fill(m, key, t, status):
        d = days.get(f"{m}|{key}")
        if d and d["time"] == t and d["status"] == "pending":
            d["status"] = "open" if status == "filled" else ("cancel" if status == "expired" else d["status"])

    def day_sweep():
        for dk, d in days.items():
            if d["status"] not in ("open", "pending") or now_ms < d["cut"]:
                continue
            sc = d.get("kind") == "scalp"
            dkind, copy = ("scalp" if sc else "day"), bool(d.get("copy"))
            if d["status"] == "pending":
                d["status"] = "cancel"
                send(f"{'⚡ Scalp' if sc else '📅 Day'} · {METHOD_NAMES.get(dk.split('|')[0], '')} · "
                     f"{head(d['pair'], d['tf'], d['dir'])}\n"
                     f"Limit {fmt_p(d['entry'], PAIRS[d['pair']]['dec'])} өдрийн хаалт хүртэл биелсэнгүй. "
                     + ("Захиалгаа цуцална уу." if sc else "Day-ээр бол захиалгаа цуцална уу."), dkind, also_scalp=copy)
                continue
            try:
                if d.get("px"):
                    pb = cache.get(("vp_1h", d["px"])) or fetch_binance(d["px"], "1h")
                else:
                    pb = get_bars(d["pair"], d["tf"])
                price = rebase(pb[-1:], d)[-1]["c"]
            except Exception as e:  # noqa: BLE001
                print("Day: үнэ алга", dk, e)
                continue
            m, key = dk.split("|", 1)
            r = (price - d["entry"]) * d["dir"] / abs(d["entry"] - d["sl"])
            dec = PAIRS[d["pair"]]["dec"]
            if sc:
                send(f"⚡ Scalp хаах · {METHOD_NAMES.get(m, m)} · {head(d['pair'], d['tf'], d['dir'])}\n"
                     f"IC Markets-ийн өдрийн хаалт ойртлоо. TP/SL-д хүрээгүй тул {fmt_p(price, dec)} орчимд хаана уу. "
                     f"Үр дүн ≈ {r:+.1f}R", "scalp")
            else:
                send(f"📅 Day хаах · {METHOD_NAMES.get(m, m)} · {head(d['pair'], d['tf'], d['dir'])}\n"
                     f"IC Markets-ийн өдрийн хаалт (swap) ойртлоо. Day арилжаагаа {fmt_p(price, dec)} орчимд хаана уу. "
                     f"Үр дүн ≈ {r:+.1f}R\n"
                     "Swing-ээр барьж байгаа бол үндсэн дохионы хаах мэдэгдлийг хүлээнэ.", "day", also_scalp=copy)
            record(state, d.get("led", m + "_d"), key, r, d, price, "day")
            d["status"] = "done"
            print(f"  → 📅 Day хаах {dk} {r:+.2f}R")
        for dk in [k for k, d in days.items() if d["status"] in ("done", "cancel") and now_ms - d["cut"] > 3 * 86400000]:
            del days[dk]

    def track_ema(key, w, bars, res, now_ms, step_ms):
        L = res["last"]
        if not L:
            print(f"{key}: EMA дохио алга")
            return
        order = limit_order(bars, L, now_ms, step_ms)
        rec = state["orders"].get(key)
        print(f"{key}: EMA сүүлийн дохио {fmt_time(L['time'])} · limit {order['status']}")
        if not rec or rec.get("time") != L["time"]:
            if order["status"] in ("pending", "filled"):
                cancel_prev = None
                if rec and rec.get("status") == "pending":
                    cancel_prev = "BUY" if rec.get("dir") == 1 else "SELL"
                market_ok = res["action"] in ("buy", "sell") and order["status"] == "pending"
                send(order_message(w["pair"], w["tf"], L, order, res["price"], market_ok, cancel_prev), "swing")
                print("  → EMA дохио илгээлээ")
                state["orders"][key] = {"time": L["time"], "dir": L["dir"], "status": order["status"], "sent": True}
                return
            state["orders"][key] = {"time": L["time"], "dir": L["dir"], "status": order["status"]}
            return
        if order["status"] != rec.get("status"):
            msg = transition_message(w["pair"], w["tf"], L, order, rec.get("status"))
            if msg:
                send(msg, "swing")
                print(f"  → EMA {rec.get('status')} → {order['status']}")
            if rec.get("sent") and order["status"] in ("tp", "sl"):
                record(state, "ema", key, RULES["tp_r"] if order["status"] == "tp" else -1.0,
                       {"dir": L["dir"], "entry": order["limit"], "sl": order["sl"], "time": L["time"]},
                       order["tp"] if order["status"] == "tp" else order["sl"], order["status"])
            rec["status"] = order["status"]

    def track_smc(key, w, bars, price, now_ms, step_ms, kinds, htf, htf_tf, ct=False):
        bucket = "smc_ct" if ct else "smc"
        label = "SMC эсрэг" if ct else "SMC"
        scalp = bool(w.get("scalp")) and not ct   # ⚡ зөвхөн Scalp чатад, IC-ийн өдрийн хаалтаар хаана
        copy = bool(w.get("scalp_copy")) and not ct
        rec = state.setdefault(bucket, {}).get(key)
        S = smc_setup(bars, now_ms, step_ms, kinds, htf, float(w.get("smc_min_risk", 0)), w.get("smc_hours_utc"))
        if S and w['pair'] == 'XAUUSD' and (not rec or rec.get('time') != S['time']) and S['status'] in ('filled', 'pending'):
            if S['status'] == 'filled' or not check_entry(state, 'smc', key, S, now_ms):
                S = None  # continue to track a previously announced frozen order
        S = select_smc(rec, S, bars, now_ms, step_ms)
        if S:
            S["htf_tf"] = htf_tf
            S["sma"] = bool(w.get("smc_sma"))
            S["ct"] = ct
            S["test"] = bool(w.get("test"))
        if not S:
            print(f"{key}: {label} бүтэц алга")
            return
        print(f"{key}: {label} {S['kind']} {'BUY' if S['dir'] == 1 else 'SELL'} {fmt_time(S['time'])} · {S['status']}")
        if not rec or rec.get("time") != S["time"]:
            if (ct or scalp) and not rec and S["status"] != "pending":
                print("  (анх нэмэгдсэн тул хуучин санааг илгээхгүй, зөвхөн тэмдэглэв)")
            elif S["status"] in ("pending", "filled"):
                if w['pair'] == 'XAUUSD':
                    S = freeze_smc(S, bars, PAIRS[w['pair']]['dec'])
                if smc_shadow:
                    state[bucket][key] = dict(time=S["time"], dir=S["dir"], status=S["status"],
                                              sent=False, shadow=True, frozen=S)
                    return
                cancel_prev = None
                if rec and rec.get("status") == "pending":
                    cancel_prev = "BUY" if rec.get("dir") == 1 else "SELL"
                msg = smc_message(w["pair"], w["tf"], S, price, cancel_prev) + flow_line('smc', key, S)
                dmsg = msg if ct else day_msg(w, bucket, key, msg, S, limit=S["status"] == "pending")
                if scalp and dmsg == msg:
                    # IC-ийн сессээс гадуур (туршилтад оруулаагүй) — илгээхгүй
                    print(f"  ({label} scalp: IC сессээс гадуур тул илгээхгүй)")
                    state[bucket][key] = {"time": S["time"], "dir": S["dir"], "status": S["status"]}
                    return
                png = render_chart([b for b in bars if b["ct"] < now_ms], step_ms, chart_title(w, "SMC " + S["kind"], S["dir"]),
                                   S, "smc", {"level": S["level"], "level_time": S["level_time"], "ob": S["ob"],
                                              "ob_time": S.get("ob_time"), "fvg": S["fvg"], "label": S["kind"],
                                              "dec": PAIRS[w["pair"]]["dec"]}, n_before=50)
                if scalp:
                    send(dmsg, "scalp", photo=png)
                else:
                    send_signal(msg, dmsg, png, copy)
                if not ct:
                    if rec and rec.get("status") == "pending":
                        reconcile_smc_feed(state, now_ms, replaced=(key, rec["time"]))
                    feed_put(state, "smc", key, S, S["status"], "limit",
                             "scalp" if scalp else ("day" if dmsg != msg else "swing"), now_ms)
                print(f"  → {label} санаа илгээлээ")
                state[bucket][key] = {"time": S["time"], "dir": S["dir"], "status": S["status"], "sent": True}
                if S.get('_frozen_version'):
                    state[bucket][key]['frozen'] = S
                return
            state[bucket][key] = {"time": S["time"], "dir": S["dir"], "status": S["status"]}
            return
        if S["status"] != rec.get("status"):
            if rec.get("shadow"):
                if S["status"] in ("tp", "sl"):
                    win = S["status"] == "tp"
                    record(state, "smc_shadow_t", key, SMC["tp_r"] if win else -1.0,
                           S, S["tp"] if win else S["sl"], S["status"])
                rec.update(status=S["status"], frozen=S)
                return
            msg = ct_tag(smc_transition(w["pair"], w["tf"], S, rec.get("status")), ct)
            dopen = None if ct else day_open(bucket, key, S["time"])
            if smc_shadow:
                msg = None
            if msg and scalp:
                if dopen and rec.get("sent"):   # өдрийн хаалтаар хаасны дараах мэдэгдлийг Scalp чатад илгээхгүй
                    send(msg, "scalp")
                    print(f"  → {label} scalp {rec.get('status')} → {S['status']}")
            elif msg:
                send(msg, "swing" if ct else kind_for(bucket, key, S["time"]), also_scalp=copy and bool(dopen))
                print(f"  → {label} {rec.get('status')} → {S['status']}")
            if rec.get("sent") and not ct:
                fx = (S["tp"] if S["status"] == "tp" else S["sl"]) if S["status"] in ("tp", "sl") else None
                feed_put(state, "smc", key, S, S["status"], now_ms=now_ms, exit_px=fx, close_time=S.get("close_time"))
            if rec.get("sent") and S["status"] in ("tp", "sl"):
                r = SMC["tp_r"] if S["status"] == "tp" else -1.0
                xp = S["tp"] if S["status"] == "tp" else S["sl"]
                if not scalp:   # scalp-ийн үр дүнг зөвхөн day бүртгэлээр ("smc_s") тоолно
                    record(state, bucket + ("_t" if w.get("test") else ""), key, r, S, xp, S["status"])
                if not ct:
                    day_result(bucket, key, S["time"], r, xp, S["status"])
            elif not ct:
                day_fill(bucket, key, S["time"], S["status"])
            rec["status"] = S["status"]
        if rec.get('frozen'):
            rec['frozen'] = S

    def track_vp(key, w, now_ms, ct=False):
        bucket = "vp_ct" if ct else "vp"
        label = "VP эсрэг" if ct else "VP"
        # ⚠️ VP эсрэг: config-д "vp_ct_scalp": true бол зөвхөн ⚡ Scalp чатад (бусад чат off үүрэгтэй).
        ct_kind = "scalp" if (ct and w.get("vp_ct_scalp")) else "swing"
        step_ms = TF["1h"][0] * 1000
        gold = w["pair"] == "XAUUSD"
        sym = VP["sym"] if gold else PAIRS[w["pair"]]["sym"]   # алтны эзэлхүүнийг PAXG-аас
        if ("vp_1h", sym) not in cache:
            raw = fetch_binance(sym, "1h")
            cache[("vp_1h", sym)] = [b for b in raw if market_open(b["ct"] + 1 - step_ms)] if gold else raw
        pbars = cache[("vp_1h", sym)]
        daily = get_daily() if gold else get_daily_bn(sym)
        vstep = None if gold else PAIRS[w["pair"]].get("vp_step", 1.0)
        if len(pbars) < 100 or len(daily) < VP["sma"] + 5:
            raise DataError(f"VP: өгөгдөл хүрэлцэхгүй ({len(pbars)} цаг, {len(daily)} өдөр)")
        rec = state.setdefault(bucket, {}).get(key)
        price = pbars[-1]["c"]
        prev, prev_kind = None, "swing"
        if rec and rec.get("status") == "open":
            st, t_ms, px = vp_outcome(rebase(pbars, rec), rec, now_ms)
            if st != "open":
                # Илгээгээгүй (хуучирсан) эсрэг дохионы хаалтыг мэдэгдэхгүй.
                prev = (ct_tag(vp_close_text(w["pair"], w["tf"], rec, st, t_ms, px), ct)
                        if rec.get("sent") or not ct else None)
                prev_kind = ct_kind if ct else kind_for(bucket, key, rec["time"])
                if rec.get("sent"):
                    r = (px - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
                    record(state, bucket, key, r, rec, px, st)
                    if not ct:
                        feed_put(state, "vp", key, rec, st, now_ms=now_ms, exit_px=px, close_time=t_ms)
                    if not ct:
                        day_result(bucket, key, rec["time"], r, px, st)
                rec["status"] = st
        # Алтны эсрэг VP ч TP 3R (BOSFib-ийн 200 өдрийн шүүлтүүргүй 3R туршилттай ижил).
        S = stamp_basis(vp_signal(pbars, daily, now_ms, step_ms, side=-1 if ct else 1, step=vstep,
                                     tp_r=VP["tp_r_gold"] if gold else None), pbars)
        trend = sma_trend_fn(daily)(now_ms)
        print(f"{key}: {label} {'BUY' if S and S['dir'] == 1 else 'SELL' if S else 'дохио алга'}"
              f"{' ' + fmt_time(S['time']) if S else ''} · 200 өдрийн чиг {'↑' if trend == 1 else '↓' if trend == -1 else '?'}")
        # Чигийн дагуух VP нээлттэй үед эсрэг дохио авахгүй (нэг удаад нэг VP позиц, үндсэн VP-г хөндөхгүй).
        main_open = ct and (state.get("vp", {}).get(key) or {}).get("status") == "open"
        if main_open and S and (not rec or rec.get("time") != S["time"]):
            print("  (чигийн дагуух VP нээлттэй тул эсрэг дохиог алгасав)")
        # Өмнөх позиц нээлттэй бол шинэ дохио авахгүй (туршилттай адил: нэг удаад нэг позиц)
        if (S and not main_open and (not rec or rec.get("time") != S["time"])
                and not (rec and rec.get("status") == "open")):
            st, t_ms, px = vp_outcome(pbars, S, now_ms)
            sent = False
            stale = S["age"] >= VP["fresh_bars"] or now_ms - S["time"] > VP["fresh_bars"] * step_ms
            if (not rec or ct) and stale:   # эсрэг дохиог хожуу (хуучирсан үед) хэзээ ч илгээхгүй
                print("  (хуучин дохиог илгээхгүй, зөвхөн тэмдэглэв)")
            elif st == "open":
                if not check_entry(state, 'vp', key, S, now_ms):
                    if prev:
                        send(prev, prev_kind)
                    return
                if prev:
                    send(prev, prev_kind)
                    print(f"  → {label} позиц хаагдлаа")
                msg = vp_message(w["pair"], w["tf"], S, price, None, ct) + flow_line('vp', key, S)
                closed = [b for b in pbars if b["ct"] < now_ms]
                sk = next((day_key(b, step_ms) for b in closed if b["ct"] + 1 >= S["time"]), None)
                ds = next((b["ct"] + 1 - step_ms for b in closed if day_key(b, step_ms) == sk), S["time"])
                png = render_chart(closed, step_ms, chart_title(w, "Volume Profile", S["dir"]), S, "vp",
                                   {"va": S["va"], "day_start": ds, "dec": PAIRS[w["pair"]]["dec"]}, n_before=30)
                dmsg = msg if ct else day_msg(w, bucket, key, msg, S)
                if ct_kind == "scalp":
                    send(msg, "scalp", photo=png)
                else:
                    send_signal(msg, dmsg, png)
                if not ct:
                    feed_put(state, "vp", key, S, "open", "market", "day" if dmsg != msg else "swing", now_ms)
                print(f"  → {label} дохио илгээлээ")
                prev, sent = None, True
            state[bucket][key] = {"time": S["time"], "dir": S["dir"], "entry": S["entry"], "sl": S["sl"],
                                  "tp": S["tp"], "status": st, "sent": sent,
                                  **{k: S[k] for k in BASIS_KEYS if k in S}}
        if prev:
            send(prev, prev_kind)
            print(f"  → {label} позиц хаагдлаа")

    def track_st(key, w, bars, now_ms, ct=False):
        bucket = "st_ct" if ct else "st"
        label = "Supertrend эсрэг" if ct else "Supertrend"
        kind = w.get("st_trend", "sma")
        led_m = bucket + ("_t" if w.get("test") else "")
        if kind == "4h_ema50":
            daily, trend = None, ema_trend_fn(get_bars(w["pair"], "4h"), now_ms)
            if not trend(now_ms):
                raise DataError(f"{key}: 4 цагийн өгөгдөл хүрэлцэхгүй")
        else:
            daily, trend = get_daily_for(w["pair"]), None
            if len(daily) < VP["sma"] + 5:
                raise DataError(f"{key}: өдрийн өгөгдөл хүрэлцэхгүй ({len(daily)})")
        rec = state.setdefault(bucket, {}).get(key)
        price = bars[-1]["c"]
        prev, prev_kind = None, "swing"
        if rec and rec.get("status") == "open":
            out = st_outcome(bars, supertrend([b for b in bars if b["ct"] < now_ms]), rec, now_ms)
            if out:
                prev = ct_tag(st_close_text(w["pair"], w["tf"], rec, out), ct)
                prev_kind = "swing" if ct else kind_for(bucket, key, rec["time"])
                if rec.get("sent"):
                    r = (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
                    record(state, led_m, key, r, rec, out["exit"], out["status"])
                    if not ct:
                        day_result(bucket, key, rec["time"], r, out["exit"], out["status"])
                rec["status"] = out["status"]
        P = st_signal(bars, daily, now_ms, side=-1 if ct else 1, trend=trend)
        print(f"{key}: {label} {('BUY' if P['dir'] == 1 else 'SELL') + ' ' + fmt_time(P['time']) + ' · ' + P['status'] if P else 'дохио алга'}")
        if P and (not rec or rec.get("time") != P["time"]) and not (rec and rec.get("status") == "open"):
            if not rec and (P["age"] >= ST["fresh_bars"] or now_ms - P["time"] > ST["fresh_bars"] * TF[w["tf"]][0] * 1000):
                print("  (анх нэмэгдсэн тул хуучин дохиог илгээхгүй, зөвхөн тэмдэглэв)")
            elif P["status"] == "open":
                if prev:
                    send(prev, prev_kind)
                    print(f"  → {label} позиц хаагдлаа")
                msg = st_message(w["pair"], w["tf"], P, price, None, ct, bool(w.get("test")), kind)
                closed = [b for b in bars if b["ct"] < now_ms]
                png = render_chart(closed, TF[w["tf"]][0] * 1000, chart_title(w, "Supertrend", P["dir"]), P, "st",
                                   {"line": supertrend(closed), "dec": PAIRS[w["pair"]]["dec"]}, n_before=60)
                send_signal(msg, msg if ct else day_msg(w, bucket, key, msg, P), png)
                print(f"  → {label} дохио илгээлээ")
                prev = None
                P["sent"] = True
            state[bucket][key] = {k: P.get(k) for k in ("time", "dir", "entry", "sl", "status", "sent")}
        if prev:
            send(prev, prev_kind)
            print(f"  → {label} позиц хаагдлаа")

    def track_amd(key, w, bars, now_ms):
        step_ms = TF[w["tf"]][0] * 1000
        daily = get_daily()
        if len(daily) < VP["sma"] + 5:
            raise DataError(f"{key}: өдрийн өгөгдөл хүрэлцэхгүй ({len(daily)})")
        scal = state.setdefault("scalp", {})
        rec = scal.get(key)
        price = bars[-1]["c"]
        if rec and rec.get("status") == "open":
            out = amd_outcome(bars, rec, now_ms)
            if out:
                r = (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
                if rec.get("shadow"):
                    record(state, "amd_t", key, r, rec, out["exit"], out["status"])
                if rec.get("sent"):
                    send(amd_close_text(w["pair"], w["tf"], rec, out, r), "scalp")
                    record(state, "amd_s", key, r, rec, out["exit"], out["status"])
                    feed_put(state, "amd", key, rec, out["status"], now_ms=now_ms, exit_px=out["exit"],
                             close_time=out.get("close_time"))
                rec["status"] = out["status"]
                print(f"  → AMD scalp позиц хаагдлаа ({out['status']}, {r:+.2f}R)")
        P = amd_signal(bars, daily, now_ms, step_ms)
        print(f"{key}: AMD scalp {('BUY' if P['dir'] == 1 else 'SELL') + ' ' + fmt_time(P['time']) if P else 'дохио алга'}")
        if P and (not rec or rec.get("time") != P["time"]) and not (rec and rec.get("status") == "open"):
            P.update(amd_outcome(bars, P, now_ms))
            P["sent"] = False
            if P["age"] > AMD["fresh_bars"] or P["status"] != "open":
                print("  (хуучин эсвэл аль хэдийн хаагдсан тул илгээхгүй, зөвхөн тэмдэглэв)")
            else:
                if not check_entry(state, 'amd', key, P, now_ms):
                    return
                if not AMD.get("telegram", True):
                    P["shadow"] = True
                    print("  → AMD scalp shadow: Telegram-д илгээгээгүй, бүртгэлд үлдээв")
                    scal[key] = {k: P.get(k) for k in ("time", "dir", "entry", "sl", "tp", "limit_time", "status", "sent", "shadow", "confirmation_version", "setup_time", "_source", "_basis")}
                    return
                closed = [b for b in bars if b["ct"] < now_ms]
                png = render_chart(closed, step_ms, chart_title(w, "AMD scalp", P["dir"]), P, "amd",
                                   {k: P[k] for k in ("hi", "lo", "ext", "ext_time", "r_start", "r_end")}
                                   | {"dec": PAIRS[w["pair"]]["dec"]}, n_before=20)
                send(amd_message(w["pair"], w["tf"], P, price) + flow_line('amd', key, P), "scalp", photo=png)
                P["sent"] = True
                feed_put(state, "amd", key, P, "open", "market", "scalp", now_ms)
                print("  → AMD scalp дохио илгээлээ")
            scal[key] = {k: P.get(k) for k in ("time", "dir", "entry", "sl", "tp", "limit_time", "status", "sent", "shadow", "confirmation_version", "setup_time", "_source", "_basis")}

    def publish_va80(key, rec, now_ms, recipients, text, png=None, *, retry=False):
        """Only acknowledged Scalp entries own a feed row and may receive a close."""
        pending = []
        for cid in sorted(recipients):
            if cid in rec["entry_ids"]:
                continue
            mid = (try_send_photo(token, cid, png, text, return_id=True) if png else
                   try_send(token, cid, text, return_id=True))
            if type(mid) is int and mid > 0:
                rec["entry_ids"][cid] = mid
                if not rec["sent"]:
                    rec["sent"] = True
                    feed_put(state, "va", key, rec, "open", "market", "scalp", now_ms)
                save_state(state)
            elif mid is None and not retry:
                pending.append(cid)
        # One text retry on the next poll, only for the original recipients and levels.
        window = VA80["early_fresh_ms"] if "early_delta" in rec else 5 * 60_000
        until = min(rec["end"], rec["time"] + window, now_ms + 120_000)
        if pending and now_ms < until:
            reminder = "🔁 Ижил дохионы давтан мэдэгдэл · давхар оролт бүү хийгээрэй.\n"
            rec["retry"] = {"chats": pending, "until": until, "text": reminder + text}
        elif not rec["sent"]:
            rec["status"] = "unconfirmed"
        print(f"  → VA 80% Telegram баталсан чат: {len(rec['entry_ids'])}")

    def track_va80(key, w, now_ms):
        """🧪 VA 80%: PAXG 1 цаг (VA) + PAXG 15 минут (дохио), зах зээлийн цагаар шүүнэ. ⚡ Scalp чатад илгээнэ."""
        if ("vp_1h", VP["sym"]) not in cache:
            raw = fetch_binance(VP["sym"], "1h")
            cache[("vp_1h", VP["sym"])] = [b for b in raw if market_open(b["ct"] + 1 - 3600000)]
        if ("va_15m", VP["sym"]) not in cache:
            raw = fetch_binance(VP["sym"], "15m")
            cache[("va_15m", VP["sym"])] = [b for b in raw if market_open(b["ct"] + 1 - 900000)]
        hb, qb = cache[("vp_1h", VP["sym"])], cache[("va_15m", VP["sym"])]
        state["va80_delivery"] = "scalp-reply-v1"
        vs = state.setdefault("va", {})
        allowed = {str(cid) for cid in chats if roles.get(str(cid)) == "scalp"}
        rec = vs.get(key)
        if rec and rec.get("status") == "open":
            out = va80_outcome(rebase(qb, rec), rec, now_ms)
            retry = rec.pop("retry", None)
            if out:
                r = (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"])
                if rec.get("sent"):
                    # Old sent flags do not prove which chat received the entry.
                    text = va80_close_text(w["pair"], w["tf"], rec, out, r)
                    for cid, entry_id in rec.get("entry_ids", {}).items():
                        if cid not in allowed or type(entry_id) is not int or entry_id <= 0:
                            continue
                        mid = try_send(token, cid, text, return_id=True, reply_to=entry_id)
                        if type(mid) is int and mid > 0:
                            rec.setdefault("close_ids", {})[cid] = mid
                    print(f"  → VA 80% хаалтын баталгаа: {len(rec.get('close_ids', {}))}")
                    record(state, "va_t", key, r, rec, out["exit"], out["status"])
                    feed_put(state, "va", key, rec, out["status"], now_ms=now_ms, exit_px=out["exit"],
                             close_time=out.get("close_time"))
                rec["status"] = out["status"]
                print(f"  → VA 80% позиц хаагдлаа ({out['status']}, {r:+.2f}R)")
            elif retry:
                if now_ms < retry["until"]:
                    publish_va80(key, rec, now_ms, allowed.intersection(retry["chats"]), retry["text"], retry=True)
                elif not rec["sent"]:
                    rec["status"] = "unconfirmed"
        P = stamp_basis(va80_signal(hb, qb, now_ms, early_delta=w.get("va80_early_delta") and market_open(now_ms)), qb)
        print(f"{key}: 🧪 VA 80% {('BUY' if P['dir'] == 1 else 'SELL') + ' ' + fmt_time(P['time']) if P else 'дохио алга'}")
        if P and rec and rec.get("sent") and va80_session(rec["time"]) == va80_session(P["time"]):
            return  # The first published setup owns the session, even after SL/TP.
        if P and (not rec or rec.get("time") != P["time"]) and not (rec and rec.get("status") == "open"):
            P.update(va80_outcome(qb, P, now_ms))
            candidate = {k: P[k] for k in ("time", "dir", "entry", "sl", "tp", "end", "status",
                                           "early_delta", *BASIS_KEYS) if k in P}
            candidate.update(sent=False, entry_ids={})
            if P["age"] > VA80["fresh_bars"] or P["status"] != "open" or now_ms >= P["end"]:
                print("  (хуучин эсвэл аль хэдийн хаагдсан тул илгээхгүй, зөвхөн тэмдэглэв)")
                vs[key] = candidate
                return
            if not allowed:
                if "early_delta" not in P:
                    candidate["status"] = "unconfirmed"
                    vs[key] = candidate  # A later role change must not replay a market entry.
                return
            if not check_entry(state, 'va80', key, P, now_ms):
                return
            closed = [b for b in qb if b["ct"] < now_ms]
            ds = day_key(closed[-1], 900000) * 86400000 - 2 * 3600000
            png = render_chart(closed, 900000, chart_title(w, "VA 80%", P["dir"]), P, "vp",
                               {"va": P["va"], "day_start": ds, "dec": PAIRS[w["pair"]]["dec"]}, n_before=40)
            text = va80_message(w["pair"], w["tf"], P, closed[-1]["c"]) + flow_line('va80', key, P)
            vs[key] = candidate
            publish_va80(key, candidate, now_ms, allowed, text, png)

    def track_dtc(key, w, bars, now_ms, ct=False):
        bucket = "dtc_ct" if ct else "dtc"
        label = "DTC эсрэг" if ct else "DTC"
        # config-д "dtc_scalp": true бол чигийн дагуух DTC дохио ба хаалтын мэдэгдлийг ⚡ Scalp чатад ч давхар илгээнэ.
        to_scalp = bool(w.get("dtc_scalp")) and not ct
        daily = get_daily()
        rec = state.setdefault(bucket, {}).get(key)
        price = bars[-1]["c"]
        if rec and rec.get("status") == "open":
            out = dtc_outcome(rebase(bars, rec), rec, now_ms)
            if out:
                send(ct_tag(dtc_close_text(w["pair"], w["tf"], rec, out), ct), "swing", also_scalp=to_scalp)
                if rec.get("sent"):
                    record(state, bucket, key, (out["exit"] - rec["entry"]) * rec["dir"] / abs(rec["entry"] - rec["sl"]),
                           rec, out["exit"], out["status"])
                rec["status"] = out["status"]
                print(f"  → {label} позиц хаагдлаа ({out['status']})")
        S = stamp_basis(dtc_signal(bars, daily, now_ms, side=-1 if ct else 1), bars)
        print(f"{key}: {label} {('BUY' if S['dir'] == 1 else 'SELL') + ' ' + fmt_time(S['time']) + ' · ' + S['status'] if S else 'дохио алга'}")
        if S and (not rec or rec.get("time") != S["time"]) and not (rec and rec.get("status") == "open"):
            if dtc_stale(S, now_ms, TF[w["tf"]][0] * 1000):
                # Арга дахин асаагдсан эсвэл бот завсарласан үед хуучин дохиог шинэ мэт илгээхгүй. "skipped" гэж
                # тэмдэглэснээр илгээгээгүй дохионы хаалтын мэдэгдэл ч гарахгүй.
                print("  (хуучин дохио тул илгээхгүй, зөвхөн тэмдэглэв)")
                S["status"] = "skipped"
            elif S["status"] == "open":
                if not check_entry(state, 'dtc', key, S, now_ms):
                    return
                closed = [b for b in bars if b["ct"] < now_ms]
                png = render_chart(closed, TF[w["tf"]][0] * 1000, chart_title(w, "DTC", S["dir"]), S, "dtc",
                                   {"dec": PAIRS[w["pair"]]["dec"]}, n_before=60)
                send(dtc_message(w["pair"], w["tf"], S, price, ct) + flow_line('dtc', key, S), "swing", photo=png, also_scalp=to_scalp)
                print(f"  → {label} дохио илгээлээ")
                S["sent"] = True
            state[bucket][key] = {k: S.get(k) for k in ("time", "dir", "entry", "sl", "tp", "status", "sent")}
            state[bucket][key].update({k: S[k] for k in BASIS_KEYS if k in S})

    errors, now_ms = [], int(time.time() * 1000)
    last_fetch = load_json(FETCH_FILE, {})
    minute = int(now_ms // 60000)
    if any(w["pair"] == "XAUUSD" for w in watch):
        gb = gold_basis(last_fetch, minute, td_key)
        BASIS.update({k: v for k, v in gb.items() if k in ("XAUTUSDT", "PAXGUSDT") and v is not None})
    cache, td_due = {}, {}

    def get_daily_td(pair):
        """200 өдрийн чигт Twelve Data-ийн өдрийн лаа. Ажлын дотор цагт нэг удаа л татна (лимит хэмнэнэ)."""
        k = f"daily:{pair}"
        hit = last_fetch.get(k)
        if hit and minute - hit["minute"] < 60:
            return hit["bars"]
        bars = fetch_twelve(PAIRS[pair]["sym"], "1d", td_key)
        last_fetch[k] = {"minute": minute, "bars": bars}
        return bars

    def get_daily():
        """200 өдрийн чигт: PAXG өдрийн лаа (Бямба гарагийг хасна)."""
        if "daily" not in cache:
            cache["daily"] = [b for b in fetch_binance(VP["sym"], "1d")
                              if (((b["ct"] + 1) // 86400000 - 1 + 3) % 7) != 5]
        return cache["daily"]

    def get_daily_bn(sym):
        """200 өдрийн чигт: Binance-ийн өдрийн лаа (крипто 24/7 тул бүх өдрийг авна)."""
        if ("daily", sym) not in cache:
            cache[("daily", sym)] = fetch_binance(sym, "1d")
        return cache[("daily", sym)]

    def get_daily_yf(pair):
        """Yahoo-ийн өдрийн лаа. Ажлын дотор цагт нэг удаа л татна."""
        k = f"daily:{pair}"
        hit = last_fetch.get(k)
        if hit and minute - hit["minute"] < 60:
            return hit["bars"]
        bars = fetch_yahoo(PAIRS[pair]["sym"], "1d")
        last_fetch[k] = {"minute": minute, "bars": bars}
        return bars

    def get_daily_for(pair):
        """200 өдрийн чигт тухайн хослолын өөрийн өдрийн лаа."""
        src = PAIRS[pair]["src"]
        if pair == "XAUUSD":
            return get_daily()
        if src == "bn":
            return get_daily_bn(PAIRS[pair]["sym"])
        if src == "yf":
            return get_daily_yf(pair)
        return get_daily_td(pair)

    def get_bars(pair, tf):
        if (pair, tf) not in cache:
            if PAIRS[pair]["src"] == "td" and tf in ("1h", "4h"):
                # Twelve Data-ийн лимит хэмнэх: 15 минутын лаанаас 1 цаг, 4 цагийг нэгтгэж гаргана
                cache[(pair, tf)] = aggregate(get_bars(pair, "15m"), TF["15m"][0] * 1000, tf)
            elif PAIRS[pair]["src"] == "yf" and tf == "4h":
                # Yahoo-д 4 цаг байхгүй тул 1 цагийн лаанаас нэгтгэнэ
                cache[(pair, tf)] = aggregate(get_bars(pair, "1h"), TF["1h"][0] * 1000, tf)
            else:
                cache[(pair, tf)] = fetch_bars(pair, tf, td_key)
        return cache[(pair, tf)]

    def settle_scalp(current, bars, now_ms, method, ledger_key, *, notify=True):
        outcome = smc_retest_outcome(current, bars, now_ms)
        if not outcome:
            return False
        current.update(outcome)
        status = outcome["status"]
        label = METHOD_NAMES[method]
        if status == "data_gap":
            message = f"{label} · Үнийн өгөгдөл тасарсан тул хаалтын үр дүн тодорхойгүй."
        else:
            px = outcome["exit"]
            r = current["dir"] * (px - current["entry"]) / abs(current["entry"] - current["sl"])
            record(state, method, ledger_key, r, current, px, status)
            reason = {"sl": "SL", "tp": "TP", "time": "Хугацааны хаалт"}[status]
            message = (f"{label} · {reason} · {fmt_time(outcome['close_time'])}\n"
                       f"Хаалтын үнэ {px:,.2f} · {r:+.2f}R (ботын тооцоо, зардлын өмнө)")
        save_state(state)
        if notify:
            send(message, "scalp")
        return True

    def track_flow_continuation(key, w, bars):
        positions = state.setdefault("flow_continuation", {})
        current = positions.get(key, {})
        now = int(time.time() * 1000)
        if current.get("status") == "open":
            was_shadow = current.get("shadow", False)
            method = "flow_continuation_shadow_t" if was_shadow else "flow_continuation_t"
            if not settle_scalp(current, bars, now, method, key, notify=not was_shadow):
                return
        if not w.get("flow_continuation"):
            return
        plan = flow_continuation_plan(bars, int(time.time() * 1000))
        if not plan or current.get("time", 0) >= plan["time"]:
            return
        plan["lots"] = GOLD_LOTS
        if w.get("flow_continuation_shadow"):
            plan["shadow"] = True
            positions[key] = plan
            save_state(state)
            return
        side = "BUY" if plan["dir"] == 1 else "SELL"
        message = (f"🧪 M1 үргэлжлэл · {side} · Алт · {fmt_time(plan['time'])} (УБ)\n"
                   f"3 лааны хүрээ {plan['range_low']:,.2f}–{plan['range_high']:,.2f} · XAUT Delta {plan['delta']:+.4f}\n"
                   f"Entry {plan['entry']:,.2f} · SL {plan['sl']:,.2f} · TP {plan['tp']:,.2f}\n"
                   f"{gold_lot_line(GOLD_LOTS, plan['entry'], plan['sl'])}\n"
                   f"{scalp_bound_line(plan)}\n"
                   f"Хугацааны хаалт {fmt_time(plan['end'])} (УБ) · XAUTUSDT жишиг үнэ")
        if send(message, "scalp", require_ack=True):
            positions[key] = plan
            save_state(state)

    def track_smc_retest(key, w, m15, now_ms):
        positions = state.setdefault("smc_retest", {})
        current = positions.get(key, {})
        if current.get("status") == "open" and not settle_scalp(
                current, get_bars("XAUUSD", "1m"), now_ms,
                "smc_retest_shadow_t" if current.get("shadow") else "smc_retest_t", "XAUUSD|5m",
                notify=not (smc_shadow or current.get("shadow"))):
            return
        if not w.get("smc_retest") or not market_open(now_ms):
            return
        m5 = get_bars("XAUUSD", "5m")
        h1 = get_bars("XAUUSD", "1h")
        plan = smc_retest_plan(m15, m5, h1, get_daily(), now_ms, w.get("smc_hours_utc") or (7, 21))
        if not plan or current.get("bos_time", 0) >= plan["bos_time"]:
            return
        minutes = get_bars("XAUUSD", "1m")
        now = int(time.time() * 1000)
        if now - plan["time"] >= 2 * RETEST_MINUTE:
            return
        plan = smc_retest_entry(plan, minutes, now)
        if not plan:
            return
        side = "BUY" if plan["dir"] == 1 else "SELL"
        message = (f"🧪 SMC M5 ретест · {side}\n"
                   f"Алт · M15 BOS {fmt_time(plan['bos_time'])} · түвшин {plan['level']:,.2f}\n"
                   f"M5 буцаалтаа баталсан · {fmt_time(plan['time'])}\n"
                   f"Entry {plan['entry']:,.2f} · SL {plan['sl']:,.2f} · TP {plan['tp']:,.2f}\n"
                   f"{gold_lot_line(GOLD_LOTS, plan['entry'], plan['sl'])}\n"
                   f"{scalp_bound_line(plan)}\n"
                   f"Хугацааны хаалт {fmt_time(plan['end'])} (УБ)\n"
                   "XAUTUSDT өгөгдлөөр тооцсон жишиг үнэ · H1 ба 200 өдрийн чигийн эсрэг туршилт.")
        if smc_shadow or send(message, "scalp", require_ack=True):
            plan["shadow"] = smc_shadow
            plan["lots"] = GOLD_LOTS
            positions[key] = plan
            save_state(state)
            print(f"SMC M5 retest: {side} {fmt_time(plan['time'])} shadow={smc_shadow}")

    m10_watch = next((item for item in watch if item['pair'] == 'XAUUSD' and item['tf'] == '15m'), {})
    observe_m10 = m10_watch.get('smc_m10_shadow') or state.get('smc_m10_shadow', {}).get('active')
    m10_primary, m10_trend = 'unknown', None
    for w in watch:
        pair, tf = w["pair"], w["tf"]
        key = f"{pair}|{tf}"
        # Binance (алт, ETH) минут тутам; Twelve Data-ийн өдрийн лимитийг хэмнэхийн тулд валют 5 минут тутам
        if PAIRS[pair]["src"] in ("td", "yf"):
            if pair not in td_due:
                prev = last_fetch.get(pair, 0)
                every = PAIRS[pair].get("td_every", TD_EVERY_MIN)
                on_grid = (minute - 2) % every == 0
                td_due[pair] = not (minute - prev < every and not (on_grid and minute != prev))
                if PAIRS[pair].get("us_hours"):
                    # АНУ-ын бирж: Даваа–Баасан 13:00–21:15 UTC-ээс гадуур QQQ-ийн үнэ хөдөлдөггүй тул лимит хэмнэнэ
                    wd, mod = (minute // 1440 + 3) % 7, minute % 1440
                    if wd >= 5 or not (13 * 60 <= mod <= 21 * 60 + 15):
                        td_due[pair] = False
                if td_due[pair]:
                    last_fetch[pair] = minute
            if not td_due[pair]:
                continue
        step_ms = TF[tf][0] * 1000
        try:
            bars = get_bars(pair, tf)
            if len(bars) < 60:
                raise DataError(f"{key}: өгөгдөл хүрэлцэхгүй ({len(bars)} лаа)")
        except Exception as e:  # noqa: BLE001
            if not PAIRS[pair].get("quiet"):
                errors.append(str(e))
            print("АЛДАА", key, e)
            continue
        if pair == "XAUUSD" and tf == "1m" and (
                w.get("flow_continuation") or state.get("flow_continuation", {}).get(key, {}).get("status") == "open"):
            try:
                track_flow_continuation(key, w, bars)
            except Exception as e:
                print("M1 үргэлжлэл АЛДАА", type(e).__name__)
        entry_slot = state.get('entry_plans', {}).get(key, {})
        if pair == 'XAUUSD' and tf == '15m' and (w.get('entry_plan') or entry_slot.get('active') or entry_slot.get('outbox')):
            entry_slot = state.setdefault('entry_plans', {}).setdefault(key, {})
            try:
                entry_now = int(time.time() * 1000)
                try:
                    daily_direction = sma_trend_fn(get_daily_for(pair))(entry_now)
                except Exception:
                    daily_direction = None
                minute_bars = fetch_binance('XAUTUSDT', '1m')
                basis_record = last_fetch.get('gold_basis', {})
                status = run_entry(entry_slot, bars, minute_bars, int(time.time() * 1000),
                                   active_recipients(chats, roles),
                                   lambda cid, kind, plan: http_json(
                                       f'https://api.telegram.org/bot{token}/sendMessage',
                                       data=dict(chat_id=cid, text=entry_message(kind, plan), disable_web_page_preview='true'), timeout=5),
                                   lambda: save_state(state), atr_fn=atr, ema_fn=ema, market_open=market_open,
                                   basis=BASIS.get('XAUTUSDT', 0),
                                   basis_fresh=('XAUTUSDT' in basis_record and 0 <= minute - basis_record.get('minute', -100000) <= 15),
                                   fixed_lots=GOLD_LOTS, daily_direction=daily_direction,
                                   enabled=bool(w.get('entry_plan')), clock_ms=lambda: int(time.time() * 1000))
                print(f"Entry {key}: {status} · bar={entry_slot.get('watermark')} · active={bool(entry_slot.get('active'))}")
            except Exception as e:
                entry_slot['last_error'] = {'at': int(time.time() * 1000), 'type': type(e).__name__}
                print('ENTRY АЛДАА', key, type(e).__name__)
        if w.get('movement_watch') and pair == 'XAUUSD' and tf == '15m':
            try:
                closed = [b for b in bars if b['ct'] < now_ms]
                latest_close = closed[-1]['ct'] + 1 if closed else now_ms
                try:
                    daily_direction = sma_trend_fn(get_daily_for(pair))(latest_close)
                except Exception:
                    daily_direction = None  # Long-term direction is context, not an alert veto.
                slot = state.setdefault('movement_watch', {}).setdefault(key, {})
                recipients = active_recipients(chats, roles)
                status = run_watch(slot, bars, int(time.time() * 1000), recipients,
                                   lambda cid, event: tg(token, 'sendMessage', chat_id=cid,
                                                        text=movement_message(event), disable_web_page_preview='true'),
                                   lambda: save_state(state), atr_fn=atr, ema_fn=ema,
                                   daily_direction=daily_direction, clock_ms=lambda: int(time.time() * 1000))
                print(f"Movement {key}: {status} · bar={slot.get('watermark')} · pending={len(slot.get('pending', {}))}")
            except Exception as e:
                print('MOVEMENT АЛДАА', key, type(e).__name__)
        if w.get("ema", True):
            if len(bars) >= RULES["trend"] + 5:
                track_ema(key, w, bars, analyze(bars, now_ms), now_ms, step_ms)
            else:
                print(f"{key}: EMA-д лаа хүрэлцэхгүй ({len(bars)})")
        if w.get("amd"):
            try:
                track_amd(key, w, bars, now_ms)
            except Exception as e:  # noqa: BLE001
                print("AMD АЛДАА", key, e)
        if w.get("va80") and pair == "XAUUSD":
            try:
                track_va80(key, w, now_ms)
            except Exception as e:  # noqa: BLE001
                print("VA 80% АЛДАА", key, e)
        ct_on = bool(config.get("counter_trend")) and w.get("ct", True)
        sides = (False, True) if ct_on else (False,)
        for ct in sides:
            if w.get("dtc"):
                try:
                    track_dtc(key, w, bars, now_ms, ct)
                except Exception as e:  # noqa: BLE001
                    print("DTC АЛДАА", key, ct, e)
            if w.get("st"):
                try:
                    track_st(key, w, bars, now_ms, ct)
                except Exception as e:  # noqa: BLE001
                    print("Supertrend АЛДАА", key, ct, e)
            if w.get("vp"):
                try:
                    track_vp(key, w, now_ms, ct)
                    if not ct and pair == "XAUUSD" and tf == "1h":
                        sync_vp_scalp(state, w.get("vp_scalp", False), int(time.time() * 1000),
                                      lambda cid, text: try_send(token, cid, text, require_ack=True),
                                      lambda: save_state(state))
                except Exception as e:  # noqa: BLE001
                    print("VP АЛДАА", key, ct, e)
        if w.get("smc", True):
            try:
                htf_tf, htf = w.get("smc_htf"), None
                if htf_tf:
                    htf = htf_trend_fn(get_bars(pair, htf_tf), now_ms)
                kinds = tuple(w.get("smc_kinds", ["BOS", "CHoCH"]))
                if w.get("smc_sma"):
                    # 200 өдрийн чигийн шүүлтүүр: том хугацааны чиг ба 200 өдрийн чиг хоёулаа таарах ёстой
                    sma, base = sma_trend_fn(get_daily_for(pair)), htf
                    with_tr = (lambda t, sma=sma, base=base: sma(t) if (base is None or base(t) == sma(t)) else 0)
                    track_smc(key, w, bars, bars[-1]["c"], now_ms, step_ms, kinds, with_tr, htf_tf)
                    if w is m10_watch and observe_m10 and htf_tf == '1h':
                        hour_bar = get_bars(pair, htf_tf)[-1]
                        if all(b.get('_source') == 'binance:XAUTUSDT' and
                               b['ct'] == (now_ms // step + 1) * step - 1
                               for b, step in ((bars[-1], step_ms), (hour_bar, 3_600_000))):
                            rec = state['smc'].get(key, {})
                            m10_primary = rec['status'] if rec.get('status') in ('pending', 'filled') else 'clear'
                            m10_trend = with_tr
                    if ct_on:
                        # Чигийн эсрэг: том хугацааны чигийн дагуу, гэхдээ 200 өдрийн чигийн эсрэг
                        against = (lambda t, sma=sma, base=base:
                                   -sma(t) if base is None else (base(t) if base(t) and sma(t) == -base(t) else 0))
                        track_smc(key, w, bars, bars[-1]["c"], now_ms, step_ms, kinds, against, htf_tf, True)
                else:
                    track_smc(key, w, bars, bars[-1]["c"], now_ms, step_ms, kinds, htf, htf_tf)
            except Exception as e:  # noqa: BLE001
                print("SMC АЛДАА", key, e)
        if pair == "XAUUSD" and tf == "15m" and (
                w.get("smc_retest") or state.get("smc_retest", {}).get(key, {}).get("status") == "open"):
            try:
                track_smc_retest(key, w, bars, now_ms)
            except Exception as e:  # noqa: BLE001
                print("SMC M5 ретест АЛДАА", type(e).__name__)

    try:
        day_sweep()
    except Exception as e:  # noqa: BLE001
        print("Day АЛДАА", e)

    # Independent Scalp-only lane. No native Binance 10m interval and no BOSFib feed.
    if config.get("fib_m10") or state.get("fib_m10"):
        journal = state.setdefault("fib_m10", {})
        try:
            fib_m10.poll(
                journal, config.get("fib_m10") is True, last_fetch.get("gold_basis", {}), market_open,
                lambda basis: fetch_closed_xaut_m10(
                    int(time.time() * 1000), http_json=http_json, hosts=BN_HOSTS, basis=basis,
                    market_open=market_open, five_minute_bars=cache.get(("XAUUSD", "5m"))),
                lambda: fetch_binance("XAUTUSDT", "1m"),
                lambda: int(time.time() * 1000), GOLD_LOTS,
                [cid for cid in chats if roles.get(cid) == "scalp"],
                lambda cid, text: try_send(token, cid, text, require_ack=True),
                lambda: save_state(state), lambda *args: record(state, *args), fmt_time, gold_lot_line,
                shadow=config.get("fib_m10_shadow") is True)
        except Exception as exc:
            journal["error"] = type(exc).__name__
            print("Auto Fib M10:", type(exc).__name__)

    if update_requests:
        def inspect_update(w, method):
            pair, tf = w["pair"], w["tf"]
            step = TF[tf][0] * 1000
            bars = get_bars(pair, tf)
            if method in ("vp", "va80"):
                sym = VP["sym"] if pair == "XAUUSD" else PAIRS[pair]["sym"]
                def profile_bars(interval):
                    key = ("vp_1h" if interval == "1h" else "va_15m", sym)
                    if key not in cache:
                        raw = fetch_binance(sym, interval)
                        cache[key] = [b for b in raw if market_open(b["ct"] + 1 - TF[interval][0] * 1000)] if pair == "XAUUSD" else raw
                    return cache[key]
                hb = profile_bars("1h")
                if method == "va80":
                    bars = profile_bars("15m")
                    prior = state.get("va", {}).get(f"{pair}|{tf}")
                    closed = [b for b in bars if b["ct"] < now_ms]
                    if prior and (prior.get("sent") or prior.get("retry")) and (prior.get("status") == "open" or (
                            closed and va80_session(prior["time"]) == day_key(closed[-1], VA80_STEP_MS))):
                        P = dict(prior)
                    else:
                        P = va80_signal(hb, bars, now_ms)
                    if P and P["status"] == "open":
                        P.update(va80_outcome(rebase(bars, P), P, now_ms))
                else:
                    bars = hb
                    P = state.get("vp", {}).get(f"{pair}|{tf}")
                    if P and P.get("status") == "open":
                        P = dict(P)
                    else:
                        P = vp_signal(bars, get_daily_for(pair), now_ms, step, step=PAIRS[pair].get("vp_step"),
                                      tp_r=VP["tp_r_gold"] if pair == "XAUUSD" else None)
                    if P:
                        P = dict(P)
                        P["status"] = vp_outcome(rebase(bars, P), P, now_ms)[0]
            elif method in ("smc_retest", "flow_continuation"):
                P = state.get(method, {}).get(f"{pair}|{tf}")
            elif method == "smc":
                htf = htf_trend_fn(get_bars(pair, w["smc_htf"]), now_ms) if w.get("smc_htf") else None
                if w.get("smc_sma"):
                    sma, base = sma_trend_fn(get_daily_for(pair)), htf
                    htf = lambda t: sma(t) if base is None or base(t) == sma(t) else 0
                P = smc_setup(bars, now_ms, step, tuple(w.get("smc_kinds", ["BOS", "CHoCH"])), htf,
                              float(w.get("smc_min_risk", 0)), w.get("smc_hours_utc"))
                P = select_smc(state.get('smc', {}).get(f'{pair}|{tf}'), P, bars, now_ms, step)
            elif method == "amd":
                P = state.get("scalp", {}).get(f"{pair}|{tf}")
                P = dict(P) if P and P.get("status") == "open" else amd_signal(bars, get_daily_for(pair), now_ms, step)
                if P:
                    P.update(amd_outcome(bars, P, now_ms))
            elif method == "ema":
                P = analyze(bars, now_ms).get("last")
                if P:
                    P = dict(P, **limit_order(bars, P, now_ms, step))
            elif method == "st":
                trend = ema_trend_fn(get_bars(pair, "4h"), now_ms) if w.get("st_trend") == "4h_ema50" else None
                P = st_signal(bars, None if trend else get_daily_for(pair), now_ms, trend=trend)
            else:
                P = dtc_signal(bars, get_daily_for(pair), now_ms)
            direction = sma_trend_fn(get_daily_for(pair))(now_ms) if method in ("smc", "vp", "amd") else None
            return bars, P, direction

        for cid in update_requests:
            reply = update_text(config, state, now_ms, inspect_update, recipient=cid)
            # Команд ирсэн чатад л хариулна; бусад чатад мэдэгдэл түгээхгүй.
            for start in range(0, len(reply), 3500):
                try_send(token, cid, reply[start:start + 3500])

    ub_now = datetime.now(UB)
    week_tag = ub_now.strftime("%G-W%V")
    if ub_now.weekday() == 0 and ub_now.hour >= 9 and state.get("report_week") != week_tag:
        rep = report_text(state, now_ms)
        send(rep)
        send(rep, "scalp")
        state["report_week"] = week_tag
        print("  → 7 хоногийн тайлан илгээлээ")

    today = datetime.now(UB).strftime("%Y-%m-%d")
    if errors and state.get("error_day") != today:
        try_send(token, chats[0],
                 "⚠️ Зарим хослолын үнийг татаж чадсангүй:\n" + "\n".join(errors[:5]) +
                 "\nДараагийн шалгалтаар дахин оролдоно. (Өдөрт нэг л удаа анхааруулна.)")
        state["error_day"] = today

    if observe_m10:
        try:
            observe_m10_shadow(state.setdefault('smc_m10_shadow', {}), m10_watch, m10_primary, m10_trend,
                               now_ms, last_fetch.get('gold_basis', {}), cache.get(('XAUUSD', '5m')))
        except Exception as exc:
            print('SMC M10 shadow:', type(exc).__name__)
    try:
        with open(FETCH_FILE, "w", encoding="utf-8") as f:
            json.dump(last_fetch, f)
    except OSError:
        pass
    reconcile_smc_feed(state, now_ms)
    if __name__ == "__main__":
        try:
            import vp30_evening
            vp30_evening.tick(state, int(time.time()*1000), http_json, BN_HOSTS, value_area)
            vp30_evening.notify(
                state["vp30_evening_v1"], int(time.time()*1000), chats, roles,
                lambda cid, msg, mid: try_send(token, cid, msg, return_id=True, reply_to=mid),
                lambda: save_state(state), fmt_time, last_fetch.get("gold_basis") or {})
            state["vp30_evening_v1"].pop("error", None)
        except Exception as exc:
            state.setdefault("vp30_evening_v1", {})["error"] = type(exc).__name__
            print("VP30 scalp:", type(exc).__name__)
    save_state(state)
    return 0


def save_state(state):
    temporary = STATE_FILE + '.tmp'
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(temporary, STATE_FILE)


if __name__ == "__main__":
    sys.exit(main())
