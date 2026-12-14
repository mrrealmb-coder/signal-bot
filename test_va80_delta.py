import copy
import io
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import signal_bot as bot


MINUTE = 60_000
STEP = bot.VA80_STEP_MS
FIRST = int(bot.datetime(2026, 12, 1, 10, 45, tzinfo=bot.timezone.utc).timestamp() * 1000)
KEY = "XAUUSD|15m"


def candle(t, close=105, *, low=None, high=None, buy="6", step=STEP):
    return {
        "ct": t - 1, "o": close, "h": close + 0.4 if high is None else high,
        "l": close - 0.4 if low is None else low, "c": close, "v": 10.0,
        "_taker_buy": buy, "_source": "binance:PAXGUSDT", "_basis": 0.0,
    }


def example(side=1, buy="6"):
    second = 103 if side == 1 else 107
    first = 101 if side == 1 else 109
    exterior = 99 if side == 1 else 111
    previous = [candle(FIRST - (i + 2) * STEP, low=104, high=106) for i in range(70, 0, -1)]
    return previous + [candle(FIRST - STEP, exterior), candle(FIRST, first, buy=buy),
                       candle(FIRST + STEP, second)]


class VA80DeltaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bot, "value_area", return_value={"val": 100, "poc": 105, "vah": 110}))
        self.h1 = [candle(FIRST - 15 * 60 * MINUTE, step=60 * MINUTE)]

    def test_positive_buy_and_negative_sell_use_only_a_closed_bar(self):
        for direction, buy in ((1, "6"), (-1, "4")):
            with self.subTest(direction=direction):
                bars = example(direction, buy)
                self.assertIsNone(bot.va80_signal(self.h1, bars, FIRST - 1, early_delta=True))
                p = bot.va80_signal(self.h1, bars, FIRST, early_delta=True)
                self.assertEqual((p["dir"], p["time"], p["early_delta"]), (direction, FIRST, 2 * direction))
                self.assertEqual(p["tp"], 110 if direction == 1 else 100)
                message = bot.va80_message("XAUUSD", "15m", p, p["entry"])
                self.assertIn("Эрт оролт", message)
                self.assertIn(f"PAXG Delta {2 * direction:+.2f}", message)

    def test_unusable_delta_or_expired_early_window_leaves_the_two_bar_rule(self):
        for buy in ("4", "5", "nan", None, "11", "-1", "bad"):
            with self.subTest(buy=buy):
                bars = example(buy=buy)
                self.assertIsNone(bot.va80_signal(self.h1, bars, FIRST, early_delta=True))
                p = bot.va80_signal(self.h1, bars, FIRST + STEP, early_delta=True)
                self.assertEqual(p["time"], FIRST + STEP)
                self.assertNotIn("early_delta", p)
        self.assertIsNone(bot.va80_signal(self.h1, example(), FIRST, early_delta=False))
        self.assertIsNone(bot.va80_signal(self.h1, example(), FIRST + 2 * MINUTE, early_delta=True))
        stale = example()
        stale[-2]["_snapshot_at"] = FIRST - 1
        self.assertIsNone(bot.va80_signal(self.h1, stale, FIRST + MINUTE, early_delta=True))

    def test_later_reentry_does_not_promote_a_second_early_attempt(self):
        bars = example(buy="4")[:-1]
        bars += [candle(FIRST + STEP, 99), candle(FIRST + 2 * STEP, 101)]
        self.assertIsNone(bot.va80_signal(self.h1, bars, FIRST + 2 * STEP, early_delta=True))

    def test_early_delta_does_not_override_stop_and_target_constraints(self):
        bars = example()
        bars[-2] = candle(FIRST, 109, buy="8")
        self.assertIsNone(bot.va80_signal(self.h1, bars, FIRST, early_delta=True))
        p = bot.va80_signal(self.h1, bars, FIRST + STEP, early_delta=True)
        self.assertEqual(p["time"], FIRST + STEP)
        self.assertNotIn("early_delta", p)

    def test_binance_taker_data_does_not_depend_on_price_basis(self):
        row = [FIRST - STEP, "101", "101.5", "100.5", "101", "10", FIRST - 1, "1000", 5, "7"]
        with patch.object(bot, "http_json", return_value=[row]), patch.dict(bot.BASIS, {"PAXGUSDT": 3.0}):
            bar = bot.fetch_binance("PAXGUSDT", "15m")[0]
        self.assertEqual(bar["c"], 98)
        self.assertEqual(bot.va80_delta(bar), 4)

    def test_early_photo_needs_an_ack_and_only_definite_bad_photo_falls_back(self):
        for response in (HTTPError("https://example.test", 429, "", {}, None), TimeoutError(),
                         io.BytesIO(b'{"ok":false}')):
            with self.subTest(response=type(response).__name__):
                options = {"side_effect": response} if isinstance(response, Exception) else {"return_value": response}
                with patch.object(bot.urllib.request, "urlopen", **options), patch.object(bot, "try_send") as text:
                    self.assertIsNone(bot.try_send_photo("test", "scalp", b"png", "caption", require_ack=True))
                    text.assert_not_called()
        with patch.object(bot.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok":true}')):
            self.assertIs(bot.try_send_photo("test", "scalp", b"png", "caption", require_ack=True), True)
        bad_photo = HTTPError("https://example.test", 400, "", {}, None)
        with patch.object(bot.urllib.request, "urlopen", side_effect=bad_photo):
            with patch.object(bot, "tg", return_value={"ok": False}) as text:
                self.assertIsNone(bot.try_send_photo("test", "scalp", b"png", "caption", require_ack=True))
                self.assertEqual(text.call_args.kwargs["text"], "caption")

    def test_live_poll_keeps_published_entry_after_a_stop_and_reports_it(self):
        self.now = FIRST + MINUTE
        self.data = example()
        # Keep the early signal live on its first poll, then hit its stop
        # inside the next candle while the two-close setup is still valid.
        self.data[-1] = candle(FIRST + STEP, 103, low=101)
        state = {
            "started": True, "smc_announced": True, "chat_ids": ["demo-scalp", "demo-off"],
            "chat_roles": {"demo-scalp": "scalp", "demo-off": "off"},
            "report_week": bot.datetime.now(bot.UB).strftime("%G-W%V"),
        }
        watch = {"pair": "XAUUSD", "tf": "15m", "ema": False, "smc": False, "va80": True,
                 "va80_early_delta": True}

        def bars(symbol, tf, *args):
            return copy.deepcopy(self.h1 if tf == "1h" else self.data)

        def load(path, default):
            return {bot.CONFIG_FILE: {"watch": [watch]}, bot.STATE_FILE: state}.get(path, default)

        with ExitStack() as stack:
            scratch = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(patch.dict(bot.os.environ, {"TELEGRAM_TOKEN": "test"}))
            stack.enter_context(patch.dict(bot.BASIS, {}, clear=True))
            stack.enter_context(patch.object(bot, "FETCH_FILE", str(Path(scratch) / "fetch.json")))
            stack.enter_context(patch.object(bot, "load_json", side_effect=load))
            stack.enter_context(patch.object(bot, "sync_chats"))
            stack.enter_context(patch.object(bot, "save_state"))
            stack.enter_context(patch.object(bot, "gold_basis", return_value={}))
            stack.enter_context(patch.object(bot, "fetch_binance", side_effect=bars))
            stack.enter_context(patch.object(bot, "fetch_bars", side_effect=bars))
            stack.enter_context(patch.object(bot.time, "time", side_effect=lambda: self.now / 1000))
            stack.enter_context(patch.object(bot, "check_entry", return_value=True))
            stack.enter_context(patch.object(bot, "render_chart", return_value=b"chart"))
            photo = stack.enter_context(patch.object(bot, "try_send_photo", return_value=101))
            send = stack.enter_context(patch.object(bot, "try_send", return_value=True))

            state["chat_roles"]["demo-scalp"] = "off"
            self.assertEqual(bot.main(), 0)
            photo.assert_not_called()
            self.assertNotIn(KEY, state["va"])
            state["chat_roles"]["demo-scalp"] = "scalp"
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            photo.assert_called_once()
            self.assertEqual(photo.call_args.args[1], "demo-scalp")
            self.assertTrue(photo.call_args.kwargs["return_id"])
            self.assertEqual(state["va"][KEY]["entry_ids"], {"demo-scalp": 101})
            self.assertEqual(state["va"][KEY]["time"], FIRST)
            self.assertEqual(state["feed"]["signals"][0]["early_delta"], 2)

            self.data[-1] = candle(FIRST + STEP, 103, low=97.9)
            self.data.append(candle(FIRST + 2 * STEP, 104))
            self.now = FIRST + STEP + MINUTE
            self.assertEqual(bot.va80_signal(self.h1, self.data, self.now)["time"], FIRST + STEP)
            state["update_requests"] = ["demo-scalp"]
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)

        photo.assert_called_once()
        self.assertEqual(len(state["feed"]["signals"]), 1)
        self.assertEqual(state["feed"]["signals"][0]["status"], "sl")
        self.assertEqual(state["history"][0]["early_delta"], 2)
        replies = [c for c in send.call_args_list if "reply_to" in c.kwargs]
        self.assertEqual([(c.args[1], c.kwargs["reply_to"]) for c in replies], [("demo-scalp", 101)])
        updates = [call.args[2] for call in send.call_args_list if "Одоогийн төлөв" in call.args[2]]
        self.assertEqual(len(updates), 1)
        self.assertIn("Delta-тай эрт оролт", updates[0])
        self.assertIn("SL хүрсэн", updates[0])


if __name__ == "__main__":
    unittest.main()
