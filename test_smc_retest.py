import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import signal_bot as bot


MIN = bot.RETEST_MINUTE
FIVE = bot.RETEST_STEP
BOS = int(bot.datetime(2026, 12, 2, 8, 30, tzinfo=bot.timezone.utc).timestamp() * 1000)
CLOSE = BOS + 3 * FIVE
KEY = "XAUUSD|15m"


def bar(t, *, low=101.4, high=103, price=102, basis=2.0):
    return dict(ct=t-1, o=price, l=low, h=high, c=price, v=3,
                _source=bot.RETEST_SOURCE, _basis=basis)


class SMCRetestTests(unittest.TestCase):
    def setUp(self):
        self.direction = 1
        self.h1_direction = -1
        self.sma_direction = -1
        self.m15 = [bar(BOS - (79-i)*15*MIN) for i in range(80)]
        self.m5 = [bar(BOS + FIVE), bar(BOS + 2*FIVE), bar(CLOSE, low=100.5)]
        self.h1 = [bar(BOS)]
        self.minute = [bar(CLOSE + MIN), bar(CLOSE + 2*MIN, price=102.2)]
        self.now = CLOSE + MIN + 5_000

        def structure(bars, last):
            return [{"kind": "CHoCH", "dir": self.direction, "idx": 78},
                    {"kind": "BOS", "dir": self.direction, "idx": 79, "level_idx": 73, "level": 100}], None

        self.enterContext(patch.object(bot, "smc_structure", side_effect=structure))
        self.enterContext(patch.object(bot, "atr", side_effect=lambda bars, _: [4.0] * len(bars)))
        self.enterContext(patch.object(bot, "htf_trend_fn", side_effect=lambda *args: lambda t: self.h1_direction))
        self.enterContext(patch.object(bot, "sma_trend_fn", side_effect=lambda *args: lambda t: self.sma_direction))

    def plan(self, now=None):
        return bot.smc_retest_plan(self.m15, self.m5, self.h1, [], now or self.now, (7, 21))

    def test_buy_and_sell_levels_use_shallow_retest(self):
        p = self.plan()
        self.assertEqual((p["dir"], p["time"], p["level"]), (1, CLOSE, 100))
        self.assertAlmostEqual(p["sl"], 99.6)
        self.assertAlmostEqual(p["tp"], 106.8)
        self.assertEqual(bot.smc_retest_entry(p, self.minute, self.now)["entry"], 102.2)
        self.direction, self.h1_direction, self.sma_direction = -1, 1, 1
        self.m5 = [dict(b, h=200-b["l"], l=200-b["h"], c=200-b["c"]) for b in self.m5]
        p = self.plan()
        self.assertEqual((p["dir"], p["time"]), (-1, CLOSE))
        self.assertAlmostEqual(p["sl"], 100.4)
        self.assertAlmostEqual(p["tp"], 93.2)

    def test_stale_and_incomplete_data_do_not_produce_alerts(self):
        self.assertIsNone(self.plan(CLOSE + MIN - 1))
        self.assertIsNone(self.plan(CLOSE + 2 * MIN))
        self.m5[-1]["_snapshot_at"] = CLOSE - 1
        self.assertIsNone(self.plan())
        self.m5[-1].pop("_snapshot_at")
        self.assertIsNone(bot.smc_retest_entry(self.plan(), self.minute[1:], self.now))
        self.minute[0]["h"] = 107.0
        self.assertIsNone(bot.smc_retest_entry(self.plan(), self.minute, self.now))

    def test_failed_retest_and_mixed_trend_are_rejected(self):
        self.h1_direction = 1
        self.assertIsNone(self.plan())
        self.h1_direction = -1
        self.m5[0].update(c=99.9)
        self.assertIsNone(self.plan())

    def test_closing_levels_remain_in_original_basis(self):
        p = bot.smc_retest_entry(self.plan(), self.minute, self.now)
        changed = [dict(b, **{k: b[k]-3 for k in ("c", "o", "l", "h")}, _basis=5) for b in self.minute]
        changed.append(bar(CLOSE + 3*MIN, price=100, low=95.9, high=105, basis=5))
        out = bot.smc_retest_outcome(p, changed, CLOSE + 3*MIN)
        self.assertEqual((out["status"], out["exit"]), ("sl", p["sl"]))

    def test_main_publishes_one_scalp_entry_and_books_one_close(self):
        state = {"started": True, "smc_announced": True, "chat_ids": ["scalp", "off"],
                 "chat_roles": {"scalp": "scalp", "off": "off"}}
        config = {"watch": [{"pair": "XAUUSD", "tf": "15m", "ema": False, "smc": False, "smc_retest": True}]}

        def bars(symbol, tf, *args):
            return {"15m": self.m15, "5m": self.m5, "1h": self.h1, "1m": self.minute, "1d": []}[tf]

        with TemporaryDirectory() as temp, ExitStack() as stack:
            for name, val in (
                ("load_json", lambda path, default: {bot.STATE_FILE: state, bot.CONFIG_FILE: config}.get(path, default)),
                ("fetch_bars", bars), ("fetch_binance", bars),
            ):
                stack.enter_context(patch.object(bot, name, side_effect=val))
            stack.enter_context(patch.object(bot, "FETCH_FILE", str(Path(temp) / "fetch.json")))
            stack.enter_context(patch.object(bot, "save_state"))
            stack.enter_context(patch.object(bot, "sync_chats"))
            stack.enter_context(patch.object(bot, "gold_basis", return_value={}))
            stack.enter_context(patch.object(bot.time, "time", side_effect=lambda: self.now / 1000))
            stack.enter_context(patch.dict(bot.os.environ, {"TELEGRAM_TOKEN": "test", "TWELVEDATA_KEY": ""}))
            send = stack.enter_context(patch.object(bot, "try_send", return_value=None))
            self.assertEqual(bot.main(), 0)
            self.assertNotIn(KEY, state["smc_retest"])
            send.reset_mock()
            send.return_value = True
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], "scalp")
            self.assertTrue(send.call_args.kwargs["require_ack"])
            self.assertIn("0.01 лот", send.call_args.args[2])
            self.assertEqual(state["smc_retest"][KEY]["lots"], 0.01)
            self.assertIn("Entry 102.20", send.call_args.args[2])
            self.assertIn("BUY дээд үнэ 102.48", send.call_args.args[2])
            self.assertNotIn("feed", state)
            self.now = CLOSE + 3*MIN
            self.minute.append(bar(self.now, high=107))
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(state["smc_retest"][KEY]["status"], "tp")
        self.assertEqual(len(state["ledger"]), 1)
        self.assertEqual(state["ledger"][0]["m"], "smc_retest_t")
        self.assertNotIn("feed", state)


if __name__ == "__main__":
    unittest.main()
