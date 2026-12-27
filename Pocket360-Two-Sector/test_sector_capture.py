"""Entirely in-process model; never uses LocalAPI or physical photos."""
import contextlib, io, json, tempfile, unittest
from pathlib import Path
from sector_capture import Capture,admit,wrap
from common import PROFILE_HASH,EXPOSURE
from plan_import import validate_plan

class MockSweep:
    # Same interfaces as production Sweep.check_thermal and gallery, with no network.
    def __init__(self,api,clock,sleep,verbose=False):
        self.api=api;self.clock=clock;self.sleep=sleep
    def check_thermal(self,s):
        if not s["connected"] or s["battery"]["temp"]>=55:raise RuntimeError("thermal or connection lost")
    def thermal_poll(self):self.check_thermal(self.api.call("/api/status",timeout=3))
    @staticmethod
    def key(f):return f["storage"],f["path"]
    def gallery(self):
        self.thermal_poll();old=self.api.call("/api/media")
        self.api.post("/api/media/refresh")
        cur=self.api.call("/api/media")
        assert cur["updated"]>old["updated"]
        return cur

import runpy
core_path=Path(__file__).resolve().parent.parent/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"
CORE=runpy.run_path(str(core_path)) if core_path.is_file() else {"Sweep":MockSweep}


class Model:
    def __init__(self):
        self.t=100.;self.pose=[0.,0.];self.facing="away";self.stick=[0.,0.]
        self.calls=[];self.files=[];self.queued=[];self.update=0;self.media=False
        self.photo_count=0;self.fail=None;self.pulses=0;self.release_count=0
        self.settings={"mode":"auto","iso":200,"shutter":"1/160","wb":"auto","wb_kelvin":5000}
        self.exposure={"iso":200,"shutter":"1/160"}
    def clock(self):return self.t
    def sleep(self,d):
        for i,v in enumerate(self.stick):
            sign=(-1 if abs(wrap(self.pose[0]))>165 else 1) if i==0 else 1
            if v:
                # One native request sets direction until neutral, including threshold crossing.
                sign=self.pulse_sign if i==0 else 1
                self.pose[i]+=sign*(1 if v>0 else -1)*(8. if abs(v)==.25 else 24.)*d
        self.t+=d
    def call(self,path,timeout=3):
        if path=="/api/status":
            if self.fail=="disconnect" and self.pulses>=3:raise ConnectionError("mock offline")
            return {"connected":True,"stage":"on","fresh":True,"active":{"address":"mock-only"},
                    "battery":{"temp":25.,"percent":100},"pocket":{"model_id":33,"facing":self.facing,"zoom":1.,
                     "gimbal":{"mode":"follow","pan":wrap(self.pose[0]),"tilt":self.pose[1]}},
                    "photo_mode":True,"capture_mode_name":"Photo","record":{"state":"idle","photo_busy":False,"storing":False},
                    "media_state":"idle","media_mode":self.media,"playback":self.media,"video_age":0.,"storage":{"shots_left":200},
                    "settings":dict(self.settings),"exposure":dict(self.exposure)}
        if path=="/api/exposure/options":
            return {"source":"camera","iso":[{"code":20,"value":200}],"shutter":[{"raw":16,"label":"1/160"}],"wb_kelvin":[5000]}
        if path=="/api/media":
            return {"state":"idle","cached":False,"partial":False,"stores":{"sd":"ok"},"updated":self.update,"files":list(self.files),"folder":"mock"}
        if path=="/api/media/downloads":return {"items":[dict(f,state="done",done=f["size"]) for f in self.queued]}
        raise AssertionError(path)
    def post(self,path,payload=None,timeout=3):
        self.calls.append((path,payload))
        if path=="/api/gimbal/stick":
            assert sum(bool(payload[k]) for k in ("pan","tilt"))<=1
            self.stick=[payload["pan"],payload["tilt"]]
            if any(self.stick):
                self.pulses+=1;self.pulse_sign=-1 if abs(wrap(self.pose[0]))>165 else 1
                if self.fail=="ack" and self.pulses==3:raise TimeoutError("ACK uncertain")
            else:self.release_count+=1
        elif path=="/api/gimbal":
            assert not any(self.stick)
            if payload["action"]=="recenter":self.pose=[0.,0.]
            elif payload["action"]=="flip":
                self.facing="you" if self.facing=="away" else "away";self.pose=[179.9 if self.facing=="you" else 0.,0.]
            else:raise AssertionError(payload)
        elif path=="/api/photo":
            assert not any(self.stick) and not self.media
            self.photo_count+=1
            if self.fail=="shutter":raise TimeoutError("uncertain shutter")
            n=self.photo_count
            self.files.append({"storage":"sd","path":f"/DCIM/mock{n}.jpg","name":f"mock{n}.jpg","size":1000,"stamp":f"{n:06d}","downloaded":False})
        elif path=="/api/media/refresh":self.media=True;self.update+=1
        elif path=="/api/media/mode/off":self.media=False
        elif path=="/api/media/download":
            self.queued=list(payload["items"]);return {"ok":True,"queued":len(self.queued)}
        elif path.startswith("/api/exposure/"):self.settings["mode"]=path.rsplit("/",1)[-1]
        elif path.startswith("/api/iso/"):self.settings["iso"]=200
        elif path.startswith("/api/shutter/"):self.settings["shutter"]="1/160"
        elif path=="/api/wb":self.settings.update(wb=payload["mode"],wb_kelvin=payload["kelvin"])
        else:raise AssertionError(path)
        return {"ok":True}

def plan(points, bridge=False):
    stages=("front","rear","bridge","cap");counts={s:0 for s in stages}
    shots=[]
    for stage,y,p in points:
        counts[stage]+=1;shots.append({"id":f"{stage}:{y}:{p}","stage":stage,"world_yaw":y,
        "optical_pitch":p,"combined_pose_verified":False,"live_enabled":False})
    return validate_plan({"schema":"pocket360.two-sector.plan.v1","mode":"dry-run","profile_sha256":PROFILE_HASH,
        "conditions":{"live_enabled":False},"exposure_plan":dict(EXPOSURE),"planner_options":{"bridge_enabled":bridge},
        "shots":shots,"count":len(shots),"per_stage":counts})

def make(t,m,p):
    return Capture(CORE,m,p,Path(t),Path(t)/"cancel",35,clock=m.clock,sleep=m.sleep,mock=True)

class Contract(unittest.TestCase):
    def test_actual_state_machine_mock(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            m=Model();p=plan([("front",10,6),("front",30,10),("rear",180,0),("rear",205,12)])
            c=make(d,m,p);result=c.run()
            self.assertEqual(result,0,c.state);self.assertEqual(c.state["completed"],4)
            self.assertEqual(m.photo_count,4);self.assertEqual(c.state["manifest"],None)
            self.assertTrue(all(x["mock"] for x in c.state["verified"]))
            self.assertGreater(sum(1 for path,x in m.calls if path=="/api/gimbal" and x["action"]=="flip"),1)
            self.assertFalse(any(m.stick))
    def test_manual_bridge_then_cap(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            m=Model();p=plan([("front",8,0),("bridge",260,8),("bridge",280,4),("cap",0,90)],True)
            c=make(d,m,p);self.assertEqual(c.run(),3,c.state)
            self.assertEqual((len(c.state["captured"]), c.state["completed"]),(1,0))
            anchor=c.state["anchor_required"];self.assertEqual(anchor["world_yaw"],270)
            c=make(d,m,p);c.state=json.loads((Path(d)/"state.json").read_text());m.pose=[0.,0.];m.facing="away"
            self.assertEqual(c.run(anchor),3,c.state)
            self.assertEqual((len(c.state["captured"]), c.state["completed"]),(3,0))
            anchor=c.state["anchor_required"];self.assertEqual(anchor["optical_pitch"],90)
            c=make(d,m,p);c.state=json.loads((Path(d)/"state.json").read_text());m.pose=[0.,90.]
            self.assertEqual(c.run(anchor),0,c.state);self.assertEqual(c.state["completed"],4)
            self.assertFalse(any(m.stick));self.assertIsNone(c.state["manifest"])
    def test_release_faults(self):
        for failure in ("disconnect","ack"):
            with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
                m=Model();m.fail=failure;c=make(d,m,plan([("front",16,3)]))
                self.assertEqual(c.run(),1,c.state);self.assertFalse(any(m.stick));self.assertEqual(m.photo_count,0)
    def test_uncertain_single_shutter(self):
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=Model();m.fail="shutter";c=make(d,m,plan([("front",8,0)]))
            self.assertEqual(c.run(),1,c.state);self.assertEqual(m.photo_count,1)
            self.assertIsNotNone(c.state["pending_shutter"]);self.assertEqual(c.state["completed"],0)
    def test_partial_original_record_on_edge(self):
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=Model();c=make(d,m,plan([("front",10,0),("front",42,-55.2)]))
            self.assertEqual(c.run(),1,c.state)
            self.assertEqual(m.photo_count,1)
            self.assertEqual(c.state["completed"],0,c.state)
            self.assertEqual(len(c.state["captured"]),1)
            self.assertFalse(any(path=="/api/media/download" for path,x in m.calls))
            m.pose=[0.,0.];m.facing="away"
            c=make(d,m,c.plan);c.state=json.loads((Path(d)/"state.json").read_text())
            self.assertEqual(c.recover("download"),0,c.state)
            self.assertEqual(len(c.state["verified"]),1)
            self.assertIsNone(c.state["manifest"])
            self.assertFalse(any(m.stick))
    def test_final_gallery_small_offset_only_after_verified_batch(self):
        expected={"pan":0.,"tilt":-.9,"facing":"away","mode":"follow"}
        current={"pocket":{"facing":"away","gimbal":{"mode":"follow"}}}
        # Recorded final exit from the completed 32-photo run.
        self.assertTrue(Capture.gallery_exit_matches(None,(5.1,-1.2),current,expected,True))
        self.assertFalse(Capture.gallery_exit_matches(None,(5.1,-1.2),current,expected,False))
        self.assertFalse(Capture.gallery_exit_matches(None,(-40.,-70.),current,expected,True))

    def test_high_gain_braking_budget_falls_back_to_low_gain(self):
        class Calibration:
            speeds={("pan",.25):10.,("pan",.6):30.}
        gain,upper,duration=Capture.motion_pulse(Calibration(),"pan",15.,21.1,50.)
        self.assertEqual(gain,.25)
        self.assertLessEqual(max(2.5,upper*.65+.7)+upper*duration,21.1)
        self.assertIsNone(Capture.motion_pulse(Calibration(),"pan",15.,2.,50.))

    def test_pre_cancel(self):
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=Model();c=make(d,m,plan([("front",8,0)]));(Path(d)/"cancel").touch()
            self.assertEqual(c.run(),2,c.state);self.assertEqual(m.calls,[])

if __name__=="__main__":unittest.main()

