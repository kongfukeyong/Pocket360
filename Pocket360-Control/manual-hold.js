/* Native Osmo joystick hold. Nonzero input only while the operator holds. */
(function(global){
  'use strict';
  class NativeStickHold {
    constructor({send,changed=()=>{},error=()=>{},makeId=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join(''),setTimer=(cb,ms)=>setTimeout(cb,ms),clearTimer=id=>clearTimeout(id),now=()=>performance.now()}){
      Object.assign(this,{send,changed,error,makeId,setTimer,clearTimer,now});this.current=null;this.stopping=false;
    }
    get active(){return !!this.current&&!this.current.released}
    get busy(){return this.active||this.stopping}
    get direction(){return this.active?this.current.direction:null}
    _changed(){try{this.changed()}catch(_){}}
    _error(e){try{this.error(e)}catch(_){}}
    press(direction,gain=.6){
      if(this.busy)return false;
      let h={id:this.makeId(),direction,gain,seq:0,released:false,timer:null,inflight:0,nextAt:this.now()+150};
      this.current=h;
      // The input request wins over synchronous page paint and layout.
      this._dispatch(h,'start');this._schedule(h);this._changed();return true;
    }
    _schedule(h){
      if(h!==this.current||h.released)return;
      try{h.timer=this.setTimer(()=>{
        if(h!==this.current||h.released)return;
        // Fixed nominal cadence, no backlog or catch-up bursts.
        const now=this.now();
        // A paused UI must not revive an old held command. Fail stopped
        // instead of extending the native watchdog with a late renewal.
        if(now-h.lastDispatch>=400){this._error(Error('页面输入响应过慢'));this.release('ui-late');return;}
        h.nextAt=now+150;this._dispatch(h,'renew');this._schedule(h);
      },Math.max(0,h.nextAt-this.now()));}
      catch(e){this._error(e);this.release('timer');}
    }
    _dispatch(h,phase){
      if(h!==this.current||h.released)return;
      if(h.inflight>=2){
        this._error(Error('摇杆连接响应过慢'));this.release('network');return;
      }
      h.inflight++;h.lastDispatch=this.now();
      const seq=h.seq++;
      let request;
      try{request=this.send({phase,session:h.id,sequence:seq,direction:h.direction,gain:h.gain,confirmed:true})}
      catch(e){request=Promise.reject(e)}
      Promise.resolve(request).catch(e=>{
        if(!h.released){this._error(e);this.release('network')}
      }).finally(()=>{h.inflight--});
    }
    release(reason='release'){
      let h=this.current;
      if(!h||h.released)return false;
      h.released=true;this.current=null;this.stopping=true;
      // Even an unavailable browser timer API cannot suppress neutral input.
      try{this.clearTimer(h.timer)}catch(e){this._error(e)}
      // UI failures must never interrupt the neutral request.
      // Server records a session tombstone to reject a delayed nonzero request.
      let request;
      try{request=this.send({phase:'stop',session:h.id,confirmed:true},true)}
      catch(e){request=Promise.reject(e)}
      this._changed();
      Promise.resolve(request).catch(e=>this._error(e)).finally(()=>{this.stopping=false;this._changed()});
      return true;
    }
  }
  function bindNativeStickButtons(controller,buttons,{windowObject=window,documentObject=document,canPress=()=>true}={}){
    let pointer=null,keyboard=null;
    const stop=()=>{pointer=null;keyboard=null;controller.release()};
    for(const [direction,b] of Object.entries(buttons)){
      b.addEventListener('pointerdown',e=>{
        if(e.button!==0||pointer!==null||keyboard!==null||!canPress(direction)||controller.busy)return;
        e.preventDefault();pointer=e.pointerId;
        try{b.setPointerCapture(e.pointerId)}catch(_){}
        if(!controller.press(direction,e.shiftKey?1:.6))pointer=null;
      });
      const end=e=>{if(pointer===e.pointerId){pointer=null;controller.release()}};
      for(const ev of ['pointerup','pointercancel','lostpointercapture'])b.addEventListener(ev,end);
      b.addEventListener('keydown',e=>{
        if(![' ','Enter'].includes(e.key)||e.repeat||pointer!==null||keyboard!==null||!canPress(direction)||controller.busy)return;
        e.preventDefault();keyboard=e.key;if(!controller.press(direction,e.shiftKey?1:.6))keyboard=null;
      });
      b.addEventListener('keyup',e=>{if(keyboard===e.key){e.preventDefault();keyboard=null;controller.release()}});
      b.addEventListener('blur',()=>{if(keyboard!==null)stop()});
    }
    windowObject.addEventListener('blur',stop);
    windowObject.addEventListener('pagehide',stop);
    documentObject.addEventListener('visibilitychange',()=>{if(documentObject.hidden)stop()});
    return stop;
  }
  const exported={NativeStickHold,bindNativeStickButtons};
  if(typeof module!=='undefined')module.exports=exported;
  else Object.assign(global,exported);
})(typeof globalThis==='undefined'?this:globalThis);

