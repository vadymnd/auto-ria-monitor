#!/usr/bin/env python3
"""Local review worker; shares monitor DB, never passes API credentials to Codex."""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse
import monitor

ROOT=Path(__file__).resolve().parent
CODEX=Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
REPORTS=ROOT/"recommendations"
FIELDS=("id","VIN","markName","modelName","year","USD","raceInt","locationCityName",
        "fuelName","gearboxName","modificationName","equipmentName","subCategoryName",
        "driveName","technicalCondition","active","isSold","description","url","carplay_evidence",
        "equipment_signals")

def safe_listing(row):
    data={k:row.get(k) for k in FIELDS}
    data["description"]=re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b","[контакт приховано]",
                               str(data.get("description") or ""))[:2500]
    return data

def validate(raw, ids):
    reviews=raw.get("reviews")
    if not isinstance(reviews,list) or len(reviews)!=len(ids) or {r.get("id") for r in reviews}!=ids:
        raise ValueError("model output does not cover exactly the input IDs")
    if len({r["id"] for r in reviews})!=len(reviews):
        raise ValueError("duplicate reviews")
    for r in reviews:
        if r.get("verdict") not in ("reject","hold","keep","check_carplay") or not isinstance(r.get("reason"),str) or not r["reason"].strip():
            raise ValueError("invalid review")
        if r["verdict"] in ("keep","check_carplay"):
            required=("powertrain","equipment","carplay","history","risks")
            if not all(isinstance(r.get(k),str) and r[k].strip() for k in required):
                raise ValueError("incomplete candidate")
            urls=r.get("sources")
            if not isinstance(urls,list) or not urls or not all(isinstance(u,str) and urlparse(u).scheme in ("https","http") and urlparse(u).hostname for u in urls):
                raise ValueError("candidate requires public source URLs")
    return reviews

def run_model(rows, notified):
    payload={"listings":[safe_listing(r) for r in rows],"previously_notified":notified}
    prompt=(ROOT/"review_prompt.txt").read_text()+"\n\nINPUT JSON:\n"+json.dumps(payload,ensure_ascii=False)
    with tempfile.TemporaryDirectory(prefix="ria-review-") as d:
        out=Path(d)/"result.json"
        cmd=[str(CODEX),"exec","--ephemeral","--skip-git-repo-check","--sandbox","read-only",
             "--ignore-user-config","-c",'approval_policy="never"',"-c",'model_reasoning_effort="medium"',
             "-c",'web_search="live"',"-m","gpt-6.2-sol","-C",d,
             "--output-schema",str(ROOT/"review_schema.json"),"-o",str(out),"-"]
        p=subprocess.run(cmd,input=prompt,text=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=1500)
        if p.returncode or not out.is_file():
            raise RuntimeError(f"Codex did not return a review (exit {p.returncode}); retry later")
        return validate(json.loads(out.read_text()),{r["id"] for r in rows})

def notify_mac(message):
    script='on run argv\n display notification (item 1 of argv) with title "AUTO.RIA — нові авто"\nend run'
    return subprocess.run(["/usr/bin/osascript","-e",script,message],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0

def main():
    os.umask(0o077)
    with open(ROOT/".review.lock","a") as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return
        # Do not create a new database if the existing scanner is unavailable.
        if not monitor.DB.is_file(): raise RuntimeError("existing scanner database missing")
        with monitor.connect() as c:
            rows=monitor.pending(c,30)
            if not rows: print("No pending listings",flush=True); return
            notified=[dict(r) for r in c.execute("SELECT id,vin FROM listings WHERE verdict='notified'")]
        print(f"Reviewing {len(rows)} listings",flush=True)
        reviews=run_model(rows,notified)
        lookup={r["id"]:r for r in rows}
        priority={r["id"]:i for i,r in enumerate(rows)}
        candidates=[]
        with monitor.connect() as c:
            for r in sorted(reviews,key=lambda r:priority[r["id"]]):
                id=r["id"]
                row=c.execute("SELECT verdict,vin,fetched,price FROM listings WHERE id=?",(id,)).fetchone()
                if not row or row["verdict"]!="pending": continue
                vin=row["vin"]
                if vin and c.execute("SELECT 1 FROM listings WHERE vin=? AND verdict='notified' AND id<>?",(vin,id)).fetchone():
                    monitor.review(c,id,"reject","Дублікат уже надісланого VIN"); continue
                if r["verdict"] not in ("keep","check_carplay"):
                    monitor.review(c,id,r["verdict"],r["reason"][:1800]); continue
                # A fresh API snapshot suffices when fetched within 45 min; otherwise only finalists are refreshed.
                z=lookup[id]
                if time.time()-row["fetched"]>2700:
                    try: z=monitor.refresh(c,id)["listing"]
                    except (monitor.StopScan,ValueError,OSError): continue  # pending for later, never bypass limits
                if z.get("active") is not True or z.get("isSold") or z.get("fromArchive") or not 9000<=z.get("USD",0)<=13000:
                    monitor.review(c,id,"reject","Неактивне або поза ціновим діапазоном після перевірки"); continue
                if r["verdict"]=="check_carplay" and vin and c.execute(
                    "SELECT 1 FROM listings WHERE vin=? AND verdict='check_carplay' AND id<>?",(vin,id)).fetchone():
                    monitor.review(c,id,"hold","Цей VIN уже передано для перевірки CarPlay")
                    continue
                if any(x[0].get("VIN")==vin for x in candidates) and vin:
                    monitor.review(c,id,"reject","Дублікат VIN у цій добірці"); continue
                candidates.append((z,r))
            if candidates:
                REPORTS.mkdir(exist_ok=True)
                stamp=dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                report=REPORTS/f"{stamp}.md"
                sections=["# Нові кандидати AUTO.RIA\n","Попередній відбір для огляду; стан і CarPlay фізично не підтверджені."]
                for z,r in candidates:
                    label="Перевірити CarPlay — " if r["verdict"]=="check_carplay" else ""
                    sections.append(f"## {label}{z['markName']} {z['modelName']} {z['year']} — ${z['USD']}\n"
                        f"{z['locationCityName']} · {z['raceInt']} тис. км · VIN {z['VIN']}\n\n"
                        f"- Двигун/коробка: {r['powertrain']}\n- Оснащення: {r['equipment']}\n"
                        f"- CarPlay: {r['carplay']}\n- Історія: {r['history']}\n- Ризики: {r['risks']}\n"
                        f"- {r['reason']}\n- Оголошення: {z['url']}\n- Джерела: {', '.join(r['sources'])}")
                report.write_text("\n\n".join(sections)+"\n")
                (ROOT/"latest-recommendations.md").write_text(report.read_text())
                summary="; ".join(f"{z['markName']} {z['modelName']} ${z['USD']}" for z,_ in candidates)
                if any(r["verdict"]=="check_carplay" for _,r in candidates):
                    summary="Є авто для перевірки CarPlay. "+summary
                sent=notify_mac(summary[:220]+f" • Звіт: latest-recommendations.md")
                for z,r in candidates:
                    verdict=r["verdict"] if r["verdict"]=="check_carplay" or not sent else "notified"
                    monitor.review(c,z["id"],verdict,(r["reason"]+"; звіт: "+report.name)[:1800])
                print(f"Candidates: {len(candidates)}; Mac notification accepted: {sent}; report {report.name}",flush=True)
            else: print("No new candidates",flush=True)

if __name__=="__main__":
    try: main()
    except Exception as exc:
        # Avoid unexpected sensitive output; details only for controlled errors.
        print("Review failed:",str(exc) if isinstance(exc,(RuntimeError,ValueError)) else type(exc).__name__,file=sys.stderr,flush=True)
        sys.exit(1)
