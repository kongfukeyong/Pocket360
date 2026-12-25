"""Local, pose-seeded spherical panorama stitcher. Camera-independent CLI."""
from __future__ import annotations
import argparse
import collections
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import cv2 as cv
import numpy as np
from PIL import Image


FOV = 80.183
QUALITIES = {"preview": 6144, "master": 15360}
TOOLS = ("pto_gen", "pto_var", "cpfind", "autooptimiser", "checkpto",
         "pano_modify", "nona", "enblend", "exiftool")
PAIR_MIN = 4
SHA = re.compile(r"[0-9a-f]{64}", re.I)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def event(kind, **fields):
    print(json.dumps({"event": kind, **fields}, ensure_ascii=False), flush=True)


def json_read(path):
    return Path(path).read_text(encoding="utf-8-sig")


def atomic_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".next")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    os.replace(tmp, path)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def numeric(x):
    return type(x) in (int, float) and math.isfinite(x)


def validate_manifest(manifest, root, *, allow_small=False):
    obj = json.loads(json_read(manifest))
    items, grid = obj["photos"], obj.get("grid", {})
    sector = grid.get("coverage_mode") == "two-sector"
    require(isinstance(items, list) and 2 <= len(items) <= 128,
            "Expected 2–128 recorded photographs.")
    require(not sector or grid.get("completed") == len(items),
            "Sector manifest count disagrees with capture journal.")
    total = grid.get("total_planned", len(items))
    if not isinstance(total, int):
        total = len(items)
    require(total >= len(items), "Invalid planned photograph count.")
    allowed = (root / "Photos").resolve(strict=True)
    folder = Path(obj["folder"]).resolve(strict=True)
    require(folder.is_dir() and folder.is_relative_to(allowed), "Source outside the Photos folder.")
    names = set()
    photos = []
    shape = None
    checked_expected = 0
    for item in items:
        require(isinstance(item, dict) and item.get("mock") is not True,
                "Mock or malformed capture records cannot be stitched.")
        name = item["name"]
        require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.jpe?g", name, re.I)
                and name.casefold() not in names, "Invalid or repeated image filename.")
        names.add(name.casefold())
        path = folder / name
        require(path.is_file() and not path.is_symlink() and path.resolve().parent == folder,
                "Missing or redirected source: " + name)
        size = item["size"]
        require(type(size) is int and 0 < size <= 100_000_000 and path.stat().st_size == size,
                "Source size mismatch: " + name)
        actual = digest(path)
        expected = item.get("sha256")
        # Preserve compatibility with ordinary older captures whose manifests had
        # sizes but no hashes. Record a fresh fingerprint, never claim it was verified
        # against a nonexistent expected digest. For sector captures hashes are mandatory.
        if expected is None:
            require(not sector, "Sector photo is missing its download digest: " + name)
        else:
            require(isinstance(expected, str) and SHA.fullmatch(expected) and expected.lower() == actual,
                    "SHA-256 mismatch: " + name)
            checked_expected += 1
        with Image.open(path) as im:
            require(im.format == "JPEG" and max(im.size) <= 8192 and min(im.size) >= 128,
                    "Invalid camera JPEG: " + name)
            require(shape is None or shape == im.size, "Mixed image dimensions.")
            shape = im.size
            im.verify()
        y, p = item.get("pan"), item.get("tilt")
        require(numeric(y) and numeric(p) and -180 <= y <= 180 and -90 <= p <= 90,
                "Missing or invalid measured yaw/pitch: " + name)
        roll = item.get("optical_roll")
        if sector:
            require(item.get("mock") is False and item.get("optical_mapping") in
                    ("candidate local native reference", "operator anchored optical pose"),
                    "Unverified sector orientation: " + name)
        if abs(p) >= 89.5:
            require(item.get("optical_roll_verified") is True and numeric(roll),
                    "Optical pole requires an independently recorded roll: " + name)
        if roll is None:
            roll = 0.
        require(numeric(roll) and abs(roll) <= 180, "Invalid roll: " + name)
        photos.append({"name": name, "path": str(path.resolve()), "pose": [y, p, roll],
                       "stage": item.get("stage", "grid"), "sha256": actual,
                       "size": size, "expectedHash": expected is not None})
    require(allow_small or shape[0] >= 640, "Image resolution too low.")
    return photos, shape, {"totalPlanned": total, "photos": len(photos),
                           "partialCapture": total > len(photos),
                           "sector": sector, "verifiedExpectedSha256": checked_expected}


def basis(pose):
    y, p, r = map(math.radians, pose)
    f = np.array((math.cos(p)*math.cos(y), math.cos(p)*math.sin(y), math.sin(p)))
    right = np.array((-math.sin(y), math.cos(y), 0))
    up = np.array((-math.sin(p)*math.cos(y), -math.sin(p)*math.sin(y), math.cos(p)))
    return f, math.cos(r)*right+math.sin(r)*up, -math.sin(r)*right+math.cos(r)*up


def focal(w, fov=FOV):
    return w / (2 * math.tan(math.radians(fov / 2)))


def camera_matrix(w, h, fov):
    f = focal(w, fov)
    return np.array([[f,0,(w-1)/2], [0,f,(h-1)/2], [0,0,1.]])


def ray_vectors(pose, xy, dim, fov=FOV):
    w,h = dim
    f, r, u = basis(pose)
    v = f + ((xy[:,0]-(w-1)/2)/focal(w,fov))[:,None]*r + (((h-1)/2-xy[:,1])/focal(w,fov))[:,None]*u
    return v / np.linalg.norm(v, axis=1)[:,None]


def angle_error(poses, i, j, x, y, dim, fov=FOV):
    a = ray_vectors(poses[i], x, dim, fov)
    b = ray_vectors(poses[j], y, dim, fov)
    return np.degrees(np.arccos(np.clip((a*b).sum(axis=1), -1, 1)))


def nominal_edges(poses, dim, fov=82.):
    w,h = dim
    a = np.linspace(0,w-1,11)
    b = np.linspace(0,h-1,11)
    xy = np.array(list(itertools.product(a,b)))
    rays = [ray_vectors(p,xy,dim,fov) for p in poses]
    fb = [basis(p) for p in poses]
    H,V = w/(2*focal(w,fov)),h/(2*focal(w,fov))
    def inside(A, B):
        f,r,u = fb[B]
        a = rays[A]
        z = a @ f
        return np.mean((z>0)&(np.abs(a@r)<=H*z+1e-10)&(np.abs(a@u)<=V*z+1e-10))
    return [(i,j) for i,j in itertools.combinations(range(len(poses)),2)
            if min(inside(i,j),inside(j,i)) >= .08]


def components(n, edges):
    adj = collections.defaultdict(set)
    for i,j in edges:
        adj[i].add(j)
        adj[j].add(i)
    left = set(range(n))
    result = []
    while left:
        pending = [min(left)]
        left.remove(pending[0])
        group = []
        while pending:
            i = pending.pop()
            group.append(i)
            todo = adj[i] & left
            pending.extend(sorted(todo))
            left -= todo
        result.append(sorted(group))
    return sorted(result,key=len,reverse=True)


def get_pts(path):
    lines = Path(path).read_text("utf-8-sig").splitlines()
    by_pair = collections.defaultdict(list)
    for line in lines:
        if line.startswith("c "):
            vals = [float(re.search(r" "+k+r"([-+\d.eE]+)",line)[1]) for k in ("n","N","x","y","X","Y")]
            i,j = map(int,vals[:2])
            x,y,X,Y = vals[2:]
            if i>j:
                i,j,x,y,X,Y = j,i,X,Y,x,y
            by_pair[i,j].append([x,y,X,Y])
    return lines, by_pair


def save_pts(seed, output, by_pair):
    lines = Path(seed).read_text("utf-8-sig").splitlines()
    points = [f"c n{i} N{j} x{x:.6f} y{y:.6f} X{X:.6f} Y{Y:.6f} t0"
              for (i,j), pts in sorted(by_pair.items()) for x,y,X,Y in pts]
    Path(output).write_text("\n".join([l for l in lines if not l.startswith("c ")]+points)+"\n",encoding="utf8")


def count_edges(points, minimum=PAIR_MIN):
    return [e for e,rows in points.items() if len(rows)>=minimum]


def find_inliers(x,y, threshold):
    if len(x) < 6:
        return np.zeros(len(x), dtype=bool)
    H, mask = cv.findHomography(np.float32(x),np.float32(y), cv.USAC_MAGSAC,
                                threshold, maxIters=4000, confidence=.999)
    return np.zeros(len(x),dtype=bool) if H is None or mask is None else mask.ravel().astype(bool)


def spread_ok(a, b, area, ratio):
    return len(a) >= 6 and min(np.prod(np.ptp(a,axis=0)),np.prod(np.ptp(b,axis=0))) >= ratio*area


def load_gray(photo, size):
    im = cv.imread(photo["path"], cv.IMREAD_GRAYSCALE|cv.IMREAD_IGNORE_ORIENTATION)
    require(im is not None, "OpenCV could not decode " + photo["name"])
    return cv.resize(im,size,interpolation=cv.INTER_AREA)


class Job:
    def __init__(self, root, manifest, out, quality, threads=8, match_only=False, test_width=None):
        self.root, self.manifest, self.out = root, manifest, out
        self.bin = root/"Hugin"/"bin"
        self.assets = root/"Panorama-viewer"
        self.quality, self.threads = quality, threads
        self.match_only, self.test_width = match_only, test_width
        self.report = {"schema":"pocket360.circular-stitch.v2", "status":"running",
                       "qualityRequested":quality, "manifest":str(manifest), "outputs":{}}
        self.started = time.monotonic()
        self.progress = 0.
        self.photos = []
        self.poses = []
        self.dim = None
        self.edges = []
        self.gray = {}
        self.timeline = out/"progress.jsonl"
        self.report_path = out/"report.json"

    def emit(self, kind, **fields):
        obj = {"event":kind, **fields}
        with self.timeline.open("a",encoding="utf8") as f:
            f.write(json.dumps(obj,ensure_ascii=False)+"\n")
        event(kind,**fields)

    def stage(self, stage, progress, message, **fields):
        self.progress = max(self.progress,progress)
        self.emit("progress",stage=stage,progress=self.progress,message=message,**fields)

    def save_report(self):
        self.report["elapsedSeconds"] = round(time.monotonic()-self.started,2)
        atomic_json(self.report_path,self.report)

    def pto(self, name):
        return self.out/(name+".pto")

    def tool(self, tool, *args, key=None, timeout=1800):
        exe = self.bin/(tool+".exe")
        log = self.out/((key or tool)+".log")
        # All image processing is local. Only trusted installed executables and this
        # run's validated input paths are passed to them; no shell or camera API.
        with log.open("wb") as f:
            r = subprocess.run([str(exe),*map(str,args)],cwd=self.out,
                env={**os.environ,"OMP_NUM_THREADS":str(self.threads)},
                stdout=f,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=timeout)
        txt = log.read_text(encoding="utf8",errors="replace")
        require(r.returncode==0, f"{tool} failed ({r.returncode}); log: {log}")
        return txt

    def verify(self):
        self.stage("validate",.01,"校验本轮照片、大小、SHA-256 和记录的云台姿态")
        self.photos,self.dim,meta = validate_manifest(self.manifest,self.root)
        self.n = len(self.photos)
        self.poses = [p["pose"] for p in self.photos]
        self.edges = nominal_edges(self.poses,self.dim)
        self.report.update(meta,dimensions=list(self.dim),sources=self.photos,
            nominalOverlapPairs=len(self.edges))
        atomic_json(self.out/"input-geometries.json",{"images":self.photos,"dimensions":self.dim})
        self.save_report()
        require(all((self.bin/(name+".exe")).is_file() for name in TOOLS), "Hugin executables missing.")
        require(all((self.assets/name).is_file() for name in ("pannellum.js","pannellum.css")),
                "Offline Pannellum assets missing.")
        self.stage("validate",.06,f"{self.n} 张有效原图，含 {meta['verifiedExpectedSha256']} 张原清单 SHA-256 校验")

    def seed(self):
        self.anchor=min(range(self.n),key=lambda i:abs(self.poses[i][0])+abs(self.poses[i][1]))
        self.tool("pto_gen","-p","0","-f",FOV,"-o",self.pto("source"),*[q["path"] for q in self.photos])
        lines=[l for l in self.pto("source").read_text("utf8").splitlines() if l.startswith("i ")]
        require(len(lines)==self.n and all(self.photos[i]["name"] in l for i,l in enumerate(lines)),
                "Hugin changed image ordering.")
        terms=",".join(f"y{i}={p[0]:.8f},p{i}={p[1]:.8f},r{i}={p[2]:.8f}" for i,p in enumerate(self.poses))
        self.tool("pto_var",f"--set={terms}",f"--anchor={self.anchor}",
                  f"--color-anchor={self.anchor}","-o",self.pto("seed"),self.pto("source"))

    def hugin_points(self):
        self.stage("features",.1,"Hugin 正在查找实拍重叠特征")
        self.tool("cpfind","--prealigned",f"--ncores={self.threads}","--sieve1width=12",
            "--sieve1height=10","--sieve2width=8","--sieve2height=8","--sieve2size=2",
            "--kdtreeseconddist=0.33","--ransacdist=15","-o",self.pto("cpfind"),self.pto("seed"))
        _,pairs = get_pts(self.pto("cpfind"))
        points = collections.defaultdict(list)
        w,h=self.dim
        for (i,j),a in pairs.items():
            uv=np.float32(a)
            x,y=uv[:,:2],uv[:,2:]
            ok=angle_error(self.poses,i,j,x,y,self.dim)<17
            x,y=x[ok],y[ok]
            take=find_inliers(x,y,7*w/3840)
            x,y=x[take],y[take]
            if spread_ok(x,y,w*h,.0015):
                points[i,j].extend(np.column_stack([x,y]).tolist())
        return points

    def sift_points(self):
        self.stage("features",.25,"补充跨区域与边缘特征匹配")
        cv.setRNGSeed(23)
        cv.setNumThreads(min(6,self.threads))
        origw,origh=self.dim
        w=min(1536,origw)
        h=round(origh*w/origw)
        sc=w/origw
        keys,descs,fl=[],[],[]
        sift=cv.SIFT_create(6200,contrastThreshold=.012)
        for q in self.photos:
            im=load_gray(q,(w,h))
            k,d=sift.detectAndCompute(im,None)
            keys.append(np.float32([p.pt for p in k]))
            descs.append(d)
            db=None
            if d is not None and len(d)>=2:
                db=cv.FlannBasedMatcher(dict(algorithm=1,trees=4),dict(checks=48))
                db.add([d]);db.train()
            fl.append(db)
        out=collections.defaultdict(list)
        for i,j in self.edges:
            if descs[i] is None or fl[j] is None:
                continue
            matches=fl[j].knnMatch(descs[i],k=2)
            good=sorted((a for pair in matches if len(pair)==2 for a,b in [pair]
                         if a.distance<.75*b.distance),key=lambda a:a.distance)
            used=set()
            good=[a for a in good if a.trainIdx not in used and not used.add(a.trainIdx)]
            if len(good)<8:
                continue
            x=keys[i][[q.queryIdx for q in good]]
            y=keys[j][[q.trainIdx for q in good]]
            ok=angle_error(self.poses,i,j,x,y,(w,h))<14
            x,y=x[ok],y[ok]
            mask=find_inliers(x,y,3)
            x,y=x[mask],y[mask]
            if len(x)<8 or not spread_ok(x,y,w*h,.0045):
                continue
            gx,gy=set(),set()
            picks=[]
            for a,b in zip(x,y):
                ca,cb=tuple((a//64).astype(int)),tuple((b//64).astype(int))
                if ca in gx or cb in gy:
                    continue
                gx.add(ca);gy.add(cb)
                picks.append(list(np.r_[(a+.5)/sc-.5,(b+.5)/sc-.5]))
                if len(picks)>=95:
                    break
            if len(picks)>=6:
                out[i,j].extend(picks)
        return out

    def warped_points(self, points):
        """Resolve weak/disconnected parts by matching actual pixels in shared projection."""
        groups=components(self.n,count_edges(points))
        if len(groups)==1:
            return points
        self.stage("bridge",.38,f"跨扇区验证：{len(groups)} 个匹配组，复核弱重叠")
        labels={i:k for k,g in enumerate(groups) for i in g}
        w=min(1920,self.dim[0]);h=round(self.dim[1]*w/self.dim[0]);sc=w/self.dim[0]
        K=camera_matrix(w,h,FOV)
        matrices=[]
        for pose in self.poses:
            f,r,u=basis(pose);matrices.append(np.stack([r,-u,f],axis=1))
        clahe=cv.createCLAHE(3.0,(12,8))
        detector=cv.SIFT_create(12000,contrastThreshold=.003,edgeThreshold=16)
        matcher=cv.BFMatcher(cv.NORM_L2)
        cv.setRNGSeed(42)
        for i,j in self.edges:
            if labels[i]==labels[j]:
                continue
            if i not in self.gray:self.gray[i]=load_gray(self.photos[i],(w,h))
            if j not in self.gray:self.gray[j]=load_gray(self.photos[j],(w,h))
            a=self.gray[i]
            H=K@matrices[i].T@matrices[j]@np.linalg.inv(K)
            mask=cv.warpPerspective(np.full((h,w),255,np.uint8),H,(w,h),flags=cv.INTER_NEAREST)
            mask=cv.erode(mask,np.ones((41,41),np.uint8))
            b=cv.warpPerspective(self.gray[j],H,(w,h))
            kp,dp=detector.detectAndCompute(clahe.apply(a),mask)
            kq,dq=detector.detectAndCompute(clahe.apply(b),mask)
            if dp is None or dq is None or min(len(dp),len(dq))<3:
                continue
            m=matcher.knnMatch(dp,dq,k=2)
            mm=matcher.knnMatch(dq,dp,k=2)
            rev={c.queryIdx:c.trainIdx for pair in mm if len(pair)==2 for c,d in [pair] if c.distance<.85*d.distance}
            x,y=[],[]
            for pair in m:
                if len(pair)!=2:continue
                a0,b0=pair
                A,B=kp[a0.queryIdx].pt,kq[a0.trainIdx].pt
                if a0.distance<.83*b0.distance and rev.get(a0.trainIdx)==a0.queryIdx and np.linalg.norm(np.subtract(A,B))<200:
                    x.append(A);y.append(B)
            if len(x)<7:continue
            x,y=np.float32(x),np.float32(y)
            ok=find_inliers(x,y,3.2)
            x,y=x[ok],y[ok]
            if len(x)<7:continue
            yy=cv.perspectiveTransform(y.reshape(-1,1,2),np.linalg.inv(H)).reshape(-1,2)
            seen=set();pairs=[]
            for A,B in zip(x,yy):
                cell=tuple((A//32).astype(int))
                if cell in seen or not (0<=B[0]<w and 0<=B[1]<h):continue
                seen.add(cell);pairs.append((A,B))
            if len(pairs)<5:continue
            spread=np.ptp(np.array([A for A,_ in pairs]),axis=0)
            if min(spread)<14 or max(spread)<130:continue
            for A,B in pairs[:110]:
                points[i,j].append(list(np.r_[(A+.5)/sc-.5,(B+.5)/sc-.5]))
        self.gray.clear()
        return points

    def geometry(self):
        self.seed()
        points=self.hugin_points()
        for e,a in self.sift_points().items():
            points[e].extend(a)
        points=self.warped_points(points)
        groups=components(self.n,count_edges(points))
        self.report["matchGroups"]=groups
        self.report["matchedPairs"]=len(count_edges(points))
        self.save_report()
        require(len(groups)==1, f"真实特征图仍分成 {len(groups)} 组；拒绝按遥测虚构拼接。原图保留。分组见 report.json")
        save_pts(self.pto("seed"),self.pto("matched"),points)
        self.stage("optimize",.48,"联合优化实测姿态、旋转和共同焦距")
        self.tool("pto_var",f"--anchor={self.anchor}",f"--color-anchor={self.anchor}",
            "--opt=y,p,r","-o",self.pto("vars"),self.pto("matched"))
        self.tool("autooptimiser","-n","-o",self.pto("initial"),self.pto("vars"),key="optimize-orientation")
        self.tool("pto_var",f"--anchor={self.anchor}","--opt=y,p,r,v","-o",self.pto("lensvars"),self.pto("initial"),key="lens-vars")
        self.tool("autooptimiser","-n","-o",self.pto("lensfit"),self.pto("lensvars"),key="optimize-lens")
        lines,fit=get_pts(self.pto("lensfit"))
        imgs=[l for l in lines if l.startswith("i ")]
        def get(l,k):return float(re.search(r" "+k+r"([-+\d.eE]+)",l)[1])
        result=[[get(l,k) for k in ("y","p","r")] for l in imgs]
        fov=get(imgs[0],"v")
        require(50<=fov<=110,"Lens fit is implausible.")
        # Estimate angular correspondence residual in native-equivalent pixel
        # units. Check sign convention by median, then preserve the minimum
        # number of real, distributed points needed to connect every component.
        def errs(sign):
            pos=[[a,b,sign*c] for a,b,c in result]
            es={}
            for (i,j),a in fit.items():
                uv=np.float32(a)
                es[i,j]=np.radians(angle_error(pos,i,j,uv[:,:2],uv[:,2:],self.dim,fov))*focal(self.dim[0],fov)
            return es
        residuals=min((errs(-1),errs(1)),key=lambda e:np.median(np.concatenate(list(e.values()))))
        sc=self.dim[0]/3840
        selected=None
        limits=(6,8,11,14,18,22,26,30,36,42,48)
        for cutoff in limits:
            keep={e:[row for row,err in zip(a,residuals[e]) if err<=cutoff*sc] for e,a in fit.items()}
            if len(components(self.n,count_edges(keep)))==1:
                selected=keep
                break
        require(selected is not None,"No connected set of geometrically plausible measured feature correspondences.")
        save_pts(self.pto("lensfit"),self.pto("vetted"),selected)
        self.tool("autooptimiser","-n","-o",self.pto("refined"),self.pto("vetted"),key="optimize-refined")
        check=self.tool("checkpto",self.pto("refined"))
        def reading(label):
            return float(re.search(label+r"\s*:\s*([\d.]+)",check)[1])
        mean,maximum=reading("Mean error"),reading("Maximum")
        edges=count_edges(selected)
        require("All images are connected" in check and mean<=8 and maximum<=60,
            f"Alignment failed geometry QC (mean={mean:.2f}, maximum={maximum:.2f}).")
        self.report["geometry"]={"controlPoints":sum(map(len,selected.values())),
            "pairs":len(edges),"crossSectorPairs":sum(self.photos[i]["stage"]!=self.photos[j]["stage"] for i,j in edges),
            "connectedComponents":1,"meanHuginError":mean,"maxHuginError":maximum,
            "matchedFovDeg":get(next(l for l in self.pto("refined").read_text("utf8").splitlines() if l.startswith("i ")),"v"),
            "angularResidualCutoffNativeEquivalent":cutoff*sc}
        self.save_report()
        self.stage("geometry",.57,f"几何检查通过：{self.n} 张连成一组，{self.report['geometry']['controlPoints']} 个控制点",
                   geometry=self.report["geometry"])

    def make_viewer(self,sub,jpg,pct,quality):
        import base64
        js=(self.assets/"pannellum.js").read_text("utf8");css=(self.assets/"pannellum.css").read_text("utf8")
        require("</script" not in js.lower() and "</style" not in css.lower(),"Invalid viewer assets.")
        image=jpg
        if quality=="master":
            # Use a WebGL-friendly texture while retaining the full original-size JPEG.
            image=sub/"viewer-preview.jpg"
            with Image.open(jpg) as im:
                scale=min(1.,6144/im.width);im.resize((round(im.width*scale),round(im.height*scale)),Image.Resampling.LANCZOS).save(image,quality=94,subsampling=0)
        uri="data:image/jpeg;base64,"+base64.b64encode(image.read_bytes()).decode("ascii")
        html="""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; connect-src data: blob:; font-src data:"><title>Pocket360 全景</title><style>CSS html,body{height:100%;margin:0;background:#101722;color:#fff;font:16px system-ui}body{display:flex;flex-direction:column}header{padding:12px}button{margin-left:12px;padding:6px 12px}#viewer{flex:1;min-height:0}</style><header>DESCRIPTION<button id="full">全屏</button><button id="reset">回正</button><span id="status"> 加载中…</span></header><div id="viewer"></div><script>LIB</script><script>const v=pannellum.viewer('viewer',{type:'equirectangular',panorama:PHOTO,autoLoad:true,ignoreGPanoXMP:true,escapeHTML:true,haov:360,vaov:180,hfov:75});document.getElementById('full').onclick=()=>v.toggleFullscreen();document.getElementById('reset').onclick=()=>v.lookAt(0,0,75,300);v.on('load',()=>{document.body.dataset.state='ready';document.getElementById('status').textContent=' 已加载，拖动浏览。'});v.on('error',()=>{document.body.dataset.state='error';document.getElementById('status').textContent=' 加载失败，请检查浏览器 WebGL。'});</script></html>"""
        desc=f"{self.n} 张实拍 · 实际球面覆盖约 {pct*100:.1f}% · 黑色为未拍区域"
        html=html.replace("CSS",css,1).replace("LIB",js,1).replace("PHOTO",json.dumps(uri),1).replace("DESCRIPTION",desc,1)
        viewer=sub/"viewer.html"
        viewer.write_text(html,encoding="utf8")
        return viewer

    def render(self,kind,start,end):
        # Staging stays inside a brand-new output directory. No raw files are modified.
        sub=self.out/kind;sub.mkdir()
        w=self.test_width or QUALITIES[kind];h=w//2
        self.stage(kind+"-remap",start,f"{kind} {w}×{h} 重投影到等距柱状球面")
        pto=sub/"panorama.pto"
        self.tool("pano_modify","-p","2","--fov=360x180",f"--canvas={w}x{h}",
            f"--crop=0,{w},0,{h}","--output-cropped-tiff","--ldr-file=TIF",
            "--ldr-compression=LZW","-o",pto,self.pto("refined"),key=kind+"-projection")
        self.tool("nona","-z","LZW","-m","TIFF_m","-o",sub/"nona-",pto,key=kind+"-nona")
        layers=[sub/f"nona-{i:04}.tif" for i in range(self.n)]
        require(all(p.is_file() for p in layers),"Missing remapped layers.")
        self.stage(kind+"-blend",(start+end)/2,f"融合 {self.n} 张照片 · 保持原色，识别实际覆盖")
        tif=sub/"stitched.tif"
        self.tool("enblend","--wrap=horizontal",f"-f{w}x{h}","--primary-seam-generator=graph-cut",
            "--blend-colorspace=IDENTITY","--compression=LZW","-o",tif,*layers,key=kind+"-enblend",timeout=3600)
        Image.MAX_IMAGE_PIXELS=max(Image.MAX_IMAGE_PIXELS or 0,w*h)
        jpg=sub/"Pocket360-panorama.jpg"
        with Image.open(tif) as im:
            require(im.size==(w,h) and "A" in im.getbands(),"Expected real coverage alpha channel.")
            alpha=im.getchannel("A")
            img=im.convert("RGB")
            img.paste((0,0,0),(0,0,w,h),Image.eval(alpha,lambda a:255 if a==0 else 0))
            img.save(jpg,quality=95,subsampling=0)
            # Raster area is not spherical area. cos(latitude) weights properly.
            # Downsampling only for masks/metrics, not the final JPEG.
            aw=min(w,6144);ah=aw//2
            mask=alpha if (w,h)==(aw,ah) else alpha.resize((aw,ah),Image.Resampling.NEAREST)
            mask.save(sub/"real-coverage.png")
            occupied=np.asarray(mask)>0
            weights=np.cos(((np.arange(ah)+.5)/ah-.5)*np.pi)
            coverage=float(np.average(occupied.mean(1),weights=weights))
        tags={"ProjectionType":"equirectangular","UsePanoramaViewer":"True",
              "FullPanoWidthPixels":w,"FullPanoHeightPixels":h,
              "CroppedAreaImageWidthPixels":w,"CroppedAreaImageHeightPixels":h,
              "CroppedAreaLeftPixels":0,"CroppedAreaTopPixels":0}
        self.tool("exiftool","-overwrite_original",*[f"-XMP-GPano:{k}={v}" for k,v in tags.items()],jpg,key=kind+"-metadata")
        with Image.open(jpg) as im:
            require(im.size==(w,h),"Wrong final JPEG dimensions.")
            im.verify()
        viewer=self.make_viewer(sub,jpg,coverage,kind)
        result={"quality":kind,"image":str(jpg),"viewer":str(viewer),"report":str(self.report_path),
                "coverage":coverage,"size":jpg.stat().st_size,"dimensions":[w,h],
                "alphaTiff":str(tif),"coverageMask":str(sub/"real-coverage.png")}
        self.report["outputs"][kind]=result
        self.save_report()  # Reporter must exist before the UI receives its result.
        # All paths below are finite, owned intermediate layers from this exact new job.
        for p in layers:p.unlink()
        self.stage(kind+"-ready",end,f"{kind} 合成完成，球面实际覆盖约 {coverage*100:.1f}%")
        self.emit("result",**result)

    def run(self):
        self.verify()
        self.geometry()
        if not self.match_only:
            if self.quality=="both":
                self.render("preview",.62,.80)
                self.render("master",.82,.99)
            else:
                self.render(self.quality,.62,.99)
        self.report["status"]="complete"
        self.save_report()
        self.stage("complete",1.,"全部任务完成")
        self.emit("complete",report=str(self.report_path),outputs=self.report["outputs"])


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path,help="New directory; no overwrite.")
    p.add_argument("--quality",choices=("preview","master","both"),default="preview")
    p.add_argument("--tools-root",type=Path,default=Path(__file__).resolve().parents[2])
    p.add_argument("--threads",type=int,choices=range(1,9),default=8)
    p.add_argument("--match-only",action="store_true",help="Validate and optimize geometry only; diagnostic.")
    a=p.parse_args(argv)
    job=None
    try:
        root=a.tools_root.resolve(strict=True)
        manifest=a.manifest.resolve(strict=True)
        out=a.out.resolve()
        require(not out.is_relative_to((root/"Photos").resolve()),"Output cannot be inside original photos.")
        require(not out.exists(),"Output directory already exists; choose a new directory.")
        # Avoid unexpectedly creating arbitrary parent directories from a typo.
        require(out.parent.is_dir(),"Output parent directory does not exist.")
        out.mkdir()
        job=Job(root,manifest,out,a.quality,a.threads,a.match_only)
        job.run()
        return 0
    except Exception as e:
        # Numerical-library exceptions and malformed manifests must obey the same
        # machine-readable contract. If disk writes fail, at least emit the error.
        detail={"stage":"failed","progress":job.progress if job else 0.,"message":str(e)}
        if job:
            job.report.update(status="failed",error=str(e))
            detail["report"]=str(job.report_path)
            try:
                job.save_report()
                job.emit("error",**detail)
            except OSError:
                event("error",**detail)
        else:event("error",**detail)
        return 1


if __name__=="__main__":
    raise SystemExit(main())

