const R=Math.PI/180,SAFE=[-45,45,-40,40],clamp=(x,a,b)=>Math.max(a,Math.min(b,x)),v=(y,p)=>{y*=R;p*=R;return[Math.cos(p)*Math.sin(y),Math.sin(p),Math.cos(p)*Math.cos(y)]},dot=(a,b)=>a[0]*b[0]+a[1]*b[1]+a[2]*b[2],basis=(y,p)=>{y*=R;p*=R;return[[Math.cos(y),0,-Math.sin(y)],[-Math.sin(p)*Math.sin(y),Math.cos(p),-Math.sin(p)*Math.cos(y)],v(y/R,p/R)]};
function inBounds(y,p,b){return y>=b[0]-1e-8&&y<=b[1]+1e-8&&p>=b[2]-1e-8&&p<=b[3]+1e-8;}
function freeRoute(p){
 const a=p.bounds;
 const xs=i=>p.cols===1?a[0]:a[0]+(a[1]-a[0])*i/(p.cols-1);
 const ys=i=>p.rows===1?a[2]:a[2]+(a[3]-a[2])*i/(p.rows-1);
 return Array.from({length:p.rows},(_,r)=>Array.from({length:p.cols},(_,j)=>({y:xs(r%2?p.cols-1-j:j),p:ys(r)}))).flat();
}
function realFree(p){
 if(!p||!inBounds(p.bounds[0],p.bounds[2],SAFE)||!inBounds(p.bounds[1],p.bounds[3],SAFE)||p.rows>9||p.cols>9||p.rows*p.cols<2||p.rows*p.cols>49)return false;
 const b=p.bounds,dx=(b[1]-b[0])/Math.max(1,p.cols-1),dy=(b[3]-b[2])/Math.max(1,p.rows-1);
 return (p.cols===1?dx===0:dx>=6&&dx<=35)&&(p.rows===1?dy===0:dy>=12&&dy<=25);
}
function uniqRoute(regions){
 const seen=new Set(),out=[];
 for(let region of regions)for(let q of freeRoute(region)){
  // Same rounding rule in Python. Keep distinct motor coordinates even if the
  // look direction repeats across the south pole: their orientation differs.
  const key=Math.floor(q.y*1e6+.5)+':'+Math.floor(q.p*1e6+.5);
  if(!seen.has(key)){seen.add(key);out.push(q);}
 }
 return out;
}
function areaValid(r){
 const b=r.bounds;
 if(r.rows===1&&r.cols===1)return inBounds(b[0],b[2],SAFE)&&b[0]===b[1]&&b[2]===b[3];
 return realFree(r);
}
function frustumPlanes(q,model){
 const [right,up,forward]=basis(q.y,q.p),planes=[];
 for(const [axis,fov] of [[right,model.hf],[up,model.vf]]){
  const t=Math.tan(fov*R/2),n=Math.hypot(1,t);
  for(const sign of [-1,1])planes.push(forward.map((x,i)=>(t*x+sign*axis[i])/n));
 }
 return planes;
}
function makeGraph(points,m){
 const graph=points.map(()=>[]);
 for(let i=0;i<points.length;i++)for(let j=0;j<i;j++){
  const a=points[i],b=points[j],overlap=Math.max(0,1-Math.abs(a.y-b.y)/m.hf)*Math.max(0,1-Math.abs(a.p-b.p)/m.vf);
  if(overlap+1e-9>=m.overlap/100){graph[i].push(j);graph[j].push(i);}
 }
 return graph;
}
function reachable(graph,start,allowed){
 const seen=new Set([start]),q=[start];for(let i=0;i<q.length;i++)for(let j of graph[q[i]])if(allowed[j]&&!seen.has(j)){seen.add(j);q.push(j)}return seen;
}
function graphParts(graph,allowed){
 let count=0;const visited=new Set();for(let i=0;i<graph.length;i++)if(allowed[i]&&!visited.has(i)){count++;for(let j of reachable(graph,i,allowed))visited.add(j)}return count;
}
function optimizeRegions(regions,points,model,enabled=true){
 const n=points.length,all=points.map((_,i)=>i),active=points.map(()=>true);
 if(!n)return {keep:all,parts:0,limited:false};
 // Do not silently trim large planning-only routes; skip the optimization
 // if its exact proof budget would make the interface unresponsive.
 if(n>225)return {keep:all,parts:null,limited:enabled};
 const graph=makeGraph(points,model),parts=graphParts(graph,active);
 if(!enabled||regions.length<2||n<=2)return {keep:all,parts,limited:false};
 // Preserve the complete estimated original photo-footprint union too,
 // not just the interior raw selection rectangles. This keeps the original
 // expected panorama extent and prevents over-aggressive edge-frame removal.
 const proofRegions=[...regions,{bounds:[-180,180,-90,90]}];
 const cellCount=proofRegions.reduce((sum,r)=>sum+Math.max(1,Math.ceil((r.bounds[1]-r.bounds[0])/3))*Math.max(1,Math.ceil((r.bounds[3]-r.bounds[2])/3)),0);
 if(cellCount>24000||cellCount*n>3200000)return {keep:all,parts,limited:true};
 const frames=points.map(q=>frustumPlanes(q,model)),touches=points.map(()=>[]),covers=[];
 for(const r of proofRegions){
  const [yl,yh,tl,th]=r.bounds,nx=Math.max(1,Math.ceil((yh-yl)/3)),ny=Math.max(1,Math.ceil((th-tl)/3)),dx=(yh-yl)/nx,dy=(th-tl)/ny,radius=(dx+dy)*R/2;
  for(let j=0;j<ny;j++)for(let i=0;i<nx;i++){
   const d=v(yl+(i+.5)*dx,tl+(j+.5)*dy),k=covers.length;let full=0;
   for(let f=0;f<n;f++){
    const z=frames[f];let s=Math.min(dot(z[0],d),dot(z[1],d),dot(z[2],d),dot(z[3],d));
    if(s>=-radius-2e-7){const inside=s>=radius+2e-7;touches[f].push([k,inside]);if(inside)full++;}
   }
   covers.push(full);
  }
 }
 // Every selected raw rectangle must retain a center. Do not keep only a
 // photo whose footprint happens to pass over an entirely unshot region.
 const memberships=points.map(q=>regions.map((r,i)=>inBounds(q.y,q.p,r.bounds)?i:-1).filter(i=>i>=0)),
       regionCounts=regions.map((_,i)=>memberships.filter(m=>m.includes(i)).length);
 let remain=n;
 const order=all.slice().sort((a,b)=>touches[a].length-touches[b].length||b-a);
 let changed=true;
 while(changed&&remain>2){changed=false;
  for(const idx of order){
   if(!active[idx]||remain<=2||memberships[idx].some(r=>regionCounts[r]<=1))continue;
   if(touches[idx].some(([k,full])=>covers[k]-(full?1:0)<1))continue;
   const neighbors=graph[idx].filter(j=>active[j]);if(!neighbors.length)continue;
   active[idx]=false;
   const linked=reachable(graph,neighbors[0],active);
   if(neighbors.some(j=>!linked.has(j))){active[idx]=true;continue;}
   for(const [k,full] of touches[idx])if(full)covers[k]--;
   for(const r of memberships[idx])regionCounts[r]--;
   remain--;changed=true;
  }
 }
 return {keep:all.filter(i=>active[i]),parts,limited:false};
}
function pointKey(q){return Math.floor(q.y*1e6+.5)+':'+Math.floor(q.p*1e6+.5)}
function pathCost(points){
 return points.reduce((s,q,i)=>s+Math.abs(q.y-(points[i-1]?.y||0))+Math.abs(q.p-(points[i-1]?.p||0)),0)+(points.length?Math.abs(points.at(-1).y)+Math.abs(points.at(-1).p):0);
}
function commonLattice(regions,m,phase){
 const hx=Math.max(6,Math.min(35,m.hf*(1-m.overlap/100))),vy=Math.max(12,Math.min(25,m.vf*(1-m.overlap/100)));
 const ticks=(lo,hi,step,offset)=>{
  const out=[lo,hi];for(let i=Math.ceil((lo-offset)/step);offset+i*step<hi-1e-8;i++){
    const q=offset+i*step;if(q>lo+1e-8)out.push(Math.round(q*1e6)/1e6);
  }return [...new Set(out)].sort((a,b)=>a-b)
 };
 const pitch=new Set();
 for(const r of regions)for(const p of ticks(r.bounds[2],r.bounds[3],vy,phase*vy))pitch.add(p);
 const points=[];
 [...pitch].sort((a,b)=>a-b).forEach((p,row)=>{
  // Merge the horizontal intervals at this actual pitch row. Never fill
  // between disjoint intervals, even if their global bounding box overlaps.
  const ints=regions.filter(r=>p>=r.bounds[2]-1e-8&&p<=r.bounds[3]+1e-8).map(r=>r.bounds.slice(0,2)).sort((a,b)=>a[0]-b[0]),merged=[];
  for(const a of ints){const b=merged.at(-1);if(b&&a[0]<=b[1]+1e-8)b[1]=Math.max(b[1],a[1]);else merged.push(a.slice());}
  const xs=merged.flatMap(a=>ticks(a[0],a[1],hx,phase*hx));if(row%2)xs.reverse();
  for(const y of xs)points.push({y,p});
 });
 const seen=new Set();return points.filter(q=>{const k=pointKey(q);if(seen.has(k))return false;seen.add(k);return true;});
}
function orderedRows(points){
 const rows=new Map();for(const q of points){const id=Math.floor(q.p*1e6+.5);if(!rows.has(id))rows.set(id,[]);rows.get(id).push(q);}
 return [...rows.entries()].sort((a,b)=>a[0]-b[0]).flatMap(([,r],i)=>r.sort((a,b)=>i%2?b.y-a.y:a.y-b.y));
}
function sameOverlap(a,b,m){return Math.max(0,1-Math.abs(a.y-b.y)/m.hf)*Math.max(0,1-Math.abs(a.p-b.p)/m.vf)+1e-9>=m.overlap/100}
function componentLabels(points,m){
 const g=makeGraph(points,m),alive=points.map(()=>true),ids=points.map(()=>-1);let k=0;
 for(let i=0;i<ids.length;i++)if(ids[i]===-1){for(const j of reachable(g,i,alive))ids[j]=k;k++;}
 return {ids,count:k};
}
function coverUnionCandidate(regions,baseline,candidate,model,budget){
 const oldKeys=new Set(candidate.map(pointKey)),missing=baseline.filter(q=>!oldKeys.has(pointKey(q)));
 if(!missing.length)return candidate;
 const old=missing.map(q=>frustumPlanes(q,model)),fresh=candidate.map(q=>frustumPlanes(q,model)),necessary=new Set();
 const proofRegions=[...regions,{bounds:[-180,180,-90,90]}];
 const cells=proofRegions.reduce((sum,r)=>sum+Math.max(1,Math.ceil((r.bounds[1]-r.bounds[0])/3))*Math.max(1,Math.ceil((r.bounds[3]-r.bounds[2])/3)),0);
 if(cells>24000||cells*(old.length+fresh.length)>3200000)return null;
 const signed=(z,d)=>Math.min(dot(z[0],d),dot(z[1],d),dot(z[2],d),dot(z[3],d));
 for(const r of proofRegions){
  const [yl,yh,tl,th]=r.bounds,nx=Math.max(1,Math.ceil((yh-yl)/3)),ny=Math.max(1,Math.ceil((th-tl)/3)),dx=(yh-yl)/nx,dy=(th-tl)/ny,rad=(dx+dy)*R/2;
  for(let j=0;j<ny;j++)for(let i=0;i<nx;i++){
   const d=v(yl+(i+.5)*dx,tl+(j+.5)*dy);
   if(fresh.some(f=>signed(f,d)>=rad+2e-7))continue;
   for(let k=0;k<missing.length;k++)if(!necessary.has(k)&&signed(old[k],d)>=-rad-2e-7)necessary.add(k);
   if(candidate.length+necessary.size>budget)return null;
  }
 }
 // Repair any cell not conservatively covered by a common-lattice photo by
 // retaining the exact old grid frame. Conservative and deterministic.
 return [...candidate,...[...necessary].sort((a,b)=>a-b).map(i=>missing[i])];
}
function verifyUnionShape(regions,baseline,points,m){
 if(points.length<2||regions.some(r=>!points.some(q=>inBounds(q.y,q.p,r.bounds))))return false;
 if(points.some(q=>!regions.some(r=>inBounds(q.y,q.p,r.bounds))))return false;
 const original=componentLabels(baseline,m),live=componentLabels(points,m),assoc=Array.from({length:original.count},()=>new Set());
 for(let i=0;i<baseline.length;i++){
  let found=false;
  for(let j=0;j<points.length;j++)if(sameOverlap(baseline[i],points[j],m)){assoc[original.ids[i]].add(live.ids[j]);found=true;}
  if(!found)return false;
 }
 return assoc.every(x=>x.size===1);
}
function blendCandidate(regions,baseline,aligned,m,budget){
 const seen=new Set(baseline.map(pointKey)),extra=aligned.filter(q=>!seen.has(pointKey(q)));
 if(!extra.length)return null;
 const n0=baseline.length,points=[...baseline,...extra],n=points.length;
 if(n>225||n<3)return null;
 const proofRegions=[...regions,{bounds:[-180,180,-90,90]}],cellCount=proofRegions.reduce((s,r)=>s+Math.max(1,Math.ceil((r.bounds[1]-r.bounds[0])/3))*Math.max(1,Math.ceil((r.bounds[3]-r.bounds[2])/3)),0);
 if(cellCount>24000||cellCount*n>3200000)return null;
 const frames=points.map(q=>frustumPlanes(q,m)),touch=points.map(()=>[]),covers=[],required=[];
 for(const r of proofRegions){
  const [yl,yh,tl,th]=r.bounds,nx=Math.max(1,Math.ceil((yh-yl)/3)),ny=Math.max(1,Math.ceil((th-tl)/3)),dx=(yh-yl)/nx,dy=(th-tl)/ny,rad=(dx+dy)*R/2;
  for(let j=0;j<ny;j++)for(let i=0;i<nx;i++){
   const d=v(yl+(i+.5)*dx,tl+(j+.5)*dy),k=covers.length;let full=0;
   for(let f=0;f<n;f++){const z=frames[f],s=Math.min(dot(z[0],d),dot(z[1],d),dot(z[2],d),dot(z[3],d));if(s>=-rad-2e-7){const yes=s>=rad+2e-7;touch[f].push([k,yes]);if(yes)full++;}}
   covers.push(full);required.push(false);
  }
 }
 const graph=makeGraph(points,m),active=points.map(()=>true),members=points.map(q=>regions.map((r,i)=>inBounds(q.y,q.p,r.bounds)?i:-1).filter(i=>i>=0)),rc=regions.map((_,i)=>members.filter(a=>a.includes(i)).length),neighborCounts=graph.map(g=>g.length);
 let count=n,changed=true;
 // Try preserving common-lattice points while removing redundant old ones;
 // only remove an original footprint if the whole affected cells stay covered.
 const order=points.map((_,i)=>i).sort((a,b)=>Number(a>=n0)-Number(b>=n0)||touch[a].length-touch[b].length||b-a);
 while(changed&&count>2){changed=false;for(const i of order){
  if(!active[i]||count<=2||members[i].some(r=>rc[r]<=1))continue;
  if(touch[i].some(([k,f])=>(i<n0||required[k])&&covers[k]-(f?1:0)<1))continue;
  const live=graph[i].filter(j=>active[j]);
  if(i<n0&&!live.length)continue;
  if(graph[i].some(j=>j<n0&&!active[j]&&neighborCounts[j]<=1))continue;
  active[i]=false;
  if(live.length){const reach=reachable(graph,live[0],active);if(live.some(j=>!reach.has(j))){active[i]=true;continue;}}
  for(const [k,f] of touch[i]){if(f)covers[k]--;if(i<n0)required[k]=true;}
  for(const j of graph[i])neighborCounts[j]--;for(const r of members[i])rc[r]--;count--;changed=true;
 }}
 if(count>budget||active.slice(n0).every(a=>!a))return null;
 return orderedRows(points.filter((_,i)=>active[i]));
}
function multiPlan(regions,model=currentModel(),enabled=optimizationEnabled,notify=()=>{}){
 const baseline=uniqRoute(regions),inputCount=regions.reduce((n,r)=>n+r.rows*r.cols,0);
 notify('检查原始网格与重叠连通');
 const orig=optimizeRegions(regions,baseline,model,enabled);
 let points=orig.keep.map(i=>baseline[i]),keep=orig.keep,method=enabled?'conservative':'legacy',waypoints=null;
 if(enabled&&baseline.length>1&&baseline.length<=225){
   for(const phase of [0,.5]){
    notify('合并完整区域，在公共角度网格上布点');
    const aligned=commonLattice(regions,model,phase);
    // If the aligned grid is worse than the existing certified solution,
    // keep the original conservative solution. Do not claim a new layout.
    if(aligned.length<2||aligned.length+baseline.length>300)continue;
    const repaired=aligned.length<=points.length?coverUnionCandidate(regions,baseline,aligned,model,points.length):null;
    const blend=blendCandidate(regions,baseline,aligned,model,points.length);
    for(const layout of [repaired,blend]){
      if(!layout)continue;
      const candidate=orderedRows(layout);
      if(candidate.length>points.length||candidate.length===points.length&&pathCost(candidate)>=pathCost(points))continue;
      if(!verifyUnionShape(regions,baseline,candidate,model))continue;
      // The independent server checks the same complete-footprint proof again.
      points=candidate;waypoints=points.map(q=>[q.y,q.p]);keep=null;method='unified';
    }
   }
 }
 const count=points.length,parts=points.length<=225?componentLabels(points,model).count:null;
 return {regions,points,count,inputCount,baseline:baseline.length,duplicates:inputCount-baseline.length,saved:inputCount-count,optimized:!waypoints&&count<baseline.length,waypoints,keep,parts,method,limited:orig.limited,model,travel:pathCost(points),planned:true,runnable:regions.length<=49&&count>=2&&count<=49&&regions.every(areaValid)};
}

function mergedIntervals(bounds,p) {
 const seg=bounds.filter(b=>b[2]-1e-8<=p&&p<=b[3]+1e-8).map(b=>[b[0],b[1]]).sort((a,b)=>a[0]-b[0]),out=[];
 for(const [lo,hi] of seg){const prev=out.at(-1);if(prev&&lo<=prev[1]+1e-8)prev[1]=Math.max(prev[1],hi);else out.push([lo,hi]);}return out;
}
function connectedAreas(regions) {
 const b=regions.map(r=>r.bounds),unseen=new Set(b.map((_,i)=>i)),groups=[];
 while(unseen.size){const k=unseen.values().next().value;unseen.delete(k);const q=[k];for(let i=0;i<q.length;i++){const a=b[q[i]];for(const j of [...unseen]){const c=b[j];if(Math.max(a[0],c[0])<=Math.min(a[1],c[1])+1e-8&&Math.max(a[2],c[2])<=Math.min(a[3],c[3])+1e-8){unseen.delete(j);q.push(j);}}}groups.push({strokes:q,bounds:q.map(i=>b[i])});}
 return groups;
}
function selectedCells(groups){
 const cells=[],add=(yl,yh,pl,ph,g)=>{
  const y=(yl+yh)/2,p=(pl+ph)/2,co=pl<=0&&ph>=0?1:Math.max(Math.abs(Math.cos(pl*R)),Math.abs(Math.cos(ph*R))),radius=Math.hypot((yh-yl)*co/2,(ph-pl)/2)*R;
  const d=v(y,p);cells.push({y,p,g,d,lat:Math.asin(Math.max(-1,Math.min(1,d[1])))/R,radius});
 },band=(yl,yh,pl,ph,g)=>{const n=Math.max(1,Math.ceil((yh-yl)/3)),dx=(yh-yl)/n;for(let i=0;i<n;i++)add(yl+i*dx,yl+(i+1)*dx,pl,ph,g);};
 groups.forEach((group,g)=>{
  const b=group.bounds,br=[...new Set(b.flatMap(x=>x.slice(2)))].sort((a,b)=>a-b);
  for(let i=1;i<br.length;i++){const lo=br[i-1],hi=br[i],n=Math.max(1,Math.ceil((hi-lo)/3)),dp=(hi-lo)/n;
   for(let j=0;j<n;j++){const p=lo+j*dp,q=p+dp;for(const [yl,yh] of mergedIntervals(b,(p+q)/2))band(yl,yh,p,q,g);}
  }
  for(const [yl,yh,pl,ph] of b)if(pl===ph)band(yl,yh,pl,ph,g);
 });
 return cells;
}
function areaCandidates(groups,m,dense){
 const sy=Math.max(1,m.hf*(1-m.overlap/100)*(dense?.5:1)),sp=Math.max(1,m.vf*(1-m.overlap/100)*(dense?.5:1)),points=[],seen=new Set();
 const add=(y,p)=>{const q={y,p},k=pointKey(q);if(!seen.has(k)){seen.add(k);points.push(q);}};
 for(const g of groups){
  const b=g.bounds,lo=Math.min(...b.map(x=>x[2])),hi=Math.max(...b.map(x=>x[3])),rows=new Set([lo,hi]);
  for(let k=Math.ceil(lo/sp);k*sp<hi;k++)rows.add(k*sp);
  const br=[...new Set(b.flatMap(x=>x.slice(2)))].sort((a,b)=>a-b);
  // Every narrow protrusion and boundary band gets a candidate row, but
  // overlapping strokes never get independent grids.
  for(let i=1;i<br.length;i++)if(![...rows].some(p=>p>br[i-1]+1e-8&&p<br[i]-1e-8))rows.add((br[i-1]+br[i])/2);
  for(const x of b){rows.add((x[2]+x[3])/2);if(x[2]===x[3])rows.add(x[2]);}
  for(const p of rows)for(const [a,z] of mergedIntervals(b,p)){
    add(a,p);add(z,p);add((a+z)/2,p);
    for(let k=Math.ceil(a/sy);k*sy<z;k++)add(k*sy,p);
  }
 }
 return points;
}
function pop32(x){x=x-((x>>>1)&0x55555555);x=(x&0x33333333)+((x>>>2)&0x33333333);return (((x+(x>>>4))&0x0f0f0f0f)*0x01010101)>>>24}
function forBits(mask,fn){for(let k=0;k<mask.length;k++){let a=mask[k]>>>0;while(a){const bit=31-Math.clz32((a&-a)>>>0);fn(k*32+bit);a=(a&(a-1))>>>0;}}}
function areaMasks(cells,points,m,rescue=true){
 const n=cells.length,words=Math.ceil(n/32),buckets=Array.from({length:37},()=>[]),all=new Uint32Array(words),masks=[],keys=new Set();
 cells.forEach((c,i)=>buckets[Math.max(0,Math.min(36,Math.floor((c.lat+90)/5)))].push(i));
 const diag=Math.atan(Math.hypot(Math.tan(m.hf*R/2),Math.tan(m.vf*R/2))),maxRad=cells.reduce((a,c)=>Math.max(a,c.radius),0);
 function add(q){
  const id=pointKey(q);if(keys.has(id))return;keys.add(id);
  const planes=frustumPlanes(q,m),f=v(q.y,q.p),lat=Math.asin(Math.max(-1,Math.min(1,f[1])))/R,maxLat=(diag+maxRad)/R,cap=Math.cos(diag+maxRad),mask=new Uint32Array(words);
  const lo=Math.max(0,Math.floor((lat-maxLat+90)/5)),hi=Math.min(36,Math.floor((lat+maxLat+90)/5));
  for(let k=lo;k<=hi;k++)for(const i of buckets[k]){
   const c=cells[i],d=c.d;if(dot(d,f)<cap-1e-8)continue;
   if(Math.min(dot(planes[0],d),dot(planes[1],d),dot(planes[2],d),dot(planes[3],d))>=c.radius+3e-7)mask[i>>>5]|=(1<<(i&31));
  }
  masks.push(mask);for(let i=0;i<words;i++)all[i]|=mask[i];
 }
 for(const q of points)add(q);
 // A cell missed by the lattice gets its own valid in-union rescue center.
 // No selected cell is silently discarded.
 for(let i=0;rescue&&i<n;i++)if(!(all[i>>>5]&(1<<(i&31)))&&points.length<5000){const c=cells[i],q={y:c.y,p:c.p};if(!keys.has(pointKey(q))){points.push(q);add(q);}}
 return {masks,words,all};
}
function connectAreaSelection(graph,selected){
 const alive=graph.map(()=>true),visited=new Set();
 for(let root=0;root<graph.length;root++)if(!visited.has(root)){
  const comp=reachable(graph,root,alive);for(const i of comp)visited.add(i);
  const targets=[...comp].filter(i=>selected[i]);if(targets.length<2)continue;
  let linked=reachable(graph,targets[0],selected);
  while(targets.some(i=>!linked.has(i))){
   const queue=[...linked],seen=new Set(queue),parent=new Map();let goal;
   for(let k=0;k<queue.length&&goal===undefined;k++)for(const j of graph[queue[k]])if(!seen.has(j)){
    seen.add(j);parent.set(j,queue[k]);queue.push(j);if(selected[j]&&!linked.has(j)){goal=j;break;}
   }
   if(goal===undefined)break;
   for(let v=goal;!linked.has(v);v=parent.get(v))selected[v]=true;
   linked=reachable(graph,targets[0],selected);
  }
 }
}
function areaRouteOrder(points,m){
 const g=componentLabels(points,m),remaining=new Set(points.map((_,i)=>i)),out=[];let prev={y:0,p:0};
 while(remaining.size){
  let next=-1,cost=Infinity;for(const i of remaining){const q=points[i],d=Math.abs(q.y-prev.y)+Math.abs(q.p-prev.p);if(d<cost){next=i;cost=d;}}
  const part=g.ids[next];
  while([...remaining].some(i=>g.ids[i]===part)){
   next=-1;cost=Infinity;for(const i of remaining)if(g.ids[i]===part){const q=points[i],d=Math.abs(q.y-prev.y)+Math.abs(q.p-prev.p);if(d<cost){next=i;cost=d;}}
   prev=points[next];out.push(prev);remaining.delete(next);
  }
 }
 return out;
}
function directAreaPlan(regions,m,target=0,notify=()=>{}){
 notify('合并接壤与重叠笔画，构建真实扫描区间');
 const groups=connectedAreas(regions),cells=selectedCells(groups);
 const baseline=uniqRoute(regions),inputCount=regions.reduce((n,r)=>n+r.rows*r.cols,0);
 if(!cells.length)return {regions,points:[],count:0,inputCount,baseline:baseline.length,groups:groups.length,planned:true,runnable:false,areaCoverage:0,uncovered:0,stitchConnected:false,target,mode:'area',model:m,reason:'没有有效选中面积'};
 let pool=areaCandidates(groups,m,true);if(pool.length>2500)pool=areaCandidates(groups,m,false);
 // The nominal DJI range is bounded, but very dense custom lens settings
 // may make a candidate set too large. Keep all requested geometry and
 // explicitly report a preview frontier rather than pretending coverage.
 if(pool.length>5000)return {regions,points:[],count:0,inputCount,baseline:baseline.length,groups:groups.length,planned:true,runnable:false,areaCoverage:0,uncovered:cells.length,stitchConnected:false,target,mode:'area',model:m,limited:true,reason:'当前镜头/重叠组合需要过多候选，请调整密度后计算；选中范围未变'};
 notify('球面索引与位图计算全部所选面积的镜头覆盖');
 const {masks,words}=areaMasks(cells,pool,m),left=new Uint32Array(words);
 for(let i=0;i<cells.length;i++)left[i>>>5]|=(1<<(i&31));
 const chosen=pool.map(()=>false);let missing=cells.length,prev={y:0,p:0};
 while(missing>0){
  let best=-1,gain=0,travel=Infinity;
  for(let i=0;i<pool.length;i++)if(!chosen[i]){
   let n=0;const z=masks[i];for(let k=0;k<words;k++)n+=pop32(z[k]&left[k]);
   const d=Math.abs(pool[i].y-prev.y)+Math.abs(pool[i].p-prev.p);
   if(n>gain||n===gain&&n>0&&d<travel){best=i;gain=n;travel=d;}
  }
  if(best<0||gain===0)break;
  chosen[best]=true;prev=pool[best];for(let k=0;k<words;k++)left[k]&=~masks[best][k];missing-=gain;
 }
 notify('在已选区域内部补足指定重叠的连通路径');
 const graph=makeGraph(pool,m);connectAreaSelection(graph,chosen);
 const counts=new Uint16Array(cells.length);let n=0;
 for(let i=0;i<pool.length;i++)if(chosen[i]){n++;forBits(masks[i],k=>counts[k]++);}
 // Remove complete footprint redundancy from the connected cover.
 const order=pool.map((_,i)=>i).filter(i=>chosen[i]).sort((a,b)=>{let x=0,y=0;for(const w of masks[a])x+=pop32(w);for(const w of masks[b])y+=pop32(w);return x-y||b-a});
 for(const i of order){
  if(n<=1||!chosen[i])continue;
  let valid=true;forBits(masks[i],k=>{if(counts[k]<2)valid=false;});if(!valid)continue;
  const live=graph[i].filter(j=>chosen[j]);chosen[i]=false;
  if(live.length&&live.some(j=>!reachable(graph,live[0],chosen).has(j))){chosen[i]=true;continue;}
  forBits(masks[i],k=>counts[k]--);n--;
 }
 const indexes=pool.map((_,i)=>i).filter(i=>chosen[i]),points=areaRouteOrder(indexes.map(i=>pool[i]),m),parts=componentLabels(points,m);
 const chosenParts=componentLabels(indexes.map(i=>pool[i]),m),partMasks=Array.from({length:chosenParts.count},()=>new Uint32Array(words));
 indexes.forEach((i,j)=>{const a=partMasks[chosenParts.ids[j]];for(let k=0;k<words;k++)a[k]|=masks[i][k];});
 const groupMasks=groups.map(()=>new Uint32Array(words));cells.forEach((c,i)=>groupMasks[c.g][i>>>5]|=(1<<(i&31)));
 const stitchConnected=groupMasks.every(g=>partMasks.some(a=>g.every((w,k)=>((w&~a[k])>>>0)===0)));
 const count=points.length,uncovered=counts.reduce((s,v)=>s+Number(v===0),0),areaCoverage=(cells.length-uncovered)/cells.length,inside=regions.every(r=>inBounds(r.bounds[0],r.bounds[2],SAFE)&&inBounds(r.bounds[1],r.bounds[3],SAFE)),targetMiss=target>0&&count>target;
 return {regions,points,waypoints:points.map(q=>[q.y,q.p]),count,inputCount,baseline:baseline.length,duplicates:inputCount-baseline.length,saved:inputCount-count,groups:groups.length,parts:parts.count,pool:pool.length,mode:'area',method:'area',coverage:'area',model:m,travel:pathCost(points),planned:true,areaCoverage,uncovered,cellCount:cells.length,stitchConnected,target,targetMiss,runnable:inside&&regions.length<=64&&count>=2&&count<=49&&!uncovered&&stitchConnected&&!targetMiss};
}


// Two-sector world-space planning. This is an optical model ONLY, not a motor route.
const SECTOR_AXES={front_reported_yaw_endpoints:[-48.1,162.5],front_upper_162_5_not_hard_limit:true,rear_reference_reported:179.9,rear_reported_right_software_stuck:168.7,rear_reported_left:-134.9,rear_left_candidate_unwrapped_world_yaw:225.1,upper_reported_tilt:104,lower_reported_tilt:-55.2,all_combinations_verified:false};
const SECTOR_PROFILE="b182c4e9b54053b6db498eb1eadb1dd14d236f5c8d439ce55f837ce3379ab8dc";
const WORLD=[-180,180,-90,90],SECTOR_STAGES=['front','rear','bridge','cap'];
const sectorWrap=y=>((y+180)%360+360)%360-180;
const sectorWorld=y=>((y+48.1)%360+360)%360-48.1;
function sectorClass(y){y=sectorWorld(y);return y<=162.5+1e-7?'front':y>=168.7-1e-7&&y<=225.1+1e-7?'rear':y>=225.1-1e-7?'bridge':'seam';}
function sectorSplit(b){
 let [a,z,l,h]=b,w=z-a;if(w>=360-1e-8)return [[-180,180,l,h]];
 if(w<0||l>h)return [];
 a=sectorWrap(a);z=a+w;
 if(z<=180+1e-8)return [[a,Math.min(180,z),l,h]];
 return [[a,180,l,h],[-180,z-360,l,h]];
}
function sectorConvert(bounds){
 return bounds.flatMap(([a,z,l,h])=>{
  const out=[];
  if(h>=-90)out.push(...sectorSplit([a,z,Math.max(-90,l),h]));
  if(l<-90)out.push(...sectorSplit([a+180,z+180,-180-Math.min(-90,h),-180-l]));
  return out;
 });
}
function sectorGroups(regions){
 let groups=connectedAreas(regions);
 // World directions that touch across the map seam or at a physical pole are adjacent.
 const adjacent=(a,b)=>Math.max(a[2],b[2])<=Math.min(a[3],b[3])+1e-8&&
 (Math.max(a[0],b[0]-360)<=Math.min(a[1],b[1]-360)+1e-8||
  Math.max(a[0],b[0]+360)<=Math.min(a[1],b[1]+360)+1e-8||
  a[2]<=-90&&b[2]<=-90||a[3]>=90&&b[3]>=90);
 for(let i=0;i<groups.length;i++)for(let j=i+1;j<groups.length;){
  if(groups[i].bounds.some(a=>groups[j].bounds.some(b=>adjacent(a,b)))){groups[i].strokes.push(...groups[j].strokes);groups[i].bounds.push(...groups[j].bounds);groups.splice(j,1);j=i+1;}
  else j++;
 }return groups;
}
function sectorGraph(pool,m){
 const graph=pool.map(()=>[]),tx=Math.tan(m.hf*R/2),ty=Math.tan(m.vf*R/2),diag=Math.atan(Math.hypot(tx,ty)),limit=Math.cos(Math.min(Math.PI,diag*2));
 const frames=pool.map(q=>{const [right,up,forward]=basis(q.y,q.p),samples=[];
 for(let j=0;j<9;j++)for(let i=0;i<9;i++){const x=tx*((i+.5)/4.5-1),z=ty*((j+.5)/4.5-1),n=Math.hypot(1,x,z);
  samples.push({d:forward.map((f,k)=>(f+right[k]*x+up[k]*z)/n),w:1/(n*n*n)});
 }return {forward,planes:frustumPlanes(q,m),samples,total:samples.reduce((a,b)=>a+b.w,0)};});
 const portion=(a,b)=>a.samples.reduce((sum,c)=>sum+(b.planes.every(p=>dot(p,c.d)>=-1e-9)?c.w:0),0)/a.total;
 for(let i=0;i<pool.length;i++)for(let j=0;j<i;j++){
  if(dot(frames[i].forward,frames[j].forward)<limit)continue;
  if(portion(frames[i],frames[j])+1e-8>=m.overlap/100&&portion(frames[j],frames[i])+1e-8>=m.overlap/100){graph[i].push(j);graph[j].push(i);}
 }return graph;
}
function sectorPlan(regions,m,target=0,options={},notify=()=>{}){
 const baseline=uniqRoute(regions),inputCount=regions.reduce((n,r)=>n+r.rows*r.cols,0);
 const groups=sectorGroups(regions),cells=selectedCells(groups),stageCounts={front:0,rear:0,bridge:0,cap:0};
 const base={regions,points:[],count:0,inputCount,baseline:baseline.length,groups:groups.length,parts:null,planned:true,runnable:false,mode:'sector',method:'sector',model:m,target,stageCounts,areaCoverage:0,uncovered:cells.length,cellCount:cells.length,stitchConnected:false,sectorOptions:{bridge:!!options.bridge,top:options.top!==false},coverage:'sector-preview',travel:0};
 if(!cells.length)return {...base,reason:'没有有效选中面积'};
 notify('将笔画转换为单一世界球面并集');
 const pitchBounds=regions.map(r=>r.bounds.slice(2)),lo=Math.min(...pitchBounds.map(b=>b[0])),hi=Math.max(...pitchBounds.map(b=>b[1]));
 const pmin=-47,pmax=68; // candidate centers inset from observed axis endpoints, selection is retained
 const sy=Math.max(3,m.hf*(1-m.overlap/100)*.7),sp=Math.max(3,m.vf*(1-m.overlap/100)*.7);
 function ticks(a,b,d){const n=Math.max(1,Math.ceil((b-a)/d));return Array.from({length:n+1},(_,i)=>Math.round((a+(b-a)*i/n)*1000)/1000);}
 // The scan-line grid is independent of individual strokes. Nearby edge/interior
 // candidates support tiny selections without imposing a shot per brush mark.
 const pool=[],seen=new Set(),add=(stage,y,p)=>{
  y=Math.round(y*1000)/1000;p=Math.round(p*1000)/1000;
  const key=pointKey({y:sectorWrap(y),p});if(seen.has(key))return;seen.add(key);pool.push({y,p,stage});
 };
 const caps=options.top!==false&&hi>=82;
 if(caps)add('cap',0,90);
 const stages=[['front',-40,155],['rear',177,217],...(options.bridge?[['bridge',227,311.9]]:[])];
 const loP=clamp(lo,pmin,pmax),hiP=clamp(hi,pmin,pmax);
 // Candidate pitch strips are generated only for pitches near the request.
 const pitchSet=new Set([loP,hiP,clamp((lo+hi)/2,pmin,pmax)]);
 for(const p of ticks(loP,hiP,sp))pitchSet.add(p);
 // Add a standard nearby ring if a selected zenith needs stitching neighbours.
 if(caps&&hiP>=pmax&&lo<82)pitchSet.add(68);
 for(const [stage,a,z] of stages){
  const ys=new Set(ticks(a,z,sy));
  for(const r of regions){const [l,h]=r.bounds;for(const k of [-360,0,360]){
   const x=Math.max(a,l+k),q=Math.min(z,h+k);if(x<=q){ys.add(x);ys.add(q);ys.add((x+q)/2);}
  }}
  for(const p of pitchSet)for(const y of ys)add(stage,y,p);
 }
 if(pool.length>5000)return {...base,limited:true,reason:'此密度产生过多候选，请降低重叠或缩小选区；选区未删减'};
 notify('估计镜头覆盖，对前/后/补区候选统一去重');
 const {masks:fullMasks,words}=areaMasks(cells,pool,m,false);
 const keepers=pool.map((_,i)=>i).filter(i=>fullMasks[i].some(x=>x!==0));
 const candidates=keepers.map(i=>pool[i]),masks=keepers.map(i=>fullMasks[i]);
 if(candidates.length>1600)return {...base,limited:true,reason:'候选重叠图超过交互预算，请减小选区或密度；选区未删减'};
 const left=new Uint32Array(words);for(let i=0;i<cells.length;i++)left[i>>>5]|=(1<<(i&31));
 const chosen=candidates.map(()=>false);let missing=cells.length;
 const take=i=>{if(chosen[i])return;chosen[i]=true;for(let k=0;k<words;k++){missing-=pop32(masks[i][k]&left[k]);left[k]&=~masks[i][k];}};
 if(caps){const cap=candidates.findIndex(q=>q.stage==='cap');if(cap>=0)take(cap);}
 while(missing>0){
  let best=-1,gain=0,penalty=Infinity;
  for(let i=0;i<candidates.length;i++)if(!chosen[i]){
   let n=0;for(let k=0;k<words;k++)n+=pop32(masks[i][k]&left[k]);
   const q=candidates[i],inside=regions.some(r=>inBounds(sectorWrap(q.y),q.p,r.bounds));
   const cost=(q.stage==='bridge'?3:0)+(inside?0:1)+Math.abs(q.p)*.001;
   if(n>gain||n===gain&&n>0&&cost<penalty){gain=n;best=i;penalty=cost;}
  }
  if(best<0||gain===0)break;take(best);
 }
 notify('检查球面重叠与拼接连通性（不生成运动指令）');
 const graph=sectorGraph(candidates,m);
 connectAreaSelection(graph,chosen);
 const counts=new Uint16Array(cells.length);let count=0;
 for(let i=0;i<candidates.length;i++)if(chosen[i]){count++;forBits(masks[i],k=>counts[k]++);}
 const order=candidates.map((_,i)=>i).filter(i=>chosen[i]).sort((a,b)=>masks[a].reduce((s,w)=>s+pop32(w),0)-masks[b].reduce((s,w)=>s+pop32(w),0)||b-a);
 for(const i of order){
  if(count<=1||!chosen[i]||candidates[i].stage==='cap'&&caps)continue;
  let valid=true;forBits(masks[i],k=>{if(counts[k]<2)valid=false;});if(!valid)continue;
  const neighbors=graph[i].filter(j=>chosen[j]);chosen[i]=false;
  if(neighbors.length&&neighbors.some(j=>!reachable(graph,neighbors[0],chosen).has(j))){chosen[i]=true;continue;}
  forBits(masks[i],k=>counts[k]--);count--;
 }
 const indexes=candidates.map((_,i)=>i).filter(i=>chosen[i]),points=(options.bridge?['front','rear','cap','bridge']:SECTOR_STAGES).flatMap(stage=>orderedRows(indexes.map(i=>candidates[i]).filter(q=>q.stage===stage)));
 for(const q of points)stageCounts[q.stage]++;
 let parts=0;const components=[],visited=new Set();for(const i of indexes)if(!visited.has(i)){const comp=reachable(graph,i,chosen);parts++;const z=new Uint32Array(words);for(const j of comp){visited.add(j);for(let k=0;k<words;k++)z[k]|=masks[j][k];}components.push(z);}
 const groupMasks=groups.map(()=>new Uint32Array(words));cells.forEach((c,i)=>groupMasks[c.g][i>>>5]|=(1<<(i&31)));
 const stitchConnected=groupMasks.every(g=>components.some(c=>g.every((w,k)=>((w&~c[k])>>>0)===0)));
 const uncovered=counts.reduce((s,x)=>s+Number(!x),0);
 return {...base,points,count:points.length,stageCounts,parts,pool:candidates.length,areaCoverage:(cells.length-uncovered)/cells.length,uncovered,stitchConnected,targetMiss:target>0&&points.length>target,uncoveredExamples:cells.filter((_,i)=>!counts[i]).slice(0,12).map(c=>[c.y,c.p]),travel:0};
}
function sectorExport(result){
 const shots=result.points.map(q=>({id:q.stage+':'+q.y+':'+q.p,stage:q.stage,world_yaw:q.y,optical_pitch:q.p,evidence:q.stage==='cap'?'optical zenith target, not a raw joint command':'nominal optical candidate; combined pose not verified',combined_pose_verified:false,live_enabled:false}));
 return {schema:'pocket360.two-sector.plan.v1',mode:'dry-run',profile_sha256:SECTOR_PROFILE,measured_axes:SECTOR_AXES,frame:'nominal optical world yaw relative to front native recenter, not raw telemetry',shots,count:shots.length,per_stage:result.stageCounts,exposure_plan:{iso:200,shutter_s:'1/160',wb_k:5000,example_only:true},covered_sample_points:result.cellCount-result.uncovered,requested_sample_points:result.cellCount,uncovered_sample_examples:result.uncoveredExamples||[],coverage_claim:'Conservative nominal pinhole coverage of selected world-sphere cells; sampled spherical overlap, NOT test results, surface-area percentage or proof of actual camera coverage',horizontal_seams:{edges_deg:[6.2,86.8],nominal_equator_gap_deg:4.8,overlap_goal:result.model.overlap/100,notes:'Nominal 82 degree estimate; rear 168.7 is a software stall, not a mechanical end. No raw-axis route.'},conditions:{front:'native recenter; separately validate reference and feedback',rear:'native 180; independently verify rear position and world mapping, no blind threshold crossing',bridge:'operator base reorientation and new measured heading required',cap:'independent optical zenith confirmation, no command of +104',live_enabled:false},selected_world_regions:result.regions.map(r=>r.bounds),planner_model:result.model,planner_options:{...result.sectorOptions,bridge_enabled:result.sectorOptions.bridge,...(result.sectorOptions.bridge?{bridge_left_90:true}:{})},target_count:result.target,estimated_overlap_groups:result.parts,estimated_coverage:result.areaCoverage};
}

self.onmessage=e=>{
 try {
  const d=e.data,notify=label=>self.postMessage({progress:label});
  let plan;
  if(d.mode==="sector")plan=sectorPlan(d.regions,d.model,d.target,d.options,notify);
  else if(d.mode==="area")plan=directAreaPlan(d.regions,d.model,d.target,notify);
  else {plan=multiPlan(d.regions,d.model,true,notify);plan.mode="compat";plan.groups=connectedAreas(d.regions).length;plan.target=d.target;plan.targetMiss=d.target>0&&plan.count>d.target;if(plan.targetMiss)plan.runnable=false;}
  self.postMessage({plan});
 }catch(error){self.postMessage({error:String(error.message)});}
};