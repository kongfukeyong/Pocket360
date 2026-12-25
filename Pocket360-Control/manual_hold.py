"""Relay an explicit human-held native joystick. No background renewal.
Caller owns the dashboard task mutex; original Osmo retains its watchdog."""
import re,time
DIRECTIONS={"pitch_up":(0.,1.),"pitch_down":(0.,-1.),"pan_left":(-1.,0.),"pan_right":(1.,0.)}
HOLD_EXPIRY=.45
# Worst local request timeout .25s + original .5s watchdog + one .05s loop.
BLOCK_WINDOW=.80
class HoldError(RuntimeError):pass
class ManualHold:
    def __init__(self,post,status,reason,clock=time.monotonic):
        self.post=post;self.status=status;self.reason=reason;self.now=clock;self.state=None;self.cancelled={};self.last_error=None
    def _prune(self):
        now=self.now();self.cancelled={k:v for k,v in self.cancelled.items() if v>now}
        s=self.state
        if s and s["active"] and now-s["last"]>HOLD_EXPIRY:
            self.last_error=f"原生摇杆续发超时（{(now-s['last'])*1000:.0f}ms）"
            s["active"]=False;self._remember_stop(s["id"])
        if s and now>=s["until"]:self.state=None
    def snapshot(self):
        self._prune();s=self.state
        if s is None:return {"active":False,"blocked":False,"canStart":True,"direction":None,"lastError":self.last_error}
        return {"active":s["active"],"blocked":True,"canStart":not s["active"] and s["release_ack"],"direction":s["direction"] if s["active"] else None,"lastError":self.last_error}
    def note_error(self,exc):
        self.last_error=str(exc)[:200]
    def _remember_stop(self,sid):
        self.cancelled[sid]=self.now()+3.
        # Bound the tombstone set without accepting many arbitrary entries.
        if len(self.cancelled)>64:self.cancelled.pop(min(self.cancelled,key=self.cancelled.get))
    def _release(self,s):
        self._remember_stop(s["id"]);s["active"]=False;s["release_ack"]=False
        s["until"]=max(s["until"],self.now()+.10)
        try:
            self.post({"pan":0.,"tilt":0.})
            s["release_ack"]=True
        except Exception as exc:
            # Original controller expires input even if neutral ACK is lost.
            raise HoldError("摇杆释放回报不可用，等待原版自动停止") from exc
        return {"released":True}
    def cancel(self):
        self._prune();s=self.state
        if s is None:return {"released":False}
        return self._release(s)
    def _validate(self,sid,phase,data):
        if not isinstance(sid,str) or not re.fullmatch(r"[a-f0-9]{32}",sid):raise HoldError("无效的手动会话")
        if phase not in ("start","renew","stop") or data.get("confirmed") is not True:raise HoldError("需现场按住摇杆")
        if phase=="stop":
            if set(data)!={"phase","session","confirmed"}:raise HoldError("无效释放请求")
            return
        if set(data)!={"phase","session","sequence","direction","gain","confirmed"}:raise HoldError("无效摇杆请求")
        d=data["direction"];g=data["gain"];seq=data["sequence"]
        if d not in DIRECTIONS or type(g) not in (int,float) or g not in (.6,1.0) or type(seq) is not int or not 0<=seq<=1000000:
            raise HoldError("无效原生摇杆输入")
    def _send(self,s):
        # No repeats here: every nonzero command requires a new human-input
        # request. Mark time before POST (ambiguous ACK still blocks jobs).
        s["last"]=self.now();s["until"]=s["last"]+BLOCK_WINDOW;s["release_ack"]=False
        pan,tilt=DIRECTIONS[s["direction"]]
        self.post({"pan":pan*s["gain"],"tilt":tilt*s["gain"]})
    def _guard(self,address=None):
        raw=self.status();reason=self.reason(raw)
        if reason:raise HoldError(reason)
        device=(raw.get("active") or {}).get("address")
        if not device or address is not None and device!=address:raise HoldError("相机连接已改变")
        return device
    def handle(self,data,job_busy=False,offline=False):
        if not isinstance(data,dict):raise HoldError("无效请求")
        sid=data.get("session");phase=data.get("phase");self._validate(sid,phase,data)
        self._prune();s=self.state
        if phase=="stop":
            self._remember_stop(sid) # cancel late start/renew even if stop races first
            if s is not None and s["id"]==sid and (s["active"] or not s["release_ack"]):
                if offline:raise HoldError("离线测试模式禁止操作")
                return self._release(s)
            return {"released":False}
        if offline:raise HoldError("离线测试模式禁止操作")
        if sid in self.cancelled:
            if phase=="renew" and s is not None and s["id"]==sid and not s["release_ack"]:self._release(s)
            raise HoldError(self.last_error or "按住操作已结束")
        if phase=="start":
            if job_busy:raise HoldError("已有自动控制任务")
            if s is not None and (s["active"] or not s["release_ack"]):raise HoldError("等待上一摇杆停止")
            if data["sequence"]!=0:raise HoldError("无效起始输入")
            address=self._guard()
            self.last_error=None
            s={"id":sid,"direction":data["direction"],"gain":data["gain"],"sequence":0,
               "address":address,"active":True,"last":self.now(),"until":self.now()+BLOCK_WINDOW,"release_ack":False}
            self.state=s
        else:
            if s is None or s["id"]!=sid or not s["active"]:
                if s is not None and s["id"]==sid and not s["release_ack"]:self._release(s)
                raise HoldError("按住输入超时，请重新按下")
            try:
                if job_busy:raise HoldError("任务冲突，终止手动摇杆")
                if data["direction"]!=s["direction"] or data["gain"]!=s["gain"]:
                    raise HoldError("摇杆方向或档位变化")
                # A fixed 150ms human input may overlap HTTP ACKs. Old
                # reordered messages never renew or move the camera.
                if data["sequence"]<=s["sequence"]:return {"active":True,"ignored":True}
                self._guard(s["address"])
                elapsed=self.now()-s["last"]
                if elapsed>=HOLD_EXPIRY:
                    raise HoldError(f"原生摇杆续发超时（{elapsed*1000:.0f}ms，状态核验后）")
                s["sequence"]=data["sequence"]
            except Exception:
                self._release(s);raise
        try:self._send(s)
        except Exception:
            self._release(s);raise
        return {"active":True}

