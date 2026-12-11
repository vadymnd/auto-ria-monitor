import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import time
from contextlib import nullcontext
import monitor

class FakeRia:
    def __init__(self,c,max_calls):
        self.calls=0; self.max_calls=max_calls
    def check(self):
        if self.calls>=self.max_calls: raise monitor.StopScan("run budget reached")
        self.calls+=1
    def search(self,page,**dates):
        self.check()
        return (["101","102"] if "created_after" not in dates else ["102","103"]),2
    def info(self,id):
        self.check()
        return {"id":id,"markName":"Kia","year":2017,"USD":11000,"VIN":"","raceInt":180,"active":True,"isSold":False,"fuelName":"Бензин 1.6","description":"Шкіряний салон, підігрів, камера, панорама"}

class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.c=monitor.connect(Path(self.temp.name)/"test.sqlite3")
    def tearDown(self):
        self.c.close();self.temp.cleanup()
    def test_resume_and_delta(self):
        with patch.object(monitor,"Ria",FakeRia), patch.object(monitor,"scan_lock",nullcontext), patch.object(monitor,"audit_baseline",lambda c,api,before: 0):
            first=monitor.sync(self.c,1)
            self.assertEqual(first["total_ids"],2)
            self.assertEqual(first["details_fetched"],0)
            second=monitor.sync(self.c,2)
            self.assertEqual(second["details_fetched"],2)
            self.assertEqual(second["requests_this_run"],2)
            again=monitor.sync(self.c,2)
            self.assertEqual(again["requests_this_run"],0)
            monitor.setmeta(self.c,"delta_last",time.time()-7*3600);self.c.commit()
            delta=monitor.sync(self.c,3)
            self.assertEqual(delta["total_ids"],3)
            self.assertEqual(delta["requests_this_run"],2)
            self.assertEqual(delta["details_fetched"],3)
            self.assertEqual(len(monitor.pending(self.c)),3)
            monitor.review(self.c,"103","notified","checked")
            self.assertEqual(len(monitor.pending(self.c)),2)
    def test_assessment(self):
        z=FakeRia(self.c,3).info("1")
        self.assertEqual(monitor.assess(z)[0],"pending")
        self.assertEqual(monitor.assess(dict(z,isSold=True))[0],"reject")
        self.assertEqual(monitor.assess(dict(z,raceInt=301))[0],"reject")
        self.assertEqual(monitor.assess(dict(z,fuelName="Бензин, 2.36 л.",VIN="5NP00000000000000"))[0],"reject")
        self.assertEqual(monitor.assess(dict(z,fuelName="Газ, 2 л.",VIN="KMH00000000000000"))[0],"pending")

    def test_new_listings_precede_initial_backlog(self):
        now=time.time()
        self.c.executemany("INSERT INTO listings(id,first_seen,source) VALUES(?,?,?)",[
            ("101",now-30,"baseline"),("102",now-25,"baseline"),
            ("201",now-20,"delta"),("202",now-10,"delta")])
        for k,v in [("baseline_start",now-60),("baseline_done",True),
                    ("baseline_verified",True),("delta_last",now)]:
            monitor.setmeta(self.c,k,v)
        self.c.commit()
        with patch.object(monitor,"Ria",FakeRia), patch.object(monitor,"scan_lock",nullcontext):
            monitor.sync(self.c,1)
            self.assertEqual([r["id"] for r in monitor.pending(self.c)],["202"])
            monitor.sync(self.c,3)
        self.c.execute("UPDATE listings SET score=100 WHERE source='baseline'")
        self.c.execute("UPDATE listings SET score=99 WHERE id='201'")
        self.c.commit()
        self.assertEqual([r["id"] for r in monitor.pending(self.c,2)],["202","201"])
        self.assertEqual([r["id"] for r in monitor.pending(self.c)][:2],["202","201"])

if __name__=="__main__": unittest.main()
