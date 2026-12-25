'use strict';
(() => {
  const el=id=>document.getElementById(id);
  const keys=['home','left','right','up','down'], sectors=['front','rear'];
  const names={home:'参考位',left:'左端',right:'右端',up:'上端',down:'下端'};
  let profiles=[],live={ready:false},current='',waiting=false,polling=false;
  const message=(s)=>{el('message').textContent=s};
  const angle=x=>Number.isFinite(x)?Number(x.toFixed(1))+'°':'—';
  const currentRow=()=>profiles.find(x=>x.profile.id===current);
  const svg=(tag,attr,txt)=>{const n=document.createElementNS('http://www.w3.org/2000/svg',tag);for(const [k,v] of Object.entries(attr))n.setAttribute(k,v);if(txt!==undefined)n.textContent=txt;return n};
  function draw(){
    const out=el('preview'),row=currentRow(),v=row?.preview?.[el('sector').value];
    const points=v?.points||{},box=v?.bounds,pointsList=Object.values(points);
    const xMax=Math.max(15,...pointsList.map(x=>Math.abs(x.x)))*1.15;
    const yMax=Math.max(15,...pointsList.map(x=>Math.abs(x.y)))*1.15;
    const X=x=>300+x*245/xMax,Y=y=>180-y*129/yMax;
    const line=(x1,y1,x2,y2,stroke,dash)=>svg('line',{x1,y1,x2,y2,stroke,'stroke-width':1,...(dash?{'stroke-dasharray':dash}:{})});
    out.replaceChildren(svg('rect',{x:25,y:30,width:550,height:300,fill:'#eceff1',rx:5}),line(35,180,565,180,'#a4aaaf'),line(300,38,300,320,'#a4aaaf'),svg('text',{x:565,y:170,'text-anchor':'end',fill:'#6f767d','font-size':11},'水平 Δ'),svg('text',{x:310,y:48,fill:'#6f767d','font-size':11},'俯仰 Δ'));
    let estimate='';
    if(box){
      let [a,b,c,d]=box;out.append(svg('rect',{x:X(a),y:Y(d),width:X(b)-X(a),height:Y(c)-Y(d),fill:'#fff7ef',stroke:'#e29261','stroke-dasharray':'5 5'}));
      const step=el('spacing').valueAsNumber;
      if(Number.isFinite(step)&&step>=1&&step<=180){
        const nx=Math.ceil((b-a)/step)+1,ny=Math.ceil((d-c)/step)+1, count=nx*ny;
        if(count<=600){
          for(let i=0;i<nx;i++)for(let j=0;j<ny;j++)out.append(svg('circle',{cx:X(a+(b-a)*i/(nx-1)),cy:Y(c+(d-c)*j/(ny-1)),r:2,fill:'#ae8a70',opacity:.65}));
          estimate=' · 候选采样点 '+count+'（非拍摄指令）';
        } else estimate=' · 网格过密（'+count+'），请增大预览间隔';
      }
      el('bounds').textContent='水平局部角差 '+angle(a)+' 至 '+angle(b)+' · 俯仰局部角差 '+angle(c)+' 至 '+angle(d)+estimate+'。'+v.reason;
    }else el('bounds').textContent=v?.reason||'暂无实测点。';
    for(const [key,p] of Object.entries(points)){
      const x=X(p.x),y=Y(p.y);
      out.append(svg('circle',{cx:x,cy:y,r:5,fill:'#ea681f',stroke:'white','stroke-width':1.5}),svg('text',{x:x+(x>480?-9:9),y:y-8,'text-anchor':x>480?'end':'start',fill:'#a84d17','font-size':12},names[key]+' '+angle(p.x)+' / '+angle(p.y)));
    }
    if(!pointsList.length)out.append(svg('text',{x:300,y:172,'text-anchor':'middle',fill:'#737a80','font-size':15},'等待确认的实测读数'));
  }
  function render(){
    el('live-state').textContent=live.ready?'● LIVE':'○ OFFLINE / UNKNOWN';
    el('model').textContent=live.ready?live.model_name+' / 型号 '+live.model_id:'型号未知或读数未就绪';
    el('pan').textContent=angle(live.pan);el('tilt').textContent=angle(live.tilt);
    el('mode').textContent='模式 '+(live.mode||'未知')+' · 朝向 '+(live.facing||'未知')+' · 变焦 '+(live.zoom??'—');
    const signature=profiles.map(x=>x.profile.id+':'+x.profile.label+':'+x.editable).join('|');
    const pick=el('profiles');
    if(pick.dataset.options!==signature){pick.dataset.options=signature;pick.replaceChildren(new Option('请选择档案',''),...profiles.map(x=>new Option(x.model_name+' · '+x.profile.label+(x.editable?'':'（只读）'),x.profile.id)))}
    if(!profiles.some(x=>x.profile.id===current))current=profiles[0]?.profile.id||'';
    pick.value=current;
    const row=currentRow(),p=row?.profile,rs=p?.records||{},canRecord=!!(live.ready&&row?.editable&&p?.model_id===live.model_id);
    el('new').disabled=waiting||!live.ready;el('export').disabled=!p||waiting;el('import').disabled=waiting||!el('import-file').files.length;
    el('profile-meta').textContent=p?(p.firmware?'固件 '+p.firmware+' · ':'')+(row.editable?'本轮可记录':'历史 / 导入档案，只读')+' · 未验证执行模式':'暂无标定档案';
    el('done').textContent=Object.keys(rs).length+' / 10';const tbody=el('steps');tbody.replaceChildren();
    for(const sec of sectors){
      const group=document.createElement('tr'),header=document.createElement('td');header.colSpan=3;header.textContent=(sec==='front'?'前向独立参考':'后向独立参考')+' / '+keys.filter(k=>rs[sec+'-'+k]).length+' / 5';header.style.fontWeight='600';group.append(header);tbody.append(group);
      for(const key of keys){
        const id=sec+'-'+key,r=rs[id],tr=document.createElement('tr'),a=document.createElement('td'),b=document.createElement('td'),c=document.createElement('td'),button=document.createElement('button');
        a.textContent=names[key];b.textContent=r?angle(r.pan)+' / '+angle(r.tilt):'未知';button.textContent=r?'重新确认':'确认记录';
        const anchored=!!rs[sec+'-home'];const hasEnds=keys.some(k=>k!=='home'&&rs[sec+'-'+k]);
        button.disabled=waiting||!canRecord||(key==='home'?hasEnds:!anchored);
        button.addEventListener('click',()=>submit({action:'record',id:current,step:id},'保持相机不动，正在跨三个实时窗口采样…'));
        c.append(button);tr.append(a,b,c);tbody.append(tr);
      }
    }
    draw();
  }
  async function refresh(){
    if(waiting||polling)return;polling=true;
    try{
      const r=await fetch('/api/free-calibration',{headers:{'X-Pocket-Token':calibrationToken},cache:'no-store'});
      if(!r.ok)throw Error('状态请求失败');
      let data=await r.json();live=data.live;profiles=data.profiles;render();
    }catch(e){live={ready:false};render();}
    finally{polling=false}
  }
  async function submit(body,caption){
    if(waiting)return;waiting=true;message(caption);render();
    try{
      const r=await fetch('/api/free-calibration',{method:'POST',headers:{'Content-Type':'application/json','X-Pocket-Token':calibrationToken},
        body:JSON.stringify({confirmed:true,...body})});
      let data=await r.json();if(!r.ok||!data.profile)throw Error(data.error||'无法保存');
      const i=profiles.findIndex(x=>x.profile.id===data.profile.id);
      if(i>=0)profiles[i]=data;else profiles.unshift(data);
      current=data.profile.id;
      message(body.action==='record'?'已保存实测读数。可手动移动到下一个机位。':body.action==='import'?'已导入只读档案。':'已创建本轮。请先确认前向参考位。');
    }catch(e){message(e.message||'未保存');}
    finally{waiting=false;render();refresh()}
  }
  el('profiles').onchange=()=>{current=el('profiles').value;render()};
  el('new').onclick=()=>submit({action:'new',label:el('label').value,firmware:el('firmware').value},'正在创建本轮标定…');
  el('export').onclick=()=>{const row=currentRow();if(!row)return;const u=URL.createObjectURL(new Blob([JSON.stringify(row.profile,null,2)],{type:'application/json'})),a=document.createElement('a');a.href=u;a.download='Pocket360-calibration-'+row.profile.id+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(u),1000)};
  el('import-file').onchange=render;
  el('import').onclick=async()=>{if(waiting)return;try{const f=el('import-file').files[0];if(!f||f.size>65536)throw Error('标定 JSON 文件不可超过64 KiB');await submit({action:'import',profile:JSON.parse(await f.text())},'正在验证档案…')}catch(e){message(e.message)}};
  el('sector').onchange=draw;el('spacing').oninput=draw;
  render();refresh();setInterval(refresh,1800);
})();