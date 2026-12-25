"""Pure unit checks for calibration. No OS / network / camera calls."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from free_calibration import CalibrationStore, pose_snapshot, stable_pose, sector_preview, validate_profile


def raw(pan=0,tilt=0,model=32,facing="away",address="example-only"):
    return {"connected":True,"stage":"on","fresh":True,"video_age":0.2,
        "record":{"state":"idle","photo_busy":False,"storing":False},
        "media_state":"idle","media_mode":False,"playback":False,"downloads_active":False,
        "pocket":{"model_id":model,"facing":facing,"zoom":1,
        "gimbal":{"pan":pan,"tilt":tilt,"mode":"follow"}},
        "active":{"address":address},"capture_mode_name":"Photo"}


class CalibrationTests(unittest.TestCase):
    def test_freshness(self):
        for delta in ({"fresh":False},{"video_age":3},{"connected":False},{"media_mode":True},
                      {"pocket":{"model_id":34,"gimbal":None}}):
            with self.assertRaises(ValueError):pose_snapshot({**raw(),**delta})
        v,_=pose_snapshot(raw(model=34))
        self.assertEqual(v["model_id"],34);self.assertNotIn("address",v)

    def test_stability(self):
        delays=[];rows=iter([raw(179.9),raw(-179.9),raw(179.8)])
        m,r,a=stable_pose(lambda:next(rows),wait=delays.append)
        self.assertEqual((m,r["pan"]),(32,-179.9));self.assertTrue(r["pan_spread"]<=.8)
        self.assertTrue(all(x>2 for x in delays));self.assertEqual(len(delays),2)
        self.assertNotIn("address",r)
        for items in ([raw(),raw(2),raw(0)], [raw(),raw(address="other"),raw()]):
            rows=iter(items)
            with self.assertRaises(ValueError):stable_pose(lambda:next(rows),wait=lambda _:None)

    def test_profile_validation_and_preview(self):
        from unittest.mock import patch
        sample=[raw()]
        with tempfile.TemporaryDirectory() as tmp:
            store=CalibrationStore(Path(tmp)/"profiles",lambda:sample[0])
            initial=store.create("test","1.0")["profile"];pid=initial["id"]
            with self.assertRaises(ValueError):store.record(pid,"front-left")
            with patch("free_calibration.stable_pose",side_effect=lambda read:stable_pose(read,wait=lambda _:None)):
                for step,x,y in [("front-home",0,0),("front-left",-30,0),("front-right",45,0),
                                 ("front-up",0,35),("front-down",0,-40)]:
                    sample[0]=raw(x,y)
                    result=store.record(pid,step)
                self.assertEqual(result["preview"]["front"]["bounds"],[-30.0,45.0,-40.0,35.0])
                self.assertIsNone(result["preview"]["rear"]["bounds"])
                with self.assertRaises(ValueError):store.record(pid,"front-home")
                sample[0]=raw(179,0,facing="you",address="other")
                with self.assertRaises(ValueError):store.record(pid,"rear-home")
            p=store.read_profile(pid)
            self.assertFalse(p["execution_enabled"])
            self.assertNotIn("example-only",json.dumps(p))
            p2=copy.deepcopy(p);p2["execution_enabled"]=True
            with self.assertRaises(ValueError):validate_profile(p2)
            p2=copy.deepcopy(p);p2["records"]["front-right"]["pan"]=-20
            self.assertIsNone(sector_preview(p2,"front")["bounds"])
            imported=store.import_profile(p)
            self.assertNotEqual(imported["profile"]["id"],pid)
            self.assertFalse(imported["editable"]);self.assertFalse(imported["profile"]["execution_enabled"])
            recovered=CalibrationStore(Path(tmp)/"profiles",lambda:raw()).summary(p)
            self.assertFalse(recovered["editable"])

if __name__=="__main__":
    unittest.main()
