#!/usr/bin/env python3
"""Pocket360 local panorama stitching. No camera/network access."""
from pathlib import Path
import argparse, datetime, json, math, os, re, secrets, shutil, subprocess, sys, statistics
from collections import defaultdict, Counter, deque
from PIL import Image, ImageDraw

ROOT=Path(__file__).resolve().parent.parent
BASE=Path(__file__).resolve().parent
HUGIN=Path(os.environ.get('POCKET360_HUGIN_BIN',str(ROOT/'Hugin'/'bin'))).resolve()
PHOTOS=ROOT/'Photos'
RESULTS=BASE/'Results'
PHOTO_SUFFIXES={'.jpg','.jpeg'}
MAX_SHOTS=49
FOV_DEFAULT=80.183
class WorkflowError(RuntimeError): pass
def require(ok,msg):
    if not ok: raise WorkflowError(msg)
def dump(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
def read_manifest(path):
    data=path.read_bytes()
    text=data.decode('utf-16') if data.startswith((b'\xff\xfe',b'\xfe\xff')) else data.decode('utf-8-sig')
    require(len(text)<25_000_000,'日志太大，请导出最终 JSON。')
    dec=json.JSONDecoder()
    try: obj=json.loads(text)
    except ValueError:
        # V8 prints many JSON trace lines, then a final pretty-printed manifest.
        obj=None
        for match in reversed(list(re.finditer(r'\{\s*"folder"\s*:',text))):
            try:
                candidate,end=dec.raw_decode(text[match.start():])
                if isinstance(candidate,dict) and 'photos' in candidate:
                    obj=candidate;break
            except ValueError: pass
    require(isinstance(obj,dict) and isinstance(obj.get('folder'),str) and isinstance(obj.get('photos'),list),'未找到 V8 最终相片 manifest（folder/photos）。')
    return obj
def validate(obj, test=False):
    folder=Path(obj['folder']).resolve(strict=True)
    allowed=(BASE/'Synthetic').resolve() if test else PHOTOS.resolve()
    require(folder.is_dir() and folder.is_relative_to(allowed),'只允许明确的 Pocket360 Photos 下载目录。')
    photos=obj['photos']
    require(2<=len(photos)<=MAX_SHOTS,'需 2–49 张 JPEG。')
    seen=set(); out=[]; dim=None
    for item in photos:
        require(isinstance(item,dict),'相片记录无效')
        n=item.get('name','')
        require(isinstance(n,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.(?:JPG|JPEG|jpg|jpeg)',n) is not None and Path(n).suffix.lower() in PHOTO_SUFFIXES,'相片文件名无效')
        p=(folder/n).resolve(strict=True)
        require(p.parent==folder and p.is_file() and p not in seen,'文件越界、重复或不存在')
        seen.add(p)
        size=item.get('size')
        require(type(size) is int and 0<size<=100_000_000 and p.stat().st_size==size,f'相片长度不符：{n}')
        pan=item.get('pan'); tilt=item.get('tilt')
        require(type(pan) in (int,float) and type(tilt) in (int,float) and math.isfinite(pan) and math.isfinite(tilt) and -180<=pan<=180 and -89<=tilt<=89,'姿态记录无效')
        with Image.open(p) as im:
            require(im.format=='JPEG' and max(im.size)<=16384,'不是有效 JPEG 或尺寸过大')
            require(dim is None or dim==im.size,'所有照片必须相同分辨率/镜头模式')
            dim=im.size
            im.verify()
        out.append({'name':n,'path':str(p),'pan':float(pan),'tilt':float(tilt),'size':size})
    require(len({(q['pan'],q['tilt']) for q in out})==len(out),'存在重复姿态记录')
    return out,dim
def rows_and_edges(photos):
    # Capture snake sequence may reverse per row; cluster measured pitch, not file labels.
    rows=[]
    for idx in sorted(range(len(photos)),key=lambda i:photos[i]['tilt']):
        if not rows or abs(photos[idx]['tilt']-statistics.median(photos[i]['tilt'] for i in rows[-1]))>6:
            rows.append([idx])
        else: rows[-1].append(idx)
    rows=[sorted(row,key=lambda i:photos[i]['pan']) for row in rows]
    horiz=set();vert=set();extra=set()
    def edge(a,b): return tuple(sorted([a,b]))
    for row in rows:
        horiz.update(edge(a,b) for a,b in zip(row,row[1:]))
    for lower,upper in zip(rows,rows[1:]):
        for a in lower:
            b=min(upper,key=lambda j:abs(photos[j]['pan']-photos[a]['pan']))
            vert.add(edge(a,b))
        for b in upper:
            a=min(lower,key=lambda i:abs(photos[i]['pan']-photos[b]['pan']))
            vert.add(edge(a,b))
        # Secondary diagonal edges can rescue missing direct matches when genuine matches exist.
        for a in lower:
            for b in upper:
                if abs(photos[a]['pan']-photos[b]['pan'])<=35:
                    extra.add(edge(a,b))
    return rows,horiz,vert,extra
CP_RE=re.compile(r'^c\s+n(\d+)\s+N(\d+)\s+')
def cp_data(path):
    lines=path.read_text(encoding='utf-8-sig').splitlines()
    cp=[]
    for line in lines:
        m=CP_RE.match(line)
        if m and re.search(r'\bt0(?:\s|$)',line):
            cp.append((tuple(sorted((int(m[1]),int(m[2])))),line))
    return lines,cp
def connected(n,edges):
    adj=defaultdict(set)
    for a,b in edges:
        adj[a].add(b);adj[b].add(a)
    seen={0}; queue=[0]
    for a in queue:
        for b in adj[a]-seen: seen.add(b);queue.append(b)
    return len(seen)==n
def cp_counts(path):
    return Counter(e for e,_ in cp_data(path)[1])
def select_edges(path,output,photos,rows,horiz,vert,extra,min_pair=6):
    lines,cp=cp_data(path);counts=Counter(e for e,_ in cp)
    eligible={e for e,v in counts.items() if v>=min_pair}
    direct=(horiz|vert)&eligible
    selected=set(direct)
    if not connected(len(photos),selected):
        selected|=extra&eligible
    if not connected(len(photos),selected):
        # Wider matches only if rough poses plausibly overlap; don't fabricate connectivity.
        selected|={e for e in eligible if abs(photos[e[0]]['pan']-photos[e[1]]['pan'])<65 and abs(photos[e[0]]['tilt']-photos[e[1]]['tilt'])<45}
    require(connected(len(photos),selected),'有效控制点无法连接全部照片；停止，保留匹配工程，不生成伪全景。')
    require(not horiz or bool(selected&horiz),'未取得水平相邻图像真实匹配。')
    require(not vert or bool(selected&vert),'未取得垂直相邻图像真实匹配。')
    # Require real inter-row edges at each boundary, not merely any vertical pair.
    for a,b in zip(rows,rows[1:]):
        require(any((e[0] in a and e[1] in b) or (e[1] in a and e[0] in b) for e in selected),'有相邻行缺少真实垂直连接。')
    selected_lines={line for e,line in cp if e in selected}
    output.write_text('\n'.join(line for line in lines if not line.startswith('c ') or line in selected_lines)+'\n',encoding='utf-8')
    return {'horizontal_pairs_expected':len(horiz),'horizontal_pairs_matched':len(selected&horiz),'vertical_pairs_expected':len(vert),'vertical_pairs_matched':len(selected&vert),'extra_pairs':len(selected-(horiz|vert)),'pairs':len(selected),'points':sum(counts[e] for e in selected)}
class Job:
    def __init__(self,out,threads):
        self.out=out; self.threads=threads;self.report={}
    def run(self,name,args,label,timeout=1200):
        exe=HUGIN/(name+'.exe'); require(exe.is_file(),f'缺少 Hugin {name}')
        log=self.out/(label+'.log')
        command=[str(exe),*map(str,args)]
        print(f'[{label}] {name}',flush=True)
        env=os.environ.copy()
        env['PATH']=str(HUGIN)+os.pathsep+env.get('PATH','')
        with log.open('wb') as f:
            f.write((subprocess.list2cmdline(command)+'\n').encode('utf-8'))
            f.flush()
            p=subprocess.run(command,cwd=self.out,stdout=f,stderr=subprocess.STDOUT,env=env,timeout=timeout,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        require(p.returncode==0,f'{name} 返回 {p.returncode}，见 {log.name}')
        return log.read_text(encoding='utf-8',errors='replace')
def pto_geom(path,image=None):
    line=next((l for l in path.read_text(encoding='utf-8-sig').splitlines() if l.startswith('p ')),None)
    require(line is not None,'PTO 缺少输出信息')
    nums=lambda field:re.search(r'(?:^|\s)'+field+r'([\d.]+)',line)
    require(all(nums(x) for x in ('f','w','h','v')),'PTO 缺少几何参数')
    proj=int(nums('f')[1]);w=int(nums('w')[1]);h=int(nums('h')[1]);hfov=float(nums('v')[1])
    require(proj==2 and 0<hfov<=360,'必须输出实际等距柱状投影')
    crop=re.search(r'\bS(\d+),(\d+),(\d+),(\d+)',line)
    l,r,t,b=map(int,crop.groups()) if crop else (0,w,0,h)
    require(0<=l<r<=w and 0<=t<b<=h,'输出裁剪范围无效')
    scale=hfov/w
    xmin,xmax=(l-w/2)*scale,(r-w/2)*scale
    ymin,ymax=(h/2-b)*scale,(h/2-t)*scale
    require(xmin>=-180.1 and xmax<=180.1 and ymin>=-90.1 and ymax<=90.1,'图像角度超出球面')
    if image:
        with Image.open(image) as im:
            require(im.size==(r-l,b-t),f'输出图与 PTO 裁剪尺寸不同：{im.size}')
            require(im.format=='JPEG','输出不是 JPEG')
            im.verify()
    return {'haov':xmax-xmin,'vaov':ymax-ymin,'vOffset':(ymax+ymin)/2,'yawCenter':(xmin+xmax)/2,'yawBounds':[xmin,xmax],'pitchBounds':[ymin,ymax],'width':r-l,'height':b-t,'sourceProjection':'equirectangular','sourceCrop':[l,r,t,b],'canvas':[w,h],'canvasHFOV':hfov}
def gpano(geo):
    w,h=geo['canvas']; l,r,t,b=geo['sourceCrop']
    full_w=2*round(w*180/geo['canvasHFOV']);full_h=full_w//2
    c_l=round((full_w-w)/2+l); c_t=round((full_h-h)/2+t)
    require(0<=c_l<=full_w-geo['width'] and 0<=c_t<=full_h-geo['height'],'完整球面坐标无法容纳实际裁剪范围')
    return {'ProjectionType':'equirectangular','UsePanoramaViewer':'True','FullPanoWidthPixels':full_w,'FullPanoHeightPixels':full_h,'CroppedAreaImageWidthPixels':geo['width'],'CroppedAreaImageHeightPixels':geo['height'],'CroppedAreaLeftPixels':c_l,'CroppedAreaTopPixels':c_t}
def validate_final(job,pto,photos,rows,horiz,vert,extra):
    counts=cp_counts(pto); edges={e for e,n in counts.items() if n>=4}
    require(connected(len(photos),edges),'优化后控制点网络断开')
    require(not horiz or bool(edges&horiz),'优化后无水平直接连接')
    require(not vert or bool(edges&vert),'优化后无垂直直接连接')
    for a,b in zip(rows,rows[1:]):
        require(any((e[0] in a and e[1] in b) or (e[1] in a and e[0] in b) for e in edges),'优化后相邻行断开')
    report=job.run('checkpto',[pto],'06_quality',timeout=90)
    require('All images are connected' in report,'Hugin 检查未确认连通')
    match=re.search(r'Mean error\s*:\s*([\d.,]+)',report);require(match is not None,'Hugin 未给出控制点误差')
    mean=float(match[1].replace(',','.'))
    require(math.isfinite(mean) and mean<=20,f'平均控制点误差过大（{mean:.2f}px），保留工程供手工检查，不输出全景。')
    return {'mean_control_error_px':mean,'points':sum(counts.values()),'pairs':len(edges),'warning':('平均误差偏高；近景视差、运动物体可能重影。' if mean>5 else '几何误差较低仍不能保证无视差重影。')}
def workflow(obj,args,test=False):
    photos,dim=validate(obj,test=test)
    rows,horiz,vert,extra=rows_and_edges(photos)
    require(all(abs(photos[a]['pan']-photos[b]['pan'])<65 for a,b in horiz),'相邻图像水平间隔过大')
    if len(photos)>25:
        require(shutil.disk_usage(BASE).free>=(300+120*len(photos))*1024*1024,'Experimental large grid requires conservative free disk reserve.')
    out=RESULTS/(datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3))
    out.mkdir(parents=True,exist_ok=False)
    dump(out/'capture-normalized.json',{'images':photos,'size':dim,'rows':rows})
    j=Job(out,args.threads)
    j.report['demo']=bool(test)
    P=lambda name:out/(name+'.pto')
    try:
        source=P('01_source')
        j.run('pto_gen',['-p','0','-f',args.fov,'-o',source,*[q['path'] for q in photos]],'01_generate')
        # Verified V7 app signs are the same as Hugin yaw and pitch. Set measured poses explicitly.
        seed=P('01b_pose_seed')
        terms=','.join(f'y{i}={q["pan"]:.6f},p{i}={q["tilt"]:.6f},r{i}=0' for i,q in enumerate(photos))
        center=min(range(len(photos)),key=lambda i:photos[i]['pan']**2+photos[i]['tilt']**2)
        j.run('pto_var',[f'--set={terms}',f'--anchor={center}',f'--color-anchor={center}','-o',seed,source],'01b_seed')
        match=P('02_matches')
        j.run('cpfind',['--prealigned',f'--ncores={args.threads}','--sieve1width=14','--sieve1height=14','--sieve1size=180','--sieve2width=9','--sieve2height=9','--sieve2size=3','--ransacdist=50','--kdtreeseconddist=0.30','-o',match,seed],'02_match')
        clean=P('03_clean')
        j.run('cpclean',['-o',clean,match],'03_clean')
        adjacent=P('04_connected')
        j.report['matches']=select_edges(clean,adjacent,photos,rows,horiz,vert,extra)
        # Optimize anchored yaw/pitch/roll using actual pose seeds, keep EXIF-independent fixed lens across images.
        pose=P('05_pose_variables')
        j.run('pto_var',[f'--anchor={center}',f'--color-anchor={center}','--opt=y,p,r','-o',pose,adjacent],'05a_variables')
        aligned=P('05_aligned')
        j.run('autooptimiser',['-n','-m','-o',aligned,pose],'05b_optimize')
        final_clean=P('05_cleaned')
        j.run('cpclean',['-w','-s','-o',final_clean,aligned],'05c_prune')
        refined=P('05_refined')
        j.run('autooptimiser',['-n','-m','-o',refined,final_clean],'05d_refine')
        j.report['quality']=validate_final(j,refined,photos,rows,horiz,vert,extra)
        # Output partial spherical panorama, never fill missing regions as full 360.
        final=P('panorama')
        blend='--fine-mask --primary-seam-generator=graph-cut --levels=1' if args.fine_seam else '--primary-seam-generator=graph-cut'
        settings=['-p','2','--fov=AUTO','--canvas=AUTO','--crop=AUTO','--output-type=NORMAL','--ldr-file=JPG','--ldr-compression=95','--blender=ENBLEND',f'--blender-args={blend}']
        j.run('pano_modify',[*settings,'-o',final,refined],'07_projection')
        geo=pto_geom(final)
        w,h=geo['canvas']; max_px=args.max_megapixels*1_000_000
        if w*h>max_px:
            factor=math.sqrt(max_px/(w*h))
            tw=max(2,2*math.floor(w*factor/2));th=max(2,2*math.floor(h*factor/2))
            limited=P('panorama_limited')
            j.run('pano_modify',[f'--canvas={tw}x{th}','--crop=AUTO','-o',limited,final],'07b_canvas-limit')
            final=limited;geo=pto_geom(final)
        prefix=out/'Pocket360-panorama'
        j.run('hugin_executor',['--stitching',f'--threads={args.threads}',f'--prefix={prefix}',final],'08_stitch',timeout=1800)
        image=prefix.with_suffix('.jpg');require(image.is_file() and image.stat().st_size>1000,'未生成全景 JPG')
        geo=pto_geom(final,image); dump(out/'geometry.json',geo)
        tags=gpano(geo)
        j.run('exiftool',['-overwrite_original',*[f'-XMP-GPano:{k}={v}' for k,v in tags.items()],image],'09_gpano',timeout=90)
        raw=j.run('exiftool',['-json','-XMP-GPano:All',image],'09b_metadata_verify',timeout=90)
        start=re.search(r'^\s*\[\s*\{',raw,re.M)
        require(start is not None,'ExifTool 未返回 JSON 元数据')
        got=json.JSONDecoder().raw_decode(raw[start.start():].lstrip())[0][0]
        require(all(str(got.get(k)).lower()==str(v).lower() for k,v in tags.items()),'GPano 元数据校验失败')
        j.report.update({'status':'complete','geometry':geo,'gpano':tags,'image':str(image),'project':str(final),'capture_rows':[len(a) for a in rows]})
        if args.viewer or args.open:
            viewer=make_viewer(out,image,geo)
            j.report['viewer']=str(viewer)
            if args.open: os.startfile(str(viewer))
        dump(out/'report.json',j.report)
        print(json.dumps(j.report,ensure_ascii=False,indent=2),flush=True)
        print('RESULT:',out,flush=True)
        return out
    except BaseException as exc:
        j.report.update({'status':'failed','reason':str(exc)})
        dump(out/'report.json',j.report)
        print('FAILED:',out,exc,file=sys.stderr,flush=True);raise
def make_viewer(out,image,geo):
    import base64
    assets=Path(os.environ.get('POCKET360_PANNELLUM_DIR',str(ROOT/'Panorama-viewer'))).resolve()
    notice=next((p for p in (assets/'COPYING',assets.parent/'COPYING') if p.is_file()),None)
    require(notice is not None,'Pannellum COPYING is required for standalone viewer output.')
    copyright_notice=notice.read_text(encoding='utf-8')
    require('-->' not in copyright_notice,'Unexpected license comment terminator.')
    js=(assets/'pannellum.js').read_text(encoding='utf-8')
    css=(assets/'pannellum.css').read_text(encoding='utf-8')
    require('</script' not in js.lower() and '</style' not in css.lower(),'查看器资产格式异常')
    url='data:image/jpeg;base64,'+base64.b64encode(image.read_bytes()).decode()
    html="""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; connect-src data: blob:; font-src data:"><title>Pocket360 本地全景</title><style>CSS html,body{height:100%;margin:0;background:#101722;color:white;font:16px system-ui}body{display:flex;flex-direction:column}#viewer{flex:1;min-height:0}header{padding:12px}button{padding:6px 12px;margin-left:12px}</style><header>实际覆盖 <span id="fov"></span> · 本地离线<button id="full">全屏</button><button id="reset">回中</button><span id="status"></span></header><div id="viewer"></div><script>LIB</script><script>const g=GEOM;const u=PHOTO;document.getElementById('fov').textContent=g.haov.toFixed(1)+'° × '+g.vaov.toFixed(1)+'°';const v=pannellum.viewer('viewer',{type:'equirectangular',panorama:u,autoLoad:true,ignoreGPanoXMP:true,escapeHTML:true,haov:g.haov,vaov:g.vaov,vOffset:g.vOffset,pitch:g.vOffset,minPitch:g.pitchBounds[0],maxPitch:g.pitchBounds[1],minYaw:-g.haov/2,maxYaw:g.haov/2,hfov:Math.min(75,g.haov*.7),avoidShowingBackground:true,strings:{loadingLabel:'载入中…'}});document.getElementById('full').onclick=()=>v.toggleFullscreen();document.getElementById('reset').onclick=()=>v.lookAt(g.vOffset,0,Math.min(75,g.haov*.7),300);v.on('load',()=>document.getElementById('status').textContent=' 已加载（拖动、滚轮缩放）');v.on('error',()=>document.getElementById('status').textContent=' 显示失败，请检查浏览器 WebGL。');</script></html>"""
    html=html.replace('CSS',css,1).replace('LIB',js,1).replace('GEOM',json.dumps(geo),1).replace('PHOTO',json.dumps(url),1)
    # Keep upstream license in the exported standalone HTML.
    html=html.replace('<!doctype html>','<!doctype html>\n<!-- '+copyright_notice+' -->',1)
    path=out/'viewer.html';path.write_text(html,encoding='utf-8')
    return path
def synth(grid=3):
    import random
    rng=random.Random(1223)
    folder=BASE/'Synthetic'/('grid-'+secrets.token_hex(3));folder.mkdir(parents=True)
    W,H=2400,1200
    world=Image.new('RGB',(W,H),(80,90,100));d=ImageDraw.Draw(world)
    for k in range(16000):
        a=rng.randrange(W);b=rng.randrange(H);s=rng.randrange(3,30)
        c=tuple(rng.randrange(20,240) for _ in range(3))
        if k%2:d.rectangle((a,b,a+s,b+s*.7),fill=c,outline=(25,25,25),width=1)
        else:d.ellipse((a,b,a+s,b+s),fill=c,outline=(230,230,230),width=1)
    sample=world.load(); iw,ih=640,360
    f=(iw/2)/math.tan(math.radians(FOV_DEFAULT/2))
    photos=[]
    tilts=[-19,0,19] if grid==3 else [-40+80*i/(grid-1) for i in range(grid)]
    yaws=[-32,0,32] if grid==3 else [-45+90*i/(grid-1) for i in range(grid)]
    for row,pitch in enumerate(tilts):
        for yaw in (yaws if row%2==0 else list(reversed(yaws))):
            y,p=map(math.radians,(yaw,pitch));sy,cy,sp,cp=math.sin(y),math.cos(y),math.sin(p),math.cos(p)
            # Rectilinear camera rays in world ENU; +yaw right and +pitch up.
            pixels=[]
            for iy in range(ih):
                ry=(ih/2-iy-.5)/f
                for ix in range(iw):
                    rx=(ix+.5-iw/2)/f
                    x=rx*cy-ry*sy*sp+sy*cp; yy=ry*cp+sp; z=-rx*sy-ry*cy*sp+cy*cp
                    lo=math.atan2(x,z); la=math.atan2(yy,math.hypot(x,z))
                    sx=int((lo/math.tau+.5)*W)%W;syy=max(0,min(H-1,int((.5-la/math.pi)*H)))
                    pixels.append(sample[sx,syy])
            im=Image.new('RGB',(iw,ih));im.putdata(pixels)
            name=f'synthetic-{len(photos):02d}.jpg';path=folder/name;im.save(path,quality=94)
            photos.append({'pan':yaw,'tilt':pitch,'name':name,'size':path.stat().st_size})
    obj={'folder':str(folder),'photos':photos}
    dump(folder/'manifest.json',obj)
    return obj
def main():
    p=argparse.ArgumentParser(description='本地 Pocket360 全景拼接；不连接相机，不上传。')
    p.add_argument('manifest',nargs='?',type=Path,help='V8 JSON 或包含最终 manifest 的完整日志')
    p.add_argument('--fine-seam',action='store_true',help='细接缝模式，较少宽区域融合，不能保证消除视差')
    p.add_argument('--viewer',action='store_true',help='生成独立本地查看器，不自动打开')
    p.add_argument('--open',action='store_true',help='显式生成并打开查看器')
    p.add_argument('--threads',type=int,choices=range(1,9),default=8)
    p.add_argument('--fov',type=float,default=FOV_DEFAULT,help='输入单张水平视场，默认已验证 Pocket4 1× 约80.183°')
    p.add_argument('--max-megapixels',type=int,default=48,choices=range(4,81),metavar='4..80')
    p.add_argument('--self-test',action='store_true',help='合成九张照片完整测试，不访问用户照片')
    p.add_argument('--self-test-25',action='store_true',help='合成25张照片完整测试，不访问用户照片')
    p.add_argument('--self-test-49',action='store_true',help='Experimental 49 original synthetic image test')
    p.add_argument('--validate-only',action='store_true',help='仅检查 manifest 文件和预期行列连接，不启动 Hugin')
    args=p.parse_args()
    require(30<=args.fov<=130,'输入视场超出支持范围')
    require(sum([bool(args.manifest),args.self_test,args.self_test_25,args.self_test_49])==1,'请选择一个 manifest 或 --self-test / --self-test-25')
    test=args.self_test or args.self_test_25 or args.self_test_49
    if test: obj=synth(7 if args.self_test_49 else 5 if args.self_test_25 else 3)
    else: obj=read_manifest(args.manifest)
    if args.validate_only:
        photos,dim=validate(obj,test=test)
        rows,horiz,vert,_=rows_and_edges(photos)
        print(json.dumps({'images':len(photos),'dimensions':dim,'rows':[len(x) for x in rows],'horizontal_pairs':len(horiz),'vertical_pairs':len(vert)},indent=2))
    else: workflow(obj,args,test=test)
if __name__=='__main__':
    try: main()
    except (WorkflowError,ValueError,OSError,subprocess.SubprocessError,StopIteration) as e:
        print('ERROR:',str(e),file=sys.stderr)
        sys.exit(1)
