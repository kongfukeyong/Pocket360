"""Pocket360 two-sector planner. Offline only; this module has no device transport."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STAGES = ("front", "rear", "bridge", "cap")
RAD = math.radians
HFOV, VFOV = 82.0, 52.0   # nominal, not calibrated
PROFILE = json.loads((ROOT / "profile.json").read_text(encoding="utf-8-sig"))
PROFILE_HASH = "b182c4e9b54053b6db498eb1eadb1dd14d236f5c8d439ce55f837ce3379ab8dc"
EXPOSURE = {"iso": 200, "shutter_s": "1/160", "wb_k": 5000, "example_only": True}

def wrap(angle):
    return (angle + 180) % 360 - 180

def unwrap(raw, last):
    return last + wrap(raw - last)

def native_axis_sign(pan):
    return -1 if abs(wrap(pan)) > 165 else 1

def fnum(v):
    x = float(v)
    if not math.isfinite(x):
        raise ValueError("non-finite angle")
    return x

def region(text):
    a, b, lo, hi = map(fnum, text.split(","))
    if not -90 <= lo <= hi <= 90 or abs(a-b)>360:
        raise ValueError("region requires yaw span <=360 and -90<=low<=high<=90")
    width = 360 if abs(a-b)==360 else (b-a)%360
    return (a % 360, width, lo, hi)

def coords(a, b, step):
    # Include edges and centre even for a tiny brush rectangle.
    n=max(1, math.ceil((b-a)/step))
    return sorted({a,b,(a+b)/2,*(a+(b-a)*i/n for i in range(n+1))})

def rays(regions, step=5):
    points=set()
    for a, width, lo, hi in regions:
        for p in coords(lo, hi, step):
            for y in coords(a, a+width, step):
                points.add((round(y%360,5) if abs(p)!=90 else 0, round(p,5)))
    return sorted(points)

def footprint(y, p, ty, tp):
    # Project a world ray into the pinhole frame, with roll=0.
    d, t, c=map(RAD,(wrap(y-ty),p,tp))
    z=math.cos(t)*math.cos(d)*math.cos(c)+math.sin(t)*math.sin(c)
    if z<=0:
        return False
    x=math.cos(t)*math.sin(d)
    v=math.sin(t)*math.cos(c)-math.cos(t)*math.cos(d)*math.sin(c)
    return abs(x)/z <= math.tan(RAD(HFOV/2))+1e-9 and abs(v)/z <= math.tan(RAD(VFOV/2))+1e-9

def point(stage,y,p,kind="interpolated candidate"):
    return {"id":f"{stage}:{y:g}:{p:g}", "stage":stage,"world_yaw":y,"optical_pitch":p,
            "evidence":kind,"combined_pose_verified":False,"live_enabled":False}

def candidates(phases, bridge=False, top=True, high=False):
    out=[]
    src=PROFILE["routes"]
    for stage in ("front","rear","bridge"):
        if stage not in phases or (stage=="bridge" and not bridge):
            continue
        rows={}
        for y,p in src[stage]:
            rows.setdefault(p,set()).add(y)
        for i,(p,ys) in enumerate(sorted(rows.items())):
            for y in sorted(ys,reverse=bool(i%2)):
                out.append(point(stage,y,p))
    if "cap" in phases and top:
        if high:
            for y in (0,90,180,270):
                if y==270 and not bridge: continue
                out.append(point("cap",y,68,"optional upper bridging candidate; re-anchor required"))
        out.append(point("cap",0,90,"optical zenith target, not a raw joint command"))
    return out

def count_by(shots):
    return {k:sum(s["stage"]==k for s in shots) for k in STAGES}

def plan(phases=STAGES, regions=(), bridge=False, top=True, high=False):
    # Use a shared optical footprint grid for a selection UNION, not one route per stroke.
    # A high-overlap band may retain neighbors helping the stitch. Not advertised as minimal.
    allshots=candidates(phases,bridge,top,high)
    desired=rays(regions or [(0,360,-55.2,90 if top and "cap" in phases else 48)])
    # On an explicit selection, keep the best-centred candidate per requested ray.
    # The winners are taken from the overlap-spaced reference grid, not from strokes.
    # Full-plan mode retains deliberate seam and pole neighbors even when redundant.
    detected=set()
    winners={}
    hits=set()
    for k,s in enumerate(allshots):
        cy=RAD(s["optical_pitch"])
        for i,(y,p) in enumerate(desired):
            if not footprint(y,p,s["world_yaw"],s["optical_pitch"]):
                continue
            hits.add(k);detected.add(i)
            if regions:
                cp=RAD(p)
                dot=(math.cos(cp)*math.cos(cy)*math.cos(RAD(wrap(y-s["world_yaw"])))
                     +math.sin(cp)*math.sin(cy))
                if i not in winners or dot>winners[i][0]+1e-12:
                    winners[i]=(dot,k)
    keep=({k for _,k in winners.values()} if regions else hits)
    included=[s for k,s in enumerate(allshots) if k in keep]
    m={"schema":"pocket360.two-sector.plan.v1","mode":"dry-run","profile_sha256":PROFILE_HASH,
       "measured_axes":PROFILE["axes"], "frame":"nominal optical world yaw relative to front native recenter, not raw telemetry",
       "shots":included,"count":len(included),"per_stage":count_by(included),"exposure_plan":dict(EXPOSURE),
       "planner_options":{"bridge_enabled":bridge},
       "covered_sample_points":len(detected),"requested_sample_points":len(desired),
       "uncovered_sample_examples":[p for i,p in enumerate(desired) if i not in detected][:12],
       "coverage_claim":"5-degree nominal pinhole samples; includes region centre/edges; NOT surface-area percentage or proof of coverage",
       "horizontal_seams":{"edges_deg":[6.2,86.8],"nominal_equator_gap_deg":4.8,
           "actual_inset_grid": {"middle_band_bridge":[253,287],"outer_band_bridge":[274]},
           "overlap_goal":0.45,"notes":"gap at axis endpoints, not insets. FOV and native orientation unverified."},
       "conditions":{"front":"native recenter and stable reference; separately verify shutter/download",
           "rear":"native 180 from front center; verify reference and mirrored yaw by fresh feedback; 168.7 is the UI stall, not a hard stop",
           "bridge":"manual base reorientation with same optical centre, new measured yaw offset required; NOT reachable by blindly commanding the same base",
           "cap":"top near optical zenith needs independent skyward check. No commanded +104, no nadir requirement",
           "live_enabled":False}}
    return m

def jbytes(v):
    return json.dumps(v,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def dump(path,value):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+".part")
    with tmp.open("w",encoding="utf-8") as f:
        json.dump(value,f,indent=2,ensure_ascii=False,allow_nan=False)
        f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)

def digest(x):
    return hashlib.sha256(jbytes(x)).hexdigest()

class Interrupted(Exception):
    pass

def simulate(plan, out, fail=None, resume=False):
    # The only transport is an in-process state machine. No socket, OS control, images or motor commands.
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    path=out/"simulation-journal.json"
    planhash=digest(plan)
    if path.exists():
        if not resume:
            raise ValueError("Existing run; use a new directory or --resume")
        j=json.loads(path.read_text(encoding="utf-8"))
        if j["plan_sha256"]!=planhash or j["mode"]!="simulation":
            raise ValueError("Resume plan mismatch")
        if j.get("pending_shutter"):
            raise ValueError("Unresolved shutter; reconcile the capture before any retry (mock does not retry).")
        if [s["id"] for s in j["simulated"]] != [s["id"] for s in plan["shots"][:len(j["simulated"])]]:
            raise ValueError("Invalid journal prefix")
        if j["state"]=="complete": return j
    else:
        if resume: raise ValueError("Cannot resume a missing journal")
        j={"schema":"pocket360.two-sector.sim.v1","mode":"simulation","plan_sha256":planhash,
           "state":"ready","pending_shutter":None,"simulated":[],"real_files":[],"events":[]}
        dump(out/"plan.json",plan)
    def event(what):j["events"].append(what)
    def probe(test, idx):
        if fail==f"{test}:{idx}":
            raise Interrupted(test)
    oldstage=None; last_yaw=None
    event("mock: native recenter -> stable front 0 before any movement")
    try:
        for i,s in enumerate(plan["shots"][len(j["simulated"]):],start=len(j["simulated"])+1):
            stage=s["stage"]; y=s["world_yaw"]; p=s["optical_pitch"]
            if stage!=oldstage:
                if stage=="rear": event("mock: front recenter -> native 180 -> verify reported rear ~179.9")
                elif stage=="cap": event("mock: independently register base and verify optical up; do not command pitch=104")
                elif stage=="bridge": event("mock: pause until operator registers manual base heading; no motor traversal")
                event("mock: confirm same manual ISO, shutter, white balance")
                oldstage=stage;last_yaw=None
            probe("disconnect",i);probe("pose",i);probe("exposure",i);probe("cancel",i)
            folded=wrap(y)
            axis_y=y if last_yaw is None else unwrap(folded,last_yaw)
            # Do not infer which physical route the motor took from two endpoint samples.
            if stage=="rear" and last_yaw is None: event("mock: stage entry requires yaw direction confirmation")
            if last_yaw is not None and native_axis_sign(last_yaw)!=native_axis_sign(axis_y):
                event("mock: stop and recheck yaw sign across +/-165; pitch sign unchanged")
            if stage=="cap" and p==68:
                event("mock: register separate upper bridge reference before capture")
            last_yaw=axis_y
            event(f"mock: {s['id']} candidate, coarse -> trim -> stop -> stable -> shutter")
            j["state"]="running"; j["pending_shutter"]=s["id"]; dump(path,j)
            probe("ambiguous",i)
            # Simulated metadata; NEVER populate V8/Hugin folder/photos with nonexistent JPEGs.
            j["simulated"].append({"id":s["id"],"world_yaw":y,"optical_pitch":p,
                                    "settings":dict(plan["exposure_plan"]),"download":"mock only; no JPEG"})
            j["pending_shutter"]=None;dump(path,j)
        j["state"]="complete" if j["simulated"] else "empty-selection";event("mock: release stick; no active device session")
    except Interrupted as exc:
        j["state"]="interrupted";event(f"mock: release stick; stopped on {exc}")
    dump(path,j)
    return j

def cli(phases=STAGES):
    p=argparse.ArgumentParser(description="Pocket360: offline scan-plan + capture rehearsal, no physical camera control")
    if phases==STAGES:
        p.add_argument("--plan",type=Path,help="import a validated UI-exported dry-run JSON plan")
    p.add_argument("--region",action="append",default=[],help="repeat yaw-start,yaw-end,pitch-low,pitch-high degrees; e.g. --region=-35,100,-30,48")
    p.add_argument("--bridge",action="store_true",help="include operator base reposition candidates")
    p.add_argument("--no-top",action="store_true",help="omit optional zenith")
    p.add_argument("--upper-bridges",action="store_true",help="near-zenith stitching neighbors (rear/near-left anchors need registration)")
    p.add_argument("--out",type=Path,help="new output directory: plan only unless --simulate")
    p.add_argument("--simulate",action="store_true",help="simulate same-session capture; writes only offline metadata")
    p.add_argument("--resume",action="store_true");p.add_argument("--fail",metavar="KIND:FRAME",help="disconnect/pose/exposure/cancel/ambiguous at one-based index")
    args=p.parse_args()
    try:
        if getattr(args,"plan",None):
            if args.region or args.no_top or args.upper_bridges:
                raise ValueError("--plan cannot be mixed with region or top geometry options")
            from plan_import import read_plan
            result=read_plan(args.plan,bridge=args.bridge)
        else:
            selected=[region(r) for r in args.region]
            result=plan(phases,selected,args.bridge,not args.no_top,args.upper_bridges)
        if args.fail:
            kind,index=args.fail.split(":")
            if kind not in ("disconnect","pose","exposure","cancel","ambiguous") or not 1<=int(index)<=result["count"]:
                raise ValueError("Unsupported fault or frame index")
        if args.resume or args.fail:
            if not args.simulate: raise ValueError("--resume and --fail need --simulate")
        state="plan-only"
        if args.simulate:
            if args.out is None:raise ValueError("--simulate requires --out")
            state=simulate(result,args.out,args.fail,args.resume)["state"]
        elif args.out:
            dest=args.out/"plan.json"
            if dest.exists():raise ValueError("plan.json already exists; choose a fresh directory")
            dump(dest,result)
        print(json.dumps({"mode":"offline", "state":state,"count":result["count"],"per_stage":result["per_stage"],
                "samples_hit_total":[result["covered_sample_points"],result["requested_sample_points"]],"physical_photos":0}))
        return 0 if state!="interrupted" else 2
    except (ValueError,OSError,KeyError) as e:
        p.exit(2,f"Stopped: {e}\n")
