"""⚠️ VP эсрэг (counter-trend VP) as a Scalp-chat test: routing, TP 3R, blocking and stale handling."""
import copy
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import signal_bot as bot

H = 3_600_000
DAY = 86_400_000
# Tuesday 2026-12-08 07:20 UTC: gold market open.
NOW = int(bot.datetime(2026, 12, 8, 7, 20, tzinfo=bot.timezone.utc).timestamp() * 1000)
KEY = "XAUUSD|1h"


def series(step, n):
    end = NOW // step * step
    return [{"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0, "ct": end - (n - 1 - i) * step - 1}
            for i in range(n)]


H1, D1 = series(H, 400), series(DAY, 300)


def signal(t, d=1):
    return {"dir": d, "time": t, "entry": 100.0, "sl": 100.0 - d * 3.0, "tp": 100.0 + d * 9.0,
            "va": {"val": 95.0, "vah": 99.0, "poc": 97.0}, "age": 0}


class VPCounterTrendTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.ct_signal = signal(NOW - 20 * 60_000)        # closed 20 minutes ago: fresh
        self.outcome = ("open", None, None)
        self.tp_r = {}
        self.state = {
            "started": True, "smc_announced": True, "vp_announced": True, "day_announced": True,
            "ct_announced": True, "chat_ids": ["scalp-chat", "off-chat"],
            "chat_roles": {"scalp-chat": "scalp", "off-chat": "off"},
            "report_week": bot.datetime.now(bot.UB).strftime("%G-W%V"),
        }
        self.config = {"counter_trend": True, "watch": [
            {"pair": "XAUUSD", "tf": "1h", "ema": False, "smc": False, "vp": True, "ct": True, "vp_ct_scalp": True}]}

    def run_main(self, times=1):
        def bars(symbol, tf, *args):
            return copy.deepcopy(D1 if tf == "1d" else H1)

        def load(path, default):
            return {bot.CONFIG_FILE: self.config, bot.STATE_FILE: self.state}.get(path, default)

        def fake_signal(pbars, daily, now_ms, step_ms, side=1, step=None, tp_r=None):
            self.tp_r[side] = tp_r
            return copy.deepcopy(self.ct_signal) if side == -1 else None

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
            stack.enter_context(patch.object(bot, "vp_signal", side_effect=fake_signal))
            stack.enter_context(patch.object(bot, "vp_outcome", side_effect=lambda *a: self.outcome))
            self.photo = stack.enter_context(patch.object(bot, "try_send_photo", return_value=True))
            self.text = stack.enter_context(patch.object(bot, "try_send", return_value=True))
            for _ in range(times):
                self.assertEqual(bot.main(), 0)

    def texts(self):
        return [(c.args[1], c.args[2]) for c in self.text.call_args_list]

    def test_fresh_signal_goes_to_scalp_once_with_3r_and_its_close_follows(self):
        self.run_main(times=2)
        self.assertEqual(self.tp_r[-1], bot.VP["tp_r_gold"])
        self.photo.assert_called_once()
        cid, caption = self.photo.call_args.args[1], self.photo.call_args.args[3]
        self.assertEqual(cid, "scalp-chat")
        self.assertIn(bot.CT_HEAD, caption)
        self.assertIn(bot.CT_NOTE_VP, caption)
        announce = [t for c, t in self.texts() if "VP чигийн ЭСРЭГ" in t]
        self.assertEqual(len(announce), 1)
        self.assertTrue(self.state["vp_ct_announced"])
        self.assertTrue(all(c == "scalp-chat" for c, _ in self.texts()))
        self.assertTrue(self.state["vp_ct"][KEY]["sent"])

        self.text.reset_mock()
        self.outcome = ("tp", NOW + H, 109.0)
        self.now = NOW + H + 60_000
        self.run_main()
        closes = [(c, t) for c, t in self.texts() if t.startswith("⚠️ Эсрэг · ")]
        self.assertEqual([c for c, _ in closes], ["scalp-chat"])
        self.assertEqual(self.state["history"][-1]["m"], "vp_ct")
        self.assertEqual(self.state["history"][-1]["r"], 3.0)
        self.photo.assert_not_called()

    def test_open_trend_vp_blocks_the_counter_signal(self):
        self.state["vp"] = {KEY: {"time": NOW - 5 * H, "dir": -1, "entry": 100.0, "sl": 103.0, "tp": 91.0,
                                  "status": "open", "sent": True}}
        self.run_main()
        self.photo.assert_not_called()
        self.assertNotIn(KEY, self.state.get("vp_ct", {}))

    def test_stale_counter_signal_is_never_sent_and_its_close_is_silent(self):
        self.state["vp_ct"] = {KEY: {"time": NOW - 3 * DAY, "dir": 1, "entry": 90.0, "sl": 87.0, "tp": 99.0,
                                     "status": "tp", "sent": True}}
        self.ct_signal = dict(signal(NOW - 5 * H), age=5)
        self.run_main()
        self.photo.assert_not_called()
        self.assertFalse(self.state["vp_ct"][KEY]["sent"])
        self.text.reset_mock()
        self.outcome = ("sl", NOW + H, 97.0)
        self.now = NOW + H + 60_000
        self.run_main()
        self.assertFalse([t for _, t in self.texts() if t.startswith("⚠️ Эсрэг · ")])

    def test_counter_trend_stays_off_without_the_global_switch(self):
        self.config["counter_trend"] = False
        self.run_main()
        self.photo.assert_not_called()
        self.assertNotIn(-1, self.tp_r)
        self.assertNotIn("vp_ct_announced", self.state)


if __name__ == "__main__":
    unittest.main()
