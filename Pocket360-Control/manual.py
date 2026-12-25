"""Conservative manual pan, pitch and recenter for the local dashboard.
No real action by default; normal application only, no discovery or capture."""
import argparse, contextlib, io, json, runpy, time
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
core=runpy.run_path(str(ROOT/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"))
Sweep=core["Sweep"];Abort=core["Abort"]

def execute(api,kind,profile=None,clock=time.monotonic,sleep=time.sleep):
    if kind not in ("pitch_up","pitch_down","pan_left","pan_right","recenter","flip"):
        raise Abort("Unknown manual action.")
    if kind=="recenter":
        # Manual button uses exactly the existing guarded firmware recenter.
        ctl=Sweep(api,clock,sleep,verbose=True)
        ctl.phase="manual-preflight"
        a,b,m,s=ctl.status()
        reason=core["manual_recenter_reason"](s)
        if reason:raise Abort(reason)
        ctl.mode=m
        def return_window(pose):
            if abs(pose[0])>50 or abs(pose[1])>45:raise Abort("原生回中前姿态变化")
        ctl.stable(2.25,inspect=return_window)
        # The real native recenter settled at (0.1,-1.6). A stable small
        # firmware reference is valid; do not impose a theoretical zero.
        # Keep the same guarded start, one standard native request, and
        # fresh identity/pose checks. Never retry an ambiguous command.
        api.post("/api/gimbal",{"action":"recenter"},timeout=3)
        ctl.phase="manual-recenter-feedback"
        deadline=clock()+15;anchor=None;since=None;count=0;last=None
        while clock()<deadline:
            a,b,_,_=ctl.status();last=(a,b)
            if max(abs(a),abs(b))>3.:
                anchor=None;since=None;count=0
            elif anchor is None or max(abs(a-anchor[0]),abs(b-anchor[1]))>.5:
                anchor=(a,b);since=clock();count=1
            else:
                count+=1
                if count>=5 and clock()-since>=2.25:
                    return {"pan":a,"tilt":b,"action":kind,"mode":"native-recenter",
                            "reference":"measured-stable"}
            sleep(.25)
        raise Abort(f"Native recenter did not reach a stable near-center reference; last={last}")
    if kind=="flip":
        # A deliberate button press, never part of automated capture or probe.
        s=api.call("/api/status",timeout=3)
        reason=core["manual_flip_reason"](s)
        if reason:raise Abort(reason)
        p=s["pocket"];address=s["active"]["address"];mode=p["gimbal"]["mode"]
        facing=p["facing"];expected="you" if facing=="away" else "away"
        # The native facing and mode reports have a two-second cache.
        # Require a continuous valid state before issuing the one command.
        start=clock();samples=1
        anchor=(p["gimbal"].get("pan"),p["gimbal"].get("tilt"))
        while clock()-start<2.25 or samples<5:
            sleep(.25);pre=api.call("/api/status",timeout=3);pp=pre.get("pocket") or {};gg=pp.get("gimbal") or {}
            reason=core["manual_flip_reason"](pre)
            if reason or (pre.get("active") or {}).get("address")!=address or pp.get("facing")!=facing or gg.get("mode")!=mode:
                raise Abort(reason or "180°前朝向或模式发生变化")
            if facing=="away" and any(abs(x-y)>.5 for x,y in zip((gg.get("pan"),gg.get("tilt")),anchor)):
                raise Abort("180°前云台姿态不稳定")
            samples+=1
        # Standard firmware flip is one command, not a held stick. ACK
        # ambiguity means no retry. Numeric Euler angles are not trusted while
        # transitioning through selfie or a wrap.
        api.post("/api/gimbal",{"action":"flip"},timeout=3)
        end=clock()+15;since=None;samples=0
        while clock()<end:
            after=api.call("/api/status",timeout=3)
            if (after.get("active") or {}).get("address")!=address:raise Abort("相机连接已改变")
            reason=core["manual_nudge_reason"](after)
            if reason and reason!="等待鲜活连接状态":raise Abort(reason)
            pp=after.get("pocket") or {};g=pp.get("gimbal") or {}
            if g.get("mode") is not None and g.get("mode")!=mode:raise Abort("原生180°期间云台模式改变")
            if not reason and pp.get("facing")==expected and g.get("mode")==mode:
                if since is None:since=clock();samples=1
                else:
                    samples+=1
                    if samples>=5 and clock()-since>=2.25:
                        return {"action":"flip","facing":expected,"mode":"native-flip"}
            else:since=None;samples=0
            sleep(.25)
        raise Abort("原生180°朝向未稳定确认；不自动重试。")
    # User-requested ordinary stick nudge, same direction semantics as the
    # normal unmirrored Osmo Client joystick. No angle or speed calibration.
    s=api.call("/api/status",timeout=3)
    reason=core["manual_nudge_reason"](s)
    if reason:raise Abort(reason)
    address=s["active"]["address"]
    axis="tilt" if kind.startswith("pitch") else "pan"
    direction=1 if kind in ("pitch_up","pan_right") else -1
    payload={"pan":0.,"tilt":0.};payload[axis]=direction*.25
    started=clock()
    try:
        api.post("/api/gimbal/stick",payload,timeout=core["MOTION_TIMEOUT"])
        # Never renew a short press, even if a response arrives late.
        sleep(max(0.,started+.15-clock()))
    finally:
        # If the link has dropped, a release attempt still occurs; the
        # upstream known 0.5s watchdog is the independent final stop.
        api.post("/api/gimbal/stick",{"pan":0.,"tilt":0.},timeout=1)
    # Do not interpret angle data. Verify link and same device after release.
    after=api.call("/api/status",timeout=3)
    reason=core["manual_nudge_reason"](after)
    if reason or (after.get("active") or {}).get("address")!=address:
        raise Abort(reason or "相机连接已改变")
    return {"axis":axis,"action":kind,"mode":"short-nudge","release":True}

def self_test():
    class Observed(core["Fake"]):
        def __init__(self,*args,scenario=None,**kwargs):
            super().__init__(*args,**kwargs);self.scenario=scenario;self.commands=[]
        def call(self,p,timeout=3):
            s=super().call(p,timeout)
            if p=="/api/status":
                g=s["pocket"]["gimbal"]
                if self.scenario=="unknown":g.pop("pan",None);g.pop("tilt",None)
                elif self.scenario=="mismatch":g.update(pan=179.,tilt=-179.)
                elif self.scenario=="offline":s["connected"]=False
                elif self.scenario=="hot":s["battery"]["temp"]=55
                elif self.scenario=="low":s["battery"]["percent"]=19
                elif self.scenario=="busy":s["record"]["state"]="recording"
                elif self.scenario=="dropped" and self.commands:s["connected"]=False
            return s
        def post(self,p,payload=None,timeout=3):
            if p=="/api/gimbal/stick":self.commands.append(dict(payload))
            v=super().post(p,payload,timeout)
            if self.scenario=="send-failure" and p=="/api/gimbal/stick" and any(payload.values()):
                raise OSError("mock interrupted send")
            return v
    expected={"pitch_up":{"pan":0.,"tilt":.25},"pitch_down":{"pan":0.,"tilt":-.25},
              "pan_left":{"pan":-.25,"tilt":0.},"pan_right":{"pan":.25,"tilt":0.}}
    for sign in (1,-1):
        for scenario in ("unknown","mismatch",None):
            for action,payload in expected.items():
                f=Observed(pan_sign=sign,tilt_sign=sign,scenario=scenario)
                v=execute(f,action,None,f.clock,f.sleep)
                assert f.commands==[payload,{"pan":0.,"tilt":0.}] and v["release"]
                assert not any(f.stick) and f.shot_count==0 and f.max_hold<=.16
        f=Observed(pan_sign=sign,tilt_sign=sign)
        with contextlib.redirect_stdout(io.StringIO()):v=execute(f,"recenter",None,f.clock,f.sleep)
        assert abs(v["pan"])<=1.5 and abs(v["tilt"])<=1.5
    for scenario in ("offline","hot","low","busy","dropped","send-failure"):
        f=Observed(scenario=scenario)
        try:execute(f,"pan_right",None,f.clock,f.sleep)
        except (Abort,OSError):
            assert not any(f.stick) and f.shot_count==0
            if scenario in ("dropped","send-failure"):assert f.commands[-1]=={"pan":0.,"tilt":0.}
            else:assert not f.commands
        else:raise AssertionError(scenario)
    # Native recenter from the independently tested end window, not limited
    # by the narrower automatic capture start UI.
    f=Observed();f.pose=[44.,1.]
    with contextlib.redirect_stdout(io.StringIO()):v=execute(f,"recenter",None,f.clock,f.sleep)
    assert f.recent_count==1 and not f.commands and max(abs(v["pan"]),abs(v["tilt"]))<=1.5
    class FlipFake(Observed):
        def __init__(self,facing="away",fault=None):
            super().__init__();self.facing=facing;self.fault2=fault;self.flips=0;self.at=None;self.initial_facing=facing
            if facing=="you":self.pose=[179.,-179.]
        def call(self,p,timeout=3):
            s=super().call(p,timeout)
            if p=="/api/status":
                if self.at is not None and self.t-self.at>=.8 and self.fault2!="stuck":
                    self.facing="you" if self.initial_facing=="away" else "away"
                    s["pocket"]["gimbal"].update(pan=179. if self.facing=="you" else 0.,tilt=-179. if self.facing=="you" else 0.)
                s["pocket"]["facing"]=self.facing
                if self.fault2=="mode":s["pocket"]["gimbal"]["mode"]="fpv"
                if self.fault2=="disconnect" and self.flips:s["connected"]=False
                if self.fault2=="identity" and self.flips:s["active"]["address"]="changed"
                if self.fault2=="stale" and self.flips:s["fresh"]=False
            return s
        def post(self,p,payload=None,timeout=3):
            if p=="/api/gimbal" and payload=={"action":"flip"}:
                self.flips+=1;self.at=self.t
                if self.fault2=="ack":raise OSError("ambiguous native flip acknowledgement")
                return {"ok":True}
            return super().post(p,payload,timeout)
    for initial in ("away","you"):
        f=FlipFake(initial)
        v=execute(f,"flip",None,f.clock,f.sleep)
        assert f.flips==1 and not f.commands and v["facing"]!=initial and f.t-f.at>=3.0
    for facing,fault,commands in ((None,None,0),("away","mode",0),("away","disconnect",1),
                                  ("away","identity",1),("away","ack",1),("away","stuck",1),("away","stale",1)):
        f=FlipFake(facing,fault)
        try:execute(f,"flip",None,f.clock,f.sleep)
        except (Abort,OSError):assert f.flips==commands and not f.commands
        else:raise AssertionError((facing,fault))
    print("MANUAL MOCK PASS native directions/recenter/180 both ways, facing/mode/cache/failure guards; no real camera calls.")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--run",choices=("pitch_up","pitch_down","pan_left","pan_right","recenter","flip"))
    p.add_argument("--profile")
    p.add_argument("--self-test",action="store_true")
    a=p.parse_args()
    if a.self_test:self_test();return
    if not a.run:print("DRY RUN: no camera access");return
    profile=None  # ordinary directional control does not use calibration
    try:print("MANUAL RESULT",json.dumps(execute(core["LocalAPI"](),a.run,profile),ensure_ascii=False),flush=True)
    except Exception as e:print("STOPPED:",str(e),flush=True);raise SystemExit(1)
if __name__=="__main__":main()
