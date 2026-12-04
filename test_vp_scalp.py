import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import signal_bot as bot


T = int(bot.datetime(2026, 12, 4, 5, tzinfo=bot.timezone.utc).timestamp() * 1000)
H = 3_600_000
KEY = "XAUUSD|1h"


class VPScalpTests(unittest.TestCase):
    def setUp(self):
        self.state = {"chat_ids": ["a", "b", "d", "off"], "chat_roles":
                      {"a": "scalp", "b": "scalp", "d": "day", "off": "off"}}
        self.plan = dict(time=T, dir=-1, entry=3674.28, sl=3706.64, tp=3577.20)

    def sync(self, now, deliver, enabled=True):
        bot.sync_vp_scalp(self.state, enabled, now, deliver, lambda: None)

    def test_size_is_fixed_across_stops_and_preserved_on_close(self):
        for stop in (self.plan["entry"] + 0.36, self.plan["entry"] + 80):
            self.assertEqual(bot.lot_size("XAUUSD", self.plan["entry"], stop), 0.01)
            self.assertIn("0.01 лот", bot.lot_lines("XAUUSD", self.plan["entry"], stop)[0])
        self.assertEqual(bot.lot_lines("EURUSD", 1.1, 1.2), [])
        self.assertIn("−$0.36", bot.gold_lot_line(0.01, 100, 100.36))
        with patch.object(bot, "GOLD_LOTS", 0.08):
            bot.feed_put(self.state, "vp", KEY, self.plan, "open", now_ms=T)
        deliver = Mock(return_value=True)
        self.sync(T, deliver)
        self.assertIn("0.08 лот", deliver.call_args.args[1])
        bot.feed_put(self.state, "vp", KEY, self.plan, "sl", now_ms=T+H, exit_px=self.plan["sl"])
        self.assertEqual(self.state["feed"]["signals"][0]["lots"], 0.08)
        bot.feed_put(self.state, "vp", KEY, dict(self.plan, time=T-H), "sl", now_ms=T+H, exit_px=self.plan["sl"])
        self.assertIsNone(self.state["feed"]["signals"][1]["lots"])

    def test_only_new_acknowledged_entries_receive_matching_close(self):
        deliver = Mock(return_value=True)
        for off in (-H, 0):
            bot.feed_put(self.state, "vp", KEY, dict(self.plan, time=T+off), "open", now_ms=T+off)
        self.sync(T+10_000, lambda cid, text: deliver(cid, text) and cid == "a")
        self.assertEqual([call.args[0] for call in deliver.call_args_list], ["a", "b"])
        self.assertIn("3R", deliver.call_args.args[1])
        deliver.reset_mock()
        self.sync(T+5*60_000, deliver)
        deliver.assert_not_called()
        for off in (-H, 0):
            bot.feed_put(self.state, "vp", KEY, dict(self.plan, time=T+off), "tp", now_ms=T+H,
                         exit_px=self.plan["tp"], close_time=T+H)
        self.sync(T+H, deliver, enabled=False)
        self.sync(T+H+60_000, deliver, enabled=False)
        deliver.assert_called_once()
        self.assertEqual(deliver.call_args.args[0], "a")
        self.assertIn("+3.00R", deliver.call_args.args[1])

    def test_main_duplicates_neither_scalp_nor_existing_day_routes(self):
        self.state.update(started=True, smc_announced=True, vp_announced=True, day_announced=True,
                          report_week=bot.datetime.now(bot.UB).strftime("%G-W%V"))
        config = {"watch": [{"pair": "XAUUSD", "tf": "1h", "vp": True, "day": True,
                             "vp_scalp": True, "smc": False, "ema": False}]}
        rows = [dict(ct=T-(350-i)*H-1, h=3680, l=3660, o=3674, c=3674, v=5)
                for i in range(351)]
        signal = dict(self.plan, age=0, va=dict(val=3680, vah=3690, poc=3685))
        outcome = ["open", None, None]
        files = {bot.CONFIG_FILE: config, bot.STATE_FILE: self.state}
        with TemporaryDirectory() as tmp, ExitStack() as st:
            st.enter_context(patch.dict(bot.os.environ, {"TELEGRAM_TOKEN": "test"}))
            st.enter_context(patch.object(bot, "FETCH_FILE", str(Path(tmp) / "fetch.json")))
            for name, result in (("sync_chats", None), ("gold_basis", {}), ("save_state", None),
                                 ("fetch_binance", rows), ("fetch_bars", rows), ("render_chart", None),
                                 ("check_entry", True), ("vp_signal", signal), ("sma_trend_fn", lambda _: -1)):
                st.enter_context(patch.object(bot, name, return_value=result))
            st.enter_context(patch.object(bot, "load_json", side_effect=lambda path, d: files.get(path, d)))
            st.enter_context(patch.object(bot, "vp_outcome", side_effect=lambda *_: tuple(outcome)))
            st.enter_context(patch.object(bot.time, "time", return_value=(T+10_000)/1000))
            sender = st.enter_context(patch.object(bot, "try_send", return_value=True))
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            self.assertCountEqual([c.args[1] for c in sender.call_args_list], ["a", "b", "d"])
            for call in sender.call_args_list:
                self.assertIn("0.01 лот", call.args[2])
                if call.args[1] in ("a", "b"):
                    self.assertTrue(call.kwargs["require_ack"])
                    self.assertIn("SELL", call.args[2])
            sender.reset_mock()
            outcome[:] = ["sl", T+10_000, self.plan["sl"]]
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            self.assertCountEqual([c.args[1] for c in sender.call_args_list], ["a", "b", "d"])
            scalp = [c.args[2] for c in sender.call_args_list if c.args[1] == "a"]
            self.assertIn("-1.00R", scalp[0])
            self.assertEqual(len(self.state["feed"]["signals"]), 1)
