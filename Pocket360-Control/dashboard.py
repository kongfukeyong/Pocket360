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
        if not d.is_dir():continue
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
    return out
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
    if path not in ("/api/status","/frame.jpg"):raise ValueError("Invalid endpoint")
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
    fresh=connected and s.get("fresh") is True and not s.get("playback") and not s.get("media_mode") and safe_number(s.get("video_age")) is not None and s["video_age"]<=2
    ready=bool(fresh and p.get("model_id")==33 and p.get("facing")=="away" and p.get("zoom")==1 and s.get("capture_mode_name")=="Photo" and g.get("mode") in ("follow","direction_lock") and pan is not None and tilt is not None and abs(pan)<=30 and abs(tilt)<=15 and temp is not None and 0<=temp<=50 and percent is not None and 30<=percent<=100 and r.get("state")=="idle" and not r.get("storing") and not r.get("photo_busy") and safe_number((s.get("storage") or {}).get("shots_left")) is not None and (s.get("storage") or {}).get("shots_left")>=2)
    reason="已满足软件预检；仍需人工确认无遮挡" if ready else "需连接、鲜活预览、朝前 Photo 1×、安全姿态、电量≥30%、温度≤50℃"
    manual_reason=NUDGE_REASON(s)
    pr,profile_state,profile_age=profile_info(s)
    if not ready:pr=None
    return {"online":True,"connected":connected,"fresh":bool(fresh),"ready":ready,"manualReady":manual_reason is None,"manualReason":manual_reason,"profile":bool(pr),"profileState":profile_state,"profileAgeMin":profile_age,"reason":reason,"temp":temp,"battery":percent,"pan":pan,"tilt":tilt,"mode":g.get("mode"),"capture":s.get("capture_mode_name"),"zoom":p.get("zoom"),"iso":e.get("iso"),"shutter":e.get("shutter"),"exposureMode":settings.get("mode"),"wbMode":settings.get("wb"),"wbKelvin":settings.get("wb_kelvin"),"profile_id":pr.name if pr else None,"shots_left":safe_number((s.get("storage") or {}).get("shots_left")),"video_age":safe_number(s.get("video_age")),"streamActive":PREVIEW_ACTIVE,"streamAge":round(time.monotonic()-PREVIEW_LAST_SENT,2) if PREVIEW_LAST_SENT else None,"previewFresh":bool(s.get("connected") is True and not s.get("playback") and not s.get("media_mode") and safe_number(s.get("video_age")) is not None and 0<=s["video_age"]<=2)}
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
def run_job(kind,manifest=None,plan=None):
    global JOB
    with MUTEX:
        if JOB and JOB["state"]=="running":raise ValueError("已有控制台任务运行中")
        if OFFLINE:raise ValueError("离线测试模式禁止操作")
        planned=None
        if kind=="capture":
            if not isinstance(plan,dict) or set(plan)!={"rows","cols","yaw","tilt","speed"}:
                raise ValueError("采集参数不完整")
            planned=GRID_CONFIG(**plan)
        if kind in ("calibrate","capture","pitch_up","pitch_down","pan_left","pan_right","recenter"):
            c=camera()
            nudge=kind in ("pitch_up","pitch_down","pan_left","pan_right")
            if nudge:
                if not c.get("manualReady"):raise ValueError(c.get("manualReason") or "相机未满足手动控制预检")
            elif not c["ready"]:raise ValueError("相机未满足安全预检")
            if planned and (c.get("shots_left") is None or c["shots_left"]<len(planned["offsets"])):
                raise ValueError("相机剩余可拍张数不足")
            if kind in ("pitch_up","pitch_down","pan_left","pan_right","recenter"):
                if kind=="recenter" and (abs(c["pan"])>25 or abs(c["tilt"])>15):raise ValueError("自动回正须在朝前安全范围")
                cmd=[str(PYTHON),"-X","utf8",str(HOME/"manual.py"),"--run",kind]
            else:
                cmd=[str(PYTHON),"-X","utf8",str(CAPTURE)]
                if kind=="calibrate":cmd+=["--calibrate-only"]
                else:
                    cmd+=["--run-auto"]
                    if c.get("profile"):cmd+=["--profile",str(ROOT/c["profile_id"])]
                    for field in ("rows","cols","yaw","tilt","speed"):cmd+=["--"+field,str(planned[field])]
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
                if kind=="capture" and code==0:
                    try:
                        value=result_manifest(read_log(log),len(planned["offsets"]))
                        out=paths/f"capture-{runid}.json"
                        with out.open("x",encoding="utf-8") as fh:json.dump(value,fh,ensure_ascii=False,indent=2)
                        JOB["detail"]=f"{len(planned['offsets'])}张已下载；清单已保存，可手动启动拼接"
                    except Exception as exc:JOB["state"]="failed";JOB["detail"]=str(exc)
        threading.Thread(target=worker,daemon=True).start()
def public():
    c=camera();versions=candidate_list();mani=manifest_list()
    with MUTEX:
        current={k:v for k,v in JOB.items() if k!="log"} if JOB else None
        if current:current.update(progress(JOB["log"]));current["log"]=str(JOB["log"])
    # Historical completed capture is evidenced by exact byte-verified manifest,
    # not by file count in any unrelated photo directory.
    # Fresh checkouts have no history. Count only a verified local manifest.
    latest=max(mani.values(),key=lambda m:m["path"].stat().st_mtime,default=None)
    hist={"verified":latest["count"] if latest else None,"shots":latest["count"] if latest else 0,
          "label":"最近已验证采集" if latest else "等待首次采集","tail":[]}
    default=max(versions,default=None)
    return {"camera":c,"versions":[{"id":k,**{x:y for x,y in v.items() if x not in ("image","project")}} for k,v in versions.items()],
      "manifests":[{"id":k,**{x:y for x,y in v.items() if x!="path"}} for k,v in mani.items()],"job":current,"history":hist,"offlineTest":OFFLINE,"default":default}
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
        if self.path!="/api/action":self.send_error(404);return
        try:
            size=int(self.headers.get("Content-Length",0))
            if not 0<size<2048:raise ValueError("请求大小无效")
            data=json.loads(self.rfile.read(size))
            if data.get("confirmed") is not True:raise ValueError("需现场操作员确认")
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
    finally:server.server_close()
if __name__=="__main__":main()
