import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import signal_bot as bot
import fib_m10 as fib

M = fib.MINUTE
T = 1_794_907_200_000


def plan(d=1, t=T):
    return dict(time=t, dir=d, entry=100., sl=100.-5*d, tp=100.+8*d, expires=t+fib.TTL,
                eligible=True, _basis=2., _source=fib.SOURCE)


def minute(t=T, low=102., high=104., offset=2., source=fib.SOURCE, opening=None):
    op = (low+high)/2 if opening is None else opening
    return dict(ct=t+M-1, o=op, h=high, l=low, c=op, _source=source, _basis=offset, _snapshot_at=t+M)


class Levels(unittest.TestCase):
    def test_no_lookahead_and_mirrored_long_short(self):
        for d in (1, -1):
            # Two rising lows and two rising highs, allowing 5 bars at both sides of each turn.
            points = [(0,110), (8,90), (22,130), (36,100), (50,150), (55,140)]
            vals = [a+(b-a)*(i-x)/(y-x) for (x,a),(y,b) in zip(points,points[1:]) for i in range(x,y)]+[140]
            bars=[]
            for i,v in enumerate(vals):
                end=T+(i-55)*fib.TEN
                px=125+d*(v-125)
                bars.append(dict(ct=end-1,h=px+.5,l=px-.5,c=px,_snapshot_at=end,_basis=0.,_source=fib.SOURCE))
            self.assertFalse(any(r['eligible'] for r in fib.legs(bars[:-1])))
            p=list(fib.legs(bars))[-1]
            self.assertTrue(p['eligible'])
            self.assertEqual((p['time'],p['dir']),(T,d))
            self.assertAlmostEqual(p['entry'],round(p['impulse_end']+.618*(p['sl']-p['impulse_end']),2))
            self.assertAlmostEqual(p['tp'],round(p['entry']+4*(p['entry']-p['sl']),2))
            self.assertTrue(d*p['tp'] > d*p['impulse_end'])
            self.assertIn('(4R)',fib.target_text(p))
            bars[-1]['l' if d==1 else 'h']=p['entry']-d
            self.assertFalse(list(fib.legs(bars))[-1]['eligible'])
            bars[-1]['_snapshot_at']=T-1
            with self.assertRaises(ValueError): list(fib.legs(bars))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.j={}
        self.sent=[]
        self.ledger=[]
        self.ack=True
        self.tick(T-M,[])

    def tick(self, now, bars, *, event=None, enabled=True, age=0, audience=('scalp',), shadow=False):
        for b in bars:
            b['_snapshot_at']=now
        def deliver(chat,text):
            self.sent.append((chat,text))
            return self.ack
        with patch.object(fib,'legs',return_value=[event] if event else []):
            fib.poll(self.j,enabled,dict(minute=now//M-age,XAUTUSDT=2.),lambda t:True,
                     lambda off:[{'ct':now//fib.TEN*fib.TEN-1}],lambda:bars,lambda:now,.01,
                     audience,deliver,lambda:None,lambda *args:self.ledger.append(args),bot.fmt_time,bot.gold_lot_line,shadow=shadow)

    def test_shadow_tracks_fill_and_tp_without_delivery(self):
        self.tick(T+5000,[minute()],event=plan(),shadow=True)
        self.tick(T+2*M+5000,[minute(),minute(T+M,96,105,5),minute(T+2*M)],shadow=True)
        self.tick(T+3*M+5000,[minute(T+2*M,101,109),minute(T+3*M)],shadow=True)
        self.assertFalse(self.sent)
        self.assertEqual(self.ledger[0][:3],('fib_m10_shadow_t','XAUUSD|10m',1.6))

    def post(self):
        self.tick(T+5000,[minute()],event=plan())
        self.assertEqual(self.j['active']['status'],'pending')
        self.assertIn('BUY LIMIT 100.00',self.sent[0][1])
        self.assertIn('0.01',self.sent[0][1])

    def test_restart_dedup_rebased_fill_tp_unchanged_after_switch_off(self):
        self.post()
        self.j=json.loads(json.dumps(self.j))
        self.tick(T+9000,[minute()],event=plan())
        self.assertEqual(len(self.sent),1)
        self.tick(T+2*M+5000,[minute(),minute(T+M,96,105,5),minute(T+2*M)],enabled=False)
        self.assertEqual(self.j['active']['status'],'filled')
        self.assertFalse(self.ledger)
        self.tick(T+3*M+5000,[minute(T+2*M,101,109),minute(T+3*M)],enabled=False)
        self.assertIsNone(self.j['active'])
        self.assertEqual(self.ledger[0][:3],('fib_m10_t','XAUUSD|10m',1.6))
        self.assertEqual(self.ledger[0][3]['time'],T+M)
        self.assertEqual(len(self.sent),3)

    def test_previously_published_three_r_exit_survives_default_change(self):
        for d in (1,-1):
            with self.subTest(d=d):
                def bar(t, lo, hi):
                    return minute(t, lo, hi) if d == 1 else minute(t, 200-hi, 200-lo)
                self.setUp()
                p=dict(plan(d), impulse_end=100+8*d, tp=100+15*d, tp_r=3)
                self.tick(T+5000,[bar(T,102,109)],event=p.copy())
                self.assertFalse(self.sent)
                self.setUp()
                self.tick(T+5000,[bar(T,102,104)],event=p.copy())
                self.assertIn('(3R)',self.sent[0][1])
                self.tick(T+2*M+5000,[bar(T,102,104),bar(T+M,102,109),bar(T+2*M,102,104)])
                self.assertEqual(self.j['records'][-1]['status'],'extended')
                self.setUp()
                self.tick(T+5000,[bar(T,102,104)],event=p.copy())
                self.tick(T+3*M+5000,[bar(T,102,104),bar(T+M,99,104),bar(T+2*M,101,109),bar(T+3*M,101,105)])
                self.assertEqual(self.j['active']['status'],'filled')
                self.assertFalse(self.ledger)
                self.tick(T+4*M+5000,[bar(T+3*M,102,115),bar(T+4*M,102,104)])
                self.assertEqual(self.ledger[0][2],3.0)
                self.assertEqual(self.ledger[0][-2:],(p['tp'],'tp'))

    def test_new_four_r_trade_stays_open_at_three_r(self):
        for d in (1, -1):
            with self.subTest(direction=d):
                self.setUp()
                def bar(t, lo, hi):
                    return minute(t, lo, hi) if d == 1 else minute(t, 200-hi, 200-lo)
                p = dict(plan(d), impulse_end=100+8*d, tp=100+20*d, tp_r=4)
                self.tick(T+5000, [bar(T,102,104)], event=p)
                self.assertIn('(4R)', self.sent[0][1])
                self.tick(T+3*M+5000, [bar(T,102,104),bar(T+M,99,104),
                          bar(T+2*M,101,115),bar(T+3*M,101,105)])
                self.assertEqual(self.j['active']['status'], 'filled')
                self.assertFalse(self.ledger)
                self.tick(T+4*M+5000, [bar(T+3*M,102,120),bar(T+4*M,102,104)])
                self.assertEqual(self.ledger[0][2], 4.0)
                self.assertEqual(self.ledger[0][-2:], (p['tp'],'tp'))

    def test_ambiguous_notice_minute_has_no_score(self):
        self.post()
        self.tick(T+M+5000,[minute(T,99),minute(T+M)])
        self.assertEqual(self.j['records'][-1]['status'],'uncertain')
        self.assertFalse(self.ledger)

    def test_extension_and_missed_history_cancel_without_score(self):
        for tape,status in [([minute(T,102,109),minute(T+M)],'extended'),([minute(T+M)],'data_gap')]:
            self.setUp()
            self.post()
            self.tick(T+M+5000,tape)
            self.assertEqual(self.j['records'][-1]['status'],status)
            self.assertFalse(self.ledger)

    def test_mirror_sell_gap_stop_before_target(self):
        self.tick(T+5000,[minute(T,96,98)],event=plan(-1))
        self.tick(T+2*M+5000,[minute(T,96,98),minute(T+M,94,109,opening=107),minute(T+2*M)])
        self.assertEqual(self.ledger[0][-2:],(107,'sl'))
        self.assertAlmostEqual(self.ledger[0][2],-1.4)

    def test_superseded_even_by_opposite_ineligible_pivot(self):
        self.post()
        self.tick(T+10*M+5000,[minute(T+i*M) for i in range(11)],
                  event=dict(plan(-1,T+10*M),eligible=False))
        self.assertEqual(self.j['records'][-1]['status'],'replaced')
        self.assertIsNone(self.j['active'])

    def test_expiry_before_touch_and_no_expiry_after_fill(self):
        self.post()
        self.j['active']['expires']=T+M
        self.tick(T+2*M+5000,[minute(),minute(T+M,99),minute(T+2*M)])
        self.assertEqual(self.j['records'][-1]['status'],'expired')
        self.setUp()
        self.post()
        self.j['active']['expires']=T+2*M
        self.tick(T+3*M+5000,[minute(),minute(T+M,99),minute(T+2*M),minute(T+3*M)])
        self.assertEqual(self.j['active']['status'],'filled')

    def test_no_backfill_no_stale_no_missing_basis_no_wrong_feed(self):
        for when,age,quote in [(T+2*M,0,minute()),(T+5000,16,minute()),(T+5000,0,minute(T,99)),
                               (T+5000,0,minute(T,103,109))]:
            self.setUp()
            self.tick(when,[quote],event=plan(),age=age)
            self.assertFalse(self.sent)
        self.setUp()
        with self.assertRaises(fib.MissingMinute):
            self.tick(T+5000,[minute(source='other')],event=plan())
        self.assertFalse(self.sent)
        self.j={}
        self.tick(T+5000,[minute()],event=plan())
        self.assertFalse(self.sent)

    def test_no_ack_no_phantom_trade_or_retry(self):
        self.ack=None
        self.tick(T+5000,[minute()],event=plan())
        self.tick(T+65000,[minute(),minute(T+M)],event=plan())
        self.assertEqual(len(self.sent),1)
        self.assertIsNone(self.j['active'])
        self.assertFalse(self.ledger)

    def test_close_retry_no_duplicate_ledger_or_new_audience(self):
        self.post()
        self.ack=None
        self.tick(T+2*M+5000,[minute(),minute(T+M,94),minute(T+2*M)],audience=('scalp','new'))
        self.assertTrue(self.j['outbox'])
        self.ack=True
        self.tick(T+3*M+5000,[],audience=('scalp','new'))
        self.assertFalse(self.j['outbox'])
        self.assertEqual(len(self.ledger),1)
        self.assertEqual({c for c,_ in self.sent},{'scalp'})


class Integration(unittest.TestCase):
    def test_config_scalp_only_no_execution_feed_update_and_report(self):
        config=json.loads(Path(bot.CONFIG_FILE).read_text(encoding='utf8'))
        self.assertIs(config['fib_m10'],True)
        state=dict(chat_ids=['a','b','c','d'],chat_roles={'a':'scalp','b':'all','c':'off','d':'day'},
                   started=True, smc_announced=True,report_week=bot.datetime.now(bot.UB).strftime('%G-W%V'),
                   fib_m10=dict(checked_close=T-fib.TEN,active=None,records=[]))
        cfg={'fib_m10':True,'watch':[]}
        now=T+5000
        quote=minute()
        quote['_snapshot_at']=now
        mock=Mock(return_value=True)
        def load(path,default):
            return {bot.CONFIG_FILE:cfg,bot.STATE_FILE:state,bot.FETCH_FILE:{'gold_basis':dict(minute=T//M,XAUTUSDT=2.)}}[path]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,TELEGRAM_TOKEN='test'), \
                patch.object(bot,'FETCH_FILE',str(Path(tmp)/'fetch.json')),patch.object(bot,'load_json',side_effect=load), \
                patch.object(bot,'sync_chats'),patch.object(bot,'save_state'),patch.object(bot,'try_send',mock), \
                patch.object(bot,'fetch_binance',return_value=[quote]),patch.object(bot,'fetch_closed_xaut_m10',return_value=[dict(ct=T-1)]), \
                patch.object(bot.time,'time',return_value=now/1000),patch.object(fib,'legs',return_value=[plan()]):
            self.assertEqual(bot.main(),0)
        mock.assert_called_once()
        self.assertEqual(mock.call_args.args[1],'a')
        self.assertTrue(mock.call_args.kwargs['require_ack'])
        self.assertNotIn('feed',state)
        self.assertIn('61.8%',bot.update_text(cfg,state,now,None))
        bot.record(state,fib.METHOD,fib.KEY,1.618)
        self.assertIn(fib.LABEL,bot.report_text(state,int(bot.time.time()*1000)))
