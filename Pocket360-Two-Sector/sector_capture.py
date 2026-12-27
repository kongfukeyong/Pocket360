"""Actual Pocket360 sector capture candidate; explicitly invoked, persistent stage journal.

Only regular Osmo Client endpoints. No discovery, firmware changes, or hidden control.
No device access on import, admission, or default CLI.
"""
import argparse
import contextlib
import hashlib
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import sys
import time
from urllib.error import HTTPError

HERE=Path(__file__).resolve().parent
TOOLS=HERE.parent
if not (HERE/"plan_import.py").is_file():sys.path.insert(0,str(TOOLS/"Pocket360-Two-Sector-QA"))
from common import dump, digest, wrap, unwrap
from plan_import import read_plan

class Stop(RuntimeError): pass
class Cancel(Stop): pass
class Anchor(Stop): pass
class PreviewRecovery(Stop): pass

def require(ok, why):
    if not ok: raise Stop(why)

def admit(plan):
    require(plan["mode"]=="dry-run" and plan["conditions"]["live_enabled"] is False,
            "Expected validated observation-only plan")
    require(1<=plan["count"]<=2048,"No usable planned frames")
    return {"total":plan["count"],"counts":plan["per_stage"],
            "needs_manual_bridge":bool(plan["per_stage"]["bridge"]),
            "needs_manual_cap":bool(plan["per_stage"]["cap"] and plan["per_stage"]["bridge"]),
            "near_zenith_candidate":bool(plan["per_stage"]["cap"] and not plan["per_stage"]["bridge"]),
            "notes":"Feedback-driven candidate; device mapping still requires first real test. No blanket angle calibration."}

def nd(v):
    return type(v) in (int,float) and math.isfinite(v)

def near(x,y,delta=2.0):return abs(x-y)<=delta

# Native references are measured origins, not theoretical Euler zero. The
# gate rejects a substantially failed command; the actual stable raw pair
# is then used for every trajectory/readback offset.
REFERENCE_WINDOW=3.0

def shutter_seconds(label):
    if not isinstance(label,str):return None
    try:
        val=float(Fraction(label.strip().lower().removesuffix("s").strip()))
        return val if math.isfinite(val) and val>0 else None
    except (ValueError,ZeroDivisionError,OverflowError):return None

def choose_metered_lock(settings, exposure, options):
    iso=exposure.get("iso");shutter=exposure.get("shutter");kelvin=settings.get("wb_kelvin")
    require(nd(iso) and iso>0 and isinstance(shutter,str) and nd(kelvin),
            "Current metered exposure unavailable")
    metered={"iso":iso,"shutter":shutter,"kelvin":kelvin}
    if settings.get("mode")=="manual":
        chosen_iso=settings.get("iso",iso);chosen_shutter=settings.get("shutter",shutter)
        require(any(o.get("value")==chosen_iso for o in options["iso"])
                and any(o.get("label")==chosen_shutter for o in options["shutter"]),
                "Selected manual exposure not advertised")
    else:
        advertised=[o["value"] for o in options["iso"] if nd(o.get("value")) and o["value"]>0]
        require(advertised,"No advertised ISO values")
        chosen_iso=min(advertised,key=lambda v:abs(math.log(v/iso)))
        native=[o["label"] for o in options["shutter"] if isinstance(o.get("label"),str)]
        if shutter in native:chosen_shutter=shutter
        else:
            secs=shutter_seconds(shutter)
            available=[(lab,shutter_seconds(lab)) for lab in native]
            available=[(lab,v) for lab,v in available if v is not None]
            require(secs is not None and available,"Cannot map metered shutter to advertised values")
            chosen_shutter=min(available,key=lambda kv:abs(math.log(kv[1]/secs)))[0]
    wb_values=[v for v in options["wb_kelvin"] if nd(v)]
    require(wb_values,"No advertised white-balance values")
    if settings.get("wb")=="manual":
        require(kelvin in wb_values,"Selected manual white balance not advertised")
        chosen_kelvin=kelvin
    else:chosen_kelvin=min(wb_values,key=lambda v:abs(v-kelvin))
    return {"iso":chosen_iso,"shutter":chosen_shutter,"kelvin":chosen_kelvin},metered

def fingerprint(s):return hashlib.sha256(str((s.get("active") or {}).get("address","")).encode()).hexdigest()

class Guarded:
    def __init__(self, api, cancel):
        self.raw=api;self.cancel=cancel
    def check(self):
        if self.cancel.exists():raise Cancel("Cancelled by operator")
    def call(self,*a,**k):
        self.check();r=self.raw.call(*a,**k);self.check();return r
    def post(self,endpoint,payload=None,**kw):
        release=endpoint=="/api/gimbal/stick" and payload=={"pan":0.,"tilt":0.}
        if not release:self.check()
        return self.raw.post(endpoint,payload,**kw)

class Capture:
    def __init__(self, core, api, plan, run_dir, cancel_file, speed, *, clock=time.monotonic,sleep=time.sleep,mock=False):
        self.core=core;self.api=Guarded(api,cancel_file);self.plan=plan;self.dir=Path(run_dir)
        self.path=self.dir/"state.json";self.clock=clock;self.sleep=sleep;self.mock=mock
        self.speed=speed;self.owner=None;self.mode=None;self.facing=None
        self.anchor_yaw=None;self.anchor_raw=None;self.last_world=None
        self.last_pose=None;self.dir_cal={};self.speeds={};self.sticking=False
        # Reuse original native status thermal guard & actual gallery implementation.
        self.corectl=core["Sweep"](self.api,clock,sleep,verbose=False)
        self.corectl.capture_deadline=clock()+3600
        self.state={"schema":"pocket360.sector-capture.v1","plan_sha256":digest(plan),
                    "mode":"mock" if mock else "capture","state":"starting","stage":None,
                    "total":plan["count"],"completed":0,"message":"","manifest":None,
                    "pending_shutter":None,"captured":[],"verified":[],"folder":None,
                    "phase":"startup","references":[],"baseline":None,"anchor_required":None,"camera":None,
                    "photo_settings":None,"initial_settings":None}
    def persist(self,message=None):
        if message is not None:self.state["message"]=message
        dump(self.path,self.state)
        print(json.dumps({k:self.state[k] for k in ("state","stage","completed","total","message","manifest","anchor_required","phase")},ensure_ascii=False),flush=True)
    def release(self):
        self.api.post("/api/gimbal/stick",{"pan":0.,"tilt":0.},timeout=1)
        self.sticking=False
    def raw_status(self, *, allow_gallery=False, busy=False, allow_facing=False):
        s=self.api.call("/api/status",timeout=3)
        self.corectl.check_thermal(s)
        active=(s.get("active") or {}).get("address")
        require(isinstance(active,str) and active,"No active camera")
        ident=fingerprint(s)
        require(self.state["camera"] in (None,ident),"Active camera changed")
        self.owner=ident;self.state["camera"]=ident;self.corectl.address=active
        p=s.get("pocket") or {};g=p.get("gimbal") or {}
        a,b=g.get("pan"),g.get("tilt");mode=g.get("mode")
        require(p.get("model_id")==33 and p.get("zoom")==1. and s.get("photo_mode") is True
                and s.get("capture_mode_name")=="Photo","Ordinary Pocket 4 1x Photo mode needed")
        record=s.get("record") or {}
        require(record.get("state")=="idle" and (busy or not (record.get("photo_busy") or record.get("storing"))),
                "Camera busy")
        # Available firmware fields vary. Never interpret the absence of a flag
        # as proof of healthy motion; the normal live feedback checks still apply.
        for source in (p,g):
            for key in ("protected","protection","overload","motor_blocked","motor_protected"):
                if source.get(key) is True:raise Stop("Device reports active gimbal protection")
        if allow_gallery:return s
        age=s.get("video_age")
        require(s.get("fresh") is True and not s.get("media_mode") and not s.get("playback")
                and s.get("media_state")=="idle" and not s.get("downloads_active")
                and nd(age) and 0<=age<=2,"Fresh ordinary live preview unavailable")
        require(nd(a) and nd(b) and -180.5<=a<=180.5 and -110<=b<=110,
                "Unreliable attitude")
        require(mode in ("follow","direction_lock"),"Follow or Direction Lock mode needed")
        require(self.mode is None or mode==self.mode,"Gimbal mode changed")
        self.mode=mode
        require(p.get("facing") in ("away","you"),"Unknown native facing")
        if not allow_facing:
            require(self.facing is None or p.get("facing")==self.facing,"Native mode changed unexpectedly")
        return s
    def raw_pose(self, **kw):
        s=self.raw_status(**kw);g=s["pocket"]["gimbal"]
        return (float(g["pan"]),float(g["tilt"]),s)
    def stable_raw(self, duration=2.25, *, predicate=None, transition=False, label="Attitude"):
        deadline=self.clock()+15;since=None;prev=None;n=0
        last_reason="no fresh sample";last_pose=None
        while self.clock()<deadline:
            try:
                a,b,s=self.raw_pose(allow_facing=transition)
            except HTTPError:
                raise
            except (OSError,json.JSONDecodeError) as exc:
                # A settled-pose wait sends no motion commands. Discard the
                # sample window on a temporary read failure, then observe again.
                last_reason=type(exc).__name__
                prev=None;since=None;n=0;self.sleep(.25);continue
            except Stop as exc:
                if not transition or str(exc) not in ("Fresh ordinary live preview unavailable","Unreliable attitude"):
                    raise
                last_reason=str(exc)
                prev=None;since=None;n=0;self.sleep(.25);continue
            pose=(a,b);last_pose=[round(a,3),round(b,3)]
            last_reason="waiting for stable samples"
            if predicate and not predicate(pose,s):
                last_reason="fresh pose outside expected reference"
                prev=None;since=None;n=0
            elif prev is None or abs(wrap(a-prev[0]))>.5 or abs(b-prev[1])>.5:
                prev=pose;n=1;since=self.clock()
            else:
                n+=1
                if n>=3 and self.clock()-since>=duration:return pose,s
            self.sleep(.25)
        suffix=f"; last measured raw pose {last_pose}" if last_pose is not None else ""
        raise Stop(f"{label} did not settle: {last_reason}{suffix}")
    def front_ref(self, manual_turn=False):
        self.facing=None
        self.state["phase"]="front-reference-precheck";self.persist("Waiting for ordinary front reference before native recenter")
        pose,s=self.stable_raw(predicate=lambda q,s: s["pocket"]["facing"]=="away" and (-48.1<=q[0]<=162.5 if manual_turn else abs(q[0])<=30) and abs(q[1])<=15,
                               label="Front reference precheck")
        self.release()
        self.state["phase"]="native-recenter";self.persist("Native recenter requested once")
        self.api.post("/api/gimbal",{"action":"recenter"},timeout=3)
        q,s=self.stable_raw(predicate=lambda q,s: abs(q[0])<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW
                            and s["pocket"]["facing"]=="away",transition=True,label="Native recenter reference")
        self.facing="away";self.state["last_native_reference"]={"facing":"away","raw_pan":q[0],"raw_tilt":q[1]}
        self.persist(f"Stable front reference: raw pan {q[0]:.2f}, tilt {q[1]:.2f}")
        return q
    def rear_ref(self):
        # Always use one native flip from freshly verified front reference.
        self.front_ref()
        self.state["phase"]="native-rear-flip";self.persist("Native 180 requested once")
        self.api.post("/api/gimbal",{"action":"flip"},timeout=3)
        q,s=self.stable_raw(predicate=lambda q,s: abs(wrap(q[0]-180))<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW
                             and s["pocket"]["facing"]=="you",transition=True,label="Native rear reference")
        self.facing="you";self.state["last_native_reference"]={"facing":"you","raw_pan":q[0],"raw_tilt":q[1]}
        self.persist(f"Stable rear reference: raw pan {q[0]:.2f}, tilt {q[1]:.2f}")
        return q
    def set_anchor(self, stage, world, raw):
        self.anchor_yaw=world;self.anchor_raw=raw
        self.last_world=world;self.last_pose=None;self.dir_cal={};self.speeds={}
        self.state["stage"]=stage
        self.state.setdefault("references",[]).append({"stage":stage,"world_yaw":world,"optical_pitch_origin":0,
                                                   "raw_pan":raw[0],"raw_tilt":raw[1]})
        self.state["phase"]="local-response-calibration";self.persist("Measured stage origin registered")
    def pose(self, *, busy=False):
        a,b,s=self.raw_pose(busy=busy)
        y=self.anchor_yaw + wrap(a-self.anchor_raw[0])
        y=unwrap(y,self.last_world)
        self.last_world=y
        return (y,b-self.anchor_raw[1]),a,s
    def limits(self, axis):
        stage=self.state["stage"]
        if axis=="tilt":
            # Within ordinary optical mounting (<90), lower observed axis endpoint.
            # This is a bounded candidate, not a proven arbitrary combination.
            # The cap path is tilt-only, from an ordinary front reference. Stop
            # well below the measured +104 raw limit and before Euler inversion.
            if stage=="cap" and getattr(self,"auto_cap",False):return -20.,94.
            return -55.2,77.
        if stage=="front":return -48.1,162.5
        if stage=="rear":return 168.7,225.1
        # Manual base reposition then ordinary known smaller local range.
        return self.anchor_yaw-45.,self.anchor_yaw+45.
    def sign_zone(self,raw):
        return -1 if abs(wrap(raw))>165 else 1
    def pulse(self, axis, command, duration, *, expected=None, speed_bound=8.):
        idx=0 if axis=="pan" else 1
        before,raw,_=self.pose();payload={"pan":0.,"tilt":0.};payload[axis]=command
        lo,hi=self.limits(axis)
        require(lo-1<=before[idx]<=hi+1,"Initial pose outside candidate region")
        reserve=max(2.5,speed_bound*.65+0.7)
        if expected is None:
            require(min(before[idx]-lo,hi-before[idx])>=reserve,"Not enough room to observe unknown response")
        else:
            require((hi-before[idx] if expected>0 else before[idx]-lo)>=reserve,"Requested target exceeds observed stopping margin")
        self.sticking=True
        started=self.clock()
        try:
            self.api.post("/api/gimbal/stick",payload,timeout=.30)
            self.sleep(max(0.,started+duration-self.clock()))
        finally:
            self.release()
        # Read changed feedback over cache interval; no same-direction retries blindly.
        deadline=self.clock()+4.5;previous=None;seen=False;unchanged=0
        while self.clock()<deadline:
            try:
                pose,nowraw,_=self.pose()
            except HTTPError:
                raise
            except (OSError,json.JSONDecodeError):
                # Stick already released; wait only for fresh readback.
                previous=None;unchanged=0;self.sleep(.12);continue
            except Stop as exc:
                if str(exc)!="Fresh ordinary live preview unavailable":raise
                previous=None;unchanged=0;self.sleep(.12);continue
            d=pose[idx]-before[idx]
            require(lo-1<=pose[idx]<=hi+1 and abs(pose[1-idx]-before[1-idx])<=3.,
                    "Pose outside candidate region or excessive cross-axis drift")
            require(abs(d)<=max(8.,speed_bound*(duration+.65)+1),"Unexpected pulse excursion")
            if expected is not None:require(d*expected>=-.45,"Gimbal response reversed; stopped")
            if abs(d)>=.14:seen=True
            if seen and previous is not None and abs(d-previous)<=.14:
                unchanged+=1
                if unchanged>=2:return d,nowraw
            else:unchanged=0
            previous=d;self.sleep(.12)
        raise Stop("No dependable movement/readback; no blind retry")
    def calibrate_axis(self,axis):
        # One local probe per axis and native reference. Learn actual direction;
        # normalize pan sign to the upstream native 165-degree behavior.
        q,raw,_=self.pose()
        zone=self.sign_zone(raw) if axis=="pan" else 1
        delta,_=self.pulse(axis,.25,.18,speed_bound=12.)
        sign=1 if delta>0 else -1
        self.dir_cal[axis]=sign*zone
        self.speeds[(axis,.25)]=max(4.,min(12.,abs(delta)/.18*1.4+1.5))
        if self.speed>=15:
            # Optional normal joystick gain near reference only.
            q,_,_=self.pose();lo,hi=self.limits(axis);idx=0 if axis=="pan" else 1
            if min(q[idx]-lo,hi-q[idx])>24.:
                dd,_=self.pulse(axis,.6,.12,expected=sign,speed_bound=30.)
                self.speeds[(axis,.6)]=max(12.,min(30.,abs(dd)/.12*1.3+3.))
    def photo_axis_target(self,axis,target):
        # A photo needs overlap, not perfect motor positioning at the limit.
        # Preserve the measured range and keep a speed-dependent braking inset.
        lo,hi=self.limits(axis)
        require(lo<=target<=hi,"Photo target outside candidate region")
        upper=self.speeds[(axis,.25)]
        inset=max(2.5,upper*.65+.7)+.8
        aim=max(lo+inset,min(hi-inset,target))
        require(abs(aim-target)<=8.,"Photo target too close to stopping boundary")
        return aim

    def motion_pulse(self,axis,err,remaining,distance_to_sign, *, gentle=False):
        # Choose a feasible gain first. A high-gain pulse that does not fit
        # must fall back to the calibrated low gain, not abort the route.
        gains=[.25]
        if not gentle and (axis,.6) in self.speeds and abs(err)>11 and remaining>21 and (axis!="pan" or distance_to_sign>9):
            gains.insert(0,.6)
        for gain in gains:
            upper=self.speeds[(axis,gain)]
            reserve=max(2.5,upper*.65+.7)
            budget=(remaining-reserve)/max(upper,.1)
            if budget<.08:
                continue
            duration=min(.16 if gentle else .23,max(.08,(abs(err)-(.8 if not gentle else 1.))/max(upper,.1)),budget)
            if axis=="pan" and distance_to_sign<8:
                duration=min(duration,.13)
            return gain,upper,duration
        return None

    def move_axis(self,axis,target,tolerance=2.):
        idx=0 if axis=="pan" else 1
        require(axis in self.dir_cal,"Missing local response calibration")
        deadline=self.clock()+180
        while self.clock()<deadline:
            pose,raw,_=self.pose();err=target-pose[idx]
            if abs(err)<=tolerance:
                self.last_axis_end[axis]=[round(v,3) for v in pose]
                return
            direction=1 if err>0 else -1
            lo,hi=self.limits(axis);remaining=hi-pose[idx] if direction>0 else pose[idx]-lo
            distance_to_sign=abs(abs(wrap(raw))-165)
            choice=self.motion_pulse(axis,err,remaining,distance_to_sign)
            self.state["last_motion"]={"axis":axis,"target":target,"pose":list(pose),"error":err,
                "remaining":remaining,"low_bound":self.speeds[(axis,.25)],"high_bound":self.speeds.get((axis,.6)),
                "chosen":choice}
            require(choice is not None,"Requested target exceeds observed stopping margin")
            gain,upper,duration=choice
            zone=self.sign_zone(raw) if axis=="pan" else 1
            # Native sign is recomputed from fresh pose after every released pulse.
            # A stall or reversed result is a hard stop, never a blind retry.
            self.pulse(axis,direction*self.dir_cal[axis]*zone*gain,duration,expected=direction,speed_bound=upper)
        raise Stop("Timed out approaching target")
    def survey_target(self,y,p,attempt,planned=None):
        self.stable_raw(1.)
        pose,raw,s=self.pose()
        delta=(wrap(y-pose[0]), p-pose[1])
        details={"attempt":attempt,"stage":self.state["stage"],"target":[y,p],
                 "pose":[round(v,3) for v in pose],
                 "raw":[raw,s["pocket"]["gimbal"]["tilt"]],"axis_end":getattr(self,"last_axis_end",{}),
                 "error":[round(v,3) for v in delta]}
        if planned is not None:
            details["planned_target"]=list(planned)
            details["planned_error"]=[round(wrap(planned[0]-pose[0]),3),round(planned[1]-pose[1],3)]
        self.state["last_alignment"]=details
        self.state["phase"]="confirm-pose"
        self.persist("Pose after settle: "+json.dumps(details,separators=(",",":")))
        return pose,s,delta
    def move(self,y,p):
        self.last_axis_end={}
        planned=(y,p)
        y=self.photo_axis_target("pan",y)
        p=self.photo_axis_target("tilt",p)
        edge_adjusted=(y,p)!=planned
        if edge_adjusted:
            self.persist("Edge target inset: "+json.dumps({"planned":planned,"aim":[y,p]},separators=(",",":")))
        # Photograph at the settled measured pose, rather than overshooting
        # a usable viewing direction to chase sub-degree accuracy.
        tolerance=min(3.,10.-max(abs(y-planned[0]),abs(p-planned[1])))
        self.move_axis("pan",y,tolerance)
        self.move_axis("tilt",p,tolerance)
        # One short, feedback-driven correction per axis per pass. Never
        # repeat a shutter or treat a large/ambiguous deviation as drift.
        last=None
        for attempt in range(3):
            pose,s,err=self.survey_target(y,p,attempt,planned)
            worst=max(map(abs,err))
            if worst<=tolerance:
                # Stitching already uses actual measured photo centers.
                require(max(abs(wrap(planned[0]-pose[0])),abs(planned[1]-pose[1]))<=10.,
                        "Edge adjustment exceeded photo error allowance")
                return pose,s
            if worst>5. or attempt==2 or (last is not None and worst>last-.1):break
            last=worst
            for i in sorted((0,1),key=lambda i:-abs(err[i])):
                fresh,raw,_=self.pose()
                delta=(wrap(y-fresh[0]),p-fresh[1])
                if max(map(abs,delta))>5.:break
                if abs(delta[i])<=tolerance:continue
                axis=("pan","tilt")[i];sign=1 if delta[i]>0 else -1
                # Single bounded, low-gain pulse; reuse native sign, stopping
                # margins, reversal and perpendicular-drift protections.
                require(axis in self.dir_cal,"Missing local response calibration")
                zone=self.sign_zone(raw) if i==0 else 1
                lo,hi=self.limits(axis)
                remaining=hi-fresh[i] if sign>0 else fresh[i]-lo
                choice=self.motion_pulse(axis,delta[i],remaining,abs(abs(wrap(raw))-165),gentle=True)
                self.state["last_motion"]={"axis":axis,"target":(y,p)[i],"pose":list(fresh),
                    "error":delta[i],"remaining":remaining,"chosen":choice,"correction":True}
                require(choice is not None,"Requested target exceeds observed stopping margin")
                gain,upper,duration=choice
                self.pulse(axis,sign*self.dir_cal[axis]*zone*gain,duration,expected=sign,speed_bound=upper)
            else:continue
            self.survey_target(y,p,attempt+1,planned);break
        raise Stop("Target not confirmed after settle; see last_alignment")
    def exposure_check(self,s):
        x=s.get("settings") or {};e=s.get("exposure") or {}
        lock=self.state["photo_settings"]
        if not lock:return False
        mode,wb=lock.get("mode","manual"),lock.get("wb","manual")
        if x.get("mode")!=mode or x.get("wb")!=wb:return False
        if mode=="manual" and (x.get("iso"),x.get("shutter"),e.get("iso"),e.get("shutter")) != (lock["iso"],lock["shutter"],lock["iso"],lock["shutter"]):
            return False
        return wb!="manual" or x.get("wb_kelvin")==lock["kelvin"]
    def lock_exposure(self):
        s=self.raw_status()
        if self.exposure_check(s):return
        x=s.get("settings") or {};e=s.get("exposure") or {}
        options=self.api.call("/api/exposure/options")
        require(options.get("source")=="camera","Live exposure options unavailable")
        if self.state["initial_settings"] is None:
            require(x.get("mode") in ("auto","manual") and x.get("wb") in ("auto","manual") and nd(x.get("wb_kelvin")),
                    "Current exposure/WB not readable")
            if x.get("mode")=="manual":require(x.get("iso_code") is not None and x.get("shutter_raw") is not None,
                                             "Current manual exposure cannot be restored")
            self.state["initial_settings"]={k:x.get(k) for k in ("mode","wb","wb_kelvin","iso_code","shutter_raw")}
        if self.state["photo_settings"] is None:
            # Freeze current measured settings (never blindly apply the old room's 1/160 example).
            selected,metered=choose_metered_lock(x,e,options)
            choice=self.plan.get("capture_settings")
            if choice:
                selected["mode"]="auto" if choice["mode"]=="auto" else "manual"
                selected["wb"]="auto" if choice["wb"]=="auto" else "manual"
                if choice["mode"]=="manual":selected.update(iso=choice["iso"],shutter=choice["shutter"])
                if choice["wb"]=="manual":selected["kelvin"]=choice["kelvin"]
                if selected["mode"]=="auto":
                    selected["iso"]=selected["shutter"]=None
                if selected["wb"]=="auto":selected["kelvin"]=None
            self.state["photo_settings"]=selected
            self.state["metered_photo_settings"]=metered
            self.state["phase"]="exposure-lock"
            if selected!=metered:self.persist(f"Metered values mapped to nearest advertised fixed settings: {selected}")
        lock=self.state["photo_settings"]
        mode,wb=lock.get("mode","manual"),lock.get("wb","manual")
        commands=[("/api/exposure/"+mode,None)]
        if mode=="manual":
            iso=next((x["code"] for x in options["iso"] if x["value"]==lock["iso"]),None)
            shutter=next((x["raw"] for x in options["shutter"] if x["label"]==lock["shutter"]),None)
            require(iso is not None and shutter is not None,"Camera does not advertise selected ISO/shutter")
            commands.extend([(f"/api/iso/{iso}",None),(f"/api/shutter/{shutter}",None)])
        if wb=="manual":
            require(lock["kelvin"] in options["wb_kelvin"],"Camera does not advertise selected white balance")
        commands.append(("/api/wb",{"mode":wb,"kelvin":lock["kelvin"] if wb=="manual" else x["wb_kelvin"]}))
        self.persist("Apply selected exposure and white balance modes")
        for endpoint,payload in commands:
            self.api.post(endpoint,payload,timeout=5)
        until=self.clock()+12
        while self.clock()<until:
            if self.exposure_check(self.raw_status()):return
            self.sleep(.4)
        raise Stop("Exposure lock readback not confirmed")
    def restore_exposure(self):
        x=self.state.get("initial_settings")
        if not x:return
        self.api.post("/api/exposure/"+x["mode"],timeout=5)
        if x["mode"]=="manual":
            self.api.post("/api/iso/"+str(x["iso_code"]),timeout=5)
            self.api.post("/api/shutter/"+str(x["shutter_raw"]),timeout=5)
        self.api.post("/api/wb",{"mode":x["wb"],"kelvin":x["wb_kelvin"]},timeout=5)
    def transfer_status(self):
        # Reuse the same read-only poll to check telemetry and camera identity.
        s=self.api.call("/api/status",timeout=3)
        self.corectl.check_thermal(s)
        active=(s.get("active") or {}).get("address")
        require(isinstance(active,str) and bool(active) and self.state.get("camera")==fingerprint(s),
                "Active camera changed during media transfer")
        return s
    def gallery(self):
        self.transfer_status()
        found=self.corectl.gallery()
        self.transfer_status()
        return found
    def gallery_reference(self):
        q,s=self.stable_raw(2.25,label="Pre-gallery ordinary attitude")
        return {"pan":q[0],"tilt":q[1],"facing":s["pocket"]["facing"],"mode":self.mode}
    def gallery_exit_matches(self,q,s,expected,final_verified):
        pocket=s["pocket"]
        if pocket["facing"]!=expected["facing"] or pocket["gimbal"]["mode"]!=expected["mode"]:
            return False
        delta=(abs(wrap(q[0]-expected["pan"])),abs(q[1]-expected["tilt"]))
        if max(delta)<=3.:
            return True
        # After all originals are verified, a small settled native-center
        # offset is harmless to the finished photos. No further motor action.
        return (final_verified and expected["facing"]=="away"
                and max(abs(expected["pan"]),abs(expected["tilt"]))<=5.
                and max(abs(q[0]),abs(q[1]))<=8. and max(delta)<=6.)

    def leave_gallery(self,expected):
        self.state["phase"]="gallery-exit"
        self.state["gallery_expected"]=expected
        self.persist("Waiting for preview at the pre-gallery measured attitude")
        self.facing=None
        try:
            self.api.post("/api/media/mode/off",timeout=3)
            final_verified=(self.state["completed"]==self.state["total"] and
                len(self.state["verified"])==self.state["total"] and not self.state.get("pending_download"))
            q,s=self.stable_raw(2.25,transition=True,label="Gallery-exit preview recovery",
                predicate=lambda q,s:self.gallery_exit_matches(q,s,expected,final_verified))
        except (Exception,KeyboardInterrupt) as exc:
            self.state["phase"]="gallery-exit-failed"
            self.state["preview_recovery_warning"]=str(exc)
            self.persist("Gallery exit attitude changed or preview unavailable; no motor recovery attempted")
            raise PreviewRecovery(str(exc)) from exc
        self.facing=expected["facing"]
        self.state["phase"]="gallery-exit-ready"
        self.state.pop("preview_recovery_warning",None)
        self.persist(f"Verified return from gallery: raw pan {q[0]:.2f}, tilt {q[1]:.2f}")
        return q,s
    def make_baseline(self):
        require(self.state["baseline"] is None,"Pending original gallery baseline")
        expected=self.gallery_reference()
        before=self.gallery()
        self.state["baseline"]={"stores":before["stores"],"keys":[list(self.corectl.key(f)) for f in before["files"]],
                                "start":len(self.state["captured"])}
        self.persist("Fresh baseline photo listing (retained until final download)")
        self.leave_gallery(expected)
    def to_front(self,stage):
        """Native mode transition from a known, settled last shooting pose."""
        raw,s=self.stable_raw(2.25,label="Before native return")
        require(self.facing in ("away","you") and s["pocket"]["facing"]==self.facing,
                "Unknown stage direction; no native return")
        pose,_,_=self.pose()
        for i,axis in enumerate(("pan","tilt")):
            lo,hi=self.limits(axis)
            require(lo-1<=pose[i]<=hi+1,"Outside verified stage pose; no native return")
        self.state["phase"]="native-stage-return"
        action="flip" if self.facing=="you" else "recenter"
        self.persist("Returning to front using one native "+action)
        if self.sticking:self.release()
        self.api.post("/api/gimbal",{"action":action},timeout=3)
        q,s=self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="away"
            and abs(q[0])<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW,
            transition=True,label="Native return front")
        self.facing="away"
        self.state["last_native_reference"]={"facing":"away","raw_pan":q[0],"raw_tilt":q[1]}
        self.persist("Native front reference confirmed")
        return q
    def enter_rear(self,front):
        require(self.facing=="away" and abs(front[0])<=REFERENCE_WINDOW and abs(front[1])<=REFERENCE_WINDOW,
                "No ordinary measured front reference before native 180")
        self.state["phase"]="native-rear-flip";self.persist("Native 180 requested once")
        self.api.post("/api/gimbal",{"action":"flip"},timeout=3)
        q,s=self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="you"
            and abs(wrap(q[0]-180))<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW,
            transition=True,label="Native rear reference")
        self.facing="you";self.state["last_native_reference"]={"facing":"you","raw_pan":q[0],"raw_tilt":q[1]}
        self.persist("Native rear reference confirmed")
        return q
    def capture_auto_cap(self,spec,front):
        """Cover zenith with a measured near-zenith frame, not a raw 90° demand."""
        require(self.facing=="away" and front is not None,"No verified front for automatic top")
        q,_=self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="away"
            and abs(q[0])<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW
            and abs(wrap(q[0]-front[0]))<=1.5 and abs(q[1]-front[1])<=1.5,
            label="Automatic top front reference")
        self.set_anchor("cap",0.,q)
        self.auto_cap=True
        try:
            self.state["phase"]="top-approach";self.persist("Approaching the zenith frame from front using tilt feedback")
            self.last_axis_end={}
            self.calibrate_axis("tilt")
            self.move_axis("tilt",80.)
            self.stable_raw(1.25,label="Measured near-zenith pose")
            pose,raw,s=self.pose()
            require(77.5<=pose[1]<=82.5 and abs(wrap(pose[0]))<=3 and
                    74<=s["pocket"]["gimbal"]["tilt"]<=86,"Near-zenith pose outside evidence; no shutter")
            self.shutter(spec,pose)
            # Do not send recenter/flip from an unknown pose. Check first; each
            # returning pulse also checks feedback and direction.
            self.stable_raw(1.,predicate=lambda v,s:abs(wrap(v[0]-raw))<=2 and
                abs(v[1]-q[1]-pose[1])<=2,label="Top pose before return")
            self.state["phase"]="top-return";self.persist("Top frame acknowledged; returning by measured tilt")
            self.move_axis("tilt",0.)
            at,s=self.stable_raw(1.5,predicate=lambda v,s:s["pocket"]["facing"]=="away" and
                abs(v[0])<=REFERENCE_WINDOW and abs(v[1])<=REFERENCE_WINDOW,label="Front after top")
            return at
        finally:self.auto_cap=False

    def shutter(self,spec,pose):
        s=self.raw_status()
        require(self.exposure_check(s),"Exposure changed before shutter")
        row={"id":spec["id"],"stage":spec["stage"],"pan":wrap(pose[0]),"tilt":pose[1],
             "planned_world_yaw":spec["world_yaw"],"planned_pitch":spec["optical_pitch"],
             "optical_mapping":"candidate local native reference" if spec["stage"]!="cap" else "operator anchored optical pose"}
        if getattr(self,"auto_cap",False):
            row["optical_mapping"]="candidate local native reference"
            row["cap_method"]="measured front-relative near-zenith, no pole crossing"
        if (spec["stage"]!="cap" or getattr(self,"auto_cap",False)) and self.anchor_raw is not None:
            row["native_reference_raw"]={"pan":self.anchor_raw[0],"tilt":self.anchor_raw[1]}
            g=s["pocket"]["gimbal"]
            row["actual_raw_pose"]={"pan":g["pan"],"tilt":g["tilt"]}
        settings=s.get("settings") or {};meter=s.get("exposure") or {}
        row["exposure_before_shutter"]={"mode":settings.get("mode"),"iso":meter.get("iso"),
            "shutter":meter.get("shutter"),"wb":settings.get("wb"),"kelvin":settings.get("wb_kelvin")}
        self.state["phase"]="shutter";self.state["pending_shutter"]=row
        self.persist("Single shutter")
        self.api.post("/api/photo",timeout=8)
        started=self.clock();ok=False;last_response=started
        # Retry reads only after a positive shutter ACK, never the shutter.
        exposure=shutter_seconds((s.get("exposure") or {}).get("shutter")) or 0.
        limit=min(120.,max(15.,exposure+15.))
        while self.clock()-started<limit:
            try:r=self.raw_status(busy=True)["record"]
            except HTTPError:raise
            except (OSError,json.JSONDecodeError):
                if self.clock()-last_response>=8.:raise
                self.sleep(.3);continue
            except Stop as exc:
                if str(exc)!="Fresh ordinary live preview unavailable" or self.clock()-last_response>=8.:raise
                # Shutter ACK exists; preview can temporarily stall during
                # image saving. Read status only, never submit a second shot.
                self.sleep(.3);continue
            last_response=self.clock()
            if self.clock()-started>=2.5 and r.get("photo_busy") is False and r.get("storing") is False:
                ok=True;break
            self.sleep(.3)
        require(ok,"Shutter sent, saving uncertain; no retry")
        self.state["captured"].append(row);self.state["pending_shutter"]=None
        self.persist("Shutter acknowledged and camera idle; original pending final verification")
    def observe_download(self,items,folder):
        # Osmo Client's queue IDs increase monotonically. Exclude old entries.
        self.transfer_status()
        old=self.api.call("/api/media/downloads")
        prior=old.get("items")
        require(isinstance(prior,list),"Invalid download queue snapshot")
        if not self.mock:
            require(all(type(v.get("id")) is int and v["id"]>0 for v in prior),
                    "Unrecognized download queue identity")
        require(not any(v.get("state") in ("queued","downloading") for v in prior),
                "Another original transfer is already running")
        floor=max((v.get("id",0) for v in prior),default=0)
        wanted={self.corectl.key(f):f for f in items}
        require(len(wanted)==len(items),"Duplicate photo path in transfer batch")
        self.state["pending_download"]["queue_floor"]=floor
        self.persist("Queueing exact camera originals")
        try:
            response=self.api.post("/api/media/download",{"items":items})
            require(response.get("queued")==len(items),"Download queue not acknowledged")
        except HTTPError:raise
        except (OSError,json.JSONDecodeError):
            # A lost reply is not proof that POST failed. Never requeue blindly.
            self.persist("Download request response lost; observing the same queue without resubmission")
        end=self.clock()+min(3600.,max(360.,sum(f["size"] for f in items)/32768.+120.))
        changed=self.clock();last_response=changed;progress=(-1,-1,-1)
        last_report=changed
        while self.clock()<end:
            try:
                self.transfer_status()
                report=self.api.call("/api/media/downloads")
            except HTTPError:raise
            except (OSError,json.JSONDecodeError):
                if self.clock()-last_response>=12.:raise
                self.sleep(.5);continue
            last_response=self.clock()
            current=report.get("items")
            require(isinstance(current,list),"Invalid download queue snapshot")
            if not self.mock:
                require(isinstance(report.get("folder"),str) and Path(report["folder"]).resolve()==folder,
                        "Download folder changed")
            got={}
            for row in current:
                key=self.corectl.key(row)
                if key not in wanted:continue
                if not self.mock:
                    require(type(row.get("id")) is int,"Invalid download item identity")
                    if row["id"]<=floor:continue
                expected=wanted[key]
                require(all(row.get(k)==expected[k] for k in ("storage","path","name","size"))
                        and (self.mock or Path(row.get("folder","")).resolve()==folder),
                        "Download queue original identity changed")
                require(key not in got,"Duplicated active original in download queue")
                got[key]=row
            require(not any(x.get("state") in ("error","failed","cancelled") for x in got.values()),"Download failed")
            require(all(type(x.get("done")) is int and 0<=x["done"]<=wanted[k]["size"] for k,x in got.items()),
                    "Invalid download byte count")
            count=sum(x.get("state")=="done" and x["done"]==wanted[k]["size"] for k,x in got.items())
            sent=sum(x["done"] for x in got.values())
            observed=(len(got),sent,count)
            if observed>progress:
                progress=observed;changed=self.clock()
            if count==len(wanted):return
            if self.clock()-last_report>=2.5:
                self.persist(f"Downloading originals: {count}/{len(wanted)} transferred, {sent}/{sum(f['size'] for f in items)} bytes")
                last_report=self.clock()
            require(self.clock()-changed<180.,"Download stalled for 180 seconds; original files remain on camera")
            self.sleep(.5)
        raise Stop("Download exceeded bounded transfer time; original files remain on camera")
    def verify_originals(self,folder,items):
        # Decode each complete JPEG and verify its exact bytes. No image writes.
        from PIL import Image
        for item in items:
            path=folder/item["name"]
            require(path.resolve().parent==folder and not path.is_symlink() and path.is_file()
                    and path.stat().st_size==item["size"],"Downloaded original size or location mismatch")
            with Image.open(path) as image:
                require(image.format=="JPEG","Downloaded file is not a JPEG")
                image.verify()
            with Image.open(path) as image:image.load()
            with path.open("rb") as fh:item["sha256"]=hashlib.file_digest(fh,"sha256").hexdigest()
    def download(self):
        b=self.state["baseline"]
        require(b and self.state["pending_shutter"] is None,"Unresolved shutter")
        shots=self.state["captured"][b["start"]:]
        require(shots,"No photos to download")
        expected=self.gallery_reference()
        final=self.gallery()
        require(b["stores"]==final["stores"],"Storage set changed")
        old={tuple(k) for k in b["keys"]};new=[f for f in final["files"] if self.corectl.key(f) not in old]
        require(old.issubset({self.corectl.key(f) for f in final["files"]}),"Gallery no longer contains original baseline")
        require(len(new)==len(shots) and all(str(f["name"]).lower().endswith((".jpg",".jpeg"))
                and type(f["size"]) is int and f["size"]>0 and not f.get("downloaded") for f in new),
                "New gallery files do not match one capture batch")
        require(len({f["stamp"] for f in new})==len(new) and all(f["stamp"] for f in new)
                and len({f["name"].casefold() for f in new})==len(new),"Uncertain photo identities/chronology")
        new.sort(key=lambda f:(f["stamp"],f["name"]))
        items=[{k:f[k] for k in ("storage","path","name","size")} for f in new]
        if not self.mock:
            folder,dest=self.core["verified_download_locations"](Path(final["folder"]))
            self.core["check_capture_destinations"](folder,dest,items)
            require(self.state["folder"] in (None,str(dest)),"Download folder changed")
        else:folder=dest=None
        self.state["pending_download"]={"items":items,"from":b["start"]}
        if not self.mock:
            self.state["pending_download"].update(folder=str(folder),destination=str(dest))
        self.observe_download(items,folder)
        self.state["pending_download"]["transfer_confirmed"]=True
        self.persist("Transfer completed; verifying local originals")
        self.finish_local_download()
        self.leave_gallery(expected)
    def finish_local_download(self):
        # Only locally recorded and confirmed transfers can be finalized
        # without a camera. Never infer success from ambiguous POST results.
        pending=self.state.get("pending_download")
        items=confirmed_download(self.state)
        shots=self.state["captured"][pending["from"]:]
        if not self.mock:
            folder,dest=self.core["verified_download_locations"](Path(pending["folder"]))
            require(str(folder)==pending["folder"] and str(dest)==pending["destination"]
                    and self.state["folder"] in (None,str(dest)),"Unrecognized local recovery folder")
            self.verify_originals(folder,items)
            if folder!=dest:
                for f in items:
                    target=dest/f["name"]
                    expected_hash=f["sha256"]
                    if target.exists() or target.is_symlink():
                        # A previous interrupted verification may already
                        # have copied this file. Never overwrite a different one.
                        existing=[dict(f)]
                        self.verify_originals(dest,existing)
                        require(existing[0]["sha256"]==expected_hash,"Previously copied original differs")
                    else:
                        self.core["copy_capture_originals"](folder,dest,[f])
                        require(f["sha256"]==expected_hash,"Copied original integrity changed")
            self.state["folder"]=str(dest)
        for shot,file in zip(shots,items):
            self.state["verified"].append(dict(shot,**file,mock=self.mock))
        self.state["completed"]=len(self.state["verified"])
        self.state["pending_download"]=None;self.state["baseline"]=None
        self.manifest();self.persist("Stage download verified" if not self.mock else "Mock stage metadata matched")
    def manifest(self):
        if self.mock or not self.state["verified"]:return
        rows=self.state["verified"]
        path=self.dir/"capture-manifest.json"
        result={"folder":self.state["folder"],"photos":rows,"grid":{"coverage_mode":"two-sector",
                    "total_planned":self.state["total"],"completed":len(rows),"complete":len(rows)==self.state["total"]},
                "exposure":self.state["photo_settings"],"stitch_compatible":
                    2<=len(rows)<=49 and all(abs(r["tilt"])<=89 for r in rows)
                    and not any(abs(a["pan"]-b["pan"])>180 and abs(wrap(a["pan"]-b["pan"]))<65
                                and abs(a["tilt"]-b["tilt"])<12
                                for i,a in enumerate(rows) for b in rows[i+1:]),
                "geometry_note":"Wrapped optical candidates; legacy stitcher needs circular adjacency/zenith support."}
        dump(path,result);self.state["manifest"]=str(path.resolve())
    def recover(self,action):
        # Validation, including existing local originals, precedes any camera action.
        count=check_recovery(self.plan,self.state,self.mock,verify_local=True)
        require(action in ("download","continue"),"Unknown recovery action")
        if action=="download":require(count>0,"No outstanding camera originals")
        else:require(count==0,"Download and verify the saved originals before resuming")
        if self.state.get("pending_download") is not None:
            require(action=="download","Finish local verification before continuing capture")
            try:self.finish_local_download()
            except Exception as e:
                self.persist("Local verification stopped: "+str(e));return 1
            if self.state["completed"]==self.state["total"]:
                self.state["state"]="complete"
                self.state["settings_restore_warning"]="Local verification only; camera settings/preview unchanged"
                self.manifest();self.persist("All downloaded originals verified locally")
            else:
                self.state["state"]="interrupted";self.persist("Originals verified locally; explicit continuation required")
            return 0
        # Never attempt to clear an abnormal device state. A new explicit
        # recovery needs ordinary preview and the same camera.
        self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="away"
                        and abs(q[0])<=30 and abs(q[1])<=15,
                        label="Operator recovery: ordinary front required")
        if action=="continue":
            self.state["baseline"]=None   # clean empty batch, proven by check_recovery
            return self.run()
        self.state["clean_recovery"]=True
        preview_ok=True
        try:
            self.download()
        except PreviewRecovery as e:
            preview_ok=False
            if self.state["completed"]!=len(self.state["captured"]) or self.state.get("pending_download"):
                self.persist("Originals recovery stopped: "+str(e));return 1
            self.state["preview_recovery_warning"]=str(e)
        except (Exception,KeyboardInterrupt) as e:
            self.persist("Originals recovery stopped: "+(str(e) or type(e).__name__))
            return 1
        if self.state["completed"]==self.state["total"]:
            self.state["state"]="complete"
            if preview_ok:
                try:self.restore_exposure()
                except Exception as e:self.state["settings_restore_warning"]=str(e)
            else:self.state["settings_restore_warning"]="Preview abnormal; no settings or motor commands after final download"
            self.manifest();self.persist("All originals verified by explicit recovery")
        else:
            self.state["state"]="interrupted"
            self.persist("Originals verified; waiting for explicit continuation")
        return 0
    def anchor_for(self,spec,group):
        stage=spec["stage"]
        fixed=stage=="bridge" and self.plan.get("planner_options",{}).get("bridge_left_90") is True
        world=270. if fixed else (min(x["world_yaw"] for x in group)+max(x["world_yaw"] for x in group))/2 if stage=="bridge" else spec["world_yaw"]
        return {"stage":stage,"world_yaw":round(world,3),"optical_pitch":0 if stage=="bridge" else spec["optical_pitch"]}
    def awaiting(self,spec,group):
        stage=spec["stage"]
        self.state["state"]="awaiting-anchor"
        # Bridge is operator reorientation once; upper cap targets independent operator optical proof.
        self.state["anchor_required"]=self.anchor_for(spec,group)
        self.persist("Register manual base direction at 0 pitch" if stage=="bridge" else "Aim camera at requested optical pose")
        raise Anchor(self.state["message"])
    def run(self, resume_anchor=None):
        self.state.pop("clean_recovery",None)
        if self.state["state"]=="starting":
            self.state["auto_front_cap_v1"]=True
        self.state["requested_speed"]=self.speed
        self.state["batch_schedule"]="single-baseline"
        self.state["state"]="running";self.persist("Starting explicit sector capture (one gallery batch)")
        front=None
        try:
            status=self.raw_status()
            available=(status.get("storage") or {}).get("shots_left")
            require(nd(available) and available>=self.state["total"]-len(self.state["captured"]),"Insufficient or unavailable camera storage")
            if not self.mock:
                require(shutil.disk_usage(TOOLS).free >= (64+16*(self.state["total"]-self.state["completed"]))*1024*1024,
                        "Insufficient free space for original photo download")
            if resume_anchor is None:
                # Ordinary front and near-center is mandatory after any stop.
                # A visibly protected or manually moved camera must be reset by
                # its operator, not by automatic corrective motion.
                front=self.front_ref()
                self.make_baseline()
                front,_=self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="away"
                    and abs(q[0])<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW,label="Ordinary front after baseline")
            else:
                require(self.state.get("baseline") and self.state["baseline"]["start"]==self.state["completed"],
                        "Missing original batch baseline")
            self.lock_exposure()
            while len(self.state["captured"])<self.state["total"]:
                idx=len(self.state["captured"]);spec=self.plan["shots"][idx];stage=spec["stage"]
                group=[]
                for x in self.plan["shots"][idx:]:
                    if x["stage"]!=stage:break
                    group.append(x)
                    if stage=="cap":break
                self.state["stage"]=stage
                # Old interrupted runs deliberately retain their original
                # operator anchor contract. New runs opt in once on creation.
                auto_top=(stage=="cap" and self.state.get("auto_front_cap_v1") is True
                    and resume_anchor is None and not self.state.get("manual_top_fallback")
                    and (not self.plan["per_stage"]["bridge"] or self.plan.get("planner_options",{}).get("bridge_left_90") is True) and len(group)==1
                    and spec["optical_pitch"]==90 and spec["world_yaw"]==0 and front is not None)
                self.state["station"]=spec["id"]
                if auto_top:
                    try:front=self.capture_auto_cap(spec,front)
                    except Exception:
                        self.state["manual_top_fallback"]=True
                        raise
                    continue
                manual=stage in ("bridge","cap")
                if manual:
                    req=self.anchor_for(spec,group)
                    if resume_anchor is None:self.awaiting(spec,group)
                    require(resume_anchor==req,"Manual anchor does not match exact requested direction")
                    resume_anchor=None;self.state["anchor_required"]=None
                if stage=="cap":
                    # User physically aims at the pole; no automatic gimbal
                    # commands, album round trip or guessed optical pose.
                    self.stable_raw(2.25,label="Operator cap attitude")
                    self.shutter(spec,(spec["world_yaw"],spec["optical_pitch"]))
                    if len(self.state["captured"])==self.state["total"]:
                        raw,s=self.stable_raw(2.25,label="Verified ordinary cap attitude")
                        action="flip" if s["pocket"]["facing"]=="you" else "recenter"
                        self.state["phase"]="native-cap-return";self.persist("Native return after confirmed cap")
                        self.api.post("/api/gimbal",{"action":action},timeout=3)
                        front,_=self.stable_raw(2.25,predicate=lambda q,s:s["pocket"]["facing"]=="away"
                            and abs(q[0])<=REFERENCE_WINDOW and abs(q[1])<=REFERENCE_WINDOW,
                            transition=True,label="Native cap return front")
                        self.facing="away"
                else:
                    if stage=="rear":
                        require(front is not None,"No verified front reference for rear stage")
                        q=self.enter_rear(front);world=180.
                    else:
                        # Bridge acquires a new user-positioned reference.
                        q=front if front is not None and stage=="front" else self.front_ref(manual_turn=(stage=="bridge" and self.plan.get("planner_options",{}).get("bridge_left_90") is True))
                        world=0. if stage=="front" else req["world_yaw"]
                    self.set_anchor(stage,world,q)
                    if stage=="bridge":
                        require(all(abs(x["world_yaw"]-world)<=43. for x in group),
                                "Bridge spans multiple local anchors; narrow or split")
                    self.calibrate_axis("pan");self.calibrate_axis("tilt")
                    for x in group:
                        self.state["station"]=x["id"];self.state["phase"]="positioning"
                        self.persist("Positioning for "+x["id"])
                        pose,s=self.move(x["world_yaw"],x["optical_pitch"])
                        self.shutter(x,pose)
                    # Native transition only from validated ordinary attitude.
                    # Avoid a lengthy pulse-driven journey across both axes.
                    front=self.to_front(stage)
            # All confirmed shots share the original immutable gallery baseline.
            self.state["phase"]="final-download";self.persist("All planned shutters confirmed; starting final original download")
            preview_ok=True
            try:self.download()
            except PreviewRecovery:
                if self.state["completed"]!=self.state["total"] or self.state.get("pending_download"):raise
                preview_ok=False   # originals already independently verified
            self.state["state"]="complete";self.state["anchor_required"]=None
            if preview_ok:
                try:self.restore_exposure()
                except Exception as e:self.state["settings_restore_warning"]=str(e)
            else:self.state["settings_restore_warning"]="Preview abnormal; no settings or motor commands after final download"
            self.manifest()
            self.persist(("Capture finished" if not self.mock else "Mock complete; no originals")+
                         ("; preview recovery requires operator" if not preview_ok else ""))
            return 0
        except Anchor:return 3
        except (Exception,KeyboardInterrupt) as e:
            error=str(e) or type(e).__name__
            self.state["state"]="interrupted";self.state["manual_recovery_required"]=True
            if self.state.get("pending_shutter") is None:self.state["anchor_required"]=None
            # Never enter the album after motion/preview failure automatically.
            # Exact known-clean stops retain an explicit download/continue path.
            base=self.state.get("baseline")
            if (isinstance(e,Stop) and not isinstance(e,(Cancel,PreviewRecovery)) and not self.sticking
                and self.state.get("pending_shutter") is None and self.state.get("pending_download") is None
                and (error.startswith("Target not confirmed after settle") or error in
                     ("Requested target exceeds observed stopping margin","No dependable movement/readback; no blind retry","Gimbal response reversed; stopped"))):
                self.state["clean_recovery"]=True
            if (base and self.state.get("pending_shutter") is None and self.state.get("pending_download") is None
                and len(self.state["captured"])>base["start"]):
                self.state["saved_batch_retained"]=True
            self.manifest()
            self.persist(f"Stopped: {error}. Recorded photos retained; no automatic retry.")
            return 2 if isinstance(e,(Cancel,KeyboardInterrupt)) else 1
        finally:
            if self.sticking:
                with contextlib.suppress(Exception):self.release()

def confirmed_download(j):
    pending=j.get("pending_download");base=j.get("baseline")
    require(isinstance(pending,dict) and pending.get("transfer_confirmed") is True and isinstance(base,dict)
            and pending.get("from")==base.get("start")==j.get("completed"),
            "No confirmed local transfer to finish")
    floor=pending.get("queue_floor");items=pending.get("items")
    require(type(floor) is int and floor>=0 and isinstance(items,list)
            and len(items)==len(j["captured"])-j["completed"]>0,"Invalid confirmed transfer count")
    names=set();paths=set()
    old={tuple(k) for k in base["keys"]}
    for f in items:
        require(isinstance(f,dict),"Invalid transfer item")
        name=f.get("name");path=f.get("path");storage=f.get("storage");size=f.get("size")
        require(isinstance(name,str) and name==Path(name).name and "/" not in name and "\\" not in name
                and Path(name).suffix.lower() in (".jpg",".jpeg")
                and name.casefold() not in names and isinstance(path,str) and bool(path)
                and type(storage) in (int,str) and type(size) is int and size>0
                and (storage,path) not in old and (storage,path) not in paths,
                "Invalid confirmed original identity")
        names.add(name.casefold());paths.add((storage,path))
    if j.get("mode")=="capture":
        require(all(isinstance(pending.get(k),str) and Path(pending[k]).is_absolute()
                    for k in ("folder","destination")),"Invalid confirmed local folder")
    return items

def check_prefix(plan,j,mock=False,verify_local=False,allow_confirmed_download=False):
    require(j.get("schema")=="pocket360.sector-capture.v1"
            and j.get("mode")==("mock" if mock else "capture") and j.get("plan_sha256")==digest(plan),
            "Journal does not match original plan and mode")
    require(j["pending_shutter"] is None,"Uncertain shutter; do not retry")
    if j.get("pending_download") is not None:
        require(allow_confirmed_download,"Uncertain download; do not retry")
        confirmed_download(j)
    rows=j["captured"];files=j["verified"];n=len(rows);k=len(files);shots=plan["shots"]
    require(0<=k<=n<=len(shots)==j["total"] and k==j["completed"] and j.get("camera")
            and j.get("photo_settings") and j.get("initial_settings"),"Inconsistent recovery counters or camera/settings")
    seen=set()
    for i,r in enumerate(rows):
        x=shots[i]
        require((r["id"],r["stage"],r["planned_world_yaw"],r["planned_pitch"])==
                (x["id"],x["stage"],x["world_yaw"],x["optical_pitch"]) and r["id"] not in seen,"Captured prefix mismatch")
        seen.add(r["id"])
        if i>=k:continue
        f=files[i]
        require(all(f.get(key)==v for key,v in r.items()) and bool(f.get("mock"))==mock,"Verified prefix mismatch")
    b=j.get("baseline")
    require((b is None and k==n) or (isinstance(b,dict) and b.get("start")==k and isinstance(b.get("keys"),list) and b.get("stores")),
            "Missing or ambiguous gallery baseline")
    if n>k and j.get("batch_schedule")!="single-baseline":
        require(all(r["stage"]==j["stage"] for r in rows[k:]),"Mixed pending capture stages")
    names=set()
    if not mock and k:
        folder=Path(j["folder"]).resolve()
        require(folder.is_relative_to((TOOLS/"Photos").resolve()),"Unrecognized original folder")
        for f in files:
            name=f.get("name");size=f.get("size");sha=f.get("sha256")
            require(isinstance(name,str) and Path(name).name==name and name.casefold() not in names and
                    Path(name).suffix.lower() in (".jpg",".jpeg") and type(size) is int and size>0 and
                    isinstance(sha,str) and len(sha)==64,"Incomplete or duplicated local photo identity")
            names.add(name.casefold())
            if verify_local:
                path=folder/name
                require(path.resolve().parent==folder and not path.is_symlink() and path.is_file()
                        and path.stat().st_size==size,"Missing or changed original; not continuing")
                with path.open("rb") as fh:
                    require(hashlib.file_digest(fh,"sha256").hexdigest()==sha,"Original content changed; not continuing")
    return n-k

def check_recovery(plan,j,mock=False,verify_local=False):
    require(j.get("state")=="interrupted" and not j.get("anchor_required"),"Not an interrupted recoverable batch")
    n=check_prefix(plan,j,mock,verify_local,allow_confirmed_download=True)
    legacy="Stopped: Target not confirmed after settle. Recorded photos retained; no automatic retry."
    require(j.get("pending_download") is not None or j.get("clean_recovery") is True or j.get("message")==legacy or
            (n>0 and j.get("saved_batch_retained") is True) or
            (n==0 and j.get("message","").startswith("Stopped: Front reference precheck did not settle")),
            "Interruption is not a known clean stop or retained batch")
    require(n>0 or j["completed"]<j["total"],"No outstanding recovery")
    return n


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--plan",required=True,type=Path)
    p.add_argument("--run-dir",required=True,type=Path);p.add_argument("--cancel-file",required=True,type=Path)
    p.add_argument("--speed",type=float,default=35);p.add_argument("--execute",action="store_true")
    p.add_argument("--resume",action="store_true");p.add_argument("--anchor-world-yaw",type=float)
    p.add_argument("--anchor-optical-pitch",type=float)
    p.add_argument("--recover",choices=("download","continue"))
    a=p.parse_args()
    try:
        plan=read_plan(a.plan);admission=admit(plan)
        if not a.execute:print(json.dumps(admission));return 0
        require(nd(a.speed) and 1<=a.speed<=60,"Requested speed must be 1..60 deg/s")
        require(not a.cancel_file.exists(),"Task already cancelled")
        a.run_dir.mkdir(parents=True,exist_ok=True)
        state_path=a.run_dir/"state.json"
        core=runpy.run_path(str(TOOLS/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"))
        mutex=HERE/"camera-owner.lock"
        fd=os.open(mutex,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        try:
            os.write(fd,str(os.getpid()).encode());os.close(fd)
            c=Capture(core,core["LocalAPI"](),plan,a.run_dir,a.cancel_file,a.speed)
            resume=None
            if a.recover:
                require(not a.resume,"Cannot combine recovery and manual anchor confirmation")
                c.state=json.loads(state_path.read_text(encoding="utf-8"))
                return c.recover(a.recover)
            if a.resume:
                q=json.loads(state_path.read_text(encoding="utf-8"))
                require(q["state"]=="awaiting-anchor" and q.get("anchor_required") and q.get("baseline"),
                        "Only exact manual-anchor boundary may resume")
                check_prefix(plan,q,verify_local=True)
                require(q["baseline"]["start"]==q["completed"] and len(q["captured"])<q["total"],
                        "Manual anchor journal identity mismatch")
                c.state=q;c.state.setdefault("phase","resume");c.state.setdefault("references",[])
                resume={"stage":q["anchor_required"]["stage"],
                          "world_yaw":a.anchor_world_yaw,"optical_pitch":a.anchor_optical_pitch}
                require(resume==q["anchor_required"],"Confirmed anchor differs")
            else:require(not state_path.exists(),"Run directory already used; never overwrite")
            return c.run(resume)
        finally:
            mutex.unlink()
    except (Stop,ValueError,OSError,KeyError) as exc:
        print(json.dumps({"state":"interrupted","message":str(exc)}),flush=True);return 1
if __name__=="__main__":raise SystemExit(main())

