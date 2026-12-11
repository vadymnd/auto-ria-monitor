#!/usr/bin/env python3
"""Read-mostly local MCP stdio facade for the AUTO.RIA monitor."""
import json
import sys
import monitor

TOOLS=[
    ("market_status","Show current inventory, unfinished queue and API quota usage.",{},[]),
    ("market_sync","Resume baseline or incrementally scan newer listings. Uses at most the requested API calls.",{"max_calls":{"type":"integer","minimum":1,"maximum":26,"default":22}},[]),
    ("market_pending","Read the best not-yet-reviewed listings and seller-declared equipment from local cache.",{"limit":{"type":"integer","minimum":1,"maximum":100,"default":30}},[]),
    ("market_shortlist","Read selected and notified listings from cache.",{},[]),
    ("market_review","Record an assessment; never contacts a seller.",{"id":{"type":"string"},"verdict":{"type":"string","enum":["keep","reject","hold","notified","check_carplay"]},"reason":{"type":"string"}},["id","verdict","reason"]),
    ("market_refresh","Recheck availability and price of a single cached listing (one API request).",{"id":{"type":"string"}},["id"]),
]
SCHEMAS=[{"name":name,"description":desc,"inputSchema":{"type":"object","properties":props,"required":required,"additionalProperties":False}} for name,desc,props,required in TOOLS]
VERSIONS={"2024-11-05","2025-03-26","2025-06-18","2025-11-25"}
INFO={"name":"auto-ria-market","version":"1.0.0"}

def dispatch(method,p):
    if method=="initialize":
        v=p.get("protocolVersion")
        return {"protocolVersion":v if v in VERSIONS else "2025-11-25","capabilities":{"tools":{}},"serverInfo":INFO}
    if method=="server/discover":
        return {"serverInfo":INFO,"capabilities":{"tools":{}}}
    if method=="ping": return {}
    if method=="tools/list": return {"tools":SCHEMAS}
    if method=="tools/call":
        n=p.get("name");a=p.get("arguments") or {}
        try:
            with monitor.connect() as c:
                if n=="market_status": o=monitor.status(c)
                elif n=="market_sync": o=monitor.sync(c,min(26,max(1,int(a.get("max_calls",22)))))
                elif n=="market_pending": o=monitor.pending(c,int(a.get("limit",30)))
                elif n=="market_shortlist": o=monitor.shortlisted(c)
                elif n=="market_review": o=monitor.review(c,a["id"],a["verdict"],a["reason"])
                elif n=="market_refresh": o=monitor.refresh(c,a["id"])
                else: raise ValueError("unknown tool")
            return {"content":[{"type":"text","text":json.dumps(o,ensure_ascii=False)}]}
        except Exception as e:
            return {"isError":True,"content":[{"type":"text","text":str(e)}]}
    raise KeyError(method)

for line in sys.stdin:
    req={}
    try:
        req=json.loads(line)
        if "id" not in req: continue
        out={"jsonrpc":"2.0","id":req["id"],"result":dispatch(req["method"],req.get("params") or {})}
    except KeyError:
        out={"jsonrpc":"2.0","id":req.get("id"),"error":{"code":-32601,"message":"Method not found"}}
    except Exception:
        out={"jsonrpc":"2.0","id":req.get("id"),"error":{"code":-32603,"message":"Internal error"}}
    print(json.dumps(out,ensure_ascii=False),flush=True)
