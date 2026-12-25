/* Stitch is a separate, explicit local action. A poll never starts a job. */
(() => {
  const el = id => document.getElementById('ho-' + id);
  const status = el('summary'), run = el('run'), quality = el('quality'), go = el('start');
  const bar = el('progress'), msg = el('message');
  if (!go) return;
  // Follow a newly completed result once. Subsequent polls never reset a manual history selection.
  const resultSelect = document.getElementById('version');
  if (resultSelect) {
    const newestResult = () => Array.from(resultSelect.options).find(
      o => /^circular-[a-f0-9]{24}-(preview|master)$/.test(o.value)
    )?.value || '';
    let previousLatest = newestResult(), pinned = false;
    resultSelect.addEventListener('change', e => {
      if (e.isTrusted) pinned = resultSelect.value !== newestResult();
    });
    new MutationObserver(() => {
      const id = newestResult();
      if (!id || id === previousLatest) return;
      previousLatest = id;
      if (pinned || (resultSelect.value === id && viewer?.getConfig?.()?.panorama === '/image/'+id)) return;
      resultSelect.value = id;
      resultSelect.dispatchEvent(new Event('change'));
    }).observe(resultSelect, {childList:true});
  }
  const headers = {'X-Pocket-Token': token};
  const labels = {starting:'准备',running:'采集中',complete:'采集结束',interrupted:'已中断',cancelled:'已停止','awaiting-anchor':'等待现场定位'};
  let snapshot = {runs:[],jobs:[]}, pending = false, fetching = false;
  let selected = '', latest = '', error = '';
  let lastDashboard=null, seenDashboard=0;
  const phaseNames={
    'front-reference-precheck':'确认正前参考位','native-recenter':'正在回中','native-rear-flip':'正在转向后方',
    'local-response-calibration':'正在校准','confirm-pose':'稳定并确认角度','exposure-lock':'正在锁定曝光',
    'positioning':'正在转向机位','top-approach':'正在仰拍定位','shutter':'等待快门应答',
    'top-return':'顶部拍摄后回位','native-stage-return':'扇区回位','native-cap-return':'顶部回位',
    'final-download':'统一下载原图','gallery-exit':'正在退出相册','gallery-exit-ready':'已退出相册',
    'gallery-exit-failed':'预览待恢复'
  };
  const sections={front:'正面',rear:'背面',bridge:'过渡',cap:'顶部'};
  function renderMotion(row, point, unavailable=false) {
    const text=(id,v)=>{const node=document.getElementById('motion-'+id);if(node && node.textContent!==v)node.textContent=v};
    const deg=v=>Number.isFinite(v)?(v>0?'+':'')+Number(v.toFixed(1))+'°':'—';
    const angles=(y,p)=>Number.isFinite(y)&&Number.isFinite(p)?'水平 '+deg(y)+' · 俯仰 '+deg(p):'—';
    const bar=document.getElementById('motion-bar');
    if (!bar) return;
    const now=Date.now();
    if (state!==lastDashboard) {lastDashboard=state;seenDashboard=now}
    const camera=state?.camera, live=!unavailable && now-seenDashboard<8000 && camera?.connected && camera?.fresh;
    text('current',live?angles(camera.pan,camera.tilt):'—');
    if (!row || unavailable) {
      text('stage',unavailable?'进度暂不可用':'等待采集');text('count','— / —');text('target','—');bar.max=1;bar.value=0;return;
    }
    const done=row.state==='complete', running=row.state==='running', tag=sections[point?.sector];
    const active=state?.job?.kind==='sector_capture' && state.job.state==='running' && state.job.sectorRunID===row.id;
    const late=running && !active && !state?.sectorCapture?.ownerLocked;
    const label=done?'路线已完成':row.state==='awaiting-anchor'?'等待现场转位':row.state==='cancelled'?'路线已停止':row.state==='interrupted'?'路线已中断':late?'最近记录 · 状态待确认':phaseNames[row.phase]||'采集准备中';
    text('stage',(!done && tag?tag+' · ':'')+label);
    text('count',Number.isInteger(point?.index)?'机位 '+point.index+' / '+row.total:'— / '+row.total);
    text('target',angles(point?.yaw,point?.pitch));
    // Only acknowledged stations fill the bar; selecting a station does not complete it.
    bar.max=Math.max(1,row.total);bar.value=Math.min(row.total,row.ack);
  }
  function render() {
    const rows = snapshot.runs, jobs = snapshot.jobs, latestId = rows[0]?.id || '';
    renderMotion(rows[0],snapshot.motion);
    if (!selected || latest !== latestId || !rows.some(x=>x.id===selected)) {
      selected=latestId; error='';
    }
    latest = latestId;
    const stamp = rows.map(x=>x.id+' '+x.verified).join();
    if (run.dataset.stamp !== stamp) {
      run.dataset.stamp=stamp;
      run.replaceChildren(...rows.map(x=>new Option(x.id.slice(4,8)+' '+x.id.slice(9,11)+':'+x.id.slice(11,13)+' · 已核验 '+x.verified+'/'+x.total,x.id)));
    }
    run.value=selected; el('choose').hidden=rows.length<2;
    const row=rows.find(x=>x.id===selected);
    const j=jobs.find(x=>row && x.run===row.id && x.identity===row.identity && x.quality===quality.value);
    const working=jobs.some(x=>['queued','running'].includes(x.state));
    const done=!!j?.viewer;
    go.disabled=pending || fetching && !row || !row?.identity || working || done;
    go.textContent=pending?'正在提交…':j?.state==='error'?'重试合成':done?'已合成':'开始合成';


    bar.hidden=!j; bar.value=Number(j?.progress)||0;
    status.textContent=row
      ? (labels[row.state]||'采集记录')+' · 快门已应答 '+row.ack+'/'+row.total+' · 本机已核验 '+row.verified+'/'+row.total+(row.pending?' · 还有一次快门结果未确认':'')+(row.station?' · 机位 '+row.station:'')
      : '尚无扇区采集记录。拍摄结束并核验原图后，可在这里开始合成。';
    const progress=j?.state==='running'&&Number.isFinite(j.progress)?Math.round(100*j.progress)+'% · ':'';
    msg.textContent=error || (j ? progress+(j.message||j.stage||'等待本机合成') : ((row?.note||'')+(working?' · 另一项合成正在进行':'')));
  }
  async function refreshHandoff() {
    if(fetching)return;
    fetching=true;
    try {
      const r=await fetch('/api/capture-handoff',{headers,cache:'no-store'});
      if (!r.ok) throw Error('采集记录暂不可用');
      const s=await r.json();
      if(!Array.isArray(s.runs)||!Array.isArray(s.jobs))throw Error('无效的采集记录');
      snapshot=s; render();
    } catch(e) {renderMotion(null,null,true);go.disabled=true;msg.textContent=e.message;} finally {fetching=false;}
  }
  run.addEventListener('change',()=>{selected=run.value;error='';render();});
  quality.addEventListener('change',()=>{error='';render();});
  go.addEventListener('click',async()=>{
    if(pending||go.disabled)return;
    const row=snapshot.runs.find(x=>x.id===selected);
    if(!row?.identity)return;
    pending=true;error='';render();
    try {
      const res=await fetch('/api/start-circular-stitch',{method:'POST',
        headers:{...headers,'Content-Type':'application/json'},
        body:JSON.stringify({confirmed:true,run:row.id,identity:row.identity,quality:quality.value})});
      const body=await res.json();if(!res.ok||!body.id)throw Error(body.error||'无法开始合成');
      await refreshHandoff();
    } catch(e){error=e.message;} finally {pending=false;render();}
  });
  refreshHandoff();setInterval(refreshHandoff,2500);
})();
