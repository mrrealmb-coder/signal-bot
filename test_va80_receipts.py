import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import signal_bot as bot
from test_va80_delta import FIRST, KEY, MINUTE, STEP, candle, example


def response(cid, mid):
    return {"ok": True, "result": {"chat": {"id": int(cid)}, "message_id": mid}}


class VA80Receipts(unittest.TestCase):
    def setUp(self):
        self.now = FIRST + STEP + 5000
        self.state = {"started": True, "smc_announced": True, "chat_ids": ["1", "2", "3"],
                      "chat_roles": {"1": "scalp", "2": "off", "3": "day"},
                      "report_week": bot.datetime.now(bot.UB).strftime("%G-W%V")}
        self.watch = {"pair": "XAUUSD", "tf": "15m", "ema": False, "smc": False,
                      "va80": True, "va80_early_delta": True}
        self.data = example(-1) + [candle(FIRST + 2 * STEP, 107)]
        h1 = [candle(FIRST - 15 * 60 * MINUTE, step=60 * MINUTE)]

        def bars(symbol, tf, *args):
            return copy.deepcopy(h1 if tf == "1h" else self.data)

        def load(path, default):
            return {bot.CONFIG_FILE: {"watch": [self.watch]}, bot.STATE_FILE: self.state}.get(path, default)

        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(bot.os.environ, {"TELEGRAM_TOKEN": "test"}))
        self.enterContext(patch.dict(bot.BASIS, {}, clear=True))
        self.enterContext(patch.object(bot, "FETCH_FILE", str(Path(scratch) / "fetch.json")))
        self.enterContext(patch.object(bot, "load_json", side_effect=load))
        self.enterContext(patch.object(bot, "sync_chats"))
        self.enterContext(patch.object(bot, "value_area", return_value={"val": 100, "poc": 105, "vah": 110}))
        self.enterContext(patch.object(bot, "save_state"))
        self.enterContext(patch.object(bot, "gold_basis", return_value={}))
        self.enterContext(patch.object(bot, "fetch_binance", side_effect=bars))
        self.enterContext(patch.object(bot, "fetch_bars", side_effect=bars))
        self.enterContext(patch.object(bot.time, "time", side_effect=lambda: self.now / 1000))
        self.enterContext(patch.object(bot, "check_entry", return_value=True))
        self.enterContext(patch.object(bot, "render_chart", return_value=b"chart"))
        self.photo = self.enterContext(patch.object(bot.urllib.request, "urlopen"))
        self.text = self.enterContext(patch.object(bot, "tg"))
        self.text.return_value = response(1, 202)

    @staticmethod
    def photo_ack(cid=1, mid=101):
        return io.BytesIO(json.dumps(response(cid, mid)).encode())

    def poll(self):
        self.assertEqual(bot.main(), 0)
        self.state = json.loads(json.dumps(self.state))
        self.now += MINUTE

    def tp(self):
        self.data[-1]["l"] = 99
        self.poll()

    def test_sell_tp_only_replies_to_confirmed_chat_even_after_role_changes(self):
        self.state["chat_roles"]["2"] = "scalp"
        self.photo.side_effect = [self.photo_ack(), TimeoutError()]
        self.poll()
        rec = self.state["va"][KEY]
        self.assertEqual((rec["entry_ids"], rec["dir"]), ({"1": 101}, -1))
        self.assertNotIn("early_delta", rec)
        self.state["chat_roles"]["3"] = "scalp"
        self.tp()
        self.poll()
        self.text.assert_called_once()
        args = self.text.call_args.kwargs
        self.assertEqual(args["chat_id"], "1")
        self.assertEqual(json.loads(args["reply_parameters"]),
                         {"message_id": 101, "allow_sending_without_reply": False})
        self.assertIn("TP хүрсэн", args["text"])
        self.assertIn("Оролт 107.00", args["text"])
        self.assertIn(bot.fmt_time(FIRST + STEP), args["text"])
        self.assertEqual(self.state["va"][KEY]["close_ids"], {"1": 202})
        self.assertEqual([r["how"] for r in self.state["history"]], ["TP"])

    def test_no_receipt_no_close_no_result_even_if_price_hits_target(self):
        self.photo.return_value = io.BytesIO(b'{"ok":true}')
        self.poll()
        self.assertFalse(self.state["va"][KEY]["sent"])
        self.tp()
        self.text.assert_not_called()
        self.assertFalse(self.state.get("history"))
        self.assertFalse(self.state.get("ledger"))
        self.assertFalse(self.state.get("feed", {}).get("signals"))

    def test_retry_once_text_only_then_reply_to_its_id(self):
        self.photo.side_effect = TimeoutError()
        self.text.side_effect = [response(1, 303), response(1, 304)]
        self.poll()
        self.poll()
        self.poll()
        self.assertEqual(self.state["va"][KEY]["entry_ids"], {"1": 303})
        self.tp()
        self.photo.assert_called_once()
        self.assertEqual(self.text.call_count, 2)
        self.assertIn("давтан мэдэгдэл", self.text.call_args_list[0].kwargs["text"])
        self.assertEqual(json.loads(self.text.call_args.kwargs["reply_parameters"])["message_id"], 303)
        self.assertEqual(len(self.state["feed"]["signals"]), 1)

    def test_unconfirmed_retry_does_not_loop_or_count(self):
        self.photo.side_effect = TimeoutError()
        self.text.return_value = {"ok": False}
        self.poll()
        self.poll()
        self.poll()
        self.tp()
        self.photo.assert_called_once()
        self.text.assert_called_once()
        self.assertFalse(self.state["va"][KEY]["sent"])
        self.assertFalse(self.state.get("ledger"))

    def test_stale_pending_attempt_expires(self):
        self.photo.side_effect = TimeoutError()
        self.poll()
        self.now += 5 * MINUTE
        self.poll()
        self.tp()
        self.text.assert_not_called()
        self.assertFalse(self.state.get("history"))

    def test_disabled_recipient_cannot_receive_close(self):
        self.photo.return_value = self.photo_ack()
        self.poll()
        self.state["chat_roles"].update({"1": "off", "3": "scalp"})
        self.tp()
        self.text.assert_not_called()
        self.assertEqual(self.state["feed"]["signals"][0]["status"], "tp")

    def test_old_sent_flag_alone_cannot_broadcast(self):
        self.photo.return_value = self.photo_ack()
        self.poll()
        del self.state["va"][KEY]["entry_ids"]
        self.tp()
        self.text.assert_not_called()
        self.assertEqual(self.state["feed"]["signals"][0]["status"], "tp")

    def test_deleted_original_never_falls_back_to_an_unlinked_close(self):
        self.photo.return_value = self.photo_ack()
        self.poll()
        self.text.side_effect = HTTPError("https://example.test", 400, "", {}, None)
        self.tp()
        self.poll()
        self.text.assert_called_once()
        self.assertIn("reply_parameters", self.text.call_args.kwargs)
        self.assertNotIn("close_ids", self.state["va"][KEY])
        self.assertIn("1", self.state["chat_ids"])

    def test_photo_rejection_uses_only_the_confirmed_text_fallback(self):
        self.photo.side_effect = HTTPError("https://example.test", 400, "", {}, None)
        self.poll()
        self.assertEqual(self.state["va"][KEY]["entry_ids"], {"1": 202})
        self.text.assert_called_once()

    def test_no_scalp_no_phantom_entry(self):
        self.state["chat_roles"]["1"] = "off"
        self.poll()
        self.state["chat_roles"]["2"] = "scalp"
        self.poll()
        self.tp()
        self.text.assert_not_called()
        self.photo.assert_not_called()
        self.assertFalse(self.state.get("ledger"))

    def test_update_only_displays_entry_to_confirmed_scalp_recipient(self):
        self.photo.return_value = self.photo_ack()
        self.poll()
        self.state["chat_roles"]["2"] = "scalp"
        self.state["update_requests"] = ["1", "2"]
        self.poll()
        replies = {c.kwargs["chat_id"]: c.kwargs["text"] for c in self.text.call_args_list}
        self.assertIn("Entry 107.00", replies["1"])
        self.assertIn("мэдэгдэл баталгаажаагүй", replies["2"])
        self.assertNotIn("Entry 107.00", replies["2"])

    def test_invalid_or_wrong_chat_ack_is_not_a_receipt(self):
        for body in (response(1, 0), response(1, True), response(1, -1), response(2, 12),
                     response(1, "12"), {"ok": True}, {"ok": False}, None):
            self.assertIsNone(bot.telegram_ack(body, "1", True))
        self.assertEqual(bot.telegram_ack(response(-200, 16), "-200", True), 16)
