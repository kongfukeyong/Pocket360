"""Experimental, observation-only gimbal calibration.

Only receives current status from the existing Osmo Client. Never imports or
calls its control API, never launches capture, and never enables execution.
"""
import json
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path

SCHEMA = "pocket360.free-calibration.v1"
ID = re.compile(r"[0-9a-f]{16}")
SECTORS = ("front", "rear")
AXES = ("home", "left", "right", "up", "down")
STEPS = tuple(s+"-"+a for s in SECTORS for a in AXES)
MODELS = {32: "DJI Pocket 3", 33: "DJI Pocket 4", 34: "DJI Pocket 4 Pro"}
SAMPLE_GAP = 2.25  # upstream attitude cache <2 seconds
MAX_SPREAD = 0.8
MAX_PROFILES = 100
MAX_SIZE = 65536


def need(ok, message):
    if not ok:
        raise ValueError(message)


def number(x, lo, hi):
    return type(x) in (float, int) and math.isfinite(x) and lo <= x <= hi


def word(v, length=32):
    if v is None:
        return None
    need(isinstance(v, str) and 0<len(v)<=length and re.fullmatch(r"[A-Za-z0-9_. +()/-]+", v),
         "无效的状态标签")
    return v


def wrap(x):
    return (x+180) % 360-180


def pose_snapshot(raw):
    """Accept only live state; return sanitized telemetry and an ephemeral device binding."""
    need(isinstance(raw, dict) and raw.get("connected") is True
         and raw.get("stage") == "on" and raw.get("fresh") is True
         and number(raw.get("video_age"),0,2)
         and not raw.get("playback") and not raw.get("media_mode")
         and raw.get("media_state") == "idle" and not raw.get("downloads_active"),
         "等待相机在线和鲜活的实时状态；不要进入相册")
    record = raw.get("record") or {}
    need(record.get("state") == "idle" and not record.get("storing")
         and not record.get("photo_busy"), "相机正忙")
    pocket = raw.get("pocket") or {}
    g = pocket.get("gimbal") or {}
    model = pocket.get("model_id")
    address = (raw.get("active") or {}).get("address")
    need(type(model) is int and 1<=model<=65535 and isinstance(address,str) and address,
         "尚无相机型号或连接标识")
    # Osmo gimbal() returns None when its attitude push is more than 2 s old.
    need(number(g.get("pan"),-3276.8,3276.7) and number(g.get("tilt"),-3276.8,3276.8),
         "该型号尚未提供有效的实时云台姿态")
    zoom = pocket.get("zoom")
    need(zoom is None or number(zoom,0.01,100), "无效的变焦读数")
    return {"model_id":model, "pan":float(g["pan"]), "tilt":float(g["tilt"]),
            "mode":word(g.get("mode")), "facing":word(pocket.get("facing")),
            "zoom":zoom, "capture_mode":word(raw.get("capture_mode_name"))}, address


def stable_pose(read, wait=time.sleep):
    """Three independent cache windows. No stale-data or motion extrapolation."""
    samples=[]
    addr=None
    for i in range(3):
        if i:
            wait(SAMPLE_GAP)
        p, binding = pose_snapshot(read())
        if addr is None:
            addr=binding
        need(binding==addr, "标定期间连接设备发生变化")
        samples.append(p)
    context = ("model_id","mode","facing","zoom","capture_mode")
    first=samples[0]
    need(all(all(p[k]==first[k] for k in context) for p in samples), "采样时相机模式或方向发生变化")
    pan=max(abs(wrap(a["pan"]-b["pan"])) for a in samples for b in samples)
    tilt=max(abs(a["tilt"]-b["tilt"]) for a in samples for b in samples)
    need(pan<=MAX_SPREAD and tilt<=MAX_SPREAD, "云台仍在移动，请停稳后重新确认")
    # Keep the real middle reading; do not invent an interpolated pose.
    selected=dict(samples[1])
    selected.pop("model_id")
    selected.update(sample_count=3, pan_spread=round(pan,3), tilt_spread=round(tilt,3),
                    observed_at=time.time())
    return first["model_id"], selected, addr


def validate_record(r):
    keys={"pan","tilt","mode","facing","zoom","capture_mode","sample_count",
          "pan_spread","tilt_spread","observed_at"}
    need(isinstance(r,dict) and set(r)==keys, "标定点格式不正确")
    need(number(r["pan"],-3276.8,3276.7) and number(r["tilt"],-3276.8,3276.8)
         and (r["zoom"] is None or number(r["zoom"],0.01,100))
         and type(r["sample_count"]) is int and r["sample_count"]==3
         and number(r["pan_spread"],0,MAX_SPREAD) and number(r["tilt_spread"],0,MAX_SPREAD)
         and number(r["observed_at"],0,4102444800),
         "标定点读数/采样记录无效")
    for k in ("mode","facing","capture_mode"):
        word(r[k])


def label(v):
    need(isinstance(v,str) and len(v)<=48 and all(ord(c)>=32 and ord(c)!=127 for c in v),
         "名称最多48字且不能含控制字符")
    return v.strip() or "自由标定"


def firmware(v):
    if v=="":
        return None
    return word(v,48)


def same_context(a,b):
    return all(a[k]==b[k] for k in ("mode","facing","zoom","capture_mode"))


def validate_profile(p):
    shape={"schema","id","model_id","label","firmware","created_at","updated_at",
           "records","source","execution_enabled"}
    need(isinstance(p,dict) and set(p)==shape and p["schema"]==SCHEMA,
         "不支持的标定文件格式")
    need(isinstance(p["id"],str) and ID.fullmatch(p["id"]) and
         type(p["model_id"]) is int and 1<=p["model_id"]<=65535 and
         p["source"] in ("local","imported") and p["execution_enabled"] is False,
         "不允许导入可执行路线或无效的设备型号")
    label(p["label"])
    firmware(p["firmware"])
    need(number(p["created_at"],0,4102444800) and
         number(p["updated_at"],p["created_at"],4102444800), "无效日期")
    rs=p["records"]
    need(isinstance(rs,dict) and set(rs).issubset(STEPS), "标定机位无效")
    for k,r in rs.items():
        validate_record(r)
        need(p["created_at"]-60<=r["observed_at"]<=p["updated_at"]+60,"无效的记录日期")
        home=k.split("-")[0]+"-home"
        need(home in rs and same_context(r,rs[home]), "端点缺少相同模式下的参考位")
    return p


def sector_preview(profile, sector):
    """Raw shortest angular offsets. Never equates independent axes to joint reachability."""
    need(sector in SECTORS, "无效扇区")
    rs=profile["records"]
    home=rs.get(sector+"-home")
    if not home:
        return {"points":{},"bounds":None,"reason":"先记录本扇区参考位"}
    points={}
    for a in AXES:
        r=rs.get(sector+"-"+a)
        if r is not None:
            points[a]={"x":round(wrap(r["pan"]-home["pan"]),3),"y":round(r["tilt"]-home["tilt"],3)}
    response={"points":points,"bounds":None,"reason":"等待四个独立端点"}
    if len(points)!=5:
        return response
    l,r,u,d=(points[x] for x in ("left","right","up","down"))
    # A same-side result can be a seam, coupling, or different control mode.
    # Do not turn ambiguous measurements into a fully reachable rectangle.
    if (l["x"]*r["x"]>=0 or u["y"]*d["y"]>=0 or
        max(abs(l["x"]),abs(r["x"]))>=170 or max(abs(u["y"]),abs(d["y"]))>=170 or
        max(abs(l["y"]),abs(r["y"]),abs(u["x"]),abs(d["x"]))>5):
        response["reason"]="端点存在同向、坐标折返或轴间耦合：无法推断独立矩形，仅显示实测点"
        return response
    response.update(bounds=[min(l["x"],r["x"]),max(l["x"],r["x"]),
                            min(u["y"],d["y"]),max(u["y"],d["y"])],
                    reason="仅按独立轴端点的局部原始角差估算；组合可达性、光轴和接缝未验证")
    return response


class CalibrationStore:
    def __init__(self, root, read):
        self.root=Path(root).absolute()
        need(self.root.resolve()==self.root,"标定目录不可重定向")
        self.read=read
        self.lock=threading.RLock()
        self.bindings={} # never written to disk/exported; restart creates new calibration sessions

    def path(self, pid):
        need(isinstance(pid,str) and ID.fullmatch(pid), "无效标定档案")
        p=self.root/(pid+".json")
        need(p.resolve()==p, "标定路径不可重定向")
        return p

    def read_profile(self,pid):
        f=self.path(pid)
        need(f.is_file() and 0<f.stat().st_size<=MAX_SIZE,"找不到标定档案")
        return validate_profile(json.loads(f.read_text(encoding="utf-8-sig")))

    def save(self,p):
        validate_profile(p)
        self.root.mkdir(parents=True,exist_ok=True)
        need(self.root.resolve()==self.root,"标定目录不可重定向")
        f=self.path(p["id"])
        tmp=f.with_suffix("."+secrets.token_hex(5)+".tmp")
        b=json.dumps(p,ensure_ascii=False,indent=2,allow_nan=False).encode("utf8")
        need(len(b)<=MAX_SIZE,"标定档案太大")
        try:
            with tmp.open("xb") as stream:stream.write(b)
            os.replace(tmp,f)
        finally:
            if tmp.is_file():tmp.unlink()

    def available(self):
        profiles=[]
        for f in self.root.glob("*.json"):
            if not ID.fullmatch(f.stem):
                continue
            try:
                p=self.read_profile(f.stem)
                profiles.append(p)
            except (OSError,ValueError,TypeError,KeyError,RuntimeError):
                continue
        return sorted(profiles,key=lambda p:p["updated_at"],reverse=True)[:MAX_PROFILES]

    def summary(self,p):
        return {"profile":p,"model_name":MODELS.get(p["model_id"],f"未识别 Pocket (0x{p['model_id']:04X})"),
                "editable":p["source"]=="local" and p["id"] in self.bindings,
                "preview":{s:sector_preview(p,s) for s in SECTORS}}

    def status(self):
        with self.lock:
            try:
                p,_=pose_snapshot(self.read())
                sample={"ready":True,**p,"model_name":MODELS.get(p["model_id"],f"未识别 Pocket (0x{p['model_id']:04X})")}
            except Exception:
                sample={"ready":False,"reason":"相机离线、状态过期或当前型号未报告实时姿态"}
            return {"live":sample,"profiles":[self.summary(p) for p in self.available()]}

    def create(self,name,version):
        with self.lock:
            sample,binding=pose_snapshot(self.read())
            need(len(self.available())<MAX_PROFILES, "已达本机标定档案数上限")
            now=time.time()
            pid=secrets.token_hex(8)
            p={"schema":SCHEMA,"id":pid,"model_id":sample["model_id"],
               "label":label(name),"firmware":firmware(version),"created_at":now,
               "updated_at":now,"records":{},"source":"local","execution_enabled":False}
            need(not self.path(pid).exists(),"标定档案编号冲突")
            self.save(p);self.bindings[pid]=binding
            return self.summary(p)

    def record(self,pid,step):
        with self.lock:
            need(step in STEPS, "无效标定机位")
            p=self.read_profile(pid)
            need(p["source"]=="local" and pid in self.bindings,"旧档案/导入档案仅可查看；请新建一轮标定")
            rs=p["records"];sector,axis=step.split("-");home=sector+"-home"
            if axis=="home":
                need(not any(k.startswith(sector+"-") and k!=home for k in rs),
                     "该扇区已有端点；如要更换参考位，请新建一轮")
            else:
                need(home in rs,"请先确认本扇区参考位")
            model,r,binding=stable_pose(self.read)
            need(binding==self.bindings[pid] and model==p["model_id"],"设备发生变化，请新建一轮标定")
            if axis!="home":
                need(same_context(r,rs[home]),"模式、朝向或变焦与本扇区参考位不一致")
            rs[step]=r;p["updated_at"]=time.time()
            self.save(p)
            return self.summary(p)

    def import_profile(self, data):
        with self.lock:
            p=validate_profile(data)
            need(len(self.available())<MAX_PROFILES, "已达本机标定档案数上限")
            # Import is never live evidence and never authorizes append/execution.
            p=dict(p,id=secrets.token_hex(8),source="imported",execution_enabled=False)
            need(not self.path(p["id"]).exists(),"标定档案编号冲突")
            self.save(p)
            return self.summary(p)
