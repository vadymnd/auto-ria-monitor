#!/usr/bin/env python3
"""Local, resumable AUTO.RIA listing monitor. No external dependencies."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse

ROOT = Path(__file__).resolve().parent
DB = ROOT / "market.sqlite3"
API = "https://developers.ria.com/auto/"
FILTER = [
    ("category_id", 1), ("s_yers[0]", 2014), ("po_yers[0]", 2020),
    ("price_ot", 9000), ("price_do", 13000), ("currency", 1),
    ("state[0]", 10), ("city[0]", 0),
] + [(f"gearbox[{i}]", v) for i, v in enumerate([2, 3, 4, 5])] \
  + [(f"type[{i}]", v) for i, v in enumerate([1, 2, 3, 4, 5, 8, 10])]
HOURLY_LIMIT = 26
ROLLING_LIMIT = 950
PAGE_SIZE = 100
OVERLAP = 7200
DELTA_INTERVAL = 3 * 3600

class StopScan(Exception):
    pass

def stamp(t=None):
    return dt.datetime.fromtimestamp(time.time() if t is None else t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def connect(path=DB):
    os.umask(0o077)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS requests(at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS req_at ON requests(at);
    CREATE TABLE IF NOT EXISTS listings(
        id TEXT PRIMARY KEY, first_seen REAL NOT NULL, source TEXT NOT NULL,
        fetched REAL, data TEXT, verdict TEXT, reason TEXT, reviewed REAL,
        vin TEXT, price INTEGER, score INTEGER DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS listings_queue ON listings(fetched,source,first_seen);
    CREATE INDEX IF NOT EXISTS listings_vin ON listings(vin);
    """)
    return c

def meta(c, k, default=None):
    row = c.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
    return json.loads(row[0]) if row else default

def setmeta(c,k,v):
    c.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k,json.dumps(v)))

def usage(c):
    now=time.time()
    return {key:c.execute("SELECT COUNT(*) FROM requests WHERE at>?", (now-window,)).fetchone()[0]
            for key,window in [("hour",3600),("rolling_30d",30*86400)]}

class Ria:
    def __init__(self,c,max_calls):
        self.c=c
        self.max_calls=max_calls
        self.calls=0
        self.key=None
    def call(self,method,args):
        if self.calls>=self.max_calls: raise StopScan("run budget reached")
        u=usage(self.c)
        if u["hour"]>=HOURLY_LIMIT or u["rolling_30d"]>=ROLLING_LIMIT:
            raise StopScan("local API quota guard reached")
        if time.time() < meta(self.c,"blocked_until",0): raise StopScan("provider rate-limit cooldown")
        if self.key is None:
            self.key=os.environ.get("RIA_API_KEY") or (ROOT/".ria-key").read_text().strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]+",self.key): raise StopScan("invalid API key format")
        url=API+method+"?"+urllib.parse.urlencode([("api_key",self.key)]+list(args))
        self.c.execute("INSERT INTO requests VALUES(?)",(time.time(),)); self.c.commit(); self.calls+=1
        try:
            p=subprocess.run(["/usr/bin/curl","-sS","--max-time","25","--write-out","\n%{http_code}","--config","-"],
                input='url = "'+url+'"\n',capture_output=True,text=True,timeout=30)
            if p.returncode: raise StopScan("network request failed; will retry")
            raw, status=p.stdout.rsplit("\n",1)
            d=json.loads(raw)
            if status=="429" or d.get("error"):
                setmeta(self.c,"blocked_until",time.time()+3600);self.c.commit()
                raise StopScan("provider returned an error or quota limit; retry later")
            if status!="200": raise StopScan("provider HTTP "+status)
            return d
        except (ValueError,subprocess.TimeoutExpired):
            raise StopScan("invalid response or timeout; will retry")
    def search(self, page, **dates):
        filters=dict(FILTER)
        filters.update(dates)
        d=self.call("search", list(filters.items())+[("countpage",PAGE_SIZE),("page",page)])
        r=d.get("result",{}).get("search_result",{})
        if not isinstance(r.get("ids"),list) or not isinstance(r.get("count"),int):
            raise StopScan("unexpected search schema")
        return [str(x) for x in r["ids"] if str(x).isdigit()],r["count"]
    def info(self,id):
        d=self.call("info",[("auto_id",id)])
        if not isinstance(d.get("autoData"),dict) or str(d["autoData"].get("autoId"))!=id:
            raise StopScan("unexpected detail schema")
        return normalize(d,id)

def normalize(d,id):
    a=d["autoData"]
    keys=("markName","modelName","USD","VIN","locationCityName","linkToView","addDate","updateDate","soldDate","subCategoryName","color","technicalCondition","checkedVin")
    adkeys=("year","raceInt","fuelName","gearboxName","gearBoxId","fuelId","bodyId","equipmentName","modificationName","generationName","driveName","active","isSold","fromArchive","statusId","description")
    z={k:d.get(k) for k in keys}
    z.update({k:a.get(k) for k in adkeys})
    z["id"]=id
    z["VIN"]=str(z.get("VIN") or "").upper().strip()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}",z["VIN"]): z["VIN"]=""
    z["description"]=re.sub(r"(?<!\w)(?:\+?38[ .-]*)?\(?0\d{2}\)?(?:[ .-]*\d){7}(?!\w)","[номер приховано]",str(z.get("description") or ""))[:12000]
    z["url"]="https://auto.ria.com"+z["linkToView"] if str(z.get("linkToView","")).startswith("/auto_") else f"https://auto.ria.com/uk/auto_{id}.html"
    # Keep the context, including negations and retrofit offers, for the reviewer.
    description=z["description"]
    mention=re.search(r"(?i)(?:car|кар)[\s-]*(?:play|пл[еєэ]й)",description)
    z["carplay_evidence"]=("Згадка в описі продавця: "+description[max(0,mention.start()-80):mention.end()+100]
                           if mention else "Потрібна перевірка опису, картки або фото мультимедіа.")
    return z

FEATURES={
    "шкіра":r"шкір|кожан|leather|шк[іи]р",
    "підігрів":r"підігрів|подогрев|heated",
    "клімат":r"клімат|климат|climate",
    "камера":r"камер|camera",
    "безключовий":r"безключ|бесключ|keyless|smart key",
    "панорама":r"панорам|panoram",
    "чорна стеля":r"чорн[а-яієї ]{0,12}стел|черн[а-яё ]{0,12}потол",
    "вентиляція":r"вентиляц|обдув сид|ventilat",
    "адаптивний круїз":r"адаптивн[а-яієїё -]{0,15}кру[їи]з|adaptive cruise",
    "сліпі зони":r"сліп[а-яієї ]{0,10}зон|мертв[а-яё ]{0,10}зон|blind spot",
    "пам'ять сидінь":r"пам[’'ʼ?]?ят|память|memory seat",
    "акустика":r"bose|infinity|fender|harman|jbl|bang\s*&\s*olufsen|jbl|sony",
}

def assess(z):
    t=z.get("description","").lower()
    make=str(z.get("markName") or "").lower()
    fuel=str(z.get("fuelName") or "").lower()
    mod=str(z.get("modificationName") or "").lower()
    vin=z.get("VIN","")
    if z.get("isSold") or z.get("fromArchive") or z.get("active") is not True:
        return "reject","inactive/sold/archive",0,[]
    if not isinstance(z.get("USD"),(int,float)) or not 9000<=z["USD"]<=13000:
        return "reject","outside price window",0,[]
    if not isinstance(z.get("year"),int) or not 2014<=z["year"]<=2020:
        return "reject","outside year window",0,[]
    if isinstance(z.get("raceInt"),(int,float)) and z["raceInt"]>300:
        return "reject","mileage >300k",0,[]
    if re.match(r"електро|электро|electric",fuel):
        return "reject","electric",0,[]
    if make in ("kia","hyundai") and re.search(r"2[.,](?:4|36)",fuel+" "+mod) and (vin.startswith(("1","4","5")) or "gdi" in mod or "gdi" in t):
        return "reject","excluded Hyundai/Kia 2.4/2.36 petrol GDI/US; verify if ambiguous",0,[]
    features=[name for name,regex in FEATURES.items() if re.search(regex,t,re.I)]
    score=len(features)*3
    score+=6 if z.get("raceInt") is not None and 0<z["raceInt"]<=200 else 3 if z.get("raceInt") is not None and 200<z["raceInt"]<=250 else 0
    score+=3 if 10000<=z["USD"]<=12000 else 0
    score+=2 if make in ("kia","hyundai","ford") else 0
    score+=2 if z["year"]>=2016 else 0
    score-=2 if "хетч" in str(z.get("subCategoryName") or "").lower() else 0
    return "pending","comfort score is only a triage heuristic; reliability and crash history must be checked separately",score,features

def add_ids(c, ids, source):
    before=c.total_changes
    now=time.time()
    c.executemany("INSERT OR IGNORE INTO listings(id,first_seen,source) VALUES(?,?,?)",[(x,now,source) for x in ids])
    n=c.total_changes-before;c.commit();return n

def save_detail(c,z):
    verdict,reason,score,features=assess(z)
    z["equipment_signals"]=features
    c.execute("""UPDATE listings SET fetched=?,data=?,verdict=?,reason=?,vin=?,price=?,score=?
                 WHERE id=?""",(time.time(),json.dumps(z,ensure_ascii=False),verdict,reason,z["VIN"],z["USD"],score,z["id"]))
    c.commit()

def pages(c,api,phase,after,before):
    # Resume per page only after successful commit; fixed upper bound avoids incoming new IDs moving the window.
    key=f"{phase}_page"
    page=meta(c,key,0)
    added=0
    while True:
        dates={"created_before":stamp(before)}
        if after is not None: dates["created_after"]=stamp(after)
        ids,count=api.search(page,**dates)
        if not ids and page*PAGE_SIZE<count: raise StopScan("unexpected empty page; will retry")
        added+=add_ids(c,ids,phase)
        setmeta(c,key,page+1);c.commit()
        page+=1
        if page*PAGE_SIZE>=count or len(ids)<PAGE_SIZE:
            setmeta(c,key,0);c.commit();return added

def audit_baseline(c, api, before):
    """One-time disjoint year/price buckets: avoid missing promoted IDs during offset pagination."""
    queue=meta(c,"baseline_audit_queue")
    if queue is None:
        queue=[[y,9000,13000] for y in range(2014,2021)]
        setmeta(c,"baseline_audit_queue",queue);c.commit()
    added=0
    while queue:
        year,lo,hi=queue[0]
        ids,count=api.search(0,**{"created_before":stamp(before),"s_yers[0]":year,
                                 "po_yers[0]":year,"price_ot":lo,"price_do":hi})
        if count>PAGE_SIZE:
            if lo==hi: raise StopScan("one exact-price bucket exceeds API page; manual partition needed")
            mid=(lo+hi)//2
            queue=[[year,lo,mid],[year,mid+1,hi]]+queue[1:]
        else:
            if len(set(ids))<count: raise StopScan("incomplete initial bucket; will retry")
            added+=add_ids(c,ids,"baseline")
            queue=queue[1:]
        setmeta(c,"baseline_audit_queue",queue);c.commit()
    setmeta(c,"baseline_verified",True);c.commit()
    return added

def status(c):
    return {"baseline_ids_collected":meta(c,"baseline_done",False),
            "baseline_partition_verified":meta(c,"baseline_verified",False),
            "last_delta":stamp(meta(c,"delta_last")) if meta(c,"delta_last") else None,
            "total_ids":c.execute("SELECT COUNT(*) FROM listings").fetchone()[0],
            "details_fetched":c.execute("SELECT COUNT(*) FROM listings WHERE fetched IS NOT NULL").fetchone()[0],
            "waiting_details":c.execute("SELECT COUNT(*) FROM listings WHERE fetched IS NULL").fetchone()[0],
            "by_verdict":dict(c.execute("SELECT COALESCE(verdict,'unfetched'),COUNT(*) FROM listings GROUP BY 1").fetchall()),
            "api_usage":usage(c),"api_limits":{"local_hour":HOURLY_LIMIT,"local_rolling_30d":ROLLING_LIMIT}}

@contextlib.contextmanager
def scan_lock():
    with open(ROOT/".scan.lock","a") as f:
        try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise StopScan("another scan is running")
        yield

def sync(c,max_calls=22):
    api=Ria(c,max_calls)
    note="completed batch"
    new_ids=0
    try:
        with scan_lock():
            if not meta(c,"wide_search_enabled",False):
                if meta(c,"baseline_start"):
                    # Freeze the old-listings window once. Resume with the next free budget.
                    setmeta(c,"wide_history_before",time.time())
                    setmeta(c,"wide_history_page",0)
                    if meta(c,"delta_end"):
                        setmeta(c,"delta_page",0)
                setmeta(c,"wide_search_enabled",True)
                c.commit()
            if not meta(c,"baseline_start"):
                setmeta(c,"baseline_start",time.time());c.commit()
            start=meta(c,"baseline_start")
            if not meta(c,"baseline_done",False):
                new_ids+=pages(c,api,"baseline",None,start)
                setmeta(c,"baseline_done",True)
                setmeta(c,"delta_last",start);c.commit()
            if not meta(c,"baseline_verified",False):
                new_ids+=audit_baseline(c,api,start)
            last=meta(c,"delta_last",start)
            if meta(c,"delta_end") or time.time()-last>=DELTA_INTERVAL:
                end=meta(c,"delta_end") or time.time()
                setmeta(c,"delta_end",end);c.commit()
                new_ids+=pages(c,api,"delta",last-OVERLAP,end)
                setmeta(c,"delta_last",end);setmeta(c,"delta_end",None);c.commit()
            while api.calls<max_calls:
                row=c.execute("""SELECT id FROM listings WHERE fetched IS NULL
                    ORDER BY CASE source WHEN 'delta' THEN 0 ELSE 1 END,
                    CASE WHEN source='delta' THEN first_seen END DESC,
                    first_seen,id DESC LIMIT 1""").fetchone()
                if row is None:
                    before=meta(c,"wide_history_before")
                    if not before: break
                    page=meta(c,"wide_history_page",0)
                    ids,count=api.search(page,created_before=stamp(before))
                    if not ids and page*PAGE_SIZE<count:
                        raise StopScan("unexpected empty history page; will retry")
                    new_ids+=add_ids(c,ids,"wide_history")
                    setmeta(c,"wide_history_page",page+1)
                    if len(ids)<PAGE_SIZE or (page+1)*PAGE_SIZE>=count:
                        setmeta(c,"wide_history_before",None)
                    c.commit()
                    continue
                save_detail(c,api.info(row["id"]))
    except StopScan as e:
        note=str(e)
    return {"note":note,"requests_this_run":api.calls,"new_ids_this_run":new_ids,**status(c)}

def pending(c,limit=30):
    rows=c.execute("""SELECT data,score,reason,source FROM listings WHERE verdict='pending'
        ORDER BY CASE source WHEN 'delta' THEN 0 ELSE 1 END,
        CASE WHEN source='delta' THEN first_seen END DESC,
        CASE WHEN source='delta' THEN id END DESC,
        score DESC,fetched,id LIMIT ?""",(min(max(limit,1),100),))
    return [dict(json.loads(r["data"]),score=r["score"],reason=r["reason"],source=r["source"]) for r in rows]

def review(c,id,verdict,reason):
    if verdict not in ("keep","reject","hold","notified","check_carplay"): raise ValueError("invalid verdict")
    row=c.execute("SELECT id,vin FROM listings WHERE id=? AND fetched IS NOT NULL",(id,)).fetchone()
    if row is None: raise ValueError("listing not fetched")
    c.execute("UPDATE listings SET verdict=?,reason=?,reviewed=? WHERE id=?",(verdict,reason,time.time(),id));c.commit()
    return {"id":id,"verdict":verdict}

def shortlisted(c):
    return [dict(json.loads(r["data"]),verdict=r["verdict"],reason=r["reason"]) for r in c.execute("SELECT data,verdict,reason FROM listings WHERE verdict IN ('keep','notified') ORDER BY score DESC LIMIT 100")]

def refresh(c,id):
    with scan_lock():
        row=c.execute("SELECT data,price,verdict FROM listings WHERE id=? AND fetched IS NOT NULL",(id,)).fetchone()
        if row is None: raise ValueError("unknown listing")
        z=Ria(c,1).info(id)
        verdict,reason,score,features=assess(z)
        z["equipment_signals"]=features
        newverdict="reject" if verdict=="reject" else row["verdict"]
        c.execute("UPDATE listings SET fetched=?,data=?,price=?,score=?,verdict=?,reason=CASE WHEN ?='reject' THEN ? ELSE reason END WHERE id=?",
                  (time.time(),json.dumps(z,ensure_ascii=False),z["USD"],score,newverdict,newverdict,reason,id));c.commit()
        return {"old_price":row["price"],"new_price":z["USD"],"active":z["active"],"isSold":z["isSold"],"listing":z}

def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest="cmd",required=True)
    s=sub.add_parser("sync");s.add_argument("--max-calls",type=int,default=22)
    sub.add_parser("status");sub.add_parser("shortlist")
    s=sub.add_parser("pending");s.add_argument("--limit",type=int,default=30)
    s=sub.add_parser("review");s.add_argument("id");s.add_argument("verdict",choices=["keep","reject","hold","notified","check_carplay"]);s.add_argument("reason")
    s=sub.add_parser("refresh");s.add_argument("id")
    a=p.parse_args()
    with connect() as c:
        if a.cmd=="sync": r=sync(c,min(max(a.max_calls,1),HOURLY_LIMIT))
        elif a.cmd=="status": r=status(c)
        elif a.cmd=="pending": r=pending(c,a.limit)
        elif a.cmd=="shortlist": r=shortlisted(c)
        elif a.cmd=="review": r=review(c,a.id,a.verdict,a.reason)
        else: r=refresh(c,a.id)
        print(json.dumps(r,ensure_ascii=False,indent=2))
if __name__=="__main__":
    try: main()
    except (StopScan,ValueError,OSError) as e:
        print(json.dumps({"error":str(e)},ensure_ascii=False))
        sys.exit(1)
