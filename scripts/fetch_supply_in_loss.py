#!/usr/bin/env python3
"""Generate data/supply_in_loss.json for btc.fabao.in (GitHub Actions, daily).
Source: Explore21 CC BY 4.0 (attribution required on page).
Frozen rule: arm L>55%, trigger = L falls >=7.5pp from rolling peak-so-far for 7 consecutive days.
State machine is recomputed over full history each run (stateless, idempotent)."""
import csv, io, json, math, time, urllib.request, datetime, pathlib
BASE="https://charts.explore21.com/data/"
def fetch(name,attempts=4):
    # retry transient source/network errors: a single failed fetch used to kill the daily run
    for i in range(attempts):
        try:
            req=urllib.request.Request(BASE+name,headers={"User-Agent":"btc.fabao.in supply-in-loss updater"})
            with urllib.request.urlopen(req,timeout=60) as r: return r.read().decode()
        except Exception as e:
            if i==attempts-1: raise
            print(f"fetch {name} attempt {i+1} failed: {e}; retrying",flush=True)
            time.sleep(5*(i+1))
rows=list(csv.DictReader(io.StringIO(fetch("bitcoin-percent-supply-in-profit.csv"))))
rp_rows=list(csv.DictReader(io.StringIO(fetch("bitcoin-realized-price.csv"))))
rp_col=[c for c in rp_rows[0] if "realized" in c][0]
realized_by_date={r["date"]:round(float(r[rp_col]),2) for r in rp_rows}
series=[]
for r in rows:
    L=100-float(r["percent_supply_in_profit"])
    series.append({"date":r["date"],"close":float(r["btc_close_usd"]),"supply_in_loss_pct":round(L,3),
 "realized_price":realized_by_date.get(r["date"])})
# state machine: episode = arm(L>55) -> trigger(dd>=7.5pp x7d) -> ends when L<45 (digested)
# or invalidation (close < pre-trigger cycle min within 90d after trigger) -> re-arm immediately
state="S0_NORMAL"; arm_date=None; peak=None; cycle_min=None; consec=0; events=[]; trigger_date=None
pre_trigger_min=None; days_since_trigger=None
for s in series:
    L,close,d=s["supply_in_loss_pct"],s["close"],s["date"]
    if state=="S0_NORMAL":
        if L>55:
            state,arm_date,peak,cycle_min,consec,trigger_date="S1_ARMED",d,L,close,0,None
            events.append({"date":d,"event":"ARMED","L":L})
    elif state=="S1_ARMED":
        peak=max(peak,L); cycle_min=min(cycle_min,close)
        consec=consec+1 if peak-L>=7.5 else 0
        if consec>=7:
            state,trigger_date,pre_trigger_min,days_since_trigger="S2_TRIGGERED",d,cycle_min,0
            events.append({"date":d,"event":"TRIGGERED","L":L,"peak":peak})
    elif state=="S2_TRIGGERED":
        days_since_trigger+=1; peak=max(peak,L)
        if days_since_trigger<=90 and close<pre_trigger_min:
            events.append({"date":d,"event":"INVALIDATED","L":L})
            state,arm_date,peak,cycle_min,consec,trigger_date="S1_ARMED",d,L,close,0,None
            events.append({"date":d,"event":"ARMED","L":L})
        elif L<45:
            events.append({"date":d,"event":"EPISODE_END_L45","L":L})
            state,arm_date,peak,trigger_date="S0_NORMAL",None,None,None
    s["state"]=state; s["peak_since_arm"]=peak
    s["dd_pp"]=round(peak-L,3) if peak else None
last=series[-1]
# OSP from current cost distribution
cd=list(csv.DictReader(io.StringIO(fetch("bitcoin-cost-basis-distribution.csv"))))
P=last["close"]; bands=[]; total=0.0
for r in cd:
    btc=float(r["btc_below_close"])+float(r["btc_at_or_above_close"]); total+=btc
    if r["from_usd"]: bands.append((float(r["from_usd"]),float(r["to_usd"]),btc))
def above(price):
    s=0.0
    for lo,hi,btc in bands:
        if hi<=price: continue
        s+=btc if lo>=price else btc*(math.log(hi)-math.log(price))/(math.log(hi)-math.log(lo))
    return s
osp={f"osp_{x}":round((above(P)-above(P*(1+x/100)))/total*100,2) for x in (5,10,20,50)}
unlock={}
for target in (55,50,45,40):
    lo,hi=P,P*5
    for _ in range(50):
        mid=(lo+hi)/2
        if above(mid)/total*100>target: lo=mid
        else: hi=mid
    unlock[f"L{target}"]=round(hi)
out={"metadata":{"schema_version":1,"generated_at_utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),
 "source":"Explore21 (CC BY 4.0) https://charts.explore21.com/bitcoin-percent-supply-in-profit",
 "rule":"arm L>55%; trigger dd>=7.5pp from rolling peak, 7 consecutive days; frozen 2026-12-16, n=3 historical cycles, not validated",
 "latest_date":last["date"]},
 "current":{**last,"arm_date":arm_date,"trigger_date":trigger_date,
   "distance_to_trigger_pp":round(max(0,7.5-(peak-last["supply_in_loss_pct"])),2) if peak else None,
   **osp,"passive_unlock_prices":unlock},
 "events":events[-20:],
 "series":series[-3000:],
 "realized_price_series":[[d,v] for d,v in sorted(realized_by_date.items())]}  # ~4y for chart; trim as needed
path=pathlib.Path("data/supply_in_loss.json"); path.parent.mkdir(exist_ok=True)
path.write_text(json.dumps(out,ensure_ascii=False))
print(json.dumps(out["current"],indent=2,ensure_ascii=False)); print(events[-6:])
