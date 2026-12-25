# -*- coding: utf-8 -*-
"""Pocket 4: staged speed calibration, then explicit 5x5 grid using the installed local controller."""
import argparse
import contextlib
import hashlib
import io
import json
import math
import sys
import shutil
import time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

BASE = "http://127.0.0.1:8091"
ROOT = Path(__file__).resolve().parent
# Tested default 5x5; alternate plans stay inside the same mechanical and
# resource envelope. Full spans are centered half angles; pitch/yaw steps
# preserve overlap and independent row detection (with +/-2 degree settling).
def grid_offsets(rows=5,cols=5,yaw=45.0,tilt=40.0):
    if type(rows) is not int or type(cols) is not int or not 1<=rows<=9 or not 1<=cols<=9 or not 2<=rows*cols<=49:
        raise ValueError("Grid rows/columns 1-9, total 2-49 (25 default real-tested; larger experimental).")
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in (yaw,tilt)):
        raise ValueError("Angles must be finite numbers.")
    if not 0<=yaw<=45 or not 0<=tilt<=40:
        raise ValueError("Centered yaw half-range <=45 deg, pitch half-range <=40 deg.")
    if (cols==1 and yaw!=0) or (rows==1 and tilt!=0):
        raise ValueError("A single column requires yaw 0; a single row requires pitch 0.")
    if cols>1 and not 6<=2*yaw/(cols-1)<=35:
        raise ValueError("Adjacent yaw steps must be 6-35 deg for distinct overlapping frames.")
    if rows>1 and not 12<=2*tilt/(rows-1)<=25:
        raise ValueError("Adjacent pitch steps must be 12-25 deg for distinct overlapping rows.")
    xs=[0.] if cols==1 else [-yaw+2*yaw*i/(cols-1) for i in range(cols)]
    ys=[0.] if rows==1 else [-tilt+2*tilt*i/(rows-1) for i in range(rows)]
    return tuple((x,y) for i,y in enumerate(ys) for x in (xs if i%2==0 else list(reversed(xs))))


def explicit_offsets(rows,cols,bounds):
    """Offset grid in the already bounded, recentered coordinate system."""
    if type(rows) is not int or type(cols) is not int or not 1<=rows<=9 or not 1<=cols<=9 or not 2<=rows*cols<=49:
        raise ValueError("Explicit grid requires 1–9 rows/columns, 2–49 photographs.")
    if not isinstance(bounds,(list,tuple)) or len(bounds)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in bounds):
        raise ValueError("Expected four finite yaw/pitch bounds.")
    yl,yh,tl,th=map(float,bounds)
    if not -45<=yl<=yh<=45 or not -40<=tl<=th<=40:
        raise ValueError("Explicit grid exceeds the existing recentered envelope.")
    if (cols==1 and yl!=yh) or (cols>1 and not 6<=(yh-yl)/(cols-1)<=35):
        raise ValueError("Explicit yaw spacing must be 6–35 degrees; single column must coincide.")
    if (rows==1 and tl!=th) or (rows>1 and not 12<=(th-tl)/(rows-1)<=25):
        raise ValueError("Explicit pitch spacing must be 12–25 degrees; single row must coincide.")
    xs=[yl] if cols==1 else [yl+(yh-yl)*i/(cols-1) for i in range(cols)]
    ys=[tl] if rows==1 else [tl+(th-tl)*i/(rows-1) for i in range(rows)]
    return tuple((x,y) for i,y in enumerate(ys) for x in (xs if i%2==0 else list(reversed(xs))))


def coverage_model(model):
    if not isinstance(model,dict) or set(model)!={"hf","vf","overlap"}:
        raise ValueError("A complete lens/overlap model is required.")
    h,v,o=(model[k] for k in ("hf","vf","overlap"))
    if any(type(x) not in (float,int) or not math.isfinite(x) for x in (h,v,o)) or not 25<=h<=100 or not 20<=v<=85 or not 20<=o<=80:
        raise ValueError("Invalid lens/overlap model.")
    return h,v,o

def angle_vector(y,p):
    y,p=math.radians(y),math.radians(p)
    return (math.cos(p)*math.sin(y),math.sin(p),math.cos(p)*math.cos(y))

def frustum_planes(y,p,h,v):
    # Four inward unit normals of the estimated rectilinear image frustum.
    f=angle_vector(y,p);a,b=math.radians(y),math.radians(p)
    right=(math.cos(a),0.,-math.sin(a))
    up=(-math.sin(b)*math.sin(a),math.cos(b),-math.sin(b)*math.cos(a))
    out=[]
    for axis,fov in ((right,h),(up,v)):
        t=math.tan(math.radians(fov/2));n=math.sqrt(1+t*t)
        for sign in (-1,1):out.append(tuple((t*x+sign*z)/n for x,z in zip(f,axis)))
    return out

def region_cells(regions):
    for r in regions:
        yl,yh,tl,th=r["bounds"]
        nx=max(1,math.ceil((yh-yl)/3));ny=max(1,math.ceil((th-tl)/3))
        dx=(yh-yl)/nx;dy=(th-tl)/ny
        # Lipschitz bound in raw yaw/tilt. Valid through the pole too:
        # any direction in this angular cell is within this chord-radius.
        radius=math.radians((dx+dy)/2)
        for j in range(ny):
            for i in range(nx):yield angle_vector(yl+(i+.5)*dx,tl+(j+.5)*dy),radius

def verify_optimized_regions(regions,baseline,keep,model):
    h,v,o=coverage_model(model)
    n=len(baseline)
    if not isinstance(keep,list) or any(type(i) is not int for i in keep) or keep!=sorted(set(keep)) or any(not 0<=i<n for i in keep):
        raise ValueError("Optimized route indices must be unique and ordered.")
    if not 2<=len(keep)<=49:
        raise ValueError("Unique optimized photographs must total 2–49.")
    retained=set(keep); removed=set(range(n))-retained
    if not removed:return tuple(baseline[i] for i in keep)
    if n>225 or len(regions)>49:raise ValueError("Coverage proof exceeds review budget; use original route.")
    if any(not any(r["bounds"][0]-1e-8<=baseline[i][0]<=r["bounds"][1]+1e-8 and r["bounds"][2]-1e-8<=baseline[i][1]<=r["bounds"][3]+1e-8 for i in keep) for r in regions):
        raise ValueError("Each requested region must retain a capture center.")
    frames=[frustum_planes(x,y,h,v) for x,y in baseline]
    cell_count=0
    # Verify the full original estimated panorama extent, including
    # outside the user-selected optical-center rectangles.
    for direction,radius in region_cells([*regions,{"bounds":[-180,180,-90,90]}]):
        cell_count+=1
        if cell_count>24000:raise ValueError("Coverage proof exceeds review budget.")
        def signed(i):
            return min(sum(x*y for x,y in zip(plane,direction)) for plane in frames[i])
        # A removed camera might intersect this entire cell only if all plane
        # distances at its center are >= -radius. Some retained camera must
        # then provably contain the *whole* cell. This is conservative, not
        # merely preserving occupancy of a finite set of sample points.
        if any(signed(i)>=-radius-1e-7 for i in removed) and not any(signed(i)>=radius+1e-7 for i in keep):
            raise ValueError("Optimized route would lose estimated requested-area coverage.")
    graph=[[] for _ in baseline]
    for i,(x,y) in enumerate(baseline):
        for j in range(i):
            xx,yy=baseline[j]
            # Conservative angular rectangular overlap proxy; preserves
            # stitching components at the user's requested overlap threshold.
            score=max(0.,1-abs(x-xx)/h)*max(0.,1-abs(y-yy)/v)
            if score+1e-9>=o/100:graph[i].append(j);graph[j].append(i)
    def component(start,allowed):
        seen={start};queue=[start]
        for i in queue:
            for j in graph[i]:
                if j in allowed and j not in seen:seen.add(j);queue.append(j)
        return seen
    remaining=set(range(n));all_nodes=remaining.copy()
    while remaining:
        group=component(next(iter(remaining)),all_nodes);remaining-=group
        live=group&retained
        if not live or component(next(iter(live)),live)!=live:
            raise ValueError("Optimized route would disconnect an original overlap component.")
    return tuple(baseline[i] for i in keep)


def verify_union_waypoints(regions,baseline,waypoints,model):
    """Verify a common-lattice route against the original per-region model."""
    h,v,o=coverage_model(model)
    if not isinstance(waypoints,list) or not 2<=len(waypoints)<=49:
        raise ValueError("Union route needs 2–49 explicit unique capture points.")
    if len(baseline)>225:
        raise ValueError("Union proof exceeds review budget.")
    def key(point):
        return tuple(math.floor(value*1e6+.5) for value in point)
    def contains(region,point):
        x,y=point;yl,yh,tl,th=region["bounds"]
        return yl-1e-8<=x<=yh+1e-8 and tl-1e-8<=y<=th+1e-8
    points=[]
    for q in waypoints:
        if not isinstance(q,list) or len(q)!=2 or any(type(a) not in (int,float) or not math.isfinite(a) for a in q):
            raise ValueError("Invalid union capture coordinate.")
        x,y=q
        if not -45<=x<=45 or not -40<=y<=40 or not any(contains(r,q) for r in regions):
            raise ValueError("Capture point is outside the selected union or existing tested envelope.")
        points.append((float(x),float(y)))
    keys={key(q) for q in points}
    if len(keys)!=len(points) or any(not any(contains(r,q) for q in points) for r in regions):
        raise ValueError("Duplicate point or selected region lacks a capture center.")
    missing=[q for q in baseline if key(q) not in keys]
    if missing:
        old=[frustum_planes(*q,h,v) for q in missing]
        new=[frustum_planes(*q,h,v) for q in points]
        cell_count=0
        for direction,radius in region_cells([*regions,{"bounds":[-180,180,-90,90]}]):
            cell_count+=1
            if cell_count>24000:raise ValueError("Union coverage proof exceeds review budget.")
            def signed(frame):
                return min(sum(x*y for x,y in zip(p,direction)) for p in frame)
            if any(signed(frame)>=-radius-1e-7 for frame in old) and not any(signed(frame)>=radius+1e-7 for frame in new):
                raise ValueError("Union route would reduce the original estimated photo coverage.")
    def adjacent(a,b):
        return max(0.,1-abs(a[0]-b[0])/h)*max(0.,1-abs(a[1]-b[1])/v)+1e-9>=o/100
    def components(items):
        ids=[-1]*len(items);count=0
        for i in range(len(items)):
            if ids[i]>=0:continue
            ids[i]=count;queue=[i]
            for j in queue:
                for k in range(len(items)):
                    if ids[k]<0 and adjacent(items[j],items[k]):ids[k]=count;queue.append(k)
            count+=1
        return ids,count
    orig,groups=components(baseline);new,_=components(points)
    associated=[set() for _ in range(groups)]
    for i,a in enumerate(baseline):
        live={new[j] for j,b in enumerate(points) if adjacent(a,b)}
        if not live:raise ValueError("Union route lost an original overlapping view.")
        associated[orig[i]].update(live)
    if any(len(v)!=1 for v in associated):
        raise ValueError("Union route split an original overlap-connected group.")
    return tuple(points)

def regional_offsets(regions,keep=None,model=None,waypoints=None):
    """Ordered union of finite, already-bounded rectangles; no exterior capture."""
    if not isinstance(regions,list) or not 1<=len(regions)<=49:
        raise ValueError("Expected 1–49 regions for an actual job.")
    route=[]; seen=set()
    for region in regions:
        if not isinstance(region,dict) or set(region)!={"rows","cols","bounds"}:
            raise ValueError("Invalid exact region shape.")
        rows,cols,bounds=region["rows"],region["cols"],region["bounds"]
        if (type(rows) is int and type(cols) is int and rows==cols==1 and
            isinstance(bounds,list) and len(bounds)==4 and
            all(type(v) in (int,float) and math.isfinite(v) for v in bounds) and
            -45<=bounds[0]==bounds[1]<=45 and -40<=bounds[2]==bounds[3]<=40):
            points=((float(bounds[0]),float(bounds[2])),)
        else:
            points=explicit_offsets(rows,cols,bounds)
        for x,y in points:
            key=(math.floor(x*1e6+0.5),math.floor(y*1e6+0.5))
            if key not in seen:
                seen.add(key);route.append((x,y))
    if waypoints is not None:
        if keep is not None:raise ValueError("Use union waypoints or kept indices, not both.")
        return verify_union_waypoints(regions,route,waypoints,model)
    if keep is not None:
        return verify_optimized_regions(regions,route,keep,model)
    if model is not None:raise ValueError("Model provided without optimized indices.")
    if not 2<=len(route)<=49:
        raise ValueError("Unique multi-region photographs must total 2–49; no automatic truncation.")
    return tuple(route)


def raw_components(bounds):
    groups=[]
    unseen=set(range(len(bounds)))
    while unseen:
        i=min(unseen);unseen.remove(i);idx=[i]
        for j in idx:
            a=bounds[j]
            hits=[k for k in unseen if max(a[0],bounds[k][0])<=min(a[1],bounds[k][1])+1e-8 and max(a[2],bounds[k][2])<=min(a[3],bounds[k][3])+1e-8]
            for k in hits:unseen.remove(k);idx.append(k)
        groups.append([bounds[j] for j in idx])
    return groups

def area_union_cells(group):
    """Partition each exact raw connected union; never fill its bounding box."""
    def intervals(p,parts):
        seq=sorted((a[0],a[1]) for a in parts if a[2]-1e-8<=p<=a[3]+1e-8)
        out=[]
        for lo,hi in seq:
            if out and lo<=out[-1][1]+1e-8:out[-1][1]=max(out[-1][1],hi)
            else:out.append([lo,hi])
        return out
    def cell(yl,yh,pl,ph):
        y=(yl+yh)/2;p=(pl+ph)/2
        co=1. if pl<=0<=ph else max(abs(math.cos(math.radians(pl))),abs(math.cos(math.radians(ph))))
        radius=math.radians(math.hypot((yh-yl)*co/2,(ph-pl)/2))
        return angle_vector(y,p),radius
    def band(yl,yh,pl,ph):
        n=max(1,math.ceil((yh-yl)/3));dx=(yh-yl)/n
        for i in range(n):yield cell(yl+i*dx,yl+(i+1)*dx,pl,ph)
    breaks=sorted({p for b in group for p in b[2:]})
    for lo,hi in zip(breaks,breaks[1:]):
        if hi<=lo:continue
        n=max(1,math.ceil((hi-lo)/3));dp=(hi-lo)/n
        for j in range(n):
            p=lo+j*dp;q=p+dp
            for yl,yh in intervals((p+q)/2,group):yield from band(yl,yh,p,q)
    for yl,yh,pl,ph in group:
        if pl==ph:yield from band(yl,yh,pl,ph)
        # A vertical zero-width rectangle is already represented by interval
        # partitioning except isolated vertical lines touching a boundary only.

def verify_area_waypoints(regions,waypoints,model,large=False):
    h,v,o=coverage_model(model)
    if not isinstance(regions,list) or not 1<=len(regions)<=(512 if large else 64):
        raise ValueError("Area route exceeds the applicable editing/proof budget.")
    bounds=[]
    for r in regions:
        if not isinstance(r,dict) or set(r)!={"rows","cols","bounds"}:
            raise ValueError("Invalid area stroke format.")
        b=r["bounds"]
        if not isinstance(b,list) or len(b)!=4 or any(type(x) not in (int,float) or not math.isfinite(x) for x in b):
            raise ValueError("Invalid raw area bounds.")
        yl,yh,pl,ph=b
        if not -45<=yl<=yh<=45 or not -40<=pl<=ph<=40:
            raise ValueError("Selected area exceeds the current real-tested coordinate envelope.")
        bounds.append(b)
    if not isinstance(waypoints,list) or not 2<=len(waypoints)<=(5000 if large else 49):
        raise ValueError("Area route has invalid photo count or exceeds the finite proof budget.")
    points=[];keys=set()
    for q in waypoints:
        if not isinstance(q,list) or len(q)!=2 or any(type(x) not in (int,float) or not math.isfinite(x) for x in q):
            raise ValueError("Invalid area capture point.")
        y,p=q
        if not -45<=y<=45 or not -40<=p<=40 or not any(a[0]-1e-8<=y<=a[1]+1e-8 and a[2]-1e-8<=p<=a[3]+1e-8 for a in bounds):
            raise ValueError("Capture point outside selected union or safe envelope.")
        k=(math.floor(y*1e6+.5),math.floor(p*1e6+.5))
        if k in keys:raise ValueError("Duplicate area capture point.")
        keys.add(k);points.append((float(y),float(p)))
    def adjacent(a,b):
        return max(0.,1-abs(a[0]-b[0])/h)*max(0.,1-abs(a[1]-b[1])/v)+1e-9>=o/100
    labels=[-1]*len(points);n=0
    for i in range(len(points)):
        if labels[i]>=0:continue
        labels[i]=n;queue=[i]
        for j in queue:
            for k in range(len(points)):
                if labels[k]<0 and adjacent(points[j],points[k]):labels[k]=n;queue.append(k)
        n+=1
    frames=[frustum_planes(*q,h,v) for q in points]
    checks=0
    for group in raw_components(bounds):
        common=set(range(n))
        for direction,radius in area_union_cells(group):
            checks+=1
            if checks>24000 or checks*len(points)>8000000:raise ValueError("Area coverage proof exceeds review budget; adjust lens/density, not selected geometry.")
            live=set()
            for i,planes in enumerate(frames):
                if min(sum(x*y for x,y in zip(z,direction)) for z in planes)>=radius+1e-7:live.add(labels[i])
            common&=live
            if not common:raise ValueError("Area route does not prove full selected coverage and required overlap for one connected area.")
    return tuple(points)

def grid_config(rows=5,cols=5,yaw=45.,tilt=40.,speed=60.,bounds=None,regions=None,keep=None,model=None,waypoints=None,coverage=None,batch=None,checks=None):
    if checks is None:checks={"repeat_precheck":True,"precise_recheck":True}
    if not isinstance(checks,dict) or set(checks)!={"repeat_precheck","precise_recheck"} or any(type(x) is not bool for x in checks.values()):
        raise ValueError("Invalid advanced capture verification options.")
    checks=dict(checks)
    if batch is not None and coverage!="area":raise ValueError("Batch capture needs the selected-area solver.")
    if type(speed) not in (int,float) or not math.isfinite(speed) or not 4<=speed<=60:
        raise ValueError("Calibrated effective speed target must be 4-60 deg/s; no native motor-speed guarantee.")
    if coverage is not None:
        if coverage!="area" or regions is None or waypoints is None or keep is not None or bounds is not None:raise ValueError("Invalid selected-area route format.")
        offsets=verify_area_waypoints(regions,waypoints,model,large=batch is not None)
        if batch is not None:
            if not isinstance(batch,list) or len(batch)!=2 or any(type(i) is not int for i in batch):
                raise ValueError("Invalid batch slice.")
            start,end=batch
            if not 0<=start<end<=len(offsets) or not 2<=end-start<=49:
                raise ValueError("Batch must contain 2–49 consecutive points in full verified route.")
            offsets=offsets[start:end]
        return {"rows":None,"cols":None,"yaw":max(abs(x) for x,y in offsets),"tilt":max(abs(y) for x,y in offsets),"speed":float(speed),"checks":checks,"regions":regions,"keep":None,"model":model,"waypoints":waypoints,"coverage":coverage,"offsets":offsets}
    if regions is not None:
        if bounds is not None:raise ValueError("Either one exact rectangle or regions, not both.")
        offsets=regional_offsets(regions,keep,model,waypoints)
        return {"rows":None,"cols":None,"yaw":max(abs(x) for x,y in offsets),"tilt":max(abs(y) for x,y in offsets),"speed":float(speed),"checks":checks,"regions":regions,"keep":keep,"model":model,"waypoints":waypoints,"offsets":offsets}
    if keep is not None or model is not None or waypoints is not None:raise ValueError("Optimization requires multiple-region format.")
    if bounds is not None:
        offsets=explicit_offsets(rows,cols,bounds)
        return {"rows":rows,"cols":cols,"yaw":max(abs(bounds[0]),abs(bounds[1])),"tilt":max(abs(bounds[2]),abs(bounds[3])),"speed":float(speed),"checks":checks,"bounds":list(bounds),"offsets":offsets}
    return {"rows":rows,"cols":cols,"yaw":float(yaw),"tilt":float(tilt),"speed":float(speed),"checks":checks,
            "offsets":grid_offsets(rows,cols,yaw,tilt)}

SWEEP=grid_offsets()
SLOW_GAIN=0.25
MEDIUM_GAIN=0.60
FAST_GAIN=MEDIUM_GAIN
BOOST_GAINS=(0.75,0.85,1.0)  # documented normal UI Shift is 1.0
ALLOWED_GAINS=(SLOW_GAIN,MEDIUM_GAIN)+BOOST_GAINS
PAN_REL_LIMIT=50.0
PAN_ABS_LIMIT=53.0
TILT_REL_LIMIT=45.0
TILT_ABS_LIMIT=48.0
CROSS_LIMIT=3.0
CALIBRATION_LIMIT=12.0
MAX_MEASURED_SPEED=60.0
MAX_PULSE_TRAVEL=8.0
PULSE=0.15
PULSE_MAX=0.8
PULSE_MIN=0.08
RENEW_INTERVAL=0.10
WATCHDOG_MARGIN_S=0.65  # 0.5s release watchdog plus coast/uncertainty
GUARD_PAD=3.0
SESSION_AGE_LIMIT=45*60
RENEW_GAP_LIMIT = 0.40  # existing app clears nonzero stick after 0.50s
MOTION_TIMEOUT = 0.30
TOL = 2.0


def manual_nudge_reason(s):
    """Ordinary stick requires a live idle link, not an angle or speed estimate."""
    if s.get("connected") is not True or s.get("stage")!="on" or not (s.get("active") or {}).get("address"):
        return "相机未连接"
    if (s.get("pocket") or {}).get("model_id")!=33:
        return "未识别 Pocket 4"
    age=s.get("video_age")
    if s.get("fresh") is not True or type(age) not in (int,float) or not math.isfinite(age) or not 0<=age<=2:
        return "等待鲜活连接状态"
    r=s.get("record") or {}
    if s.get("playback") or s.get("media_mode") or s.get("media_state")=="listing" or s.get("downloads_active") or r.get("state")!="idle" or r.get("photo_busy") or r.get("storing"):
        return "相机忙碌"
    b=s.get("battery") or {};percent=b.get("percent");temp=b.get("temp")
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in (percent,temp)) or not 20<=percent<=100 or not 0<=temp<55:
        return "电量或温度未满足启动保护"
    return None

def manual_recenter_reason(s):
    reason=manual_nudge_reason(s)
    if reason:return reason
    p=s.get("pocket") or {};g=p.get("gimbal") or {}
    if p.get("facing")=="you":return "自拍方向：请先用原生180°切回朝前"
    if p.get("facing")!="away" or s.get("capture_mode_name")!="Photo" or p.get("zoom")!=1.0:
        return "需要朝前 Photo 1×"
    if g.get("mode") not in ("follow","direction_lock"):return "当前云台模式无法核验回中"
    a,b=g.get("pan"),g.get("tilt")
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in (a,b)) or abs(a)>50 or abs(b)>45:
        return "当前位置超出已验证的原生回中范围"
    return None


def manual_flip_reason(s):
    reason=manual_nudge_reason(s)
    if reason:return reason
    p=s.get("pocket") or {};g=p.get("gimbal") or {}
    if p.get("facing") not in ("away","you"):return "等待相机朝向回报"
    if g.get("mode") not in ("follow","direction_lock"):return "当前云台模式无法核验原生180°"
    if p.get("facing")=="away":
        a,b=g.get("pan"),g.get("tilt")
        if any(type(x) not in (int,float) or not math.isfinite(x) for x in (a,b)) or abs(a)>50 or abs(b)>45:
            return "请先让朝前相机回到普通姿态"
    # Selfie is a native-facing state; numeric Euler angles near 180 degrees
    # are not used as motor coordinates. An explicit flip may return to away.
    return None


class Abort(RuntimeError):
    pass


class PreviewPending(Abort):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise Abort('Unexpected localhost redirect; stop.')

class LocalAPI:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}),NoRedirect())

    def call(self, endpoint, payload=None, timeout=3):
        # The endpoint is selected by the program, not by a remote URL.
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(BASE + endpoint, data=body, headers={"Content-Type": "application/json",
                     "Cache-Control": "no-cache"})
        with self.opener.open(req, timeout=timeout) as response:
            return json.load(response)

    def post(self, endpoint, payload=None, timeout=3):
        result = self.call(endpoint, {} if payload is None else payload, timeout)
        if result.get("ok") is not True:
            raise Abort(f"{endpoint} failed: {result.get('error', 'unknown')}")
        return result


def default_osmo_download_root():
    """Match standard upstream Osmo's platform Videos/DJI Osmo default.
    Never trust a path supplied by the HTTP response as an arbitrary root."""
    folder=None
    if sys.platform=="win32":
        import ctypes
        with contextlib.suppress(Exception):
            buf=ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None,0x000E,None,0,buf)==0:
                folder=Path(buf.value)
    elif sys.platform=="darwin":
        folder=Path.home()/"Movies"
    else:
        import subprocess
        with contextlib.suppress(Exception):
            said=subprocess.run(["xdg-user-dir","VIDEOS"],capture_output=True,text=True,timeout=5).stdout.strip()
            if said and Path(said)!=Path.home():folder=Path(said)
    return (folder or Path.home()/"Videos")/"DJI Osmo"

def safe_camera_label(label):
    return bool(label and label.strip()) and all(ch.isalnum() or ch in "-_ " for ch in label)

def verified_download_locations(supplied,root=ROOT,default_root=None):
    """Only our project Photos or the standard Osmo Videos root (a single
    camera subfolder). Copy standard downloads into a stable project folder
    so old manifests and batch capture can find the exact originals."""
    root=Path(root).resolve();project=(root/"Photos").resolve()
    folder=Path(supplied).resolve()
    if not project.is_relative_to(root):raise Abort("Project Photos resolves outside the project.")
    def known(base):
        return folder==base or (folder.parent==base and safe_camera_label(folder.name))
    if known(project):return folder,folder
    standard=Path(default_root if default_root is not None else default_osmo_download_root()).resolve()
    if not known(standard):raise Abort("Download folder is not the project Photos directory or standard Osmo Videos folder.")
    label=folder.name if folder!=standard else "camera"
    dest=(project/"Osmo-default"/label).resolve()
    if not dest.is_relative_to(project) or dest.parent!=(project/"Osmo-default").resolve():
        raise Abort("Project import directory resolves outside the permitted location.")
    return folder,dest

def check_capture_destinations(folder,dest,items):
    for f in items:
        name=f["name"]
        if Path(name).name!=name or "/" in name or "\\" in name:
            raise Abort("Unexpected photo filename.")
        for p in {folder/name,folder/(name+".part"),dest/name}:
            if p.exists() or p.is_symlink():raise Abort("Local photo or partial file already exists; no automatic overwrite.")

def copy_capture_originals(folder,dest,items):
    """Copy exact original bytes with exclusive creation and digest check;
    source remains in Osmo's normal folder. Return stable project folder."""
    if folder==dest:return
    dest.mkdir(parents=True,exist_ok=True)
    if dest.resolve()!=dest:raise Abort("Project import directory changed.")
    for f in items:
        src=folder/f["name"];target=dest/f["name"]
        if src.is_symlink() or src.resolve().parent!=folder or not src.is_file() or src.stat().st_size!=f["size"]:raise Abort("Source location or size changed before import.")
        with src.open("rb") as source,target.open("xb") as output:
            shutil.copyfileobj(source,output)
        with src.open("rb") as source,target.open("rb") as output:
            a=hashlib.file_digest(source,"sha256").hexdigest()
            b=hashlib.file_digest(output,"sha256").hexdigest()
        if a!=b or target.stat().st_size!=f["size"]:raise Abort("Copied photo differs from camera download.")
        f["sha256"]=a

class Sweep:
    def __init__(self, api, clock=time.monotonic, sleep=time.sleep, verbose=False,
                 fast_mode=False, profile=None, grid=None):
        self.api = api
        self.clock = clock
        self.sleep = sleep
        self.address = None
        self.center = None
        self.tilt = None
        self.mode = None
        self.signs={}
        self.speeds={}
        self.uppers={}
        self.fast_mode=fast_mode
        self.profile=profile
        self.grid=grid_config(**(grid or {}))
        self.checks=self.grid["checks"]
        self.sweep=self.grid["offsets"]
        self.speed_ceiling={"pan":1.0,"tilt":1.0}
        self.capture_deadline=None
        self.calibration_scope=False
        self.latency_bound=0.04
        self.feedback_interval_bound=0.13
        self.calibration_records={}
        self.directional_calibration=[]
        self.applied_gains={"pan":set(),"tilt":set()}
        self.started_motion = False
        self.shots = []
        self.verbose = verbose
        self.phase = "preflight"
        self.thermal_checks_started=False
        self.start_time = clock()

    def trace(self, event, **fields):
        if self.verbose:
            print(json.dumps({"elapsed_s": round(self.clock()-self.start_time,3),
                              "phase": self.phase, "event": event, **fields},
                             ensure_ascii=False), flush=True)

    def check_thermal(self,s):
        if self.capture_deadline is not None and self.clock()>=self.capture_deadline:
            raise Abort("Bounded total capture deadline reached; no more motion or captures.")
        # Battery push is normally about 1 Hz. Osmo Client exposes None
        # if the last push is >=10 s old; an independent sensor timestamp
        # is not exposed. Missing, malformed or implausible data fail closed.
        if not s.get("connected") or s.get("stage")!="on":
            raise Abort("Disconnected while checking battery telemetry.")
        battery=s.get("battery")
        p=battery.get("percent") if isinstance(battery,dict) else None
        t=battery.get("temp") if isinstance(battery,dict) else None
        if (type(p) not in (int,float) or type(t) not in (int,float)
            or not math.isfinite(p) or not math.isfinite(t)
            or not 0<=p<=100 or not 0<=t<=100):
            raise Abort("Battery or temperature telemetry missing/untrusted; stop.")
        self.trace("thermal",percent=p,temp_c=t,initial=not self.thermal_checks_started)
        if p<20 or t>=55:
            raise Abort(f"Thermal stop: battery {p}% or temperature {t} C.")
        self.thermal_checks_started=True

    def thermal_poll(self):
        # During gallery/download we cannot assume valid shooting attitude.
        # Check thermal telemetry only; do not issue any camera motion.
        self.check_thermal(self.api.call("/api/status",timeout=3))

    def status(self, *, busy_ok=False, preview_wait=False, request_timeout=3):
        if preview_wait and (self.phase != "preview-recovery" or self.started_motion):
            raise Abort("Preview recovery is only permitted before any movement.")
        before=self.clock()
        s = self.api.call("/api/status", timeout=request_timeout)
        elapsed=self.clock()-before
        self.check_thermal(s)
        if request_timeout<=MOTION_TIMEOUT:
            self.latency_bound=max(0.04,0.95*self.latency_bound,elapsed)
        p = s.get("pocket") or {}
        g = p.get("gimbal") or {}
        self.trace("status", connected=s.get("connected"), fresh=s.get("fresh"),
                   stage=s.get("stage"), pan=g.get("pan"), tilt=g.get("tilt"),
                   mode=g.get("mode"), facing=p.get("facing"), zoom=p.get("zoom"),
                   capture=s.get("capture_mode_name"), playback=s.get("playback"),
                   media_mode=s.get("media_mode"), media_state=s.get("media_state"),
                   video_age=s.get("video_age"), downloads_active=s.get("downloads_active"),
                   photo_busy=(s.get("record") or {}).get("photo_busy"),
                   storing=(s.get("record") or {}).get("storing"),
                   center_pan=self.center, center_tilt=self.tilt,
                   relative_pan_limit=PAN_REL_LIMIT, relative_tilt_limit=TILT_REL_LIMIT,
                   absolute_pan_limit=PAN_ABS_LIMIT, absolute_tilt_limit=TILT_ABS_LIMIT)
        if not s.get("connected") or s.get("stage") != "on":
            raise Abort("Disconnected; stop the test.")
        identity = (s.get("active") or {}).get("address")
        if not identity or (self.address is not None and identity != self.address):
            raise Abort("No active camera or active camera changed.")
        self.address = identity
        # In the one pre-motion gallery recovery phase, do not interpret transitional
        # playback attitude as a valid shooting pose. No movement or shutter is allowed
        # here. Once live view is fresh, all original angle limits apply.
        preview_pending = (not s.get("fresh") or s.get("playback") or s.get("media_mode")
                           or s.get("media_state") == "listing" or s.get("downloads_active")
                           or s.get("video_age") is None or s.get("video_age", 99) > 2)
        if preview_wait and preview_pending:
            raise PreviewPending("Waiting for gallery to release fresh live preview.")
        if not s.get("fresh"):
            raise Abort("Camera status stale; stop the test.")
        if p.get("model_id") != 33 or p.get("facing") != "away":
            raise Abort("Expected fresh forward-facing Pocket 4. If facing is unknown or selfie, turn forward manually.")
        if not s.get("photo_mode") or s.get("capture_mode_name") != "Photo":
            raise Abort("Set ordinary Photo mode on the camera first.")
        if p.get("zoom") != 1.0:
            raise Abort("Set 1x zoom first.")
        a, b = g.get("pan"), g.get("tilt")
        if not isinstance(a, (int,float)) or not isinstance(b, (int,float)) or not math.isfinite(a) or not math.isfinite(b):
            if preview_wait:
                raise PreviewPending("Waiting for attitude after gallery.")
            raise Abort("Attitude feedback missing or stale.")
        if self.mode is not None and g.get("mode") != self.mode:
            raise Abort("Gimbal mode changed.")
        if preview_wait and self.center is not None:
            # Real Pocket 4 can report its prior playback attitude (-179.5 tilt)
            # even when media_mode/playback are clear and video_age is fresh.
            # Do not normalize those values. Wait, with NO motion/capture, until
            # actual reported pose returns very close to the original center.
            if abs(a-self.center) > 1.5 or abs(b-self.tilt) > 1.5:
                raise PreviewPending(f"Attitude not yet at original center: pan={a:.1f}, tilt={b:.1f}; "
                                     f"center={self.center:.1f},{self.tilt:.1f} (tolerance 1.5 deg).")
        if self.center is not None and (abs(a-self.center)>PAN_REL_LIMIT or abs(b-self.tilt)>TILT_REL_LIMIT):
            raise Abort(f"Outside authorized small sweep at {self.phase}: pan={a:.1f}, tilt={b:.1f}; "
                        f"center={self.center:.1f},{self.tilt:.1f}; relative={a-self.center:+.1f},{b-self.tilt:+.1f} "
                        f"(limits {PAN_REL_LIMIT:g}/{TILT_REL_LIMIT:g} deg).")
        if abs(a)>PAN_ABS_LIMIT or abs(b)>TILT_ABS_LIMIT:
            raise Abort(f"Angle outside conservative safety envelope at {self.phase}: {a:.1f},{b:.1f} "
                        f"(limits {PAN_ABS_LIMIT:g}/{TILT_ABS_LIMIT:g} deg).")
        if self.calibration_scope and self.center is not None and (
            abs(a-self.center)>CALIBRATION_LIMIT or abs(b-self.tilt)>CALIBRATION_LIMIT):
            raise Abort("Calibration moved outside its small centered envelope; stop.")
        record = s.get("record") or {}
        if record.get("state") != "idle" or (not busy_ok and (record.get("photo_busy") or record.get("storing"))):
            raise Abort("Camera is busy.")
        if preview_pending:
            raise Abort("Exit Gallery and wait for a fresh live view.")
        return float(a), float(b), g.get("mode"), s

    def stop(self):
        self.trace("stick-release")
        self.api.post("/api/gimbal/stick", {"tilt": 0, "pan": 0}, timeout=1)
        self.trace("stick-release-ack")

    @staticmethod
    def axis_index(axis):
        if axis not in ("pan","tilt"):
            raise Abort("Unknown axis.")
        return 0 if axis=="pan" else 1

    def guard_remaining(self,axis,pose,direction):
        idx=self.axis_index(axis)
        center=(self.center,self.tilt)[idx]
        rel=(PAN_REL_LIMIT,TILT_REL_LIMIT)[idx]
        absolute=(PAN_ABS_LIMIT,TILT_ABS_LIMIT)[idx]
        lo=max(-absolute,center-rel)
        hi=min(absolute,center+rel)
        return hi-pose[idx] if direction>0 else pose[idx]-lo

    def watchdog_reserve(self,upper):
        # Worst no-renew reserve: measured/pessimistic speed for 0.5s
        # watchdog plus 0.15s coast/uncertainty and an angular pad.
        return upper*WATCHDOG_MARGIN_S+GUARD_PAD

    def pulse(self,axis,v,duration=PULSE,*,expected=None,target=None,reference=None,
              cross_reference=None,upper=20.0):
        idx=self.axis_index(axis)
        if not PULSE_MIN<=duration<=PULSE_MAX or abs(v) not in ALLOWED_GAINS:
            raise Abort("Invalid bounded pulse.")
        a0,b0,_,_=self.status()
        start=(a0,b0)
        if reference is not None and any(abs(x-y)>0.8 for x,y in zip(start,reference)):
            raise Abort("Pose changed after stable readback; stop before movement.")
        held=start[1-idx] if cross_reference is None else cross_reference
        payload={"tilt":0.0,"pan":0.0}
        payload[axis]=v
        if abs(start[1-idx]-held)>CROSS_LIMIT:
            raise Abort("Cross-axis outside its held reference before motion.")
        directions=(expected,) if expected is not None else (-1,1)
        reserve=self.watchdog_reserve(upper)
        if any(self.guard_remaining(axis,start,d)<reserve for d in directions):
            raise Abort(f"Insufficient watchdog stopping distance for {axis} pulse.")
        def inspect():
            a,b,_,_=self.status(request_timeout=MOTION_TIMEOUT)
            pose=(a,b)
            delta=pose[idx]-start[idx]
            if abs(pose[1-idx]-held)>CROSS_LIMIT or abs(pose[1-idx]-start[1-idx])>CROSS_LIMIT:
                raise Abort(f"Unexpected cross-axis drift while moving {axis}: {pose}.")
            if abs(delta)>MAX_PULSE_TRAVEL:
                raise Abort(f"{axis} pulse excursion {delta:+.1f} deg exceeds cap.")
            if expected is not None and delta*expected < -0.5:
                raise Abort(f"{axis} moved opposite to command ({delta:+.1f} deg).")
            if target is not None and expected is not None and (target-pose[idx])*expected < -TOL:
                raise Abort(f"{axis} pulse overshot target {target:.1f}, at {pose[idx]:.1f}.")
            return pose
        self.started_motion=True
        started=self.clock()
        deadline=started+duration
        last_send=started
        self.applied_gains[axis].add(abs(v))
        self.trace("stick-pulse",axis=axis,command=v,pulse_s=duration,start=start,target=target,
                   held_other=held,upper_deg_s=upper,watchdog_reserve_deg=reserve)
        try:
            self.api.post("/api/gimbal/stick",payload,timeout=MOTION_TIMEOUT)
            while self.clock()<deadline:
                self.sleep(min(RENEW_INTERVAL,deadline-self.clock()))
                if self.clock()>=deadline:
                    break
                pose=inspect()
                if target is not None and abs(target-pose[idx])<=TOL:
                    break
                # Do not renew as soon as worst-case watchdog displacement
                # could eat the physical guard. An ordinary stop follows.
                if any(self.guard_remaining(axis,pose,d)<reserve for d in directions):
                    self.trace("guard-release",axis=axis,pose=pose,reserve=reserve)
                    break
                now=self.clock()
                if now>=deadline:
                    break
                if now-last_send>RENEW_GAP_LIMIT:
                    raise Abort("Control latency too high to renew before stick watchdog.")
                last_send=now
                self.trace("stick-renew",axis=axis,age_s=round(now-started,3),pose=pose)
                self.api.post("/api/gimbal/stick",payload,timeout=MOTION_TIMEOUT)
        finally:
            self.stop()
        elapsed=max(PULSE_MIN,self.clock()-started)
        inspect()
        self.sleep(0.25)
        return elapsed

    def stable(self, settle_s=1.0, inspect=None):
        # 3+ samples for stopped intermediate motion; full 1s and 5+ samples
        # before calibration/shutter/recenter. Do NOT shorten shutter stability.
        if settle_s not in (0.5, 1.0, 2.25):
            raise Abort("Invalid settling interval.")
        min_samples = 3 if settle_s==0.5 else 5
        deadline = self.clock()+5
        anchor = None
        since = None
        samples = 0
        while self.clock()<deadline:
            a,b,_,_ = self.status()
            if inspect is not None:inspect((a,b))
            if anchor is None or abs(a-anchor[0])>0.5 or abs(b-anchor[1])>0.5:
                anchor=(a,b)
                since=self.clock()
                samples=1
            else:
                samples+=1
                if since is not None and samples>=min_samples and self.clock()-since>=settle_s:
                    return a,b
            self.sleep(0.25)
        raise Abort("Gimbal did not settle.")

    def recenter(self, end=False, force=False):
        """Normal built-in recenter, once only from a fresh, stable, near-forward
        attitude. No recovery motion after a failure and no command retries."""
        self.phase="end-recenter" if end else "start-recenter"
        a,b=self.stable()
        aa,bb,_,s=self.status()
        if abs(aa-a)>0.5 or abs(bb-b)>0.5:
            raise Abort("Pose not stable enough to recenter.")
        if abs(aa)>(50 if end else 30) or abs(bb)>(45 if end else 15):
            raise Abort("Outside safe recenter region. Recenter manually while facing forward.")
        if not force and abs(aa)<=1.5 and abs(bb)<=1.5:
            self.trace("recenter-skipped",pan=aa,tilt=bb)
            return aa,bb
        self.trace("recenter-command",pan=aa,tilt=bb,end=end)
        # Firmware controls the complete recenter. Only a single command is sent.
        # It is not a held stick and cannot be guaranteed to halt instantly; an
        # ambiguous acknowledgement aborts all subsequent commands.
        self.api.post("/api/gimbal",{"action":"recenter"},timeout=3)
        deadline=self.clock()+12
        since=None
        anchor=None
        while self.clock()<deadline:
            ap,bp,_,_=self.status()
            if abs(ap)<=1.5 and abs(bp)<=1.5:
                if anchor is None or abs(ap-anchor[0])>0.5 or abs(bp-anchor[1])>0.5:
                    anchor=(ap,bp)
                    since=self.clock()
                elif self.clock()-since>=1:
                    self.trace("recenter-verified",pan=ap,tilt=bp)
                    return ap,bp
            else:
                since=None
                anchor=None
            self.sleep(.25)
        raise Abort("Built-in recenter did not settle at center; check manually; no automatic retry.")

    def camera_hash(self):
        return hashlib.sha256(self.address.encode("utf-8")).hexdigest()

    def measure_gain(self,axis,gain,predicted_upper,preferred_direction=None):
        idx=self.axis_index(axis)
        self.phase=f"calibrate-{axis}-{gain:g}"
        # A successfully completed prior calibration may recenter. Never do
        # compensation movement from a failure/exception handler.
        before=self.stable()
        self.trace("calibration-center-check",pose=before,grid_reference=(self.center,self.tilt))
        self.recenter()
        self.phase=f"calibrate-{axis}-{gain:g}"
        pose=self.stable()
        if any(abs(x)>1.5 for x in pose):
            raise Abort("Calibration is not objectively centered.")
        # Pulse reference is local; grid origin is not changed.
        self.trace("calibration-local-reference",pose=pose)
        held=pose[1-idx]
        sign=self.signs.get(axis)
        desired=(preferred_direction if preferred_direction in (-1,1) else (-1 if pose[idx]>0.5 else 1))
        duration=PULSE if gain==SLOW_GAIN else (0.10 if gain==MEDIUM_GAIN else PULSE_MIN)
        # For first unknown-sign low pulse, test both directions' margin.
        command=gain if sign is None else gain*sign*desired
        direction=None if sign is None else desired
        if any(self.guard_remaining(axis,pose,d)<self.watchdog_reserve(predicted_upper)
               for d in ((-1,1) if direction is None else (direction,))):
            raise Abort("Calibration cannot safely guarantee watchdog stopping distance.")
        elapsed=self.pulse(axis,command,duration,expected=direction,reference=pose,
                           cross_reference=held,upper=predicted_upper)
        def inspect_settled(value):
            if abs(value[1-idx]-held)>CROSS_LIMIT or abs(value[idx]-pose[idx])>MAX_PULSE_TRAVEL:
                raise Abort("Calibration excursion or cross-axis drift after release.")
            if direction is not None and (value[idx]-pose[idx])*direction<-.35:
                raise Abort("Calibration feedback reversed after release.")
        after=self.stable(inspect=inspect_settled)
        delta=after[idx]-pose[idx]
        if abs(delta)<.4:
            # Osmo standard gimbal() can return a reading up to two seconds
            # old. First wait beyond that entire cache window with zero stick.
            # No fake sensor clock and no immediate retry of a zero response.
            self.trace("calibration-cache-observation",displacement_deg=delta)
            after=self.stable(settle_s=2.25,inspect=inspect_settled)
            delta=after[idx]-pose[idx]
            if abs(delta)<.15:
                raise Abort(f"No useful {axis} gain {gain} response after full cache observation ({delta:+.1f} deg); stopped.")
            # A small but genuinely observed same-direction low-gain pulse
            # may contribute once more to a cumulative measurable response.
            # Never do this after true zero, wrong direction or high-gain trial.
            if abs(delta)<.4 and gain==SLOW_GAIN:
                confirmed=1 if delta>0 else -1
                if direction is not None and confirmed!=direction:
                    raise Abort("Small low-gain response was reversed.")
                self.trace("calibration-cumulative-low",displacement_deg=delta)
                second_start=after
                extra=self.pulse(axis,command,duration,expected=confirmed,
                    reference=second_start,cross_reference=held,upper=predicted_upper)
                after=self.stable(settle_s=2.25,inspect=inspect_settled)
                step=(after[idx]-second_start[idx])*confirmed
                delta=after[idx]-pose[idx]
                if step<.10-1e-8:raise Abort("No consistent second low-gain displacement; stopped.")
                elapsed+=extra
                duration*=2
        if abs(after[1-idx]-held)>CROSS_LIMIT or not 0.4-1e-8<=abs(delta)<=MAX_PULSE_TRAVEL:
            raise Abort(f"Unreliable {axis} gain {gain} cumulative calibration ({delta:+.1f} deg); stopped.")
        if sign is None:
            sign=1 if delta>0 else -1
            self.signs[axis]=sign
        elif delta*desired<0.4:
            raise Abort(f"Axis direction changed at {gain}; stopped.")
        speed=abs(delta)/elapsed
        commanded_est=abs(delta)/duration  # includes response/coast; not physical motor telemetry
        upper=max(speed*1.5,commanded_est*1.15)
        if speed>MAX_MEASURED_SPEED:
            raise Abort(f"Effective speed {speed:.1f} deg/s exceeds trial cap; no higher gain.")
        rec={"gain":gain,"sign":sign,"direction":1 if delta>0 else -1,"displacement_deg":round(delta,4),
             "commanded_s":duration,"elapsed_s":round(elapsed,4),
             "effective_deg_s":round(speed,4),"commanded_est_deg_s":round(commanded_est,4),
             "upper_deg_s":round(upper,4)}
        self.speeds[(axis,gain)]=speed
        self.uppers[(axis,gain)]=upper
        self.trace("calibration",axis=axis,**rec)
        print(f"CAL {axis} gain {gain:.2f}: displacement {delta:+.1f}°, effective {speed:.1f}°/s; "
              f"guard estimate {upper:.1f}°/s",flush=True)
        return rec

    def set_native_fast(self):
        self.phase="native-fast-setting"
        self.stable()
        self.trace("native-speed-request",value="fast",restore="unknown prior setting; not automatic")
        self.api.post("/api/gimbal",{"action":"speed","value":"fast"},timeout=3)
        self.trace("native-speed-ack",value="fast")
        print("Native Fast mode requested; previous setting is not readable and will not be auto-restored.",flush=True)
        self.stable()

    def initial_center(self,*,need_storage):
        a,b,mode,s=self.status()
        if abs(a)>30 or abs(b)>15 or mode not in ("follow","direction_lock"):
            raise Abort("Unsafe automatic recenter start; manually face forward, near pan +/-30 and tilt +/-15 in Follow/Direction Lock.")
        if need_storage and (s.get("storage") or {}).get("shots_left",0)<len(self.sweep):
            raise Abort("Not enough available camera storage.")
        self.mode=mode
        # A single cached sample is not enough to start another job after
        # album recovery or manual handling. Observe across the full cache.
        def inspect_start(pose):
            if abs(pose[0])>30 or abs(pose[1])>15:
                raise Abort("Starting attitude left the verified recenter region.")
        self.stable(2.25,inspect=inspect_start)
        self.recenter()
        a,b,mode,s=self.status()
        if abs(a)>1.5 or abs(b)>1.5:
            raise Abort("Centered attitude lost.")
        self.center,self.tilt,self.mode=a,b,mode
        return a,b

    def calibrate_profile(self,allow_boost=False):
        # No gallery, shutter or download is touched during calibration-only.
        self.initial_center(need_storage=False)
        if self.fast_mode:self.set_native_fast()
        self.calibration_scope=True
        result={}
        try:
            for axis in ("tilt","pan"):
                records=[]
                previous=None
                for gain in (SLOW_GAIN,MEDIUM_GAIN)+(BOOST_GAINS if allow_boost else ()):
                    predicted=20.0 if previous is None else max(previous["upper_deg_s"]*1.25,
                                                                  previous["effective_deg_s"]+15)
                    pose=self.stable()
                    # Before increasing gain, allow both center directions'
                    # conservative stopping reserve. If next stage cannot fit,
                    # retain preceding safe gain, rather than forcing speed.
                    if gain>SLOW_GAIN and min(self.guard_remaining(axis,pose,d) for d in (-1,1))<self.watchdog_reserve(predicted)+2:
                        self.trace("skip-higher-gains",axis=axis,gain=gain,estimated_upper=predicted)
                        break
                    record=self.measure_gain(axis,gain,predicted)
                    records.append(record)
                    previous=record
                    if record["effective_deg_s"]>=55:
                        break
                if len(records)<2:
                    raise Abort(f"Could not calibrate both slow and normal UI gain for {axis}.")
                result[axis]=records
        finally:
            if self.started_motion:self.stop()
        # Only all-success calibration can auto-recenter.
        self.recenter(end=True)
        self.calibration_scope=False
        return {"version":8,"created_epoch":time.time(),"device_hash":self.camera_hash(),
                "native_fast_requested":bool(self.fast_mode),"allow_boost":bool(allow_boost),
                "axes":result,"note":"Estimated effective travel speeds, not direct firmware speed telemetry. Do not change speed setting before grid."}

    def verify_profile(self):
        p=self.profile
        if not isinstance(p,dict) or p.get("version")!=8 or p.get("device_hash")!=self.camera_hash():
            raise Abort("Missing or wrong camera calibration profile.")
        age=time.time()-float(p.get("created_epoch",0))
        if not 0<=age<=SESSION_AGE_LIMIT:
            raise Abort("Calibration expired; run calibration-only again after confirmation.")
        if not isinstance(p.get("native_fast_requested"),bool) or not isinstance(p.get("axes"),dict):
            raise Abort("Invalid calibration profile.")
        for axis in ("pan","tilt"):
            values=p["axes"].get(axis)
            if not isinstance(values,list) or len(values)<2:
                raise Abort("Missing axis calibration.")
            signs=set()
            gains=[]
            for r in values:
                try:
                    gain=float(r["gain"]); sign=int(r["sign"]); speed=float(r["effective_deg_s"]); upper=float(r["upper_deg_s"])
                except (KeyError,ValueError,TypeError):
                    raise Abort("Invalid calibration record.")
                if gain not in ALLOWED_GAINS or sign not in (-1,1) or not 0.1<=speed<=MAX_MEASURED_SPEED or not speed<=upper<=120:
                    raise Abort("Calibration values out of range.")
                signs.add(sign); gains.append(gain)
            if len(signs)!=1 or tuple(gains[:2])!=(SLOW_GAIN,MEDIUM_GAIN) or gains!=sorted(set(gains)):
                raise Abort("Calibration gain/sign sequence invalid.")
        self.trace("profile-accepted",native_fast=p["native_fast_requested"],age_seconds=age)

    def calibrate(self):
        # Revalidate every actually usable gain, at low-travel center. Use only
        # low, normal UI and the highest previously approved safe boost.
        self.calibration_scope=True
        try:
            for axis in ("tilt","pan"):
                options=self.profile["axes"][axis]
                approved=[x for x in options if float(x["effective_deg_s"])<=self.grid["speed"]]
                if not approved or approved[0]["gain"]!=SLOW_GAIN:
                    raise Abort("Requested speed is below measured slow gain; choose a higher estimate or recalibrate.")
                wanted=[approved[0]]
                if len(approved)>1:
                    if float(approved[1]["gain"])==MEDIUM_GAIN:wanted.append(approved[1])
                    if approved[-1] not in wanted:wanted.append(approved[-1])
                for old in wanted:
                    gain=float(old["gain"])
                    predicted=float(old["upper_deg_s"])*1.15
                    if gain==SLOW_GAIN: predicted=max(15,predicted)
                    # V8 records contain signed displacement, even if made
                    # before the explicit direction field was introduced.
                    old_delta=old.get("displacement_deg")
                    if type(old_delta) not in (int,float) or not math.isfinite(old_delta) or abs(old_delta)<.4-1e-8:
                        raise Abort("Reviewed calibration lacks a valid directional displacement.")
                    old_direction=1 if old_delta>0 else -1
                    # Revalidate the SAME previously measured direction,
                    # rather than mistaking normal directional asymmetry for
                    # an unexpected response change.
                    fresh=self.measure_gain(axis,gain,predicted,preferred_direction=old_direction)
                    if fresh["sign"]!=old["sign"] or fresh["direction"]!=old_direction or fresh["effective_deg_s"]>float(old["effective_deg_s"])*1.5+2:
                        raise Abort("Same-direction camera response changed since reviewed calibration; stop before grid.")
                    # No reviewed record exists for the other direction. Use
                    # a conservative bounded center pulse and the actual
                    # measured response, never assume symmetry or average it.
                    # A normal/boost pulse must fit the 60deg/s watchdog reserve.
                    other_upper=max(predicted,float(fresh["upper_deg_s"])*1.15,20. if gain==SLOW_GAIN else MAX_MEASURED_SPEED)
                    other=self.measure_gain(axis,gain,other_upper,preferred_direction=-old_direction)
                    if other["sign"]!=old["sign"] or other["direction"]!=-old_direction:
                        raise Abort("Opposite direction did not confirm the same axis mapping.")
                    self.directional_calibration.extend([{"axis":axis,**fresh},{"axis":axis,**other}])
                    self.speeds[(axis,gain)]=max(float(fresh["effective_deg_s"]),float(other["effective_deg_s"]))
                    self.uppers[(axis,gain)]=max(float(old["upper_deg_s"]),float(fresh["upper_deg_s"]),float(other["upper_deg_s"]))
                    self.trace("directional-calibration-envelope",axis=axis,gain=gain,positive=next(v for v in (fresh,other) if v["direction"]>0),
                               negative=next(v for v in (fresh,other) if v["direction"]<0),upper_deg_s=self.uppers[(axis,gain)])
                fitting=[g for (a,g),v in self.speeds.items() if a==axis and v<=self.grid["speed"]]
                if not fitting:raise Abort("Revalidated response exceeds speed preference even at lowest gain.")
                self.speed_ceiling[axis]=max(fitting)
                self.trace("calibrated-speed-selection",axis=axis,target_deg_s=self.grid["speed"],
                           gain_ceiling=self.speed_ceiling[axis],
                           estimated_deg_s=self.speeds[(axis,self.speed_ceiling[axis])])
        finally:
            self.calibration_scope=False

    def select_leg_gain(self,axis,error,pose,direction,ceiling):
        available=sorted((g for a,g in self.speeds if a==axis and g<=ceiling),reverse=True)
        latency=min(0.30,max(0.04,self.latency_bound))
        gap=max(self.feedback_interval_bound,RENEW_INTERVAL+2*latency)
        for gain in available:
            upper=self.uppers[(axis,gain)]
            # The requested rate must fit a full feedback interval even with
            # measured request delay; never accept wider-than-8deg samples
            # merely to get a faster result.
            if gain>SLOW_GAIN and upper*gap>MAX_PULSE_TRAVEL:
                continue
            # Begin downshifting before reaching the current faster gain's
            # watchdog reserve: reserve additional distance to coast into a
            # verified lower rate. Low gain keeps the explicit 3deg guard pad.
            extra=upper*(0.35+latency)+1.0 if gain>SLOW_GAIN else 0.0
            if self.guard_remaining(axis,pose,direction)<self.watchdog_reserve(upper)+extra:
                continue
            # At least one feedback interval + request latency + coast must
            # fit before target. For a higher gain, stop before the target;
            # for low final approach reserve the allowed +/-2degree tolerance.
            predicted=upper*(RENEW_INTERVAL+latency+0.10)+1.0
            if gain>SLOW_GAIN:
                if error<max(6.0,predicted+1.0):continue
            elif error+TOL<predicted:
                continue
            return gain,upper
        return None

    def continuous_leg(self,axis,target,held,*,low_only=False,max_gain=1.0,reference=None):
        """Bounded one-axis closed-loop hold: start, renew with feedback,
        downshift only, release. The camera's 0.5s watchdog is never disabled.
        A single short low-speed correction is allowed only after settling
        safely; it is NOT an automatic retry of a failed command."""
        idx=self.axis_index(axis)
        # Reuse only an immediately preceding stable stop/start observation
        # from this same move. A new live status still enforces every core
        # check and must agree with the settled reference before motion.
        if self.checks["repeat_precheck"] or reference is None:
            start=self.stable(settle_s=0.5)
        else:
            a,b,_,_=self.status(request_timeout=MOTION_TIMEOUT)
            start=(a,b)
            if any(abs(x-y)>.5 for x,y in zip(start,reference)):
                raise Abort("Pose changed since the confirmed settled reference; stopped before movement.")
            self.trace("reuse-settled-precheck",axis=axis,pose=start)
        error=abs(target-start[idx])
        if error<=TOL:return start
        desired=1 if target>start[idx] else -1
        if abs(start[1-idx]-held)>CROSS_LIMIT:raise Abort("Cross-axis drift before motion.")
        picked=self.select_leg_gain(axis,error,start,desired,SLOW_GAIN if low_only else max_gain)
        if picked is None:raise Abort(f"No calibrated {axis} gain fits target and watchdog stopping margins.")
        gain,upper=picked
        used_gain=gain
        prev_upper=upper
        payload={"pan":0.0,"tilt":0.0}
        payload[axis]=gain*self.signs[axis]*desired
        self.started_motion=True
        self.applied_gains[axis].add(gain)
        started=self.clock()
        deadline=started+(5.0 if low_only else 15.0)  # bounded per target
        last_send=started
        last_pose=start
        last_progress_time=started
        progress_anchor=start[idx]
        speed_anchor=start[idx]
        speed_time=started
        downshift_time=None
        lower_samples=0
        last_sample_time=started
        direction=desired
        self.trace("continuous-start",axis=axis,pose=start,target=target,gain=gain,upper=upper,
                   reserve=self.watchdog_reserve(upper),low_correction=low_only)
        try:
            self.api.post("/api/gimbal/stick",payload,timeout=MOTION_TIMEOUT)
            for _ in range(120):
                if self.clock()>=deadline:
                    raise Abort(f"{axis} continuous target timed out; stopped.")
                self.sleep(RENEW_INTERVAL)
                a,b,_,_=self.status(request_timeout=MOTION_TIMEOUT)
                now=self.clock()
                pose=(a,b)
                if now-last_send>RENEW_GAP_LIMIT:
                    raise Abort("Control latency too high to renew before stick watchdog.")
                if abs(pose[1-idx]-held)>CROSS_LIMIT or abs(pose[1-idx]-start[1-idx])>CROSS_LIMIT:
                    raise Abort(f"Unexpected cross-axis drift during {axis}: {pose}.")
                step=(pose[idx]-last_pose[idx])*desired
                gap=now-last_sample_time
                self.feedback_interval_bound=max(0.13,0.995*self.feedback_interval_bound,gap)
                if step<-0.5 or step>MAX_PULSE_TRAVEL:
                    raise Abort(f"{axis} feedback jumped/changed direction: {step:+.1f} deg.")
                if (target-pose[idx])*desired < -TOL:
                    raise Abort(f"{axis} overshot target beyond tolerance; stopped.")
                if abs(pose[idx]-target)<=TOL:
                    self.trace("continuous-target-release",axis=axis,pose=pose,target=target)
                    break
                if (pose[idx]-progress_anchor)*desired>=0.4:
                    progress_anchor=pose[idx]
                    last_progress_time=now
                elif now-last_progress_time>=0.9:
                    raise Abort(f"{axis} stalled; stopped.")
                # Monitor measured aggregate travel speed over a useful time
                # span, not a single quantized 0.1s attitude sample.
                if downshift_time is None and now-speed_time>=0.4:
                    velocity=(pose[idx]-speed_anchor)*desired/(now-speed_time)
                    if velocity>MAX_MEASURED_SPEED:
                        raise Abort("Measured movement exceeded trial speed cap.")
                    key=(axis,gain)
                    if velocity>0:
                        self.speeds[key]=max(velocity,0.8*self.speeds[key]+0.2*velocity)
                        self.uppers[key]=max(self.uppers[key],velocity*1.5)
                    speed_anchor=pose[idx]
                    speed_time=now
                    prev_upper=max(prev_upper,self.uppers[key])
                # The previously commanded rate may coast after downshifting.
                # Keep its stopping reserve until a full lower-rate observation;
                # a safe early release is preferred to renewing near a guard.
                if downshift_time is not None:
                    # Each sample reflects the last command interval. Discard
                    # the first mixed-rate sample if too fast; require two
                    # consecutive low-speed samples across at least .25s.
                    observed=max(0.0,step/max(0.01,now-last_sample_time))
                    if observed<=self.uppers[(axis,gain)]:
                        lower_samples+=1
                    else:
                        lower_samples=0
                        prev_upper=max(prev_upper,observed*1.5)
                    if lower_samples>=2 and now-downshift_time>=0.25:
                        prev_upper=max(self.uppers[(axis,gain)],observed*1.5)
                        downshift_time=None
                        # This is the first verified lower-rate interval. Do
                        # not contaminate its rate estimate with preceding coast.
                        speed_anchor=pose[idx]
                        speed_time=now
                guard=self.guard_remaining(axis,pose,desired)
                if guard<self.watchdog_reserve(prev_upper):
                    self.trace("continuous-guard-release",axis=axis,pose=pose,upper=prev_upper)
                    break
                error=abs(target-pose[idx])
                picked=self.select_leg_gain(axis,error,pose,desired,gain)
                if picked is None:
                    self.trace("continuous-margin-release",axis=axis,pose=pose,error=error)
                    break
                new_gain,new_upper=picked
                if new_gain<gain:
                    # If current faster command could coast outside the allowed
                    # target tolerance before the lower gain takes effect, stop.
                    if error+TOL<prev_upper*(0.12+max(0.04,self.latency_bound))+1:
                        self.trace("continuous-early-release",axis=axis,pose=pose,error=error)
                        break
                    self.trace("continuous-downshift",axis=axis,old=gain,new=new_gain,pose=pose)
                    gain=new_gain
                    self.applied_gains[axis].add(gain)
                    # After a slower-rate command, retain faster reserve for
                    # the following sample; update only after verified progress.
                    speed_anchor=pose[idx]
                    speed_time=now
                    prev_upper=max(prev_upper,new_upper)
                    downshift_time=now
                    lower_samples=0
                elif downshift_time is None:
                    prev_upper=max(new_upper,self.uppers[(axis,gain)])
                # In all cases keep watching fresh state and the current
                # watchdog reserve; there is no unobserved long open-loop move.
                payload[axis]=gain*self.signs[axis]*desired
                last_send=now
                last_pose=pose
                last_sample_time=now
                self.api.post("/api/gimbal/stick",payload,timeout=MOTION_TIMEOUT)
            else:
                raise Abort("Continuous renewal count exhausted.")
        finally:
            self.stop()
        settled=self.stable(settle_s=0.5)
        if abs(settled[1-idx]-held)>CROSS_LIMIT:
            raise Abort("Cross-axis drift after release.")
        if (target-settled[idx])*desired < -TOL:
            raise Abort("Target overshot after release.")
        if (settled[idx]-start[idx])*desired <0.4:
            raise Abort("No useful continuous-leg progress.")
        self.trace("continuous-stopped",axis=axis,pose=settled,target=target,
                   elapsed_s=self.clock()-started)
        return settled

    def move_axis(self,axis,target,held,reference=None):
        idx=self.axis_index(axis)
        pose=self.continuous_leg(axis,target,held,max_gain=self.speed_ceiling[axis],reference=reference)
        error=abs(pose[idx]-target)
        if error>TOL:
            # A planned safety release is not failure. One more *lower-rate*
            # closed-loop leg is allowed; never rerun a failed command or
            # remove margins. The original error branches still abort instantly.
            self.trace("single-conservative-leg",axis=axis,error=error)
            pose=self.continuous_leg(axis,target,held,low_only=error<=6,max_gain=min(MEDIUM_GAIN,self.speed_ceiling[axis]),reference=pose)
        if abs(pose[idx]-target)>TOL:
            raise Abort("Single low correction did not reach target; no shutter.")
        return pose

    def move(self,target_pan,target_tilt):
        a,b=self.stable(settle_s=0.5)
        # Move tilt once first while preserving current pan; then sweep pan
        # holding the requested row angle. At most one bounded correction.
        if abs(b-target_tilt)>TOL:
            a,b=self.move_axis("tilt",target_tilt,a,reference=(a,b))
        if abs(a-target_pan)>TOL:
            a,b=self.move_axis("pan",target_pan,target_tilt,reference=(a,b))
        if abs(b-target_tilt)>TOL:
            a,b=self.move_axis("tilt",target_tilt,target_pan,reference=(a,b))
        # Fast mode retains a real settled observation (>=0.5s, >=3
        # status samples), the exact same angular tolerance and all guards.
        # Strict mode collects the extra half second / two samples.
        a,b=self.stable(settle_s=1.0 if self.checks["precise_recheck"] else 0.5)
        if abs(a-target_pan)>TOL or abs(b-target_tilt)>TOL:
            raise Abort("Pose drifted away from target before shutter; no shutter.")
        return a,b

    def gallery(self):
        self.thermal_poll()
        old = self.api.call("/api/media")
        if old.get("state") == "listing":
            raise Abort("Gallery is already refreshing.")
        old_updated = old.get("updated") or 0
        result = self.api.post("/api/media/refresh")
        if result.get("already"):
            raise Abort("Gallery refresh already active.")
        end = self.clock()+45
        while self.clock() < end:
            self.thermal_poll()
            m = self.api.call("/api/media")
            if m.get("error"):
                raise Abort(f"Gallery error: {m['error']}")
            if m.get("state") == "idle" and (m.get("updated") or 0)>old_updated:
                if m.get("cached") or m.get("partial") or not isinstance(m.get("files"), list):
                    raise Abort("Incomplete or cached gallery; cannot select new photos safely.")
                return m
            self.sleep(0.5)
        raise Abort("Gallery refresh timed out.")

    def wait_preview(self):
        # state.gimbal() guarantees an attitude is less than 2 seconds old but
        # doesn't expose its actual timestamp. Require a valid uninterrupted
        # pose over more than that cache interval: five+ samples spanning >=2s.
        deadline = self.clock()+20
        stable_since = None
        samples = 0
        previous = None
        last_reason = "no sample"
        while self.clock()<deadline:
            try:
                a,b,_,_ = self.status(preview_wait=True)
                now = self.clock()
                if previous is None or abs(a-previous[0])>0.5 or abs(b-previous[1])>0.5:
                    stable_since = now
                    samples = 1
                else:
                    samples += 1
                previous = (a,b)
                last_reason = f"waiting for continuous stable pose ({samples} valid samples)"
                self.trace("preview-valid-sample", samples=samples, stable_s=round(now-stable_since,3))
                if samples>=5 and now-stable_since>=2.0:
                    self.trace("fresh-preview-ready", samples=samples, stable_s=round(now-stable_since,3))
                    return
            except PreviewPending as exc:
                last_reason = str(exc)
                stable_since = None
                samples = 0
                previous = None
                self.trace("preview-pending", reason=last_reason)
            self.sleep(0.5)
        raise Abort(f"Live preview or original gimbal pose did not recover within 20s: {last_reason}. No motion or capture was started.")

    def finish_gallery(self):
        """Return to ordinary preview after verified downloads. Album transitions
        can change or temporarily invalidate attitude. Observe first, never jog
        toward a guessed center, and keep verified files even if recovery fails."""
        self.phase="final-preview-recovery"
        recovery={"ready":False,"last_reported":None,"recenter_attempted":False}
        try:
            self.api.post("/api/media/mode/off",timeout=3)
            self.trace("final-gallery-exit-ack")
            deadline=self.clock()+20
            anchor=None
            since=None
            samples=0
            waiting="no valid sample"
            while self.clock()<deadline:
                s=self.api.call("/api/status",timeout=3)
                self.check_thermal(s)
                if (s.get("active") or {}).get("address")!=self.address:
                    raise Abort("Camera identity changed after downloads.")
                p=s.get("pocket") or {};g=p.get("gimbal") or {}
                a,b=g.get("pan"),g.get("tilt")
                valid=all(type(x) in (int,float) and math.isfinite(x) for x in (a,b))
                if valid:recovery["last_reported"]=[float(a),float(b)]
                age=s.get("video_age")
                record=s.get("record") or {}
                ordinary=(s.get("fresh") is True and not s.get("playback")
                          and not s.get("media_mode") and s.get("media_state")=="idle"
                          and not s.get("downloads_active")
                          and type(age) in (int,float) and math.isfinite(age) and 0<=age<=2
                          and p.get("model_id")==33 and p.get("facing")=="away"
                          and p.get("zoom")==1.0 and s.get("photo_mode") is True
                          and s.get("capture_mode_name")=="Photo"
                          and g.get("mode")==self.mode
                          and record.get("state")=="idle" and not record.get("photo_busy")
                          and not record.get("storing"))
                safe=(valid and abs(a)<=50 and abs(b)<=45
                      and abs(a)<=PAN_ABS_LIMIT and abs(b)<=TILT_ABS_LIMIT
                      and abs(a-self.center)<=PAN_REL_LIMIT
                      and abs(b-self.tilt)<=TILT_REL_LIMIT)
                self.trace("final-preview-sample",ordinary=ordinary,
                           pan=a if valid else None,tilt=b if valid else None,
                           safe_recenter=bool(safe))
                if not ordinary or not safe:
                    waiting=("ordinary photo preview not ready" if not ordinary
                             else "reported pose outside verified recenter region")
                    anchor=None;since=None;samples=0
                elif anchor is None or abs(a-anchor[0])>.5 or abs(b-anchor[1])>.5:
                    anchor=(float(a),float(b));since=self.clock();samples=1
                else:
                    samples+=1
                    if samples>=5 and self.clock()-since>=2.25:
                        # Status checks still apply immediately before the
                        # existing guarded firmware recenter, if needed.
                        aa,bb,_,_=self.status()
                        if abs(aa-anchor[0])>.5 or abs(bb-anchor[1])>.5:
                            anchor=None;since=None;samples=0
                        else:
                            if abs(aa)>1.5 or abs(bb)>1.5:
                                recovery["recenter_attempted"]=True
                                self.recenter(end=True)
                                self.phase="final-recenter-verification"
                            def centered(pose):
                                if abs(pose[0])>1.5 or abs(pose[1])>1.5:
                                    raise Abort("Centered attitude lost after gallery.")
                            final_pose=self.stable(2.25,inspect=centered)
                            recovery.update(ready=True,last_reported=list(final_pose),reason="Ordinary preview and center verified.")
                            self.trace("final-recovery-ready",pan=final_pose[0],tilt=final_pose[1])
                            return recovery
                self.sleep(.25)
            raise Abort("Post-download preview recovery timed out: "+waiting)
        except (Exception,KeyboardInterrupt) as exc:
            # No retry or recovery motion after an uncertain/invalid state.
            # File verification already succeeded; the capture manifest is
            # returned normally with a separate readiness warning.
            recovery["reason"]=str(exc) or type(exc).__name__
            self.trace("final-recovery-pending",**recovery)
            return recovery

    def photograph(self, target_pan,target_tilt):
        a,b = self.move(target_pan,target_tilt)
        print(f"Shot {len(self.shots)+1}/{len(self.sweep)} at pan {a:.1f}, tilt {b:.1f}", flush=True)
        # One single shutter call; no repeat even if the acknowledgement is ambiguous.
        self.api.post("/api/photo", timeout=8)
        self.shots.append({"pan":a,"tilt":b})
        deadline = self.clock()+15
        started = self.clock()
        while self.clock()<deadline:
            _,_,_,s = self.status(busy_ok=True)
            r=s["record"]
            if self.clock()-started>=2.5 and not r["photo_busy"] and not r["storing"]:
                return
            self.sleep(0.3)
        raise Abort("Shutter sent once but saving did not finish. Check the camera manually.")

    @staticmethod
    def key(f):
        return f["storage"],f["path"]

    def run(self,verify_local=True):
        self.status()
        self.verify_profile()  # before movement, recenter, or gallery access
        if verify_local and shutil.disk_usage(ROOT).free < (64+16*len(self.sweep))*1024*1024:
            raise Abort("Insufficient local disk reserve for requested capture.")
        self.capture_deadline=self.clock()+min(1080,max(240,60+20*len(self.sweep)))
        if len(self.sweep)>25:
            print("EXPERIMENTAL >25 photos; not yet real-device validated; thermal and deadline guards active.",flush=True)
        a,b=self.initial_center(need_storage=True)
        targets=[(a+dy,b+dt) for dy,dt in self.sweep]
        if any(abs(y)>46.5001 or abs(t)>41.5001 or abs(y-a)>45.0001 or abs(t-b)>40.0001 for y,t in targets):
            raise Abort("Grid target outside centered 45-degree yaw / 40-degree tilt plan.")
        self.trace("preflight-accepted",targets=targets)
        self.phase="baseline-gallery"
        initial=self.gallery()
        self.phase="preview-recovery"
        self.wait_preview()
        aa,bb=self.stable()
        if abs(aa-a)>1.5 or abs(bb-b)>1.5:
            raise Abort("Camera moved before the sweep.")
        baseline={self.key(f) for f in initial["files"]}
        try:
            self.phase="revalidate-reviewed-calibration"
            self.calibrate()
            # Keep 25 pictures with equal row/column spacing. If the measured
            # low-rate watchdog reserve cannot reach a nominal edge within
            # tolerance, reduce that axis's PLAN, never the safety guard.
            y_guard=min(PAN_REL_LIMIT,PAN_ABS_LIMIT-abs(self.center))
            t_guard=min(TILT_REL_LIMIT,TILT_ABS_LIMIT-abs(self.tilt))
            y_span=min(self.grid["yaw"],max(0.,y_guard-self.watchdog_reserve(self.uppers[("pan",SLOW_GAIN)])+TOL-0.75))
            t_span=min(self.grid["tilt"],max(0.,t_guard-self.watchdog_reserve(self.uppers[("tilt",SLOW_GAIN)])+TOL-0.75))
            if self.grid.get("bounds") is not None or self.grid.get("regions") is not None:
                # Explicit ROI is exact: never silently move or resize the requested grid.
                # Reject after conservative calibrated margin validation, before any shutter.
                if y_span+1e-9<self.grid["yaw"] or t_span+1e-9<self.grid["tilt"]:
                    raise Abort("Explicit range is outside the measured stopping margin. Narrow the range; no photos taken.")
                self.plan=self.sweep
            else:
                if (self.grid["yaw"] and y_span<self.grid["yaw"]*.70) or (self.grid["tilt"] and t_span<self.grid["tilt"]*.67):
                    raise Abort("Calibrated stopping margin cannot cover requested grid; reduce range.")
                try:self.plan=grid_offsets(self.grid["rows"],self.grid["cols"],y_span,t_span)
                except ValueError as exc:raise Abort("Actual safe span cannot maintain requested grid spacing: "+str(exc))
            self.trace("safe-grid-span",yaw_span=y_span,tilt_span=t_span,targets=self.plan,
                       requested={k:v for k,v in self.grid.items() if k!="offsets"})
            print(f"SAFE GRID PLAN: yaw +/-{y_span:.2f}deg; tilt +/-{t_span:.2f}deg; {len(self.plan)} shots",flush=True)
            for pan_offset,tilt_offset in self.plan:
                self.phase=f"shoot-{len(self.shots)+1}"
                self.trace("target",target_pan=a+pan_offset,target_tilt=b+tilt_offset)
                self.photograph(a+pan_offset,b+tilt_offset)
        finally:
            if self.started_motion:
                self.trace("cleanup")
                self.stop()
        # The capture loop and its release cleanup completed without exceptions.
        # Recenter only here, before final gallery mode; no recenter from
        # exception/finally branches. Subsequent file checks remain strict.
        self.recenter(end=True)
        self.phase = "final-gallery"
        final=self.gallery()
        if initial.get("stores") != final.get("stores"):
            raise Abort("Storage set changed; no automatic download.")
        newer=[f for f in final["files"] if self.key(f) not in baseline]
        jpgs=[f for f in newer if str(f["name"]).lower().endswith((".jpg",".jpeg"))]
        if len(self.shots)!=len(self.sweep) or len(jpgs)!=len(self.sweep) or len(newer)!=len(jpgs):
            raise Abort(f"Expected exactly {len(self.sweep)} new JPEG files; found {len(jpgs)} JPEGs and {len(newer)} new files. No automatic download.")
        if len({f["name"] for f in jpgs})!=len(self.sweep) or any(int(f["size"])<=0 or f.get("downloaded") for f in jpgs):
            raise Abort("Ambiguous filenames, invalid sizes, or preexisting download; no download.")
        jpgs.sort(key=lambda f: (f.get("stamp") or "", f["name"]))
        if not all(f.get("stamp") for f in jpgs) or len({f["stamp"] for f in jpgs})!=len(self.sweep):
            raise Abort("Ambiguous photo chronology; no automatic download.")
        folder=Path(final["folder"])
        destination=folder
        if verify_local:folder,destination=verified_download_locations(folder)
        items=[{k:f[k] for k in ("storage","path","name","size")} for f in jpgs]
        for f in items:
            if Path(f["name"]).name!=f["name"] or "/" in f["name"] or "\\" in f["name"]:
                raise Abort("Unexpected photo filename.")
        if verify_local:check_capture_destinations(folder,destination,items)
        self.thermal_poll()
        queued=self.api.post("/api/media/download",{"items":items})
        if queued.get("queued")!=len(self.sweep):
            raise Abort("Download queue did not acknowledge all new photos.")
        end=self.clock()+min(360,max(180,60+6*len(self.sweep)))
        wanted={(f["storage"],f["path"]):f for f in items}
        while self.clock()<end:
            self.thermal_poll()
            d=self.api.call("/api/media/downloads")
            received={self.key(f):f for f in d.get("items",[]) if self.key(f) in wanted}
            if any(f.get("state") in ("failed","error","cancelled") for f in received.values()):
                raise Abort("One of the new photo downloads failed.")
            if len(received)==len(self.sweep) and all(f.get("state")=="done" or f.get("done")==wanted[k]["size"]
                                        for k,f in received.items()):
                # Verify bytes on disk without viewing or decoding any photos.
                if not verify_local or all((folder/f["name"]).is_file() and (folder/f["name"]).stat().st_size==f["size"]
                                           for f in items):
                    if verify_local:
                        copy_capture_originals(folder,destination,items)
                    for shot,f in zip(self.shots,items): shot.update(f)
                    result={"folder":str(destination),"source_download_folder":str(folder),"photos":self.shots,
                            "grid":{"rows":self.grid["rows"],"cols":self.grid["cols"],
                                    "requested_yaw_half_deg":self.grid["yaw"],"requested_pitch_half_deg":self.grid["tilt"],
                                    "planned_yaw_half_deg":y_span,"planned_pitch_half_deg":t_span,
                                    "requested_bounds_deg":self.grid.get("bounds"), "requested_regions":self.grid.get("regions"), "coverage_mode":self.grid.get("coverage"), "kept_indices":self.grid.get("keep"), "coverage_model":self.grid.get("model"), "planned_offsets_deg":self.plan,
                                    "speed_target_deg_s":self.grid["speed"],
                                    "speed_gain_ceiling":self.speed_ceiling,"verification_options":self.checks,"directional_calibration":self.directional_calibration}}
                    result["camera_recovery"]=self.finish_gallery()
                    return result
            self.sleep(0.5)
        raise Abort("Download confirmation timed out; originals remain on camera.")


class Fake:
    """Deterministic simulated camera, never connects to real hardware."""
    def __init__(self, pan_sign=1,tilt_sign=1,jitter=False,fault=None,max_speed=45):
        self.t=100.0
        self.pose=[0.,0.]
        self.signs=[pan_sign,tilt_sign]
        self.stick=[0.,0.]
        self.jitter=jitter
        self.fault=fault
        self.max_speed=max_speed
        self.native_fast=False
        self.seq=0
        self.files=[]
        self.updated=1.
        self.queued=[]
        self.recent_count=0
        self.native_requests=0
        self.shot_count=0
        self.pulse_count=0
        self.stop_count=0
        self.first_gallery=False
        self.preview_samples=0
        self.pose_at_shot=[]
        self.held_samples=[]
        self.pulse_start=None
        self.max_hold=0.
    def clock(self): return self.t
    def sleep(self,n):
        for i,g in enumerate(self.stick):
            if g==0: continue
            # Calibratable approximate response; not a claim about V7 hardware.
            gain=abs(g)
            speeds={SLOW_GAIN:(4.2 if i==0 else 4.0),MEDIUM_GAIN:(25 if i==0 else 24),
                    0.75:36,0.85:48,1.0:60}
            speed=min(self.max_speed,speeds[gain])
            if self.native_fast: speed=min(self.max_speed,speed*1.10)
            if self.fault=="stall" and self.pulse_count>6: speed=0
            if self.fault=="no-tilt" and i==1: speed=0
            if self.fault=="overshoot" and self.pulse_count>6: speed=200
            self.pose[i]+=(1 if g>0 else -1)*speed*self.signs[i]*n
        self.t+=n
    def call(self,p,timeout=3):
        if p=="/api/status":
            if self.jitter:
                self.seq+=1
                self.sleep((.035,.06,.09)[self.seq%3])
            if self.fault=="latency" and any(self.stick):
                self.sleep(.32)
            a,b=self.pose
            media=False
            if self.first_gallery:
                self.preview_samples+=1
                if self.fault in ("gallery-transition","gallery-persistent") and (
                    self.preview_samples<=2 or self.fault=="gallery-persistent"):
                    media=self.preview_samples==1
                    b=-179.5
            if self.fault=="wrap" and self.pulse_count>6: b=-179.5
            if self.fault=="cross" and any(self.stick):
                if self.stick[0]: b+=6
                else: a+=6
            fresh=self.fault!="stale" and not (self.fault=="stale-during-motion" and any(self.stick))
            status={"connected":True,"fresh":fresh,"stage":"on","active":{"address":"mock"},
               "battery":{"percent":65,"temp":45.0},
               "pocket":{"model_id":33,"facing":"you" if self.fault=="selfie" else "away",
                         "zoom":1.,"gimbal":{"pan":a,"tilt":b,"mode":"follow"}},
               "photo_mode":True,"capture_mode_name":"Photo",
               "record":{"state":"idle","storing":False,"photo_busy":False},"video_age":2.5 if media else 0.,
               "media_mode":media,"playback":media,"media_state":"idle","storage":{"shots_left":50}}
            if self.fault=="cross" and self.pulse_count and not any(self.stick) and self.pulse_count==1:
                # persist simulated cross-axis shift until post-release sample catches it
                status["pocket"]["gimbal"]["pan"]+=6
            return status
        if p=="/api/media":
            return {"state":"idle","updated":self.updated,"cached":False,"partial":False,"files":list(self.files),
                    "stores":{"internal":"ok"},"folder":"mock"}
        if p=="/api/media/downloads":
            return {"items":[dict(f,state="done",done=f["size"]) for f in self.queued]}
        raise AssertionError(p)
    def post(self,p,payload=None,timeout=3):
        if self.jitter:
            self.sleep((.03,.05,.065)[self.seq%3])
        if p=="/api/gimbal/stick":
            v=[payload["pan"],payload["tilt"]]
            assert sum(x!=0 for x in v)<=1, "no dual-axis control"
            if any(v) and not any(self.stick):
                self.pulse_count+=1
                self.pulse_start=self.t
            if not any(v):
                self.stop_count+=1
                if self.pulse_start is not None:
                    self.max_hold=max(self.max_hold,self.t-self.pulse_start)
                    self.pulse_start=None
            self.stick=v
        elif p=="/api/gimbal":
            if payload=={"action":"speed","value":"fast"}:
                self.native_requests+=1
                self.native_fast=True
            else:
                assert payload=={"action":"recenter"} and not any(self.stick)
                self.recent_count+=1
                if self.fault!="stuck-recenter":
                    self.pose=[0.,0.]
        elif p=="/api/photo":
            assert not any(self.stick)
            self.shot_count+=1
            self.pose_at_shot.append(tuple(self.pose))
            name=f"mock{self.shot_count:02d}.JPG"
            if not(self.fault=="missing" and self.shot_count==getattr(self,"expected_shots",len(SWEEP))):
                self.files.append({"name":name,"path":"DCIM/"+name,"storage":1,
                                   "stamp":f"{self.shot_count:02d}","size":100})
            if self.fault=="ambiguous":
                self.files.append({"name":"extra.DNG","path":"DCIM/extra.DNG","storage":1,"stamp":"extra","size":100})
        elif p=="/api/media/refresh":
            self.updated+=1
            self.first_gallery=True
        elif p=="/api/media/download":
            self.queued=payload["items"]
            return {"ok":True,"queued":len(self.queued)}
        elif p=="/api/media/mode/off":
            return {"ok":True}
        else: raise AssertionError(p)
        return {"ok":True}


def self_test():
    safe_profiles={}
    for max_speed in (30,45,60):
        for jitter in (False,True):
            fake=Fake(jitter=jitter,max_speed=max_speed)
            with contextlib.redirect_stdout(io.StringIO()):
                profile=Sweep(fake,fake.clock,fake.sleep).calibrate_profile(True)
            assert fake.shot_count==0 and not fake.queued and not any(fake.stick)
            assert fake.native_requests==0
            gains={a:[x["gain"] for x in profile["axes"][a]] for a in ("pan","tilt")}
            speeds={a:profile["axes"][a][-1]["effective_deg_s"] for a in gains}
            safe_profiles[(max_speed,jitter)]=profile
            print("CALIBRATION MOCK",max_speed,jitter,"gains",gains,"last speeds",speeds)
            run=Fake(jitter=jitter,max_speed=max_speed)
            start=run.t
            grid=Sweep(run,run.clock,run.sleep,profile=profile)
            with contextlib.redirect_stdout(io.StringIO()):
                out=grid.run(False)
            assert len(out["photos"])==25 and run.shot_count==25 and len(run.queued)==25
            assert not any(run.stick) and run.pose==[0.,0.]
            assert all(abs(a-y)<=TOL and abs(b-t)<=TOL for (a,b),(y,t) in zip(run.pose_at_shot,grid.plan))
            assert run.max_hold<=15.31 and run.native_requests==0
            print("GRID MOCK",max_speed,jitter,round(run.t-start,1),"s","gains used",
                  {k:sorted(v) for k,v in grid.applied_gains.items()})
    for ps,ts in ((1,-1),(-1,1),(-1,-1)):
        fake=Fake(ps,ts,max_speed=45)
        with contextlib.redirect_stdout(io.StringIO()):
            profile=Sweep(fake,fake.clock,fake.sleep).calibrate_profile(True)
        run=Fake(ps,ts,max_speed=45)
        with contextlib.redirect_stdout(io.StringIO()):
            out=Sweep(run,run.clock,run.sleep,profile=profile).run(False)
        assert len(out["photos"])==25 and run.pose==[0.,0.] and not any(run.stick)
        print("AXIS SIGN MOCK",ps,ts,"PASS")
    profile=safe_profiles[(45,False)]
    for fault in ("stale","stale-during-motion","wrap","cross","no-tilt","stall","overshoot","latency",
                  "selfie","gallery-persistent","missing","ambiguous"):
        fake=Fake(fault=fault,max_speed=45)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                Sweep(fake,fake.clock,fake.sleep,profile=profile).run(False)
        except Abort as exc:
            assert not any(fake.stick) and not fake.queued, (fault,str(exc))
            print("SAFE ABORT",fault,str(exc))
        else: raise AssertionError(f"{fault} must abort")
    fake=Fake()
    fake.pose=[54.,0.]
    try: Sweep(fake,fake.clock,fake.sleep,profile=profile).run(False)
    except Abort: assert fake.recent_count==0 and fake.shot_count==0 and fake.pulse_count==0
    else: raise AssertionError("unsafe start must abort")
    for bad in (None,dict(profile,device_hash="wrong"),dict(profile,created_epoch=0)):
        fake=Fake()
        try: Sweep(fake,fake.clock,fake.sleep,profile=bad).run(False)
        except Abort: assert fake.recent_count==0 and fake.shot_count==0 and fake.pulse_count==0
        else: raise AssertionError("profile must be valid before motion")
    fake=Fake(fault="cross")
    try: Sweep(fake,fake.clock,fake.sleep).calibrate_profile(True)
    except Abort: assert fake.shot_count==0 and not any(fake.stick) and fake.recent_count==0
    else: raise AssertionError("cross drift during calibration must abort")
    class RealOffset(Fake):
        def post(self,p,payload=None,timeout=3):
            result=super().post(p,payload,timeout)
            if p=="/api/gimbal" and payload=={"action":"recenter"}:
                self.pose=[-0.1,1.3]
            return result
    fake=RealOffset(tilt_sign=-1)
    fake.pose=[0.,-1.3]
    ctl=Sweep(fake,fake.clock,fake.sleep)
    ctl.center=-0.1;ctl.tilt=1.3;ctl.mode="follow";ctl.calibration_scope=True
    ctl.signs["tilt"]=-1
    with contextlib.redirect_stdout(io.StringIO()):
        record=ctl.measure_gain("tilt",0.75,45.)
    assert fake.recent_count==0 and record["sign"]==-1 and fake.shot_count==0
    print("SELF TEST PASS (staged calibration 30/45/60 response, latency, all signs, exact 25 images, guards, profile gate, real offset regression; zero hardware calls)")


def read_profile(path):
    p=Path(path).resolve()
    if not p.is_relative_to(ROOT.resolve()) or not p.name.startswith("Pocket360-v8-calibration-") or p.suffix!=".json":
        raise Abort("Use a reviewed calibration JSON generated beside this script.")
    return json.loads(p.read_text(encoding="utf-8"))


def save_profile(profile):
    stamp=time.strftime("%Y%m%d-%H%M%S")
    p=ROOT/f"Pocket360-v8-calibration-{stamp}.json"
    with p.open("x",encoding="utf-8") as f:
        json.dump(profile,f,ensure_ascii=False,indent=2)
    print(f"CALIBRATION PROFILE: {p}",flush=True)
    print(json.dumps(profile,ensure_ascii=False,indent=2),flush=True)


def run_auto(api,params,profile=None,clock=time.monotonic,sleep=time.sleep,verify_local=True,save=None):
    """One operator-started job. A missing/invalid calibration is refreshed
    once, without native speed changes, before the guarded capture path.
    """
    planned=grid_config(**params)
    probe=Sweep(api,clock,sleep,profile=profile,grid=params,verbose=True)
    _,_,_,status=probe.status()  # connection, thermal & identity before policy decision
    if (status.get("storage") or {}).get("shots_left",0)<len(planned["offsets"]):
        raise Abort("Not enough available camera storage.")
    if verify_local and shutil.disk_usage(ROOT).free<(64+16*len(planned["offsets"]))*1024*1024:
        raise Abort("Insufficient local disk reserve for requested capture.")
    address=probe.address
    try:
        if not isinstance(profile,dict) or profile.get("native_fast_requested") is not False:
            raise Abort("No compatible ordinary-speed calibration.")
        probe.verify_profile()
    except (Abort,ValueError,TypeError,KeyError):
        print("AUTO STAGE: calibrating",flush=True)
        calibrator=Sweep(api,clock,sleep,verbose=True)
        calibrator.address=address   # refuse camera change within one operator job
        calibrator.capture_deadline=clock()+180
        profile=calibrator.calibrate_profile(False)  # no boost or mode change
        if save is not None:save(profile)
    # A new Sweep repeats strict start thermal/connection/attitude and profile
    # identity checks, including the original calibrated-gain revalidation.
    print("AUTO STAGE: capture",flush=True)
    runner=Sweep(api,clock,sleep,profile=profile,grid=params,verbose=True)
    runner.address=address
    return runner.run(verify_local)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    opts=parser.add_mutually_exclusive_group()
    opts.add_argument("--calibrate-only",action="store_true",help="center microburst calibration only, zero captures")
    opts.add_argument("--run",action="store_true",help="actual configurable grid, requires a reviewed recent profile")
    opts.add_argument("--run-auto",action="store_true",help="operator-started grid; refresh missing/invalid calibration once before capture")
    opts.add_argument("--self-test",action="store_true",help="offline in-memory simulations")
    parser.add_argument("--allow-boost",action="store_true",help="explicitly permit staged .75/.85/1.0 calibration (only calibrate-only)")
    parser.add_argument("--fast-mode",action="store_true",help="set native Fast once during calibration (previous value unreadable)")
    parser.add_argument("--profile",help="reviewed calibration JSON, required for grid")
    parser.add_argument("--rows",type=int,default=5)
    parser.add_argument("--cols",type=int,default=5)
    parser.add_argument("--yaw",type=float,default=45.,help="centered half-range degrees")
    parser.add_argument("--tilt",type=float,default=40.,help="centered half-range degrees")
    parser.add_argument("--union-json",help="precise union waypoints and estimated lens model")
    parser.add_argument("--optimization-json",help="reviewed keep indices and estimated lens model")
    parser.add_argument("--regions-json",help="explicit region list; only validated recentered envelope")
    parser.add_argument("--bounds",nargs=4,type=float,metavar=("Y_MIN","Y_MAX","P_MIN","P_MAX"),help="exact recentered rectangle, requires the existing safe envelope")
    parser.add_argument("--speed",type=float,default=60.,help="calibrated effective speed preference, not motor guarantee")
    parser.add_argument("--reuse-settled-precheck",action="store_true",help="reuse immediately verified settled pose; still require a new valid status before motion")
    parser.add_argument("--short-angle-recheck",action="store_true",help="use 0.5s settled window instead of optional extra 0.5s, same target tolerance")
    args=parser.parse_args()
    params={"rows":args.rows,"cols":args.cols,"yaw":args.yaw,"tilt":args.tilt,"speed":args.speed,"checks":{"repeat_precheck":not args.reuse_settled_precheck,"precise_recheck":not args.short_angle_recheck}}
    if args.bounds is not None:params["bounds"]=args.bounds
    if args.regions_json is not None:
        try:params["regions"]=json.loads(args.regions_json)
        except ValueError:parser.error("--regions-json is not valid JSON")
    if args.optimization_json is not None:
        try:
            opt=json.loads(args.optimization_json)
            if not isinstance(opt,dict) or set(opt)!={"keep","model"}:raise ValueError()
            params.update(opt)
        except ValueError:parser.error("--optimization-json must contain keep and model")
    if args.union_json is not None:
        if args.optimization_json is not None:parser.error("Use one route format.")
        try:
            opt=json.loads(args.union_json)
            if not isinstance(opt,dict) or set(opt) not in ({"waypoints","model"},{"waypoints","model","coverage"}):raise ValueError()
            params.update(opt)
        except ValueError:parser.error("--union-json must contain waypoints and model")
    try:validated=grid_config(**params)
    except ValueError as e:parser.error(str(e))
    if args.self_test: self_test();return 0
    if not(args.run or args.run_auto or args.calibrate_only):
        print("DRY RUN: no camera calls. Calibration-only, then review profile and explicit run of 25-photo grid.")
        print("PROPOSED GRID (not final measured coverage)",json.dumps(validated,ensure_ascii=False))
        return 0
    if (args.fast_mode or args.allow_boost) and not args.calibrate_only:
        parser.error("--fast-mode/--allow-boost only apply to explicit calibration-only")
    if args.run and not args.profile:
        parser.error("--run requires a reviewed --profile")
    if args.calibrate_only and args.profile:
        parser.error("--profile is only for a subsequent grid")
    try:
        if args.calibrate_only:
            profile=Sweep(LocalAPI(),verbose=True,fast_mode=args.fast_mode).calibrate_profile(args.allow_boost)
            save_profile(profile)
        elif args.run_auto:
            # An absent/invalid profile is not a reason to skip device
            # preflight; only the guarded workflow can create its replacement.
            profile=None
            if args.profile:
                try:profile=read_profile(args.profile)
                except (OSError,ValueError,TypeError,Abort):pass
            result=run_auto(LocalAPI(),params,profile,save=save_profile)
            print(json.dumps(result,ensure_ascii=False,indent=2))
        else:
            profile=read_profile(args.profile)
            result=Sweep(LocalAPI(),verbose=True,profile=profile,grid=params).run()
            print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except (Exception,KeyboardInterrupt) as exc:
        print(f"STOPPED: {exc}. Do not retry blindly; check camera and photos.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
