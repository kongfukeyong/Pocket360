"""File-backed handoff from a shutter journal to a user-started stitch.
This module does not import the camera, open its API, or interpret image pixels.
"""
import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

RUN = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
JOB = re.compile(r"[a-f0-9]{24}")
QUALITIES = ("preview", "master")
TERMINAL = {"complete", "interrupted", "cancelled"}
ACTIVE = {"queued", "running"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def read_small(path, limit=4*1024*1024):
    if not (0 < path.stat().st_size <= limit):
        raise ValueError("无效的本地记录")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, data):
    tmp = path.with_suffix("."+secrets.token_hex(5)+".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def is_under(path, root):
    try:
        return path.resolve(strict=True).is_relative_to(root.resolve()) and not path.is_symlink()
    except (RuntimeError, OSError):
        return False


def alive(pid):
    if type(pid) != int or pid <= 0:return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)
        if not h:return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
        finally:k.CloseHandle(h)
    try:os.kill(pid, 0); return True
    except OSError:return False


class Handoff:
    def __init__(self, home, root):
        self.home = Path(home).resolve()
        self.root = Path(root).resolve()
        self.runs = self.home/"Runs"
        self.jobs = self.runs/"local-stitch-jobs"
        self.results = self.root/"Panorama-workflow"/"Results"
        self.lock = threading.RLock()

    def scan_run(self, rid):
        if not isinstance(rid,str) or not RUN.fullmatch(rid):return None
        directory = self.runs/("sector-"+rid)
        journal = directory/"state.json"
        if not is_under(journal,self.runs):return None
        s = read_small(journal)
        if s.get("schema")!="pocket360.sector-capture.v1" or s.get("mode")!="capture":return None
        n = s.get("total")
        if type(n)!=int or not 1<=n<=2048:return None
        shots, verified = s.get("captured",[]), s.get("verified",[])
        if not isinstance(shots,list) or not isinstance(verified,list) or not 0<=len(verified)<=len(shots)<=n:return None
        phase, state = s.get("phase",""), s.get("state")
        pending = s.get("pending_shutter") or {}
        row = {"id":rid,"total":n,"ack":len(shots),"verified":len(verified),"state":state,
               "station":str(pending.get("id") or s.get("station") or "")[:100],
               "pending":bool(pending),"identity":None,"phase":str(phase)[:60]}
        if state not in TERMINAL:
            row["note"]="等待这一轮结束并统一下载核验"
            return row
        if len(verified)>128:
            row["note"]="这一版圆周合成最多支持 128 张；所有已核验原图均保留";return row
        if len(verified)<2:
            row["note"]="至少需要两张已下载并核验的原图";return row
        manifest = directory/"capture-manifest.json"
        if not is_under(manifest,directory):row["note"]="等待可核验的采集清单";return row
        m = read_small(manifest)
        folder = Path(m["folder"]).resolve()
        files = m["photos"]
        if not is_under(folder,self.root/"Photos") or not isinstance(files,list) or len(files)!=len(verified):
            row["note"]="本机原图与记录不一致";return row
        seen=set()
        for item,rec in zip(files,verified):
            name = item.get("name");size=item.get("size")
            if (not isinstance(name,str) or name!=Path(name).name or
                name.casefold() in seen or Path(name).suffix.lower() not in (".jpg",".jpeg") or
                type(size)!=int or size<4 or not re.fullmatch(r"[a-fA-F0-9]{64}",str(item.get("sha256",""))) or
                item.get("mock") or any(item.get(k)!=rec.get(k) for k in ("id","name","size","sha256")) or
                not is_under(folder/name,folder) or (folder/name).stat().st_size!=size):
                row["note"]="原图已清理或与核验记录不符";return row
            seen.add(name.casefold())
        # A lightweight identity for the UI. The stitch CLI verifies source
        # content before processing. Polling never reads a photograph.
        payload = json.dumps([(f["id"],f["sha256"]) for f in files],separators=(",",":"))
        row["identity"]=hashlib.sha256((rid+"\0"+payload).encode()).hexdigest()
        row["note"]=("本轮原图已齐" if len(files)==n else "部分完成，可用现有原图合成；不会补拍")
        return row

    def history(self):
        out=[]
        for directory in sorted(self.runs.glob("sector-*"),reverse=True):
            if len(out)>=25:break
            if not directory.is_dir():continue
            try:
                row=self.scan_run(directory.name[7:])
                if row:out.append(row)
            except (KeyError,TypeError,ValueError,OSError):continue
        return out

    def records(self):
        out=[]
        for f in self.jobs.glob("*.json"):
            if not JOB.fullmatch(f.stem) or not is_under(f,self.jobs):continue
            try:
                item=read_small(f,65536)
                if item["id"]!=f.stem or not RUN.fullmatch(item["run"]) or item['quality'] not in QUALITIES:continue
                if item["state"] in ACTIVE and time.time()-item["updated"]>45 and not alive(item.get("worker")):
                    item=dict(item,state="error",message="上一次合成进程已经退出；可手动重试，不会重拍照片")
                out.append(item)
            except (KeyError,TypeError,ValueError,OSError):continue
        return sorted(out,key=lambda x:x["created"],reverse=True)

    def latest_motion(self, row):
        """Current planned station from this run's own journal. A plan is not telemetry."""
        if not row or not RUN.fullmatch(row["id"]):
            return None
        run = row["id"]
        p = self.runs/("sector-plan-"+run+".json")
        try:
            if not is_under(p, self.runs) or p.resolve(strict=True) != p:
                return None
            route = read_small(p)
            shots = route["shots"]
            if not isinstance(shots,list) or len(shots) != row["total"]:
                return None
            sid = row.get("station")
            for n, shot in enumerate(shots,1):
                if shot["id"] != sid:
                    continue
                yaw, pitch = shot["world_yaw"], shot["optical_pitch"]
                if (type(yaw) not in (int,float) or type(pitch) not in (int,float)
                    or not math.isfinite(yaw) or not math.isfinite(pitch) or abs(yaw)>720 or abs(pitch)>90):
                    return None
                return {"index":n, "yaw":yaw, "pitch":pitch, "sector":str(shot["stage"])[:16]}
        except (KeyError, TypeError, ValueError, RuntimeError, OSError):
            pass
        return None

    def status(self):
        jobs=self.records()
        keys=("id","run","quality","identity","state","progress","stage","message")
        out=[]
        for j in jobs[:24]:
            s={k:j.get(k) for k in keys}
            if j.get("state")=="complete" and self.viewer(j["id"],j["quality"]) is not None:
                s["viewer"]="/capture-view/"+j["id"]+"/"+j["quality"]
            out.append(s)
        rows=self.history()
        return {"runs":rows,"jobs":out,"motion":self.latest_motion(rows[0]) if rows else None}

    def viewer(self,jid,quality):
        if not JOB.fullmatch(jid) or quality not in QUALITIES:return None
        f=self.jobs/(jid+".json")
        if not is_under(f,self.jobs):return None
        rec=read_small(f,65536)
        if rec.get("id")!=jid or rec.get("quality")!=quality or rec.get("state")!="complete":return None
        directory=self.results/("circular-"+jid)
        p=directory/quality/"viewer.html"
        return p if is_under(p,directory) and is_under(p,self.results) and p.is_file() else None

    def circular_versions(self):
        """Use the completed local job ledger, never enumerate arbitrary JPEG paths."""
        versions = {}
        for job in self.records():  # newest job first; jobs are serialized
            try:
                if job["state"] != "complete":
                    continue
                jid, rid, quality = job["id"], job["run"], job["quality"]
                if not JOB.fullmatch(jid) or not RUN.fullmatch(rid) or quality not in QUALITIES:
                    continue
                if not re.fullmatch(r"[a-f0-9]{64}", job.get("identity", "")):
                    continue
                directory = self.results/("circular-"+jid)
                report = directory/"report.json"
                image = directory/quality/"Pocket360-panorama.jpg"
                viewer = directory/quality/"viewer.html"
                # The only allowed files are the fixed regular files under this job;
                # refuse redirection via symlinks, reparse points and directory junctions.
                if any(p.resolve(strict=True) != p or not p.is_file() or not p.is_relative_to(self.root)
                       for p in (report, image, viewer)):
                    continue
                r = read_small(report)
                if (r.get("schema") != "pocket360.circular-stitch.v2" or r.get("status") != "complete"
                    or r.get("demo") or r.get("mock") or type(r.get("photos")) is not int or r["photos"] < 2
                    or r.get("verifiedExpectedSha256") != r["photos"]
                    or Path(r["manifest"]) != self.runs/("sector-"+rid)/"capture-manifest.json"):
                    continue
                output = r["outputs"][quality]
                if (output["quality"] != quality or Path(output["image"]) != image or Path(output["viewer"]) != viewer
                    or type(output["size"]) is not int or output["size"] <= 0 or output["size"] != image.stat().st_size):
                    continue
                width, height = output["dimensions"]
                coverage = output["coverage"]
                err = r["geometry"]["meanHuginError"]
                if (type(width) is not int or type(height) is not int or not 0 < height <= 32768 or width != height*2
                    or type(coverage) not in (int, float) or not 0 < coverage <= 1
                    or type(err) not in (int, float) or not math.isfinite(err) or err < 0):
                    continue
                # 360x180 is the canvas, NOT a claim that every direction was photographed.
                key = "circular-"+jid+"-"+quality
                stamp = rid[:4]+"-"+rid[4:6]+"-"+rid[6:8]+" "+rid[9:11]+":"+rid[11:13]
                versions[key] = {"name":stamp+" · "+str(r["photos"])+"张 · "+str(round(width/1024))+"K",
                    "badge":"已合成","kind":"candidate","image":image,
                    "geometry":{"width":width,"height":height,"haov":360,"vaov":180,"vOffset":0},
                    "coverageFraction":coverage,"error":err}
            except (KeyError, TypeError, ValueError, RuntimeError, OSError, OverflowError):
                continue
        return versions

    def dependencies(self):
        # Only installed project-local files may be launched. Resolve each fixed
        # candidate before executing; a symlink/junction must not redirect us.
        def local_file(path):
            try:
                resolved=path.resolve(strict=True)
                return resolved == path and resolved.is_relative_to(self.root) and path.is_file()
            except (OSError, RuntimeError, ValueError):
                return False

        cli=self.home/"stitch"/"circular_stitch.py"
        if self.home != self.root/"Pocket360-Control" or not local_file(cli):
            raise ValueError("缺少项目内的圆周拼接脚本 stitch/circular_stitch.py")
        portable=self.root/"runtime"/"python.exe"
        source=self.root/"Panorama-workflow"/"Flow-venv"/"Scripts"/"python.exe"
        if os.path.lexists(portable):
            if not local_file(portable):
                raise ValueError("便携 Python 路径无效：必须为本项目 runtime/python.exe")
            return portable,cli
        if not local_file(source):
            raise ValueError("缺少有效的项目内拼接 Python：runtime/python.exe 或 Panorama-workflow/Flow-venv")
        return source,cli

    def start(self,rid,identity,quality):
        if quality not in QUALITIES:raise ValueError("请选择 6K 预览或 15K 高清")
        with self.lock:
            row=self.scan_run(rid)
            if not row or not row.get("identity") or row["identity"]!=identity:
                raise ValueError("本轮素材已变化或还未核验，请刷新")
            self.dependencies()
            records=self.records()
            for j in records:
                if (j.get("run"),j.get("identity"),j.get("quality"))==(rid,identity,quality):
                    if j["state"] in ACTIVE or (j["state"]=="complete" and self.viewer(j["id"],quality)):
                        return {"id":j["id"],"reused":True}
                if j["state"] in ACTIVE:raise ValueError("另一项合成尚未结束")
            self.jobs.mkdir(parents=True,exist_ok=True)
            jid=secrets.token_hex(12);f=self.jobs/(jid+".json");now=time.time()
            rec={"id":jid,"run":rid,"identity":identity,"quality":quality,
                 "state":"queued","stage":"queue","progress":0,"message":"等待本机拼接程序",
                 "created":now,"updated":now}
            write(f,rec)
            try:
                subprocess.Popen([sys.executable,"-I","-X","utf8",str(Path(__file__).resolve()),
                    "--job",jid,"--home",str(self.home),"--root",str(self.root)],
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW)
            except Exception as e:
                write(f,dict(rec,state="error",message="无法启动本地进程："+str(e)));raise
            return {"id":jid,"reused":False}

    def work(self,jid):
        if not JOB.fullmatch(jid):raise ValueError("Invalid job")
        f=self.jobs/(jid+".json");rec=read_small(f,65536)
        if rec["id"]!=jid or rec["state"]!="queued":raise ValueError("Already started")
        def update(**kw):
            rec.update(kw,updated=time.time());write(f,rec)
        update(state="running",worker=os.getpid(),stage="validate",message="检查本地原图")
        child=None
        try:
            row=self.scan_run(rec["run"])
            if not row or row["identity"]!=rec["identity"]:raise ValueError("运行前发现素材已变化")
            python,cli=self.dependencies()
            directory=self.results/("circular-"+jid)
            if directory.exists():raise ValueError("成品目录已存在；不会覆盖旧结果")
            m=self.runs/("sector-"+rec["run"])/"capture-manifest.json"
            cmd=[str(python),"-u","-X","utf8",str(cli),"--manifest",str(m),"--out",str(directory),"--quality",rec["quality"],"--tools-root",str(self.root)]
            log=f.with_suffix(".log")
            got_result=False;got_complete=False;err=""
            with log.open("x",encoding="utf-8") as stream,subprocess.Popen(cmd,
                   stdout=subprocess.PIPE,stderr=stream,stdin=subprocess.DEVNULL,
                   text=True,encoding="utf-8",errors="replace",creationflags=NO_WINDOW) as child:
                for line in child.stdout:
                    stream.write(line);stream.flush()
                    try:e=json.loads(line)
                    except ValueError:continue
                    if not isinstance(e,dict):continue
                    event=e.get("event")
                    if event=="progress":
                        p=e.get("progress")
                        update(stage=str(e.get("stage",""))[:80],
                              progress=max(0,min(1,p)) if type(p) in (int,float) else rec["progress"],
                              message=str(e.get("message",""))[:400])
                    elif event=="result" and e.get("quality")==rec["quality"]:
                        v=directory/rec["quality"]/"viewer.html";img=v.with_name("Pocket360-panorama.jpg")
                        got_result=(Path(e.get("viewer","")).resolve()==v.resolve() and
                            Path(e.get("image","")).resolve()==img.resolve() and
                            all(is_under(x,directory) and x.stat().st_size>0 for x in (v,img)))
                    elif event=="complete":got_complete=True
                    elif event=="error":err=str(e.get("message") or "本地圆周拼接程序报告错误")[:400]
                code=child.wait()
            if code or err or not(got_result and got_complete):raise ValueError(err or f"合成未产生完整输出（退出码 {code}）")
            update(state="complete",stage="complete",progress=1,message="合成完成，可打开全景")
        except Exception as e:
            update(state="error",stage="error",message=str(e)[:400])


if __name__=="__main__":
    p=argparse.ArgumentParser()
    for key in ("home","root","job"):p.add_argument("--"+key,required=True)
    args=p.parse_args();Handoff(args.home,args.root).work(args.job)
