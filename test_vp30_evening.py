import unittest
import vp30_evening as v
from datetime import datetime, timezone


class Study(unittest.TestCase):
    def test_trigger(self):
        t = int(datetime(2026,12,15,14,tzinfo=timezone.utc).timestamp()*1000)
        def trigger(cs, trend=1):
            bars = [dict(t=t-(len(cs)-i)*30*v.M,c=c,h=c+1,l=c-1) for i,c in enumerate(cs)]
            return v.find(dict(val=9,vah=11,trend=trend),t,bars)
        self.assertIsNone(trigger([11,12,13]))
        self.assertIsNone(trigger([10,11,8]))
        self.assertIsNone(trigger([10,11,12],-1))
        self.assertEqual(trigger([10,9,8],-1)["side"],-1)
        self.assertEqual(trigger([10,11,12]*2)["ordinal"],2)
        self.assertIsNone(trigger([10,11,12]*3))

    def test_stop_first(self):
        t = int(datetime(2026,12,15,14,tzinfo=timezone.utc).timestamp()*1000)
        for d in (1,-1):
            s = dict(active=dict(cursor=t,hours=0,entry=10,sl=10-d,tp=10+d,side=d))
            v.settle(s,[dict(t=t,h=11,l=9,o=10)])
            self.assertAlmostEqual(s["closed"][0]["net"],-1.3)
            self.assertNotIn("active",s)

    def test_clock(self):
        for month,h in ((7,13),(12,14)):
            t = int(datetime(2026,month,15,h,tzinfo=timezone.utc).timestamp()*1000)
            self.assertEqual(v.local(t).hour,16)
