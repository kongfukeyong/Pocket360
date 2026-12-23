"""Conservative manual pan, pitch and recenter for the local dashboard.
No real action by default; normal application only, no discovery or capture."""
import argparse, contextlib, io, json, runpy, time
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
core=runpy.run_path(str(ROOT/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"))
Sweep=core["Sweep"];Abort=core["Abort"]

def execute(api,kind,profile=None,clock=time.monotonic,sleep=time.sleep):
    if kind not in ("pitch_up","pitch_down","pan_left","pan_right","recenter"):
        raise Abort("Unknown manual action.")
    if kind=="recenter":
        # Automatic recenter remains the previously guarded angle-aware path.
        ctl=Sweep(api,clock,sleep,verbose=True)
        ctl.phase="manual-preflight"
        a,b,m,s=ctl.status()
        if m not in ("follow","direction_lock") or abs(a)>25 or abs(b)>15:
            raise Abort("Start near forward in Follow / Direction Lock, with safe clearance.")
        ctl.mode=m
        result=ctl.recenter(force=True)
        return {"pan":result[0],"tilt":result[1],"action":kind}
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
                elif self.scenario=="hot":s["battery"]["temp"]=52
                elif self.scenario=="low":s["battery"]["percent"]=29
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
    print("MANUAL MOCK PASS no angle dependency, direction/neutral, offline/thermal/busy/dropped/send failure, no real camera calls.")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--run",choices=("pitch_up","pitch_down","pan_left","pan_right","recenter"))
    p.add_argument("--profile")
    p.add_argument("--self-test",action="store_true")
    a=p.parse_args()
    if a.self_test:self_test();return
    if not a.run:print("DRY RUN: no camera access");return
    profile=None  # ordinary directional control does not use calibration
    try:print("MANUAL RESULT",json.dumps(execute(core["LocalAPI"](),a.run,profile),ensure_ascii=False),flush=True)
    except Exception as e:print("STOPPED:",str(e),flush=True);raise SystemExit(1)
if __name__=="__main__":main()
