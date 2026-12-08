import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import signal_bot as bot


MIN = 60_000
TRIGGER = int(bot.datetime(2026, 12, 2, 14, 0, tzinfo=bot.timezone.utc).timestamp() * 1000)
NOW = TRIGGER + 6_000
KEY = "XAUUSD|1m"


def example(sell=False):
    candles = [(99.5, 100, 99, 99.8)] * 56
    candles += [(100, 104, 99.8, 103.5), (103.4, 103.8, 102.4, 103.2),
                (103.1, 103.7, 102.8, 103), (103.2, 103.6, 102.6, 103.1),
                (103.2, 104.4, 103.1, 104), (104.1, 104.3, 104.0, 104.2)]
    bars = []
    for i, (o, h, l, c) in enumerate(candles):
        if sell:
            o, h, l, c = 200-o, 200-l, 200-h, 200-c
        bars.append(dict(ct=TRIGGER + (i-len(candles)+2)*MIN - 1, o=o, h=h, l=l, c=c,
                         v=10, _taker_buy=3 if sell else 7, _basis=2.1,
                         _snapshot_at=NOW-1000, _source=bot.RETEST_SOURCE))
    return bars


class ContinuationTests(unittest.TestCase):
    def test_mirrored_entries_and_conservative_price_bounds(self):
        for sell in (False, True):
            plan = bot.flow_continuation_plan(example(sell), NOW)
            self.assertEqual(plan["dir"], -1 if sell else 1)
            self.assertAlmostEqual(plan["entry"], 95.8 if sell else 104.2)
            self.assertAlmostEqual(plan["sl"], 97.61 if sell else 102.39)
            self.assertAlmostEqual(plan["tp"], 92.78 if sell else 107.22)
            self.assertAlmostEqual(bot.scalp_entry_bound(plan), 95.68 if sell else 104.32)
        replay = dict(dir=1, entry=3618.31, sl=3614.2810496244397, tp=3623.15790075112)
        self.assertEqual(bot.scalp_entry_bound(replay), 3617.83)
        self.assertIn("1.20R", bot.scalp_bound_line(replay))

    def test_requires_completed_pattern_correct_delta_and_fresh_entry(self):
        for index, change in [
                (-6, {"o": 103.3}), (-4, {"l": 99}), (-2, {"c": 103.8}),
                (-2, {"_taker_buy": 4}), (-2, {"_taker_buy": None}),
                (-2, {"_snapshot_at": TRIGGER - 1}), (-3, {"_source": "other"}),
                (-3, {"_basis": 3.0}), (-3, {"ct": TRIGGER-1}),
                (-1, {"c": 104.33, "h": 104.33}), (-1, {"l": 102.38}),
                (-1, {"_snapshot_at": NOW+1})]:
            with self.subTest(change=change):
                bars = example()
                bars[index].update(change)
                self.assertIsNone(bot.flow_continuation_plan(bars, NOW))
        self.assertIsNone(bot.flow_continuation_plan(example(), NOW+16_000))
        self.assertIsNone(bot.flow_continuation_plan(example(), TRIGGER+MIN))

    def mock_poll(self, stack, temp, *, sell=False, shadow=False):
        state = {"started": True, "smc_announced": True, "chat_ids": ["s", "d"],
                 "chat_roles": {"s": "scalp", "d": "day"},
                 "report_week": bot.datetime.now(bot.UB).strftime("%G-W%V")}
        watch = {"pair": "XAUUSD", "tf": "1m", "flow_continuation": True, "ema": False, "smc": False}
        if shadow:
            watch["flow_continuation_shadow"] = True
        config = {"watch": [watch]}
        bars, clock = example(sell), [NOW]
        files = {bot.CONFIG_FILE: config, bot.STATE_FILE: state}
        stack.enter_context(patch.object(bot, "load_json", side_effect=lambda path, default: files.get(path, default)))
        stack.enter_context(patch.object(bot, "FETCH_FILE", str(Path(temp)/"fetch.json")))
        for name in ("sync_chats", "save_state", "gold_basis"):
            stack.enter_context(patch.object(bot, name))
        stack.enter_context(patch.object(bot, "fetch_bars", side_effect=lambda *_: deepcopy(bars)))
        stack.enter_context(patch.object(bot.time, "time", side_effect=lambda: clock[0]/1000))
        stack.enter_context(patch.dict(bot.os.environ, {"TELEGRAM_TOKEN": "test"}))
        sender = stack.enter_context(patch.object(bot, "try_send", return_value=None))
        return state, config, bars, clock, sender

    def test_main_routes_only_to_scalp_retries_ack_and_books_one_outcome(self):
        for sell in (False, True):
            with self.subTest(sell=sell), TemporaryDirectory() as temp, ExitStack() as stack:
                state, config, bars, clock, sender = self.mock_poll(stack, temp, sell=sell)
                watch = config["watch"][0]
                self.assertEqual(bot.main(), 0)
                self.assertNotIn(KEY, state["flow_continuation"])
                sender.reset_mock()
                sender.return_value = True
                self.assertEqual(bot.main(), 0)
                self.assertEqual(bot.main(), 0)
                sender.assert_called_once()
                self.assertEqual(sender.call_args.args[1], "s")
                self.assertTrue(sender.call_args.kwargs["require_ack"])
                self.assertIn("SELL доод үнэ" if sell else "BUY дээд үнэ", sender.call_args.args[2])
                self.assertIn("1.5R", sender.call_args.args[2])
                self.assertIn("0.01 лот", sender.call_args.args[2])
                plan = state["flow_continuation"][KEY]
                self.assertEqual(plan["lots"], 0.01)
                update = bot.update_text(config, state, NOW, lambda w, method: (bars, plan, None))
                self.assertIn("Алтны шинэ дохионы хэмжээ · 0.01 лот", update)
                self.assertIn("M1 үргэлжлэл", update)
                self.assertIn(bot.scalp_bound_line(plan), update)
                if sell:
                    bars[-1]["l"] = plan["tp"]
                else:
                    bars[-1]["h"] = plan["tp"]
                if sell:
                    watch["flow_continuation"] = False
                else:
                    watch["flow_continuation_shadow"] = True
                clock[0] += 5_000
                self.assertEqual(bot.main(), 0)
                self.assertEqual(bot.main(), 0)
                self.assertEqual(len(state["ledger"]), 1)
                self.assertEqual(state["ledger"][0]["m"], "flow_continuation_t")
                self.assertEqual(plan["status"], "tp")
                self.assertEqual(sender.call_count, 2)
                self.assertNotIn("feed", state)


    def test_shadow_logs_entry_and_stop_silently_even_if_mode_changes_before_close(self):
        with TemporaryDirectory() as temp, ExitStack() as stack:
            state, config, bars, clock, sender = self.mock_poll(stack, temp, shadow=True)
            self.assertEqual(bot.main(), 0)
            plan = state["flow_continuation"][KEY]
            self.assertTrue(plan["shadow"])
            self.assertEqual(state["flow_continuation_mode"], "shadow")
            self.assertEqual(plan["lots"], 0.01)
            self.assertEqual(plan["status"], "open")
            sender.assert_not_called()
            update = bot.update_text(config, state, NOW, lambda *_: (bars, plan, None))
            self.assertIn("Shadow горим", update)
            self.assertNotIn("Entry", update)

            config["watch"][0]["flow_continuation_shadow"] = False
            bars[-1]["l"] = plan["sl"]
            clock[0] += 5_000
            self.assertEqual(bot.main(), 0)
            self.assertEqual(bot.main(), 0)
            self.assertEqual(plan["status"], "sl")
            self.assertEqual(len(state["ledger"]), 1)
            self.assertEqual(state["ledger"][0]["m"], "flow_continuation_shadow_t")
            self.assertEqual(state["history"][0]["how"], "SL")
            self.assertIn("M1 үргэлжлэл · Shadow", bot.report_text(state, clock[0]))
            self.assertNotIn("feed", state)
            sender.assert_not_called()
