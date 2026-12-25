"""Offline QA on generated test textures. No real camera files are read."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import math
import hashlib
import numpy as np
import cv2 as cv
from PIL import Image
import circular_stitch as c

def synthetic(dir):
    root=dir/"sandbox";root.mkdir()
    photos=root/"Photos";photos.mkdir()
    rng=np.random.default_rng(1224)
    W,H=2048,1024
    world=np.full((H,W,3),110,np.uint8)
    for k in range(5500):
        a=int(rng.integers(W));b=int(rng.integers(H))
        colors=tuple(int(x) for x in rng.integers(15,245,3))
        d=int(rng.integers(3,22))
        if k%2:cv.rectangle(world,(a,b),(a+d,b+d),colors,-1)
        else:cv.circle(world,(a,b),d,colors,-1)
    w,h=960,540
    xs,ys=np.meshgrid(np.arange(w),np.arange(h))
    xy=np.column_stack([xs.ravel(),ys.ravel()])
    captures=[]
    for n,pose in enumerate([(-30,0,0),(0,8,0),(30,-5,0)]):
        v=c.ray_vectors(pose,xy,(w,h))
        lon=np.arctan2(v[:,1],v[:,0]);lat=np.arcsin(v[:,2])
        sx=((lon/(2*np.pi)+.5)*W).reshape(h,w).astype("float32")
        sy=((.5-lat/np.pi)*H).reshape(h,w).astype("float32")
        im=cv.remap(world,sx,sy,cv.INTER_LINEAR,borderMode=cv.BORDER_WRAP)
        path=photos/f"shot-{n}.jpg"
        assert cv.imwrite(str(path),im,[cv.IMWRITE_JPEG_QUALITY,96])
        captures.append({"name":path.name,"size":path.stat().st_size,"sha256":c.digest(path),"pan":pose[0],"tilt":pose[1]})
    manifest=root/"manifest.json"
    c.atomic_json(manifest,{"folder":str(photos),"photos":captures})
    return root,manifest

def test(tools):
    assert c.components(4,[(0,1),(2,3)])==[[0,1],[2,3]]
    assert c.nominal_edges([(-179,0,0),(179,0,0),(0,0,0)],(3840,2160))==[(0,1)]
    with tempfile.TemporaryDirectory(prefix="pocket360-stitch-qa-") as td:
        td=Path(td)
        root,m=synthetic(td)
        p,dim,meta=c.validate_manifest(m,root)
        assert meta["verifiedExpectedSha256"]==3
        obj=json.loads(m.read_text("utf8"))
        broken=json.loads(json.dumps(obj));broken["photos"][0]["sha256"]="0"*64
        invalid=root/"wrong.json";c.atomic_json(invalid,broken)
        try:c.validate_manifest(invalid,root)
        except ValueError as exc:assert "SHA-256 mismatch" in str(exc)
        else:raise AssertionError("Bad digest accepted")
        broken=json.loads(json.dumps(obj));broken["photos"][0].pop("sha256")
        old=root/"legacy.json";c.atomic_json(old,broken)
        assert c.validate_manifest(old,root)[2]["verifiedExpectedSha256"]==2
        broken["grid"]={"coverage_mode":"two-sector","completed":3}
        missing=root/"sector-missing.json";c.atomic_json(missing,broken)
        try:c.validate_manifest(missing,root)
        except ValueError:pass
        else:raise AssertionError("Unverified sector accepted")
        output=td/"results";output.mkdir()
        orig={q["path"]:q["sha256"] for q in p}
        # Use installed tools with an isolated QA root and smaller canvas.
        j=c.Job(root,m,output,"both",threads=4,test_width=1024)
        j.bin=tools/"Hugin"/"bin";j.assets=tools/"Panorama-viewer"
        j.run()
        r=json.loads((output/"report.json").read_text("utf8"))
        assert r["status"]=="complete" and set(r["outputs"])=={"preview","master"}
        records=[json.loads(l) for l in (output/"progress.jsonl").read_text("utf8").splitlines()]
        result=[z for z in records if z["event"]=="result"]
        assert [z["quality"] for z in result]==["preview","master"]
        for z in result:
            assert Path(z["report"]).is_file() and Path(z["viewer"]).is_file() and 0 < z["coverage"] < .8
            with Image.open(z["image"]) as im:im.verify()
            assert "data:image/jpeg;base64," in Path(z["viewer"]).read_text("utf8")
        assert all(c.digest(Path(f))==d for f,d in orig.items())
        buf=io.StringIO()
        with redirect_stdout(buf):
            assert c.main(["--manifest",str(m),"--out",str(output),"--tools-root",str(root)])==1
        assert json.loads(buf.getvalue())["event"]=="error"
    print("PASS: isolated synthetic both render, coverage, event protocol, source preservation, SHA mismatch, legacy compatibility, circular overlap and no-overwrite.")

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--tools-root",type=Path,required=True);a=p.parse_args()
    test(a.tools_root.resolve(strict=True))

