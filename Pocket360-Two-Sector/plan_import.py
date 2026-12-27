"""Read and normalize a UI-exported offline plan. No transport or command interpreter."""
import json
import math
from pathlib import Path
import re

from common import PROFILE, PROFILE_HASH, STAGES, EXPOSURE, wrap, count_by

MAX_BYTES = 2 * 1024 * 1024
MAX_FRAMES = 2048
BOUNDS = {"front":(-48.1,162.5), "rear":(168.7,225.1),"bridge":(225.1,311.9)}
ID_PATTERN = re.compile(r"(front|rear|bridge|cap):([+-]?\d+(?:\.\d+)?):([+-]?\d+(?:\.\d+)?)\Z")

def require(ok, why):
    if not ok:
        raise ValueError(why)

def bounded_number(value, low, high, why):
    require(type(value) in (int,float), why)
    require(low <= value <= high and math.isfinite(value), why)
    # Canonical milli-degree angles, so equivalent 0/-0 and wrap boundaries deduplicate.
    require(abs(value-round(value,3))<=1e-7, "Angles must have at most 3 decimal digits")
    return round(value,3)+0.0

def unique_keys(pairs):
    result={}
    for k,v in pairs:
        require(k not in result,"Duplicate JSON key")
        result[k]=v
    return result

def bad_constant(_):
    raise ValueError("Invalid non-finite JSON number")

def _intent(raw,cli_bridge):
    opts=raw.get("planner_options",raw.get("options",{}))
    require(isinstance(opts,dict),"Invalid planner_options")
    bridge=opts.get("bridge_enabled",False)
    require(type(bridge) is bool,"bridge_enabled must be boolean")
    return bridge or cli_bridge

def validate_capture_settings(value):
    require(isinstance(value,dict),"Invalid capture settings")
    mode, wb = value.get("mode"), value.get("wb")
    require(mode in ("lock","auto","manual") and wb in ("lock","auto","manual"),"Invalid exposure/WB mode")
    keys={"mode","wb"} | ({"iso","shutter"} if mode=="manual" else set()) | ({"kelvin"} if wb=="manual" else set())
    require(set(value)==keys,"Incomplete or extra capture settings")
    if mode=="manual":
        iso, shutter=value["iso"],value["shutter"]
        require(type(iso) is int and 1<=iso<=1048576 and isinstance(shutter,str) and
                1<=len(shutter)<=40 and re.fullmatch(r"[0-9./ sS]+",shutter),"Invalid manual exposure")
    if wb=="manual":
        require(type(value["kelvin"]) is int and 1000<=value["kelvin"]<=20000,"Invalid white balance")
    return dict(value)


def validate_plan(raw, *, bridge=False):
    require(isinstance(raw,dict),"Plan must be a JSON object")
    require(raw.get("schema")=="pocket360.two-sector.plan.v1" and raw.get("mode")=="dry-run",
            "Not a Pocket360 two-sector dry-run plan")
    require(raw.get("profile_sha256")==PROFILE_HASH,"Wrong observation profile hash")
    conditions=raw.get("conditions")
    require(isinstance(conditions,dict) and conditions.get("live_enabled") is False,
            "Plan lacks explicit no-live flag")
    for key in ("live_enabled","execution_authorized","automatic_execution_authorized_by_record"):
        require(key not in raw or raw[key] is False, "Live or verified device execution flags are not accepted")
    axes=raw.get("measured_axes",{})
    require(isinstance(axes,dict) and not axes.get("all_combinations_verified",False),
            "An observation-only file cannot certify combined positions")
    src_settings=raw.get("exposure_plan")
    require(isinstance(src_settings,dict) and src_settings.get("example_only") is True
            and type(src_settings.get("iso")) is int and type(src_settings.get("wb_k")) is int
            and src_settings["iso"]==EXPOSURE["iso"] and src_settings["wb_k"]==EXPOSURE["wb_k"]
            and src_settings.get("shutter_s")==EXPOSURE["shutter_s"],
            "Exposure must be the shared offline example; no physical settings imported")
    src_shots=raw.get("shots")
    require(isinstance(src_shots,list) and len(src_shots)<=MAX_FRAMES,
            "shots must be a list, at most 2048 frames")
    require(type(raw.get("count")) is int and raw["count"]==len(src_shots),"Incorrect plan count")
    allow_bridge=_intent(raw,bridge)
    fixed_bridge=raw.get('planner_options',{}).get('bridge_left_90',False)
    require(type(fixed_bridge) is bool and (not fixed_bridge or allow_bridge),'Invalid fixed left-turn bridge intent')
    stage_order=('front','rear','cap','bridge') if fixed_bridge else STAGES
    shots=[]; seen_ids=set(); seen_pos=set(); prev_stage=0
    for i,s in enumerate(src_shots,1):
        require(isinstance(s,dict),f"Frame {i}: must be an object")
        stage=s.get("stage")
        require(stage in STAGES,f"Frame {i}: invalid stage")
        require(stage_order.index(stage)>=prev_stage,"Invalid stage order for selected bridge mode")
        prev_stage=stage_order.index(stage)
        require(s.get("combined_pose_verified") is False and s.get("live_enabled") is False,
                f"Frame {i}: observed axis endpoints do not certify this live position")
        label=s.get("id")
        match=ID_PATTERN.fullmatch(label) if isinstance(label,str) and len(label)<=64 else None
        require(match and match[1]==stage and label not in seen_ids,f"Frame {i}: bad/duplicate id")
        if stage=="cap":
            y=bounded_number(s.get("world_yaw"),0,270,f"Frame {i}: cap yaw")
            p=bounded_number(s.get("optical_pitch"),68,90,f"Frame {i}: cap pitch")
            require((p==90 and y==0) or (p==68 and y in (0,90,180,270)),
                    f"Frame {i}: cap must be dedicated zenith or a legacy upper neighbor")
            require(y!=270 or allow_bridge,"Manual base bridge not enabled")
        else:
            lo,hi=BOUNDS[stage]
            y=bounded_number(s.get("world_yaw"),lo,hi,f"Frame {i}: yaw outside {stage} plan sector")
            if stage=="bridge" and fixed_bridge:
                require(abs(y-270.)<=43.,f"Frame {i}: outside fixed left-turn bridge")
            p=bounded_number(s.get("optical_pitch"),-55.2,68,f"Frame {i}: ordinary optical pitch range")
            require(stage!="bridge" or allow_bridge,
                    "Manual base bridge not enabled (export bridge_enabled=true or pass --bridge)")
        require(float(match[2])==y and float(match[3])==p,f"Frame {i}: id and angles differ")
        key=(round(wrap(y)*1000),round(p*1000))
        require(key not in seen_pos,"Duplicate physical direction (including the 360-degree seam)")
        seen_ids.add(label);seen_pos.add(key)
        shots.append({"id":label,"stage":stage,"world_yaw":y,"optical_pitch":p,
                      "evidence":"imported nominal optical candidate only",
                      "combined_pose_verified":False,"live_enabled":False})
    counts=count_by(shots)
    reported=raw.get("per_stage")
    require(isinstance(reported,dict) and set(reported)==set(counts)
            and all(type(reported[k]) is int and reported[k]==n for k,n in counts.items()),
            "Incorrect per_stage counts")
    covered=raw.get("covered_sample_points"); total=raw.get("requested_sample_points")
    if covered is not None or total is not None:
        require(type(total) is int and type(covered) is int and 0<=covered<=total<=100_000_000,
                "Incorrect nominal sample counts")
    # Construct a fresh value. Ignore all unknown fields including raw commands, addresses, paths,
    # arbitrary input descriptions, and control parameters. Do not copy user-supplied conditions.
    normalized = {"schema":"pocket360.two-sector.plan.v1","mode":"dry-run","profile_sha256":PROFILE_HASH,
            "measured_axes":PROFILE["axes"],"frame":"nominal world optical pose, not joint command",
            "shots":shots,"count":len(shots),"per_stage":counts,
            "exposure_plan":dict(EXPOSURE),"planner_options":{"bridge_enabled":allow_bridge},
            "covered_sample_points":covered,"requested_sample_points":total,
            "coverage_claim":"Imported planner report only; not independently recalculated or verified",
            "source":"validated offline export (metadata only)",
            "conditions":{"live_enabled":False,
                          "front":"native front reference needed",
                          "rear":"independent rear direction and reference needed",
                          "bridge":"manual base reposition and re-registration needed",
                          "cap":"optical skyward direction must be independently verified"}}

    if fixed_bridge:normalized["planner_options"]["bridge_left_90"]=True
    if "capture_settings" in raw:
        choice=validate_capture_settings(raw["capture_settings"])
        if choice!={"mode":"lock","wb":"lock"}:
            normalized["capture_settings"]=choice
    return normalized


def read_plan(path, *, bridge=False):
    with Path(path).open("rb") as file:
        body=file.read(MAX_BYTES+1)
    require(len(body)<=MAX_BYTES,"Plan JSON too large (2 MiB limit)")
    try:
        raw=json.loads(body.decode("utf-8-sig"),object_pairs_hook=unique_keys,parse_constant=bad_constant)
    except RecursionError as error:
        raise ValueError("Plan JSON nesting too deep") from error
    return validate_plan(raw,bridge=bridge)
