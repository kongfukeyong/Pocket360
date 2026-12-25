"""Pocket360 local-only dashboard. No camera or workflow starts at launch."""
import runpy
import argparse, os, hashlib, json, math, mimetypes, re, secrets, subprocess, sys, threading, time, webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from urllib.request import Request,ProxyHandler,HTTPRedirectHandler,build_opener
HOME=Path(__file__).resolve().parent
ROOT=HOME.parent
RESULTS=ROOT/"Panorama-workflow"/"Results"
ASSETS=Path(os.environ.get("POCKET360_PANNELLUM_DIR", str(ROOT/"Panorama-viewer"))).resolve()
PYTHON=Path(sys.executable)
CAPTURE=ROOT/"Pocket360-Sweep-MVP-v8-continuous-thermal.py"
CORE=runpy.run_path(str(CAPTURE))
GRID_CONFIG=CORE["grid_config"]
NUDGE_REASON=CORE["manual_nudge_reason"]
RECENTER_REASON=CORE["manual_recenter_reason"]
FLIP_REASON=CORE["manual_flip_reason"]
ManualHold=runpy.run_path(str(HOME/"manual_hold.py"))["ManualHold"]
# Each nonzero native vector is sent only in response to one browser hold
# request. The controller itself supplies the original 0.5s watchdog.
# Construct the opener once. Per-pulse construction is slow on Windows
# and can miss the watchdog. The task mutex serializes this dedicated API.
MANUAL_NATIVE=CORE["LocalAPI"]()
HOLD=ManualHold(lambda payload:MANUAL_NATIVE.post("/api/gimbal/stick",payload,timeout=.25),
                lambda:json.loads(raw_api("/api/status",timeout=.25)),NUDGE_REASON)
# Separate local-only stitch worker: no camera imports, no device polling.
from capture_handoff import Handoff
HANDOFF=Handoff(HOME,ROOT)
from free_calibration import CalibrationStore
# Observations live in their own local folder; never use them for automatic capture.
CALIBRATION=CalibrationStore(ROOT/"CalibrationProfiles",lambda:json.loads(raw_api("/api/status",timeout=2)))
TOKEN=secrets.token_urlsafe(24)
MUTEX=threading.RLock()
JOB=None
OFFLINE=False
PREVIEW_SLOT=threading.BoundedSemaphore(1)
PREVIEW_FPS=24
PREVIEW_TOKEN=secrets.token_urlsafe(24)
PREVIEW_ACTIVE=False
PREVIEW_LAST_SENT=0.
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError("Unexpected localhost redirect")
OPENER=build_opener(ProxyHandler({}),NoRedirect())
def read_json(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))
def read_log(p):
    if not p.is_file():return ""
    data=p.read_bytes()
    # Preserve UTF-8 and Windows PowerShell UTF-16 legacy logs.
    return data.decode("utf-16",errors="replace") if data[:2] in (b"\xff\xfe",b"\xfe\xff") else data.decode("utf-8-sig",errors="replace")
def allowed_child(p,root):
    try:return p.resolve().is_relative_to(root.resolve()) and p.is_file()
    except OSError:return False
def candidate_list():
    out={}
    if not RESULTS.is_dir():return out
    for d in sorted(RESULTS.iterdir(),reverse=True):
        if not d.is_dir() or d.name.startswith("circular-"):continue
        try:
            r=read_json(d/"report.json")
            if r.get("status")!="complete":continue
            img=Path(r["image"])
            if not img.is_absolute():img=d/img
            if not allowed_child(img,d) or img.suffix.lower() not in (".jpg",".jpeg"):continue
            geom=r["geometry"]
            if not all(isinstance(geom.get(x),(float,int)) and math.isfinite(geom[x]) for x in ("width","height","haov","vaov","vOffset")):continue
            if not (0<geom["haov"]<=360 and 0<geom["vaov"]<=180 and abs(geom["vOffset"])+geom["vaov"]/2<=90.001):continue
            if r.get("demo") is True:continue
            out[d.name]={"name":"本地合成 "+d.name,
                         "badge":"已完成 · 待人工验收",
                         "kind":"candidate",
                         "image":img,"geometry":geom,"error":r.get("quality",{}).get("mean_control_error_px"),
                         "project":d/"panorama.pto"}
        except (OSError,ValueError,KeyError,TypeError):continue
    return HANDOFF.circular_versions()|out
def manifest_list():
    paths=list(ROOT.glob("capture-manifest-*.json"))+list((HOME/"Runs").glob("capture-*.json"))
    out={}
    for p in paths:
        try:
            m=read_json(p);rows=m["photos"];folder=Path(m["folder"]).resolve()
            if not folder.is_relative_to((ROOT/"Photos").resolve()) or not rows:continue
            if not all(Path(f["name"]).name==f["name"] and allowed_child(folder/f["name"],folder) and (folder/f["name"]).stat().st_size==f["size"] for f in rows):continue
            key=p.stem
            out[key]={"path":p,"count":len(rows),"name":("本地采集 · "+key[-15:]),"locked":bool(m.get("settings",{}).get("manual"))}
        except (OSError,ValueError,TypeError,KeyError):pass
    return out
def raw_api(path,timeout=1.8):
    if OFFLINE:raise OSError("offline test")
    if path not in ("/api/status","/frame.jpg","/api/exposure/options"):raise ValueError("Invalid endpoint")
    with OPENER.open(Request("http://127.0.0.1:8091"+path,headers={"Cache-Control":"no-cache"}),timeout=timeout) as res:
        return res.read(8*1024*1024+1)
def preview_live():
    s=json.loads(raw_api("/api/status"))
    age=safe_number(s.get("video_age"))
    # Video and movement telemetry are independent. Do not require the
    # gimbal/status heartbeat for an already linked camera's fresh video.
    return (s.get("connected") is True and not s.get("playback") and not s.get("media_mode")
            and age is not None and 0<=age<=2)

def preview_frames(upstream,now=time.monotonic):
    # Upstream normal Osmo Client v1.7.0 multipart stream. Strict bounds and
    # discard obsolete frames rather than accumulating a delayed queue.
    deadline=now()+60; next_sent=0.; checked=0.
    while now()<deadline:
        if now()-checked>=.75:
            if not preview_live():return
            checked=now()
        if upstream.readline(128)!=b"--frame\r\n":return
        headers={}
        for _ in range(6):
            line=upstream.readline(256)
            if line==b"\r\n":break
            if not line or b":" not in line:return
            key,val=line.split(b":",1);headers[key.strip().lower()]=val.strip()
        else:return
        if headers.get(b"content-type")!=b"image/jpeg":return
        try: size=int(headers.get(b"content-length",b"0"))
        except ValueError:return
        if not 4<=size<=8*1024*1024:return
        frame=upstream.read(size)
        if len(frame)!=size or upstream.read(2)!=b"\r\n":return
        if not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9"):return
        if now()-checked>=.75:
            if not preview_live():return
            checked=now()
        if now()>=next_sent:
            # Keep cadence without the half-rate quantization when source
            # runs slightly faster than the display cap. No frame queue.
            next_sent=max(next_sent+1/PREVIEW_FPS,now()+.5/PREVIEW_FPS)
            yield frame

def safe_number(x):
    return x if type(x) in (int,float) and math.isfinite(x) else None
def profile_info(s):
    """Read-only calibration age for operator guidance; never relax its validity."""
    addr=(s.get("active") or {}).get("address")
    if not addr:return None,"missing",None
    digest=hashlib.sha256(addr.encode()).hexdigest()
    latest=None
    for path in sorted(ROOT.glob("Pocket360-v8-calibration-*.json"),reverse=True):
        try:
            p=read_json(path)
            if p.get("device_hash")!=digest or p.get("version")!=8 or p.get("native_fast_requested") is not False:continue
            age=time.time()-float(p["created_epoch"])
            if not math.isfinite(age) or age<0:continue
            if latest is None or age<latest:latest=age
            if age<=2700:
                # The existing movement script revalidates the entire profile.
                return path,"valid",round(age/60,1)
        except (OSError,ValueError,KeyError,TypeError):pass
    return None,("expired" if latest is not None else "missing"),round(latest/60,1) if latest is not None else None

def profile_for(s):
    return profile_info(s)[0]
def camera():
    try:s=json.loads(raw_api("/api/status"))
    except Exception:
        return {"online":False,"connected":False,"ready":False,"profile":False,"reason":"Osmo Client 离线或不可达"}
    connected=s.get("connected") is True and s.get("stage")=="on"
    p=s.get("pocket") or {};b=s.get("battery") or {};g=p.get("gimbal") or {};settings=s.get("settings") or {};e=s.get("exposure") or {};r=s.get("record") or {}
    temp=safe_number(b.get("temp"));percent=safe_number(b.get("percent"))
    pan=safe_number(g.get("pan"));tilt=safe_number(g.get("tilt"))
    fresh=connected and s.get("fresh") is True and not s.get("playback") and not s.get("media_mode") and s.get("media_state")=="idle" and not s.get("downloads_active") and safe_number(s.get("video_age")) is not None and 0<=s["video_age"]<=2
    ready=bool(fresh and p.get("model_id")==33 and p.get("facing")=="away" and p.get("zoom")==1 and s.get("capture_mode_name")=="Photo" and g.get("mode") in ("follow","direction_lock") and pan is not None and tilt is not None and abs(pan)<=30 and abs(tilt)<=15 and temp is not None and 0<=temp<55 and percent is not None and 20<=percent<=100 and r.get("state")=="idle" and not r.get("storing") and not r.get("photo_busy") and safe_number((s.get("storage") or {}).get("shots_left")) is not None and (s.get("storage") or {}).get("shots_left")>=2)
    # Display only the present blocker, not a permanent preflight checklist.
    reason=("相机离线" if not connected else "等待实时预览" if not fresh else
            "请切换 Photo 1×" if s.get("capture_mode_name")!="Photo" or p.get("zoom")!=1 else
            "自拍方向：请用180°切回朝前" if p.get("facing")=="you" else
            "请让相机朝前并靠近回中" if p.get("facing")!="away" or pan is None or tilt is None or abs(pan)>30 or abs(tilt)>15 else
            "相机忙碌" if r.get("state")!="idle" or r.get("storing") or r.get("photo_busy") else
            "相机状态未就绪" if not ready else "")
    manual_reason=NUDGE_REASON(s);return_reason=RECENTER_REASON(s);flip_reason=FLIP_REASON(s)
    pr,profile_state,profile_age=profile_info(s)
    if not ready:pr=None
    return {"online":True,"connected":connected,"fresh":bool(fresh),"ready":ready,"probeReady":bool(ready and pan is not None and tilt is not None),"manualReady":manual_reason is None,"manualReason":manual_reason,"recenterReady":return_reason is None,"recenterReason":return_reason,"flipReady":flip_reason is None,"flipReason":flip_reason,"facing":p.get("facing"),"profile":bool(pr),"profileState":profile_state,"profileAgeMin":profile_age,"reason":reason,"temp":temp,"battery":percent,"pan":pan,"tilt":tilt,"mode":g.get("mode"),"capture":s.get("capture_mode_name"),"zoom":p.get("zoom"),"iso":e.get("iso"),"shutter":e.get("shutter"),"exposureMode":settings.get("mode"),"wbMode":settings.get("wb"),"wbKelvin":settings.get("wb_kelvin"),"profile_id":pr.name if pr else None,"shots_left":safe_number((s.get("storage") or {}).get("shots_left")),"video_age":safe_number(s.get("video_age")),"streamActive":PREVIEW_ACTIVE,"streamAge":round(time.monotonic()-PREVIEW_LAST_SENT,2) if PREVIEW_LAST_SENT else None,"previewFresh":bool(s.get("connected") is True and not s.get("playback") and not s.get("media_mode") and safe_number(s.get("video_age")) is not None and 0<=s["video_age"]<=2)}
def progress(path):
    text=read_log(path)
    shots=re.findall(r"(?m)^(?:LOCKED SHOT\s+(\d+)|Shot\s+(\d+)/\d+)",text)
    shot=max((int(x or y) for x,y in shots),default=0)
    phases=re.findall(r'"phase"\s*:\s*"([^"]+)"',text)
    steps=re.findall(r"(?m)^\[([^\]]+)\]\s+([^\r\n]+)",text)
    stages=re.findall(r"(?m)^AUTO STAGE: (calibrating|capture)\s*$",text)
    return {"taskStage":stages[-1] if stages else None,"shots":shot,"phase":phases[-1] if phases else (steps[-1][1] if steps else "等待日志"),"steps":[a+" "+b for a,b in steps[-10:]],"tail":text.splitlines()[-8:]}
def result_manifest(text,expected):
    decoder=json.JSONDecoder()
    for match in reversed(list(re.finditer(r"(?m)^\{",text))):
        try:
            value,_=decoder.raw_decode(text[match.start():])
            if isinstance(value,dict) and len(value.get("photos",[]))==expected and "folder" in value:return value
        except (ValueError,TypeError):continue
    raise ValueError(f"捕获成功但未找到{expected}张结果清单")
def batch_resume_path():
    for path in sorted((HOME/"Runs").glob("area-batch-*.json"),reverse=True):
        try:
            data=read_json(path)
            if data.get("state")=="ready" and 0<data.get("next",0)<data.get("total",0):
                return path,data
        except (OSError,ValueError,TypeError):pass
    return None,None

def write_state(path,value):
    with path.open("x",encoding="utf-8") as f:json.dump(value,f,ensure_ascii=False,indent=2)


# Front/rear sector orchestration. The planner's inferred directions never become
# raw joint commands here: sector_capture.py owns admission and live feedback.
SECTOR_ROOT=ROOT/"Pocket360-Two-Sector"
SECTOR_RUNNER=SECTOR_ROOT/"sector_capture.py"
SECTOR_MOCK=False
SECTOR_INTERNAL={"log","cancel","sectorDir","sectorPlan","sectorSpeed","sectorRunID","sectorActive","sectorPaused","sectorMock"}
def sector_capability():
    available=SECTOR_RUNNER.is_file() and (SECTOR_MOCK or all((SECTOR_ROOT/n).is_file() for n in ("plan_import.py","common.py","profile.json")))
    return {"available":available,"mock":bool(SECTOR_MOCK and OFFLINE),"experimental":True,"checks":False,"ownerLocked":sector_external_owner()}
def sector_external_owner():
    # Do not take ownership of a runner that survived a dashboard restart or
    # auto-clear a potentially live lock. An own paused JOB also blocks motion.
    return (SECTOR_ROOT/"camera-owner.lock").exists() and not (JOB and JOB.get("kind")=="sector_capture" and JOB.get("state")=="running" and JOB.get("sectorActive"))
def sector_admission(plan_path):
    # Only our installed local scripts are loaded. The submitted route is data.
    # Both read_plan and admit are documented pure validators, no camera I/O.
    old=sys.path[:]
    try:
        sys.path.insert(0,str(SECTOR_ROOT))
        from sector_capture import read_plan, admit
        return admit(read_plan(plan_path))
    finally:
        sys.path[:]=old
def sector_state(job):
    """Read a journal from this job only. Treat malformed/partial files as pending."""
    try:
        root=Path(job["sectorDir"]).resolve()
        f=root/"state.json"
        if not allowed_child(f,root) or f.stat().st_size>2*1024*1024:return {}
        x=read_json(f)
        if x.get("schema")!="pocket360.sector-capture.v1" or x.get("state") not in ("running","awaiting-anchor","complete","interrupted","cancelled"):return {}
        total=x.get("total");completed=x.get("completed")
        if type(total)!=int or total!=job.get("planned") or type(completed)!=int or not 0<=completed<=total:return {}
        stage=x.get("stage");stage=stage if stage in ("front","rear","bridge","cap","prepare","download","return","complete") else "prepare"
        result={"sectorStatus":x["state"],"sectorStage":stage,"sectorCompleted":completed,"sectorCaptured":len(x.get("captured") or []),"sectorTotal":total,"sectorMessage":str(x.get("message") or "")[:420],"sectorPendingShutter":bool(x.get("pending_shutter"))}
        result["sectorStation"]=str((x.get("pending_shutter") or {}).get("id") or x.get("station") or "")[:100]
        a=x.get("anchor_required")
        if x["state"]=="awaiting-anchor" and isinstance(a,dict) and a.get("stage") in ("front","rear","bridge","cap") and safe_number(a.get("world_yaw")) is not None and safe_number(a.get("optical_pitch")) is not None:
            result["sectorAnchor"]={"stage":a["stage"],"world_yaw":a["world_yaw"],"optical_pitch":a["optical_pitch"]}
        return result
    except (OSError,ValueError,TypeError,KeyError):return {}
def sector_verified_manifest(job,raw):
    # Only a completed actual run may register a stitchable manifest. Preserve
    # the source file, and independently verify real local originals.
    directory=Path(job["sectorDir"]).resolve()
    if not isinstance(raw,str) or not raw:return None
    f=Path(raw).resolve()
    if not allowed_child(f,directory) or f.suffix.lower()!=".json":return None
    m=read_json(f)
    photos=m.get("photos");folder=Path(m.get("folder","")).resolve()
    if not isinstance(photos,list) or len(photos)!=job["planned"] or not folder.is_relative_to((ROOT/"Photos").resolve()):return None
    names=set()
    for item in photos:
        if not isinstance(item,dict):return None
        name=item.get("name");size=item.get("size")
        if not isinstance(name,str) or Path(name).name!=name or name in names or type(size)!=int or size<4:return None
        p=folder/name
        if not allowed_child(p,folder) or p.suffix.lower() not in (".jpg",".jpeg") or p.stat().st_size!=size:return None
        # Runner's hash remains authoritative; verify it when present in the
        # manifest. Never invent a digest or a completed image.
        digest=item.get("sha256")
        if digest is not None:
            if not isinstance(digest,str) or len(digest)!=64:return None
            with p.open("rb") as stream:actual=hashlib.file_digest(stream,"sha256").hexdigest()
            if actual!=digest.lower():return None
        names.add(name)
    return m
def sector_ui_state(job):
    x=sector_state(job)
    mock=bool(job.get("sectorMock"))
    out={**x,"sectorRunID":job.get("sectorRunID"),"sectorMock":mock,"sectorPaused":bool(job.get("sectorPaused")),"sectorActive":bool(job.get("sectorActive"))}
    if not x:out.update({"sectorStatus":"starting" if job.get("state")=="running" else "interrupted","sectorStage":"prepare","sectorCompleted":0,"sectorTotal":job.get("planned",0)})
    out["shots"]=0 if mock else out.get("sectorCompleted",0)
    out["phase"]=out.get("sectorStage","prepare")
    return out
def sector_process(job,anchor=None,recovery=None):
    # This function is invoked under the dashboard task mutex. Resume is a
    # continuation of the same immutable route and never an implicit retry.
    cmd=[str(PYTHON),"-u","-X","utf8",str(SECTOR_RUNNER),"--plan",job["sectorPlan"],"--run-dir",job["sectorDir"],"--cancel-file",job["cancel"],"--speed",str(job["sectorSpeed"]),"--execute"]
    if anchor is not None:cmd+=["--resume","--anchor-world-yaw",str(anchor["world_yaw"]),"--anchor-optical-pitch",str(anchor["optical_pitch"])]
    if recovery:cmd+=["--recover",recovery]
    log=job["log"]
    with log.open("a" if anchor is not None or recovery else "x",encoding="utf-8") as stream:
        proc=subprocess.Popen(cmd,cwd=str(ROOT),stdout=stream,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    job["pid"]=proc.pid;job["sectorActive"]=True;job["sectorPaused"]=False;job["state"]="running";job["detail"]="继续同一扇区路线" if anchor is not None else "前/后扇区采集任务已启动"
    def finish():
        code=proc.wait()
        # Read/verify local files outside shared lock. JOB cannot be replaced
        # while still running, and the final update checks object identity.
        journal=sector_state(job);manifest=None;failure=None
        stopped=Path(job["cancel"]).exists()
        if code==0 and journal.get("sectorStatus")=="complete" and journal.get("sectorCompleted")==job["planned"] and not journal.get("sectorPendingShutter") and not job["sectorMock"]:
            try:
                raw=read_json(Path(job["sectorDir"])/"state.json").get("manifest")
                manifest=sector_verified_manifest(job,raw)
                if manifest is None:failure="完整任务已结束，但清单未通过本地原图复核；原文件保留。"
            except (OSError,ValueError,TypeError,KeyError):failure="采集清单无法复核；原文件保留。"
        with MUTEX:
            if JOB is not job:return
            job["sectorActive"]=False;job["pid"]=None;job["exit"]=code
            if recovery=="download" and code==0 and journal.get("sectorStatus")=="interrupted":
                job["state"]="complete";job["detail"]="本轮已拍原图已核验；未发送云台或快门指令。";return
            if code==3 and journal.get("sectorStatus")=="awaiting-anchor" and journal.get("sectorAnchor") and not stopped:
                job["state"]="running";job["sectorPaused"]=True;job["detail"]=journal.get("sectorMessage") or "等待现场转位后继续"
                return
            job["sectorPaused"]=False
            if code==0 and journal.get("sectorStatus")=="complete" and journal.get("sectorCompleted")==job["planned"] and not journal.get("sectorPendingShutter") and not stopped:
                if job["sectorMock"]:
                    job["state"]="complete";job["detail"]="隔离测试排演完成（无真实照片）";return
                if manifest is not None:
                    try:
                        compatible=manifest.get("stitch_compatible",manifest.get("grid",{}).get("stitch_compatible")) is True
                        if compatible:
                            out=HOME/"Runs"/("capture-sector-"+job["sectorRunID"]+".json")
                            write_state(out,manifest)
                        job["state"]="complete";job["detail"]=f"{job['planned']} 张原图已下载并复核；"+("可启动拼接" if compatible else "可点击开始合成")
                        job["sectorManifest"]=str(Path(job["sectorDir"])/"capture-manifest.json");job["sectorStitchCompatible"]=compatible
                        return
                    except (OSError,ValueError,TypeError):failure="原图已保留，但无法登记拼接清单。"
            job["state"]="failed"
            job["detail"]=("停止完成，已下载照片保留。" if stopped else failure or journal.get("sectorMessage") or f"扇区任务停止（退出码 {code}）；已保存原图保留。")
    threading.Thread(target=finish,daemon=True).start()
def sector_recovery(rid=None,*,launch=None):
    """A historical handoff is keyed to the exact run, plan and prefix shown."""
    runs=(HOME/"Runs").resolve()
    if rid is None:
        files=sorted(runs.glob("sector-plan-*.json"),reverse=True)
        if not files:return None
        rid=files[0].name[len("sector-plan-"):-5]
    if not isinstance(rid,str) or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}",rid):return None
    file=runs/("sector-plan-"+rid+".json");directory=runs/("sector-"+rid);sf=directory/"state.json"
    cancel=runs/("cancel-sector-"+rid+".flag")
    if not all(p.is_file() and p.resolve().is_relative_to(runs) and p.stat().st_size<=2*1024*1024 for p in (file,sf)):return None
    j=read_json(sf)
    if j.get("state")!="interrupted":return None
    old=sys.path[:]
    try:
        sys.path.insert(0,str(SECTOR_ROOT))
        from sector_capture import read_plan,check_recovery
        plan=read_plan(file)
        pending=check_recovery(plan,j)
    finally:sys.path[:]=old
    info={"id":rid,"sha":j["plan_sha256"],"saved":len(j["captured"]),"verified":j["completed"],"total":j["total"],"pending":pending}
    # Status polls perform metadata checks only (real continuation still
    # independently validates every original SHA-256 inside the runner).
    files=j.get("verified") or []
    incomplete=0
    if files:
        folder=Path(j.get("folder") or "").resolve()
        for item in files:
            try:
                p=folder/item["name"]
                if (not folder.is_relative_to((ROOT/"Photos").resolve()) or
                    not allowed_child(p,folder) or p.stat().st_size!=item["size"]):
                    incomplete+=1
            except (OSError,ValueError,TypeError,KeyError):incomplete+=1
    if incomplete:
        info["unavailable"]=f"本机原图副本已清理或不完整（{incomplete}/{len(files)}）；无需恢复旧任务，可以开启新的全景。"
    if launch is None:return info
    if info.get("unavailable"):raise ValueError(info["unavailable"])
    global JOB
    kind,shown=launch
    if shown!=info or kind not in ("download","continue") or ((kind=="download") != (pending>0)):
        raise ValueError("本轮进度已变化，请刷新后再操作")
    if OFFLINE or batch_resume_path()[0] is not None:raise ValueError("请先退出离线模式或处理既有分批任务")
    job={"kind":"sector_capture","state":"running","planned":j["total"],"started":time.time(),
         "log":runs/("sector-"+rid+".log"),"sectorDir":str(directory),"sectorPlan":str(file),
         "sectorSpeed":j.get("requested_speed",15),"sectorRunID":rid,"cancel":str(runs/("cancel-sector-"+rid+"-recovery-"+secrets.token_hex(3)+".flag")),"sectorMock":False,
         "detail":"处理已选的中断任务","sectorActive":False,"sectorPaused":False}
    JOB=job
    try:sector_process(job,recovery=kind)
    except Exception as exc:job["state"]="failed";job["detail"]=str(exc);raise
    return info

def latest_sector_recovery():
    try:return sector_recovery()
    except (OSError,ValueError,RuntimeError,ImportError,TypeError,KeyError):return None

def start_sector_job(request):
    global JOB
    if not sector_capability()["available"]:raise ValueError("前后扇区采集组件尚未安装")
    if not isinstance(request,dict) or set(request) not in ({"route","speed"},{"route","speed","capture_settings"}):raise ValueError("无效的扇区采集请求")
    route=request["route"];speed=request["speed"]
    if not isinstance(route,dict) or safe_number(speed) is None or not 4<=speed<=180:raise ValueError("无效路线或速度")
    route=dict(route)
    route.pop("capture_settings",None)
    if "capture_settings" in request:
        route["capture_settings"]=request["capture_settings"]
    n=route.get("count")
    if type(n)!=int or not 1<=n<=2048 or not isinstance(route.get("shots"),list) or len(route["shots"])!=n:raise ValueError("无有效完整拍摄路线")
    # Refuse partial optical coverage, rather than quietly execute a cropped route.
    expected=route.get("requested_sample_points");covered=route.get("covered_sample_points")
    if type(expected)!=int or expected<=0 or type(covered)!=int or covered!=expected:raise ValueError("选区仍有覆盖缺口，请调整规划")
    c=camera()
    if not c.get("ready"):raise ValueError(c.get("reason") or "相机未连接或未准备好")
    if safe_number(c.get("shots_left")) is None or c["shots_left"]<n:raise ValueError("相机剩余拍摄容量不足")
    if batch_resume_path()[0] is not None:raise ValueError("请先完成或处理既有分批采集")
    rid=datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+secrets.token_hex(3)
    runs=HOME/"Runs";runs.mkdir(exist_ok=True)
    file=runs/("sector-plan-"+rid+".json");directory=runs/("sector-"+rid);cancel=runs/("cancel-sector-"+rid+".flag")
    write_state(file,route);sector_admission(file)
    job={"kind":"sector_capture","state":"running","planned":n,"started":time.time(),"log":runs/("sector-"+rid+".log"),"sectorDir":str(directory),"sectorPlan":str(file),"sectorSpeed":speed,"sectorRunID":rid,"cancel":str(cancel),"sectorMock":bool(SECTOR_MOCK and OFFLINE),"detail":"正在准备","sectorActive":False,"sectorPaused":False}
    JOB=job
    try:sector_process(job)
    except Exception as exc:job["state"]="failed";job["detail"]="任务未启动："+str(exc);raise
def continue_sector_job(anchor):
    if not JOB or JOB.get("kind")!="sector_capture" or JOB.get("state")!="running" or not JOB.get("sectorPaused") or JOB.get("sectorActive"):raise ValueError("当前没有等待转位的扇区任务")
    if Path(JOB["cancel"]).exists():raise ValueError("任务已停止")
    journal=sector_state(JOB)
    if journal.get("sectorStatus")!="awaiting-anchor" or not journal.get("sectorAnchor") or journal.get("sectorPendingShutter"):raise ValueError("无法确认等待转位状态")
    if not isinstance(anchor,dict) or set(anchor)!={"world_yaw","optical_pitch"} or safe_number(anchor["world_yaw"]) is None or safe_number(anchor["optical_pitch"]) is None or not -480<=anchor["world_yaw"]<=480 or not -90<=anchor["optical_pitch"]<=90:raise ValueError("请输入现场确认的世界方位和光轴纬度")
    sector_process(JOB,anchor)


def stop_job():
    with MUTEX:
        if not JOB or JOB["state"]!="running" or JOB.get("kind") not in ("batch","range_test","sector_capture") or not JOB.get("cancel"):
            raise ValueError("没有可取消的实验任务")
        Path(JOB["cancel"]).touch(exist_ok=True)
        if JOB.get("kind")=="sector_capture" and JOB.get("sectorPaused") and not JOB.get("sectorActive"):
            f=Path(JOB["sectorDir"])/"state.json"
            j=read_json(f)
            if (j.get("state")=="awaiting-anchor" and j.get("pending_shutter") is None
                and j.get("pending_download") is None and j.get("baseline")):
                j["state"]="interrupted";j["anchor_required"]=None;j["manual_recovery_required"]=True
                j["clean_recovery"]=True;j["saved_batch_retained"]=bool(len(j["captured"])>j["completed"])
                j["message"]="Operator stopped at a clean manual anchor; originals retained"
                tmp=f.with_name("state.stop-"+secrets.token_hex(4)+".tmp")
                write_state(tmp,j);tmp.replace(f)
            JOB["state"]="failed";JOB["sectorPaused"]=False;JOB["detail"]="已停止等待转位；先前原图保留"
        else:JOB["detail"]="停止已请求；等候摇杆释放及任务结束"

def start_experimental_job(kind,plan):
    global JOB
    c=camera()
    if not c.get("ready"):raise ValueError("需要先连接、Photo 1×并在朝前回中附近")
    rid=datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+secrets.token_hex(3)
    paths=HOME/"Runs";paths.mkdir(exist_ok=True)
    cancel=paths/("cancel-"+rid+".flag")
    log=paths/(kind+"-"+rid+".log")
    report=paths/("range-"+rid+".json")
    journal=None;count=None
    if kind=="range_test":
        if not c.get("probeReady"):raise ValueError("请通过原版 Osmo Client 正常连接相机，朝前回中附近并开启 Photo 1×")
        if not isinstance(plan,dict) or set(plan) not in ({"target","speed"},{"target","speed","return_center"}):raise ValueError("无效的实验目标")
        target=plan["target"];speed=plan["speed"]
        if type(plan.get("return_center",False)) is not bool:raise ValueError("无效的回中选项")
        if not isinstance(target,list) or len(target)!=2 or any(safe_number(x) is None for x in target) or not -235<=target[0]<=58 or not -120<=target[1]<=70 or safe_number(speed) is None or not 4<=speed<=180:raise ValueError("官方角度或速度目标无效")
        cmd=[str(PYTHON),"-X","utf8",str(HOME/"range_probe.py"),"--target",*[str(x) for x in target],"--cancel-file",str(cancel),"--report",str(report)]
        if plan.get("return_center"):cmd+=["--return-center"]
    else:
        if kind=="batch_resume":
            journal,data=batch_resume_path()
            if journal is None:raise ValueError("无干净的续拍清单")
            plan=data["plan"];start=data["next"];total=data["total"]
        else:
            if batch_resume_path()[0] is not None:raise ValueError("请先完成已保存的分批路线")
            if not isinstance(plan,dict) or (set(plan)-{"checks"})!={"regions","speed","waypoints","model","coverage"} or plan["coverage"]!="area" or not isinstance(plan["waypoints"],list):raise ValueError("分批采集需要完整面积规划")
            start=0;total=len(plan["waypoints"]);journal=paths/("area-batch-"+rid+".json")
            data={"state":"ready","plan":plan,"next":0,"total":total,"photos":[]}
        end=min(start+49,total)
        if total-end==1:end-=1
        checked=GRID_CONFIG(**plan,batch=[start,end]);count=len(checked["offsets"])
        if c.get("shots_left") is None or c["shots_left"]<total-start:raise ValueError("相机剩余可拍张数不足")
        if kind=="batch":write_state(journal,data)
        cmd=[str(PYTHON),"-X","utf8",str(HOME/"area_batch.py"),"--journal",str(journal),"--cancel-file",str(cancel)]
        kind="batch"
    if not Path(cmd[3]).is_file():raise ValueError("实验脚本缺失")
    with log.open("x",encoding="utf-8") as stream:
        proc=subprocess.Popen(cmd,cwd=str(ROOT),stdout=stream,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    JOB={"kind":kind,"state":"running","pid":proc.pid,"started":time.time(),"planned":count,"log":log,"cancel":str(cancel),"detail":"逐轴低速验证（不拍照）" if kind=="range_test" else "完整路线已复核，开始本批采集"}
    def finish():
        code=proc.wait()
        with MUTEX:
            JOB["state"]="complete" if code==0 else "failed";JOB["exit"]=code
            try:
                if kind=="range_test":
                    value=read_json(report)
                    measured=value.get("target_reported") or value.get("boundary_reported") or value.get("last_reported")
                    JOB["detail"]={"complete":"已到达回报姿态（机械raw坐标未证实）","partial":"到达当前软件余量边界","stopped":"验证停止"}.get(value["status"],"验证结束")+" · 实测 "+str(measured)+" · "+value["reason"]
                    if value.get("returned"):JOB["detail"]+=" · 原生回中 "+str(value.get("last_reported"))
                    elif value.get("return_reason"):JOB["detail"]+=" · "+value["return_reason"]
                else:
                    value=read_json(journal)
                    JOB["detail"]="已验证 "+str(value["next"])+"/"+str(value["total"])+" 张；"+("完整清单已保存" if value["state"]=="complete" else "点击续拍下一批" if value["state"]=="ready" else "本批中断，保留上次已验证清单，先核对相机")
                    recovery=value.get("camera_recovery")
                    if isinstance(recovery,dict):
                        JOB["cameraRecovery"]=recovery
                        if not recovery.get("ready"):
                            JOB["detail"]+="；已保存原图，待恢复相机普通预览与回中"
            except (OSError,ValueError,KeyError,TypeError):JOB["detail"]="任务已停止，请查看日志"
    threading.Thread(target=finish,daemon=True).start()

def run_job(kind,manifest=None,plan=None):
    global JOB
    with MUTEX:
        if OFFLINE and not (SECTOR_MOCK and kind in ("sector_capture","sector_continue","stop")):raise ValueError("离线测试模式禁止操作")
        if kind=="stop":
            if HOLD.snapshot()["blocked"]:HOLD.cancel();return
            stop_job();return
        if sector_external_owner():raise ValueError("另一个扇区执行器占用相机；请等待结束，勿重复发送动作")
        if HOLD.snapshot()["blocked"]:raise ValueError("等待原生摇杆释放")
        if kind=="sector_continue":continue_sector_job(plan);return
        if JOB and JOB["state"]=="running":raise ValueError("已有控制台任务运行中")
        if kind in ("sector_download_saved","sector_resume_remaining"):
            if not isinstance(plan,dict) or not sector_recovery(plan.get("id"),launch=("download" if kind=="sector_download_saved" else "continue",plan)):
                raise ValueError("没有可核验的中断任务")
            return
        if kind=="sector_capture":start_sector_job(plan);return
        if kind in ("batch","batch_resume","range_test"):
            start_experimental_job(kind,plan);return
        planned=None
        if kind=="capture":
            if not isinstance(plan,dict) or (set(plan)-{"checks"}) not in ({"rows","cols","yaw","tilt","speed"},{"rows","cols","bounds","speed"},{"regions","speed"},{"regions","speed","keep","model"},{"regions","speed","waypoints","model"},{"regions","speed","waypoints","model","coverage"}):
                raise ValueError("采集参数不完整")
            planned=GRID_CONFIG(**plan)
        if kind in ("calibrate","capture","pitch_up","pitch_down","pan_left","pan_right","recenter","flip"):
            c=camera()
            nudge=kind in ("pitch_up","pitch_down","pan_left","pan_right")
            if nudge:
                if not c.get("manualReady"):raise ValueError(c.get("manualReason") or "相机未满足手动控制预检")
            elif kind=="recenter":
                if not c.get("recenterReady"):raise ValueError(c.get("recenterReason") or "暂不能原生回正")
            elif kind=="flip":
                if not c.get("flipReady"):raise ValueError(c.get("flipReason") or "暂不能原生180°")
            elif not c["ready"]:raise ValueError("相机未满足安全预检")
            if planned and (c.get("shots_left") is None or c["shots_left"]<len(planned["offsets"])):
                raise ValueError("相机剩余可拍张数不足")
            if kind in ("pitch_up","pitch_down","pan_left","pan_right","recenter","flip"):
                cmd=[str(PYTHON),"-X","utf8",str(HOME/"manual.py"),"--run",kind]
            else:
                cmd=[str(PYTHON),"-X","utf8",str(CAPTURE)]
                if kind=="calibrate":cmd+=["--calibrate-only"]
                else:
                    cmd+=["--run-auto"]
                    if c.get("profile"):cmd+=["--profile",str(ROOT/c["profile_id"])]
                    cmd+=["--speed",str(planned["speed"])]
                    if not planned["checks"]["repeat_precheck"]:cmd+=["--reuse-settled-precheck"]
                    if not planned["checks"]["precise_recheck"]:cmd+=["--short-angle-recheck"]
                    if planned.get("regions") is not None:
                        cmd+=["--regions-json",json.dumps(planned["regions"],separators=(",",":"))]
                        if planned.get("keep") is not None:cmd+=["--optimization-json",json.dumps({"keep":planned["keep"],"model":planned["model"]},separators=(",",":"))]
                        if planned.get("waypoints") is not None:
                            bundle={"waypoints":planned["waypoints"],"model":planned["model"]}
                            if planned.get("coverage") is not None:bundle["coverage"]=planned["coverage"]
                            cmd+=["--union-json",json.dumps(bundle,separators=(",",":"))]
                    else:
                        for field in ("rows","cols"):cmd+=["--"+field,str(planned[field])]
                        if planned.get("bounds") is not None:cmd+=["--bounds"]+[str(v) for v in planned["bounds"]]
                        else:
                            for field in ("yaw","tilt"):cmd+=["--"+field,str(planned[field])]
        elif kind=="stitch":
            entry=manifest_list().get(manifest)
            if not entry:raise ValueError("无已验证照片清单")
            tool="stitch_exposure_lock.py" if entry["locked"] else "stitch.py"
            cmd=[str(PYTHON),"-X","utf8",str(ROOT/"Panorama-workflow"/tool),str(entry["path"]),"--fine-seam","--viewer","--threads","4"]
        else:raise ValueError("未知任务")
        if not Path(cmd[2] if cmd[1]!="-X" else cmd[3]).is_file():raise ValueError("既有脚本缺失")
        runid=datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+secrets.token_hex(3)
        paths=HOME/"Runs";paths.mkdir(exist_ok=True)
        log=paths/f"{kind}-{runid}.log"
        f=log.open("x",encoding="utf-8")
        try:
            proc=subprocess.Popen(cmd,cwd=str(ROOT),stdout=f,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        finally:f.close()
        JOB={"planned":len(planned["offsets"]) if planned else None,"kind":kind,"state":"running","log":log,"pid":proc.pid,"started":time.time(),"detail":"已启动既有脚本"}
        def worker():
            code=proc.wait()
            with MUTEX:
                JOB["state"]="complete" if code==0 else "failed"
                JOB["exit"]=code;JOB["detail"]="既有脚本成功退出" if code==0 else f"脚本停止（退出码 {code}），请检查日志"
                if kind in ("pitch_up","pitch_down","pan_left","pan_right","recenter","flip") and code==0:
                    JOB["detail"]="原生回正已确认" if kind=="recenter" else "原生180°朝向已确认" if kind=="flip" else "原生摇杆已释放"
                if kind=="capture" and code==0:
                    try:
                        value=result_manifest(read_log(log),len(planned["offsets"]))
                        out=paths/f"capture-{runid}.json"
                        with out.open("x",encoding="utf-8") as fh:json.dump(value,fh,ensure_ascii=False,indent=2)
                        JOB["detail"]=f"{len(planned['offsets'])}张已下载；清单已保存，可手动启动拼接"
                        recovery=value.get("camera_recovery")
                        if isinstance(recovery,dict):
                            JOB["cameraRecovery"]=recovery
                            if not recovery.get("ready"):
                                JOB["detail"]+="；待恢复相机普通预览与回中"
                    except Exception as exc:JOB["state"]="failed";JOB["detail"]=str(exc)
        threading.Thread(target=worker,daemon=True).start()
def public():
    c=camera();versions=candidate_list();mani=manifest_list()
    with MUTEX:
        current={k:v for k,v in JOB.items() if k not in SECTOR_INTERNAL} if JOB else None
        sector_snapshot=JOB.copy() if JOB and JOB.get("kind")=="sector_capture" else None
        log=JOB["log"] if JOB else None
        manual_hold=HOLD.snapshot()
    # Disk reads and progress parsing must not hold the native-stick mutex.
    # The copied job snapshot refers to its own log even if a task changes.
    if current:
        current.update(progress(log));current["log"]=str(log)
        if sector_snapshot:current.update(sector_ui_state(sector_snapshot))
    if sector_external_owner():
        c={**c,"ready":False,"manualReady":False,"recenterReady":False,"flipReady":False,"probeReady":False,"reason":"独立扇区任务占用相机","manualReason":"独立扇区任务占用相机"}
    # Historical completed capture is evidenced by exact byte-verified manifest,
    # not by file count in any unrelated photo directory.
    # Fresh checkouts have no history. Count only a verified local manifest.
    latest=max(mani.values(),key=lambda m:m["path"].stat().st_mtime,default=None)
    hist={"verified":latest["count"] if latest else None,"shots":latest["count"] if latest else 0,
          "label":"最近已验证采集" if latest else "等待首次采集","tail":[]}
    default=next((k for k in versions if k.startswith("circular-")),max(versions,default=None))
    bp,bd=batch_resume_path()
    resume={"next":bd["next"],"total":bd["total"]} if bd else None
    return {"camera":c,"sectorRecovery":None if (current and current.get("state")=="running") or sector_external_owner() else latest_sector_recovery(),"sectorCapture":sector_capability(),"manualHold":manual_hold,"batchResume":resume,"rangeTest":True,"batchGrid":True,"captureChecks":True,"versions":[{"id":k,**{x:y for x,y in v.items() if x not in ("image","project")}} for k,v in versions.items()],
      "manifests":[{"id":k,**{x:y for x,y in v.items() if x!="path"}} for k,v in mani.items()],"job":current,"history":hist,"offlineTest":OFFLINE,"freeGrid":True,"multiGrid":True,"optimizedGrid":True,"unionGrid":True,"areaGrid":True,"hasRecoveryPlan":(HOME/"saved-plan.json").is_file(),"default":default}
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def host_ok(self):
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}",f"localhost:{self.server.server_port}")
    def send_data(self,data,content,code=200):
        self.send_response(code);self.send_header("Content-Type",content)
        self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer");self.send_header("X-Frame-Options","SAMEORIGIN")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'")
        self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
    def send_json(self,obj,code=200):
        self.send_data(json.dumps(obj,ensure_ascii=False,allow_nan=False).encode(),"application/json; charset=utf-8",code)
    def relay_preview(self):
        global PREVIEW_ACTIVE,PREVIEW_LAST_SENT
        if not PREVIEW_SLOT.acquire(blocking=False):
            self.send_error(503);return
        started=False
        try:
            if OFFLINE or not preview_live():self.send_error(503);return
            # Open only the existing read-only stream, never request camera link/on.
            with OPENER.open(Request("http://127.0.0.1:8091/stream",headers={"Cache-Control":"no-cache"}),timeout=3) as upstream:
                if upstream.headers.get("Content-Type")!="multipart/x-mixed-replace; boundary=frame":
                    self.send_error(503);return
                self.send_response(200)
                self.send_header("Content-Type","multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control","no-store")
                self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("X-Frame-Options","SAMEORIGIN")
                self.end_headers();started=True
                PREVIEW_ACTIVE=True;PREVIEW_LAST_SENT=0.
                self.connection.settimeout(2.5)
                for frame in preview_frames(upstream):
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"%len(frame)+frame+b"\r\n")
                    self.wfile.flush();PREVIEW_LAST_SENT=time.monotonic()
        except (OSError,ValueError,TimeoutError):
            if not started:
                try:self.send_error(503)
                except OSError:pass
        finally:
            PREVIEW_ACTIVE=False;PREVIEW_LAST_SENT=0.
            self.close_connection=True;PREVIEW_SLOT.release()
    def do_GET(self):
        if not self.host_ok():self.send_error(403);return
        path=urlparse(self.path).path
        try:
            if path=="/":self.send_data((HOME/"index.html").read_text(encoding="utf-8-sig").replace("__TOKEN__",TOKEN).replace("__PREVIEW_TOKEN__",PREVIEW_TOKEN).encode(),"text/html; charset=utf-8")
            elif path=="/calibration":
                self.send_data((HOME/"calibration.html").read_text(encoding="utf8").replace("__TOKEN__",TOKEN).encode(),"text/html; charset=utf-8")
            elif path=="/calibration.js":
                self.send_data((HOME/"calibration.js").read_bytes(),"application/javascript; charset=utf-8")
            elif path=="/api/free-calibration":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                self.send_json(CALIBRATION.status())
            elif path=="/api/photo-options":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                if OFFLINE:self.send_error(503);return
                options=json.loads(raw_api("/api/exposure/options",timeout=3))
                if options.get("source")!="camera":self.send_error(503);return
                self.send_json({"iso":[x["value"] for x in options["iso"] if type(x.get("value")) is int and x["value"]>0],
                                "shutter":[x["label"] for x in options["shutter"] if isinstance(x.get("label"),str) and len(x["label"])<=40],
                                "kelvin":[x for x in options["wb_kelvin"] if type(x) is int and 1000<=x<=20000]})
            elif path=="/api/capture-handoff":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                self.send_json(HANDOFF.status())
            elif re.fullmatch(r"/capture-view/[a-f0-9]{24}/(preview|master)",path):
                # Only a viewer registered by our worker, never an arbitrary file.
                if self.headers.get("Sec-Fetch-Site") not in (None,"same-origin","none"):self.send_error(403);return
                viewer=HANDOFF.viewer(*path.split("/")[2:])
                if viewer is None:self.send_error(404);return
                data=viewer.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type","text/html; charset=utf-8")
                self.send_header("Content-Security-Policy","sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; connect-src data: blob:; font-src data:; frame-ancestors 'none'")
                self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("Referrer-Policy","no-referrer");self.send_header("Content-Length",str(len(data)))
                self.end_headers();self.wfile.write(data)
            elif path=="/capture-handoff.js":
                self.send_data((HOME/"capture-handoff.js").read_bytes(),"application/javascript; charset=utf-8")
            elif path=="/api/sector-recovery":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                self.send_json({"recovery":latest_sector_recovery()})
            elif path=="/api/dashboard":self.send_json(public())
            elif path=="/api/live":
                # Native img cannot send a custom header. Scope the separate
                # ephemeral capability to preview only, never to actions.
                query=parse_qs(urlparse(self.path).query)
                if query.get("view")!=[PREVIEW_TOKEN] and self.headers.get("X-Pocket-Token")!=TOKEN:
                    self.send_error(403);return
                if self.headers.get("Sec-Fetch-Site") not in (None,"same-origin","none"):
                    self.send_error(403);return
                self.relay_preview()
            elif path=="/api/frame":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                # Independent normal snapshot subscription: no camera connect or capture.
                started=time.monotonic()
                if not preview_live():self.send_error(503);return
                data=raw_api("/frame.jpg")
                if time.monotonic()-started>2.5 or not data.startswith(b"\xff\xd8") or len(data)>8*1024*1024:self.send_error(503);return
                self.send_data(data,"image/jpeg")
            elif path=="/api/recovery-plan":
                if self.headers.get("X-Pocket-Token")!=TOKEN:self.send_error(403);return
                recovery=HOME/"saved-plan.json"
                if not recovery.is_file() or recovery.stat().st_size>65536:self.send_error(404);return
                self.send_data(recovery.read_bytes(),"application/json; charset=utf-8")
            elif path=="/planner-worker.js":self.send_data((HOME/"planner-worker.js").read_bytes(),"application/javascript; charset=utf-8")
            elif path=="/manual-hold.js":self.send_data((HOME/"manual-hold.js").read_bytes(),"application/javascript; charset=utf-8")
            elif path in ("/pannellum.js","/pannellum.css"):
                p=ASSETS/path[1:];self.send_data(p.read_bytes(), "application/javascript" if path.endswith(".js") else "text/css")
            elif path.startswith("/image/"):
                item=candidate_list().get(path[7:])
                if not item:self.send_error(404);return
                self.send_data(item["image"].read_bytes(),"image/jpeg")
            else:self.send_error(404)
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:self.send_error(503)
    def do_POST(self):
        origin=self.headers.get("Origin")
        if not self.host_ok() or origin not in (f"http://127.0.0.1:{self.server.server_port}",f"http://localhost:{self.server.server_port}") or self.headers.get("X-Pocket-Token")!=TOKEN:
            self.send_json({"error":"本地操作验证失败"},403);return
        if self.path not in ("/api/action","/api/manual-stick","/api/start-circular-stitch","/api/free-calibration"):self.send_error(404);return
        try:
            size=int(self.headers.get("Content-Length",0))
            if not 0<size<=(2048 if self.path=="/api/manual-stick" else 262144):raise ValueError("请求超过计算预算")
            data=json.loads(self.rfile.read(size))
            if data.get("confirmed") is not True:raise ValueError("需现场操作员确认")
            if self.path=="/api/free-calibration":
                if size>65536:raise ValueError("标定档案最多64 KiB")
                operation=data.get("action")
                if operation=="new" and set(data)=={"confirmed","action","label","firmware"}:
                    with MUTEX:
                        if OFFLINE or (JOB and JOB["state"]=="running") or HOLD.snapshot()["active"] or sector_external_owner():
                            raise ValueError("等待已有任务结束；相机在线后才能新建读数会话")
                        result=CALIBRATION.create(data["label"],data["firmware"])
                elif operation=="record" and set(data)=={"confirmed","action","id","step"}:
                    with MUTEX:
                        if OFFLINE or (JOB and JOB["state"]=="running") or HOLD.snapshot()["active"] or sector_external_owner():
                            raise ValueError("等待已有任务结束")
                        result=CALIBRATION.record(data["id"],data["step"])
                elif operation=="import" and set(data)=={"confirmed","action","profile"}:
                    result=CALIBRATION.import_profile(data["profile"])
                else:raise ValueError("无效的自由标定请求")
                self.send_json(result);return
            if self.path=="/api/start-circular-stitch":
                if set(data)!={"confirmed","run","identity","quality"}:raise ValueError("无效的合成请求")
                self.send_json(HANDOFF.start(data["run"],data["identity"],data["quality"]));return
            if self.path=="/api/manual-stick":
                with MUTEX:
                    try:
                        if sector_external_owner():raise ValueError("另一扇区任务独占相机")
                        answer=HOLD.handle(data,job_busy=bool(JOB and JOB["state"]=="running"),offline=OFFLINE)
                    except Exception as exc:HOLD.note_error(exc);raise
                self.send_json({"ok":True,**answer});return
            run_job(data.get("kind"),data.get("manifest"),data.get("plan"))
            self.send_json({"ok":True})
        except Exception as exc:self.send_json({"error":str(exc)},400)
def main():
    global OFFLINE
    p=argparse.ArgumentParser();p.add_argument("--port",type=int,default=8100);p.add_argument("--no-open",action="store_true");p.add_argument("--offline-test",action="store_true");a=p.parse_args()
    OFFLINE=a.offline_test
    if (not all((ASSETS/x).is_file() for x in ("pannellum.js","pannellum.css")) or not any(p.is_file() for p in (ASSETS/"COPYING",ASSETS.parent/"COPYING"))):
        p.error("Install local Pannellum assets and COPYING, or set POCKET360_PANNELLUM_DIR.")
    server=ThreadingHTTPServer(("127.0.0.1",a.port),Handler)
    url=f"http://127.0.0.1:{a.port}/"
    print("Pocket360 Control",url,flush=True)
    if not a.no_open:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        with MUTEX:
            if not OFFLINE and HOLD.snapshot()["active"]:
                try:HOLD.cancel()
                except Exception:pass # original watchdog still runs
        server.server_close()
if __name__=="__main__":main()
