"""Execute or dry-run expanded Luna relationships; export without altering source runs."""
import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from pathlib import Path
from openai import OpenAI, OpenAIError
from analysis import causal_reasoning as cr
from analysis import exploratory_relatedness as rel


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path,data):
    temp=path.with_suffix(path.suffix+".tmp")
    temp.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    temp.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def report(candidates, rows, visible=None):
    counts=defaultdict(Counter)
    for c in candidates:
        counts["|".join(c["regions"])]["candidates"]+=1
    for r in rows:
        counter=counts["|".join(r["candidate"]["regions"])]
        counter["processed"]+=1
        counter["non_none"]+=int(r.get("raw_verdict") in {"CAUSAL","COMMON_CAUSE","CORRELATION","REVIEW"})
        counter["quote_valid"]+=int(bool(r.get("judgment")) and r["judgment"]["verdict"]!="NONE")
        if r.get("judgment"):
            counter[r["judgment"]["verdict"]]+=1
            counter[r["judgment"]["strength"]]+=1
    if visible is not None:
        for c in visible:
            counts["|".join(c["regions"])]["visible"]+=1
    total=Counter()
    for c in counts.values():
        total.update(c)
    for key in ("processed","non_none","quote_valid","visible"):
        if key!="visible" or visible is not None:
            total.setdefault(key,0)
    return {"totals":dict(total),"by_region":{k:dict(v) for k,v in sorted(counts.items())}}


def request(client, data, budget):
    req=dict(model=rel.MODEL,store=False,reasoning={"effort":"medium"},instructions=rel.PROMPT,
        input=json.dumps(data,ensure_ascii=False),max_output_tokens=cr.OUTPUT_LIMIT,
        text={"format":{"type":"json_schema","name":"exploratory_relatedness","schema":rel.SCHEMA,"strict":True}})
    reserved=budget.reserve(req)
    if reserved is None:
        return None,"cost_limit"
    actual=None
    record={"raw_verdict":None,"judgment":None,"error":None}
    stop=None
    try:
        response=client.responses.create(**req)
        actual=cr.cost(rel.MODEL,getattr(response,"usage",None))
        if not str(getattr(response,"model","")).startswith(rel.MODEL):
            stop="unexpected_model"
        elif getattr(response,"status","completed")!="completed":
            record["error"]="incomplete_response"
        else:
            raw=json.loads(response.output_text)
            if isinstance(raw,dict):
                record["raw_verdict"]=raw.get("verdict")
            record["judgment"]=rel.validate(raw,data)
            if record["judgment"] is None:
                record["error"]="invalid_schema_or_evidence"
    except (OpenAIError,OSError,ValueError,TypeError,AttributeError) as exc:
        record["error"]=type(exc).__name__
        if getattr(exc,"status_code",None) in {400,401,403,404,422,429}:
            stop=record["error"]
    finally:
        budget.settle(reserved,actual)
    record["cost_usd"]=actual
    return record,stop


def export(source,snapshot,destination,rows):
    from analysis.ocean_overlay import build_ocean_overlay
    events=read(source/"entity_enriched_events.json")
    base=read(snapshot)
    if base["run_id"]!=source.name:
        raise ValueError("Snapshot and run differ")
    real=base["events"]; realids={e["id"] for e in real}
    links=[]
    for r in rows:
        j=r["judgment"]
        if not j or j["verdict"]=="NONE":
            continue
        c=r["candidate"]
        links.append(dict(event_a_id=c["event_a_id"],event_b_id=c["event_b_id"],regions=c["regions"],
            relation="RELATED_EVENT",relationship_type=j["verdict"],direction=j["direction"],
            reason=j["explanation_ko"],evidence=j["evidence"],status=j["verdict"],strength=j["strength"],
            verification_level="luna_only_experimental",event_level_verified=False,
            uncertain=j["verdict"]=="REVIEW",line_style="dashed" if j["verdict"]=="REVIEW" else "solid",
            line_width={"STRONG":3.5,"MEDIUM":2.25,"WEAK":1.25}[j["strength"]],model=rel.MODEL))
    overlay=build_ocean_overlay(real,events,links)
    virtualids={e["id"] for e in overlay["nodes"]}
    ids=virtualids|realids
    visible=[r for r in links if {r["event_a_id"],r["event_b_id"]}<=ids]
    direct=[r for r in visible if {r["event_a_id"],r["event_b_id"]}<=realids]
    overlay["relationships"]=[r for r in visible if r not in direct]
    output={**base,"experiment_id":destination.parent.name,"publish_ready":False,
            "causalRelationships":direct,"virtual_ocean_overlay":overlay}
    save(destination,output)
    return visible


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--snapshot",type=Path)
    p.add_argument("--execute",action="store_true",help="Enable paid Luna API calls")
    p.add_argument("--per-event",type=int,default=8)
    p.add_argument("--per-region",type=int,default=5)
    args=p.parse_args()
    if not 1<=args.per_event<=30 or not 0<=args.per_region<=30:
        p.error("Invalid candidate quotas")
    source=args.source; out=args.out
    if out.resolve()==source.resolve() or source.resolve() in out.resolve().parents:
        p.error("Output must be outside the original run")
    source_files=[source/"entity_enriched_events.json",source/"event_relationship_verification_audit.json"]
    hashes={f.name:digest(f) for f in source_files}
    events,audit=map(read,source_files)
    candidates,metadata=rel.discover(events,[r["before"] for r in audit["comparisons"]],
        per_event=args.per_event,per_region=args.per_region)
    metadata.update(source_run_id=source.name,source_sha256=hashes,model=rel.MODEL)
    out.mkdir(parents=True,exist_ok=False)
    save(out/"candidates.json",{**metadata,"candidates":candidates})
    print(json.dumps(metadata,ensure_ascii=False),flush=True)
    if not args.execute:
        return
    client=OpenAI(api_key=os.environ["OPENAI_API_KEY"],base_url="https://api.openai.com/v1",timeout=90,max_retries=0)
    budget=cr.LunaBudget(rel.MODEL)
    by={e["event_id"]:e for e in events}
    rows=[]; stop=None
    with (out/"judgments.jsonl").open("x",encoding="utf-8") as f:
        for c in candidates:
            data=cr.payload(c,by)
            r,stop=request(client,data,budget)
            if r is not None:
                r.update(candidate=c,fingerprint=rel.fingerprint(data))
                rows.append(r)
                f.write(json.dumps(r,ensure_ascii=False)+"\n"); f.flush(); os.fsync(f.fileno())
            state={"state":"running","processed":len(rows),"candidate_count":len(candidates),
                   "percent":round(100*len(rows)/max(1,len(candidates)),2),
                   "reserved_or_spent_usd":float(budget.spent),"stop":stop,**report(candidates,rows)}
            save(out/"status.json",state)
            print(f"[RELATEDNESS] {len(rows)}/{len(candidates)} {state['percent']}%",flush=True)
            if stop:
                break
    valid=len(rows)==len(candidates) and all(r["judgment"] is not None for r in rows)
    if any(digest(f)!=hashes[f.name] for f in source_files):
        raise RuntimeError("Source files changed during analysis")
    visible=None
    if valid and args.snapshot:
        visible=export(source,args.snapshot,out/"events.json",rows)
    save(out/"status.json",{"state":"completed" if valid else "partial","processed":len(rows),
        "candidate_count":len(candidates),"stop":stop,"reserved_or_spent_usd":float(budget.spent),
        **report(candidates,rows,visible)})
    if not valid:
        raise SystemExit("Partial analysis; existing published JSON was not changed")


if __name__=="__main__":
    main()
