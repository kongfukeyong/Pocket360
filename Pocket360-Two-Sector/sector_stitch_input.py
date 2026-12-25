"""Experimental Hugin input preparation for actual, verified local photo files.

No camera access. Generates an anchored project and circular overlap graph, not a
finished or guaranteed panorama. Complete stitching requires image match QA.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
from itertools import combinations

HERE=Path(__file__).resolve().parent
TOOLS=HERE.parent
PHOTOS=(TOOLS/"Photos").resolve()
HUGIN=TOOLS/"Hugin"/"bin"
MAX_SHOTS=128

def require(ok,why):
    if not ok:raise ValueError(why)

def nd(x):return type(x) in (float,int) and math.isfinite(x)

def delta(a,b):return abs((a-b+180)%360-180)

def basis(yaw,pitch,roll=0):
    y,p,r=map(math.radians,(yaw,pitch,roll))
    f=(math.cos(p)*math.cos(y),math.cos(p)*math.sin(y),math.sin(p))
    right=(-math.sin(y),math.cos(y),0.)
    up=(-math.sin(p)*math.cos(y),-math.sin(p)*math.sin(y),math.cos(p))
    rr=tuple(math.cos(r)*a+math.sin(r)*b for a,b in zip(right,up))
    uu=tuple(-math.sin(r)*a+math.cos(r)*b for a,b in zip(right,up))
    return f,rr,uu

def dot(a,b):return sum(x*y for x,y in zip(a,b))

def overlap(a,b,hfov=82.,vfov=52.,n=11):
    fa,ra,ua=basis(*a);fb,rb,ub=basis(*b)
    H,V=math.tan(math.radians(hfov/2)),math.tan(math.radians(vfov/2))
    count=0
    for i in range(n):
        for j in range(n):
            x=H*(2*i/(n-1)-1);y=V*(2*j/(n-1)-1)
            ray=tuple(f+x*r+y*u for f,r,u in zip(fa,ra,ua));z=dot(ray,fb)
            if z>0 and abs(dot(ray,rb))/z<=H+1e-10 and abs(dot(ray,ub))/z<=V+1e-10:count+=1
    return count/(n*n)

def graph(poses):
    edges=[]
    for (i,a),(j,b) in combinations(enumerate(poses),2):
        rate=min(overlap(a,b),overlap(b,a))
        if rate>=.08:
            edges.append({"a":i,"b":j,"nominal_overlap_sample_fraction":round(rate,4),
                          "yaw_circular_delta_deg":round(delta(a[0],b[0]),4)})
    remaining=set(range(len(poses)));groups=[]
    while remaining:
        todo=[remaining.pop()];group=[]
        while todo:
            q=todo.pop();group.append(q)
            for e in edges:
                v=e["b"] if e["a"]==q else e["a"] if e["b"]==q else None
                if v in remaining:remaining.remove(v);todo.append(v)
        groups.append(sorted(group))
    return {"edges":edges,"groups":groups,"note":"Nominal optical footprint graph; NOT proof of real matched image overlap."}

def validate(path,legacy=False,partial=False):
    # Parse a genuine local capture manifest. No image-generating fallback.
    from PIL import Image
    obj=json.loads(Path(path).read_text(encoding="utf-8-sig"))
    require(isinstance(obj,dict) and isinstance(obj.get("photos"),list),"Not an actual capture manifest")
    grid=obj.get("grid",{})
    if not legacy:
        require(grid.get("coverage_mode")=="two-sector","Not a sector capture manifest")
        require(grid.get("completed")==len(obj["photos"]),"Incomplete/inconsistent capture metadata")
        require(partial or (grid.get("complete") is True and grid.get("total_planned")==len(obj["photos"])),
                "Partial capture needs explicit --partial; no fill or claim of full coverage")
    else:
        require(grid.get("directional_calibration") and grid.get("planned_offsets_deg")
                and len(grid["planned_offsets_deg"])==len(obj["photos"]),
                "Legacy path requires recorded centered V8 calibration and exact shot count")
    folder=Path(obj["folder"]).resolve(strict=True)
    require(folder.is_dir() and folder.is_relative_to(PHOTOS),"Photos outside project")
    require(2<=len(obj["photos"])<=MAX_SHOTS,"Input preparation supports 2..128 originals")
    results=[];names=set();positions=set();dimension=None
    for f in obj["photos"]:
        require(isinstance(f,dict) and f.get("mock") is not True,"Mock photos not accepted")
        if not legacy:require(f.get("mock") is False,"Missing real photograph flag")
        name=f.get("name")
        require(isinstance(name,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:jpg|jpeg)",name,re.I)
                and name not in names,"Invalid or duplicate filename")
        p=folder/name
        require(p.is_file() and not p.is_symlink() and p.resolve().parent==folder,"Invalid local original")
        size=f.get("size");sha=f.get("sha256")
        require(type(size) is int and 0<size<=100_000_000 and p.stat().st_size==size
                and isinstance(sha,str) and re.fullmatch(r"[0-9a-f]{64}",sha,re.I),"Missing size/digest verification")
        with p.open("rb") as inp:require(hashlib.file_digest(inp,"sha256").hexdigest()==sha.lower(),"Photo digest differs")
        with Image.open(p) as im:
            require(im.format=="JPEG" and max(im.size)<=16384,"Not a valid JPEG")
            require(dimension is None or im.size==dimension,"Inconsistent camera resolution")
            dimension=im.size;im.verify()
        y,t=f.get("pan"),f.get("tilt")
        require(nd(y) and nd(t) and -180<=y<=180 and -90<=t<=90,"Invalid world-pose candidate")
        if legacy:
            require(abs(y)<=50 and abs(t)<=45,"Legacy calibration only confirmed near center")
            provenance="centered V8 measured native pose"
        else:
            provenance=f.get("optical_mapping")
            require(provenance in ("candidate local native reference","operator anchored optical pose"),"Missing pose provenance")
        roll=f.get("optical_roll")
        # At an optical pole the direction alone does not define the image
        # orientation. A human pointed upward is not a recorded roll.
        if abs(t)>=89.5:
            require(not legacy and provenance=="operator anchored optical pose" and
                    f.get("optical_roll_verified") is True and nd(roll) and abs(roll)<=180,
                    "Pole orientation needs independently recorded optical roll; original retained, no assumed yaw/roll")
        elif roll is None:roll=0.
        else:require(nd(roll) and abs(roll)<=180,"Invalid optical roll")
        key=(round((y+180)%360,4),round(t,4),round(roll,4))
        require(key not in positions,"Duplicate world pose")
        names.add(name);positions.add(key)
        results.append({"name":name,"path":str(p),"size":size,"sha256":sha.lower(),
                        "pose":[float(y),float(t),float(roll)],"provenance":provenance})
    return results,dimension

def run_tool(name,args,out):
    exe=HUGIN/(name+".exe")
    require(exe.is_file(),f"Missing local Hugin tool {name}")
    r=subprocess.run([str(exe),*map(str,args)],capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=180)
    (out/(name+".log")).write_text(r.stdout+"\n"+r.stderr,encoding="utf-8")
    require(r.returncode==0,f"{name} failed; see log")

def prepare(path,out,legacy=False,partial=False,write_project=False):
    photos,dim=validate(path,legacy=legacy,partial=partial)
    poses=[f["pose"] for f in photos]
    g=graph(poses)
    report={"schema":"pocket360.circular-stitch-input.v1","photos":len(photos),"dimension":dim,
            "graph":g,"coverage_verified":False,"real_pixels_matched":False,
            "project":None,"geometry_source":"actual local originals and recorded candidate poses; no fabricated photos"}
    # A disconnected nominal graph is useful to report, but seed creation
    # would waste a matching job. Require next capture or explicit revised plan.
    require(len(g["groups"])==1,"Nominal overlap graph disconnected")
    if write_project:
        out.mkdir(parents=True,exist_ok=False)
        source=out/"source.pto";seed=out/"pose-seed.pto"
        run_tool("pto_gen",["-p","0","-f","82","-o",source,*[q["path"] for q in photos]],out)
        terms=",".join(f"y{i}={q[0]:.6f},p{i}={q[1]:.6f},r{i}={q[2]:.6f}" for i,q in enumerate(poses))
        # Use an ordinary off-pole image as orientation reference.
        center=min(range(len(poses)),key=lambda j:abs(poses[j][1]))
        run_tool("pto_var",[f"--set={terms}",f"--anchor={center}",f"--color-anchor={center}","-o",seed,source],out)
        require(seed.is_file() and seed.stat().st_size>0,"Hugin did not create seeded project")
        report["project"]=str(seed)
        (out/"input-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    return report

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest",type=Path);p.add_argument("--out",type=Path)
    p.add_argument("--legacy-centered",action="store_true");p.add_argument("--partial",action="store_true")
    a=p.parse_args()
    try:
        r=prepare(a.manifest,a.out,a.legacy_centered,a.partial,bool(a.out))
        print(json.dumps(r,ensure_ascii=False));return 0
    except (ValueError,OSError,KeyError,subprocess.SubprocessError) as exc:p.exit(1,"Stopped: "+str(exc)+"\n")
if __name__=="__main__":raise SystemExit(main())

