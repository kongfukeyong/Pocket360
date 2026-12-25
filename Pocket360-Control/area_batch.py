"""Operator-started, bounded area-route batches. No motion on import."""
import argparse, hashlib, json, os, runpy, time
from pathlib import Path

def write_json(path,data):
    tmp=path.with_suffix(path.suffix+".tmp")
    with tmp.open("x",encoding="utf-8") as f:
        json.dump(data,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)

def batch_slice(cursor,total,limit=49):
    if type(cursor) is not int or type(total) is not int or not 0<=cursor<total or total-cursor<2:
        raise ValueError("Invalid batch count/cursor")
    end=min(total,cursor+limit)
    if total-end==1:end-=1
    return [cursor,end]

def run_batch(core,journal,cancel,api=None,clock=None,sleep=None,verify_local=True):
    """One explicitly started batch, full independent area proof before each slice.
    A failure after starting cannot be blindly resumed (ambiguous shutter)."""
    state=json.loads(journal.read_text(encoding="utf-8"))
    if state.get("state")!="ready":raise ValueError("Batch is not cleanly resumable.")
    params=state["plan"];total=len(params["waypoints"]);cursor=state["next"]
    part=batch_slice(cursor,total)
    config=dict(params,batch=part)
    expected=core["grid_config"](**config)["offsets"]
    if state["total"]!=total or len(state["photos"])!=cursor:
        raise ValueError("Batch journal does not match exact route.")
    if cancel.exists():raise RuntimeError("Stopped before batch started.")
    raw=api or core["LocalAPI"]()
    Abort=core["Abort"]
    class CancellableAPI:
        def guard(self):
            if cancel.exists():raise Abort("Operator requested stop. No further movement/shutter.")
        def call(self,*a,**kw):
            self.guard();r=raw.call(*a,**kw);self.guard();return r
        def post(self,endpoint,payload=None,**kw):
            # The release must always remain available even after cancellation.
            zero=endpoint=="/api/gimbal/stick" and isinstance(payload,dict) and not payload.get("pan") and not payload.get("tilt")
            if not zero:self.guard()
            r=raw.post(endpoint,payload,**kw)
            if not zero:self.guard()
            return r
    guarded=CancellableAPI()
    state["state"]="running";state["pending"]=part;write_json(journal,state)
    try:
        print("BATCH",part[0]+1,part[1],"/",total,flush=True)
        kw={"verify_local":verify_local}
        if clock is not None:kw["clock"]=clock
        if sleep is not None:kw["sleep"]=sleep
        result=core["run_auto"](guarded,config,**kw)
        photos=result["photos"]
        if len(photos)!=len(expected):raise ValueError("Batch manifest count changed.")
        if [tuple(q) for q in result["grid"]["planned_offsets_deg"]]!=list(expected):
            raise ValueError("Batch did not follow exact verified route.")
        if state.get("folder") and state["folder"]!=result["folder"]:
            raise ValueError("Camera download directory changed across batches.")
        if len({(f["storage"],f["path"]) for f in state["photos"]+photos})!=cursor+len(photos):
            raise ValueError("Duplicate photo identity across batches.")
        state["folder"]=result["folder"];state["photos"]+=photos
        state["next"]=part[1];state["pending"]=None
        state["camera_recovery"]=result.get("camera_recovery")
        state["state"]="complete" if part[1]==total else "ready"
        # Save cumulative verified photos after every batch, including the
        # full route and exact completed prefix. Never substitute partial
        # capture for the complete panorama.
        out=journal.parent/("capture-"+journal.stem+"-"+str(part[1])+".json")
        write_json(out,{"folder":state["folder"],"photos":state["photos"],
            "camera_recovery":state["camera_recovery"],"grid":{
            "requested_regions":params["regions"],"coverage_mode":"area",
            "planned_offsets_deg":params["waypoints"][:part[1]],
            "total_planned":total,"completed":part[1],"complete":part[1]==total,
            "coverage_model":params["model"],"speed_target_deg_s":params["speed"],"verification_options":params.get("checks",{"repeat_precheck":True,"precise_recheck":True})}})
        write_json(journal,state)
        return state
    except BaseException as exc:
        # The old verified prefix remains in the journal; a failed batch
        # may contain additional photos. No auto-repeat.
        state["state"]="interrupted";state["error"]=str(exc)
        write_json(journal,state)
        raise

def main():
    p=argparse.ArgumentParser();p.add_argument("--journal",required=True,type=Path);p.add_argument("--cancel-file",required=True,type=Path);a=p.parse_args()
    core=runpy.run_path(str(Path(__file__).resolve().parent.parent/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"))
    try:
        r=run_batch(core,a.journal,a.cancel_file)
        print(json.dumps({"next":r["next"],"total":r["total"],"state":r["state"]},ensure_ascii=False),flush=True);return 0
    except Exception as exc:
        print("STOPPED:",str(exc),flush=True);return 1
if __name__=="__main__":raise SystemExit(main())

