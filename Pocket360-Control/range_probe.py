"""Pocket 4 attitude range probe: explicit operator start, no shutter or gallery.
The status angles are reported attitude, NOT certified raw motor coordinates.
Never test past the controller's yaw-mirroring / Euler-fold boundaries.
"""
import argparse, json, math, time, sys, contextlib, io, runpy
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler

LIMITS=((-235.,58.),(-120.,70.))
# Stop well before the known 165-deg stick remapping and +/-90 Euler fold.
FEEDBACK_LIMITS=((-150.,55.),(-75.,65.))
WATCHDOG=.65
GAIN=.25
PULSE=.12
MAX_PULSE=.25
MAX_STEP=8.
TOL=2.
# Standard Osmo Client gimbal() drops readings once its own cache is >=2s.
# HTTP request times measure only our observation interval, not sensor time.
CACHE_WINDOW=2.25
MAX_HTTP=.25
MAX_RATE=45.  # conservative bound for this previously exercised slow gain
MAX_DURATION=480
AXES=("pan","tilt")

class Abort(RuntimeError): pass
class Partial(Abort): pass

class Progress:
    """Quantized pose readback: isolated small forward changes are valid.
    Never extend pulse length for weak/frozen/reverse feedback."""
    def __init__(self):
        self.window=[];self.quiet=0;self.good=0;self.reverse=0.
    def add(self,forward):
        if forward < -.35-1e-8:raise Abort("Movement opposite to measured sign")
        if forward < -.10-1e-8:
            self.reverse+=-forward;self.good=0
            if self.reverse>=.35-1e-8:raise Abort("Repeated reverse displacement")
        elif forward>.10+1e-8:
            self.reverse=0.;self.good+=1
        else:self.good=0
        self.quiet=self.quiet+1 if forward<=.10+1e-8 else 0
        self.window=(self.window+[forward])[-4:]
        if self.quiet>=2 or (len(self.window)==4 and sum(self.window)<.55-1e-8):
            raise Abort("No useful cumulative reported displacement after settled short pulses")
    def duration(self,remaining,upper):
        if self.good<3 or len(self.window)<3 or sum(self.window[-3:])<.60 or remaining<4:return PULSE
        return max(PULSE,min(MAX_PULSE,MAX_STEP/(max(upper,20)*1.25)))

class LocalAPI:
    def __init__(self):
        self.opener=build_opener(ProxyHandler({}))
    def call(self,endpoint,payload=None,timeout=MAX_HTTP):
        req=Request("http://127.0.0.1:8091"+endpoint,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type":"application/json","Cache-Control":"no-cache"})
        with self.opener.open(req,timeout=timeout) as response:
            return json.load(response)
    def post(self,endpoint,payload,timeout=MAX_HTTP):
        r=self.call(endpoint,payload,timeout)
        if r.get("ok") is not True:raise Abort("Command not acknowledged")
        return r

class Probe:
    def __init__(self,api,target,cancel=lambda:False,clock=time.monotonic,sleep=time.sleep,emit=None):
        if len(target)!=2 or any(type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi for v,(lo,hi) in zip(target,LIMITS)):
            raise ValueError("Invalid requested planning coordinates")
        self.api=api;self.target=tuple(target);self.cancel=cancel;self.now=clock;self.sleep=sleep
        self.emit=emit or (lambda x: print(json.dumps(x,ensure_ascii=False),flush=True))
        self.started=clock();self.addr=None;self.mode=None;self.pose=None;self.stable_pose=None
        self.commanded=False; self.signs={};self.upper={};self.path=[];self.initial=True
    def log(self,phase,**kv):
        self.emit(dict(phase=phase,elapsed_s=round(self.now()-self.started,2),**kv))
    def check(self):
        if self.cancel():raise Abort("Operator cancelled")
        if self.now()-self.started>MAX_DURATION:raise Abort("Range probe deadline exceeded")
    def sample(self):
        self.check()
        before=self.now()
        s=self.api.call("/api/status",timeout=MAX_HTTP)
        self.check()
        if self.now()-before>MAX_HTTP:raise Abort("Delayed camera status")
        p=s.get("pocket") or {};g=p.get("gimbal") or {};r=s.get("record") or {}
        b=s.get("battery") or {};a=(s.get("active") or {}).get("address")
        values=(b.get("percent"),b.get("temp"),s.get("video_age"),g.get("pan"),g.get("tilt"))
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in values):
            raise Abort("Missing/unusable reported attitude or camera status")
        pct,temp,vid,y,t=values
        if s.get("connected") is not True or s.get("stage")!="on" or s.get("fresh") is not True or not a or self.addr not in (None,a):
            raise Abort("Camera disconnected, changed or stale")
        if p.get("model_id")!=33 or p.get("facing")!="away" or p.get("zoom")!=1. or s.get("capture_mode_name")!="Photo" or not s.get("photo_mode"):
            raise Abort("Expected forward-facing Pocket 4 at Photo 1x")
        if g.get("mode") not in ("follow","direction_lock") or self.mode not in (None,g.get("mode")):
            raise Abort("Gimbal mode changed")
        if s.get("playback") or s.get("media_mode") or s.get("media_state")=="listing" or s.get("downloads_active") or r.get("state")!="idle" or r.get("storing") or r.get("photo_busy") or not 0<=vid<=2:
            raise Abort("Camera busy or no fresh preview")
        if not 20<=pct<=100 or not 0<=temp<55:raise Abort("Battery/thermal stop")
        self.initial=False;self.addr=a;self.mode=g.get("mode")
        pose=(float(y),float(t))
        if any(not lo<=v<=hi for v,(lo,hi) in zip(pose,FEEDBACK_LIMITS)):raise Abort("Attitude entered ambiguous or out-of-feedback region")
        if self.pose is not None and any(abs(v-old)>MAX_STEP+.5 for v,old in zip(pose,self.pose)):
            raise Abort("Attitude jumped/wrapped/folded or moved too far")
        self.pose=pose
        return pose
    def stable(self,inspect=None):
        """No independent attitude timestamp in standard Osmo. Require an
        uninterrupted stable observation window exceeding its 2s cache.
        This proves a valid *reported* pose, not the physical motor position.
        Never synthesize timestamps/sequences or renew a stick before settling."""
        first=self.sample();anchor=first;since=self.now();end=since+7
        n=1
        if inspect is not None:inspect(first)
        while self.now()<end:
            self.sleep(.12);pos=self.sample()
            if inspect is not None:inspect(pos)
            if any(abs(x-y)>.5 for x,y in zip(pos,anchor)):anchor=pos;since=self.now();n=1
            else:
                n+=1
                if n>=5 and self.now()-since>=CACHE_WINDOW:
                    self.stable_pose=pos
                    return pos
        raise Abort("Reported attitude did not settle over the standard cache window")
    def confirm_stable(self):
        if self.stable_pose is None:return self.stable()
        p=self.sample()
        if any(abs(x-y)>.5 for x,y in zip(p,self.stable_pose)):
            raise Abort("Reported attitude changed after confirmed settle")
        return p
    def zero(self):
        self.api.post("/api/gimbal/stick",{"pan":0.,"tilt":0.},timeout=.40)
    def reserve(self,axis,direction,pose,upper):
        lo,hi=FEEDBACK_LIMITS[axis]
        remaining=hi-pose[axis] if direction>0 else pose[axis]-lo
        # includes controller's 0.5-second release watchdog and uncertainty
        return remaining-(upper*WATCHDOG+3.)
    def pulse(self,axis,command,direction,target,upper,duration=PULSE):
        if not PULSE<=duration<=MAX_PULSE:raise Abort("Invalid short-pulse duration")
        start=self.confirm_stable()
        dirs=(-1,1) if direction is None else (direction,)
        if any(self.reserve(axis,d,start,upper)<0 for d in dirs):raise Partial("Stopping reserve prevents another pulse")
        payload={"pan":0.,"tilt":0.};payload[AXES[axis]]=command
        self.check();self.commanded=True;when=self.now();self.stable_pose=None
        try:
            self.api.post("/api/gimbal/stick",payload)
            # No renewal; bounded pulse then explicit zero even on cancellation.
            self.sleep(duration);self.check()
        finally:
            self.zero()
        self.sleep(.12)
        def inspect(pos):
            delta=pos[axis]-start[axis]
            if abs(pos[1-axis]-start[1-axis])>1.5:raise Abort("Cross-axis drift")
            if abs(delta)>MAX_STEP:raise Abort("Pulse excursion too large")
            if direction is not None and delta*direction<-.35:raise Abort("Movement opposite to measured sign")
            if target is not None and (target-pos[axis])*direction<-TOL:raise Abort("Target overshot")
        stop=self.stable(inspect);delta=stop[axis]-start[axis]
        effective=abs(delta)/max(duration,self.now()-when)
        # commanded estimate includes coast; reject unexpected response rather than
        # assuming linear gain; no direct firmware speed telemetry.
        estimate=abs(delta)/duration
        if estimate>MAX_RATE:raise Abort("Unexpected slow-gain response; rate estimate exceeds tested cap")
        self.path.append([round(v,2) for v in stop])
        self.log("range-pulse",axis=AXES[axis],from_deg=start,to_deg=stop,commanded_rate_estimate=round(estimate,2),displacement_deg=round(delta,3),command_s=duration)
        return delta,estimate,effective
    def calibrate_axis(self,axis):
        sense=0;total=0.;estimates=[]
        # Two consistent moving samples near center, up to three short pulses.
        for _ in range(3):
            delta,estimate,_=self.pulse(axis,GAIN,sense or None,None,MAX_RATE)
            estimates.append(estimate)
            if abs(delta)>.10+1e-8:
                sign=1 if delta>0 else -1
                if sense and sign!=sense:raise Abort("Calibration direction is inconsistent")
                sense=sign
                total+=abs(delta)
                if total>=.45 and len(estimates)>=2 and sum(e>0.9 for e in estimates)>=2:break
        else:raise Abort("Calibration could not confirm cumulative direction and movement")
        self.signs[axis]=sense
        self.upper[axis]=max(20.,max(estimates)*2.0)
        if self.upper[axis]>MAX_RATE:raise Abort("Slow-gain calibration leaves insufficient margin")
    def travel(self,target,reverse=False):
        for axis in ((1,0) if reverse else (0,1)):
            goal=target[axis]
            if axis not in self.signs:continue
            progress=Progress();direction_before=None
            for _ in range(160):
                pose=self.confirm_stable();error=goal-pose[axis]
                if abs(error)<=TOL:break
                direction=1 if error>0 else -1
                if direction_before not in (None,direction):raise Abort("Direction changed before reaching target")
                direction_before=direction
                duration=progress.duration(abs(error),self.upper[axis])
                delta,estimate,_=self.pulse(axis,GAIN*self.signs[axis]*direction,direction,goal,self.upper[axis],duration=duration)
                progress.add(delta*direction)
                self.upper[axis]=max(self.upper[axis],estimate*2.0)
                if self.upper[axis]>MAX_RATE:raise Abort("Response changed beyond measured bound")
            else:raise Abort("Pulse count limit reached")
    def native_return(self,center):
        # Only a confirmed ordinary, forward pose within the independently
        # exercised capture recenter window. Outside it, do not extrapolate
        # the raw mechanical coordinate mapping or invent a reverse path.
        pose=self.confirm_stable()
        if (abs(pose[0])>50 or abs(pose[1])>45 or
            abs(pose[0]-center[0])>50 or abs(pose[1]-center[1])>45):
            return False,"超出已验证原生回中范围；已停止，请检查相机"
        self.check()
        core=runpy.run_path(str(Path(__file__).resolve().parent.parent/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"))
        probe=self
        class Guarded:
            def call(self,*args,**kwargs):
                probe.check();res=probe.api.call(*args,**kwargs);probe.check()
                if args and args[0]=="/api/status" and (res.get("active") or {}).get("address")==probe.addr:
                    g=(res.get("pocket") or {}).get("gimbal") or {}
                    v=(g.get("pan"),g.get("tilt"))
                    if all(type(x) in (int,float) and math.isfinite(x) for x in v):probe.pose=v
                return res
            def post(self,*args,**kwargs):
                probe.check();res=probe.api.post(*args,**kwargs);probe.check();return res
        ctl=core["Sweep"](Guarded(),self.now,self.sleep,verbose=False)
        ctl.center,ctl.tilt=center;ctl.address=self.addr;ctl.mode=self.mode
        self.log("native-return-start",pose=pose)
        self.commanded=True
        ctl.recenter(end=True)
        def centered(v):
            if max(map(abs,v))>1.5:raise Abort("原生回中未保持稳定")
        final=ctl.stable(2.25,inspect=centered)
        self.pose=self.stable_pose=final
        self.path.append([round(x,2) for x in final])
        self.log("native-return-verified",pose=final)
        return True,"原生回中已跨缓存复核"

    def run(self,return_center=False):
        target_pose=None;returned=False;boundary_pose=None;center=None;return_reason=None
        status="complete";reason="Reached target in reported attitude only (raw mechanical mapping unverified)"
        try:
            a,b=self.stable()
            if abs(a)>30 or abs(b)>15:raise Abort("Manually recenter near forward pose before starting")
            if abs(a)>1.5 or abs(b)>1.5:
                self.log("range-recenter")
                self.check();self.commanded=True;self.stable_pose=None
                self.api.post("/api/gimbal",{"action":"recenter"},timeout=2.)
                # Existing firmware recenter has no instant-cancel guarantee;
                # read continuously and never issue an additional move on failure.
                end=self.now()+12
                while self.now()<end:
                    self.sleep(.10)
                    pose=self.sample()
                    if max(map(abs,pose))<=1.5:break
                else:raise Abort("Recenter did not reach forward attitude")
            center=self.stable()
            if max(map(abs,center))>1.5:raise Abort("Forward origin was not established")
            self.path.append(list(center));self.log("range-center",pose=center)
            # Independent signs are established only near center. Each actual
            # pulse subsequently verifies sign, pose and held other axis.
            for axis,target in enumerate(self.target):
                if abs(target-center[axis])<=TOL:continue
                self.log("range-calibration",axis=AXES[axis])
                self.calibrate_axis(axis)
            self.travel(self.target)
            target_pose=self.confirm_stable()
            if any(abs(x-y)>TOL for x,y in zip(target_pose,self.target)):raise Abort("Combined target drifted outside tolerance")
            self.log("range-target-confirmed",pose=target_pose)
            if return_center:
                returned,return_reason=self.native_return(center)
        except Partial as exc:
            status="partial";reason=str(exc)
            # Partial only arises before the next pulse at the software
            # reserve boundary, not from a stalled motor or lost response.
            # An ordinary verified pose may use the same native return.
            try:
                boundary_pose=self.confirm_stable()
                if return_center and center is not None:
                    returned,return_reason=self.native_return(center)
            except (Exception,KeyboardInterrupt) as recovery:
                status="stopped";reason+="; native return stopped: "+str(recovery)
        except (Exception,KeyboardInterrupt) as exc:
            status="stopped";reason=str(exc)
        finally:
            if self.commanded:
                try:self.zero()
                except Exception:
                    status="stopped";reason+="; release ACK unavailable, controller watchdog remains active"
        result=dict(status=status,reason=reason,requested=list(self.target),last_reported=self.pose,target_reported=target_pose,
                    boundary_reported=boundary_pose,returned=returned,return_method="native" if returned else None,
                    return_reason=return_reason,verified_path=self.path,
                    raw_mapping_verified=False,telemetry="standard Osmo attitude; no independent sensor timestamp",photos=0,signs={AXES[k]:v for k,v in self.signs.items()})
        self.log("range-result",**result)
        return result

class Fake:
    def __init__(self,fault=None):
        self.t=0.;self.pose=[0.,0.];self.stick=[0.,0.];self.seq=0;self.count=0;self.fault=fault;self.zero_count=0;self.history=[(0.,(0.,0.))]
    def now(self):return self.t
    def sleep(self,s):
        self.t+=s
        for i,v in enumerate(self.stick):self.pose[i]+=v*65*s
        self.history.append((self.t,tuple(self.pose)))
    def call(self,e,timeout=None):
        assert e=="/api/status"
        self.seq+=self.fault!="frozen"
        if self.fault=="latency": self.t+=.3
        reported=tuple(self.pose)
        if self.fault=="frozen":reported=(0.,0.)
        if self.fault=="cache-delay":
            reported=next((p for t,p in reversed(self.history) if t<=self.t-1.75),(0.,0.))
        g=dict(pan=reported[0],tilt=reported[1],mode="follow")
        if self.fault=="stale":g={}
        if self.count>2 and self.fault=="wrap":g["pan"]+=360
        if self.count>2 and self.fault=="fold":g["tilt"]+=90
        if self.count>2 and self.fault=="cross":g["tilt"]+=4
        return dict(pocket=dict(model_id=33,facing="you" if self.count>2 and self.fault=="selfie" else "away",zoom=1.,gimbal=g),
             connected=not(self.count>2 and self.fault=="disconnect"),stage="on",fresh=True,video_age=.01,
             active={"address":"mock"},photo_mode=True,capture_mode_name="Photo",battery={"percent":80,"temp":56 if self.count>2 and self.fault=="hot" else 35},record={"state":"idle"})
    def post(self,e,payload,timeout=None):
        if e=="/api/gimbal":
            assert payload=={"action":"recenter"};self.pose=[0.,0.]
        else:
            assert e=="/api/gimbal/stick"
            self.stick=[payload["pan"],payload["tilt"]]
            if any(self.stick):
                self.count+=1
                if self.count>2 and self.fault=="opposite":self.stick=[-v for v in self.stick]
            else:self.zero_count+=1
        return {"ok":True}

def self_test():
    for fault,expected,target in [(None,"complete",(-12,8)),("cache-delay","complete",(-12,8)),(None,"partial",(-235,-120)),("stale","stopped",(10,0)),("frozen","stopped",(10,0)),("latency","stopped",(10,0)),("wrap","stopped",(-20,0)),("fold","stopped",(-20,0)),("cross","stopped",(-20,0)),("selfie","stopped",(-20,0)),("disconnect","stopped",(-20,0)),("hot","stopped",(-20,0)),("opposite","stopped",(-20,0)),("cancel","stopped",(-20,0))]:
        fake=Fake(fault)
        result=Probe(fake,target,cancel=lambda:fault=="cancel" and fake.count>2,clock=fake.now,sleep=fake.sleep,emit=lambda x:None).run()
        assert result["status"]==expected,(fault,result)
        assert not any(fake.stick) and result["photos"]==0
        print(fault or "normal",expected,"PASS",result["reason"])
    class SmallStep(Fake):
        def sleep(self,seconds):
            self.t+=seconds
            for i,v in enumerate(self.stick):
                self.pose[i]+=v*10*seconds
            self.history.append((self.t,tuple(self.pose)))
    f=SmallStep()
    result=Probe(f,(10,0),clock=f.now,sleep=f.sleep,emit=lambda x:None).run(return_center=True)
    assert result["status"]=="complete" and result["returned"] and abs(result["target_reported"][0]-10)<=TOL and not any(f.stick),result
    tracker=Progress()
    for x in (.3,.5,.3,.1,.25,.3):tracker.add(x)
    for steps in ((0.,0.),(-.2,-.2),(.12,.12,.12,.12)):
        tracker=Progress()
        try:
            for x in steps:tracker.add(x)
        except Abort:pass
        else:raise AssertionError("Expected accumulated progress stop "+str(steps))
    print("Small 0.3-degree steps and verified return PASS; frozen/reverse/cumulative-stall stopped")
    class NativeFake(Fake):
        def __init__(self,fault=None):super().__init__(fault);self.native=0
        def post(self,e,payload,timeout=None):
            if e=="/api/gimbal" and payload=={"action":"recenter"}:
                self.native+=1
                if self.fault=="native-failure":raise Abort("mock native ACK unavailable")
            return super().post(e,payload,timeout)
    for target in ((10,0),(50,0)):
        f=NativeFake();v=Probe(f,target,clock=f.now,sleep=f.sleep,emit=lambda x:None).run(return_center=True)
        assert v["status"] in ("complete","partial") and v["returned"] and v["return_method"]=="native" and f.native==1 and not any(f.stick),v
    f=NativeFake("native-failure");v=Probe(f,(10,0),clock=f.now,sleep=f.sleep,emit=lambda x:None).run(return_center=True)
    assert v["status"]=="stopped" and not v["returned"] and f.native==1 and not any(f.stick),v
    f=NativeFake("disconnect");v=Probe(f,(10,0),clock=f.now,sleep=f.sleep,emit=lambda x:None).run(return_center=True)
    assert v["status"]=="stopped" and f.native==0 and not any(f.stick),v
    f=NativeFake();v=Probe(f,(-235,0),clock=f.now,sleep=f.sleep,emit=lambda x:None).run(return_center=True)
    assert v["status"]=="partial" and not v["returned"] and v["return_reason"] and f.native==0 and not any(f.stick),v
    print("Native return PASS successful/known reserve, no blind return on fault/outside tested window.")
    print("RANGE PROBE SELF TEST PASS: zero hardware calls")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target",type=float,nargs=2,metavar=("PAN","TILT"))
    parser.add_argument("--cancel-file",type=Path)
    parser.add_argument("--report",type=Path)
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--return-center",action="store_true",help="After verified arrival/reserve stop only, use normal native recenter within its tested window; never after a fault")
    a=parser.parse_args()
    if a.self_test:self_test();return 0
    if a.target is None or a.cancel_file is None or a.report is None:parser.error("Explicit target, cancellation path and report required")
    if a.report.exists():parser.error("Report already exists")
    r=Probe(LocalAPI(),a.target,cancel=a.cancel_file.exists).run(return_center=a.return_center)
    with a.report.open("x",encoding="utf-8") as f:json.dump(r,f,ensure_ascii=False,indent=2)
    return 0 if r["status"] in ("complete","partial") else 1
if __name__=="__main__":raise SystemExit(main())
