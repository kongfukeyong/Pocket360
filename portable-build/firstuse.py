"""First-use installer; verified user-local files only. No pip, MSI registration or administrator."""
import argparse, concurrent.futures, hashlib, json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zipfile import ZipFile
ROOT=Path(__file__).resolve().parents[1]
LOCK=Path(__file__).with_name('dependencies.json')
TOOLS=('pto_gen','pto_var','cpfind','cpclean','autooptimiser','checkpto','pano_modify','hugin_executor','nona','enblend','exiftool')
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def source_ok(url):
    u=urlsplit(url)
    return u.scheme=='https' and (u.hostname=='files.pythonhosted.org' or u.hostname=='downloads.sourceforge.net' or (u.hostname or '').endswith('.sourceforge.net'))
def file_for(row, cache):
    if Path(row['file']).name != row['file'] or not source_ok(row['url']): raise ValueError('Unexpected download')
    p=cache/row['file']
    if p.is_file() and sha(p)==row['sha256']:return p
    for attempt in range(3):
        try:
            req=Request(row['url'],headers={'User-Agent':'Pocket360-Portable/1'})
            tmp=p.with_suffix(p.suffix+'.part')
            with urlopen(req,timeout=45) as r, tmp.open('wb') as f:
                if not source_ok(r.geturl()):raise ValueError('Unexpected redirect')
                n=0
                while block:=r.read(256*1024):
                    n+=len(block)
                    if n>row['bytes']:raise ValueError('Download too large')
                    f.write(block)
            if tmp.stat().st_size!=row['bytes'] or sha(tmp)!=row['sha256']: raise ValueError('Integrity verification failed: '+p.name)
            tmp.replace(p); print('已校验',p.name,flush=True); return p
        except (OSError,ValueError):
            if attempt==2:raise
            time.sleep(2)
def unpack_wheel(p,dst):
    with ZipFile(p) as z:
        for info in z.infolist():
            if info.is_dir(): continue
            parts=PurePosixPath(info.filename).parts
            if not parts or any(x in ('.','..') or ':' in x or '\\' in x for x in parts):raise ValueError('Invalid wheel path')
            if parts[0].endswith('.data'):
                if parts[1] not in ('purelib','platlib'):raise ValueError('Unsupported wheel data layout: '+info.filename)
                parts=parts[2:]
            to=dst.joinpath(*parts).resolve()
            if not to.is_relative_to(dst.resolve()):raise ValueError('Invalid wheel')
            to.parent.mkdir(parents=True,exist_ok=True)
            if to.exists():
                content=z.read(info)
                if to.read_bytes()!=content:raise ValueError('Wheel collision: '+info.filename)
            else:
                with z.open(info) as i,to.open('wb') as o:shutil.copyfileobj(i,o)
def ready():
    proof=ROOT/'runtime'/'installed.sha256'
    return proof.is_file() and proof.read_text().strip()==sha(LOCK) and (ROOT/'runtime'/'packages').is_dir() and all((ROOT/'Hugin'/'bin'/(f+'.exe')).is_file() for f in TOOLS)
def install(cache=None, download_only=False):
    spec=json.loads(LOCK.read_text('utf-8'))
    cache=(cache or ROOT/'downloads-cache').resolve()
    cache.mkdir(parents=True,exist_ok=True)
    # Concurrent first-run attempts should not act on the same cache or runtime.
    import msvcrt
    with (ROOT/'runtime'/'setup.lock').open('a+b') as lock:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:raise ValueError('准备程序已在运行，请等待原窗口完成')
        if ready() and not download_only:return
        print('首次需要从官方站点下载约 142 MiB，请先保持互联网连接。此步骤不会扫描相机。',flush=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            files=list(ex.map(lambda row:file_for(row,cache),spec['wheels']+[spec['hugin']]))
        if download_only:return
        with tempfile.TemporaryDirectory(dir=ROOT/'runtime',prefix='prepare-') as folder:
            tmp=Path(folder); packages=tmp/'packages';packages.mkdir()
            for p in files[:-1]:unpack_wheel(p,packages)
            print('正在本地解包 Hugin（不安装为系统软件）…',flush=True)
            image=tmp/'msi-image'; image.mkdir()
            # MSI property syntax quotes the value, not the entire KEY=value argument.
            # CreateProcess directly (no shell); image is an OS-created absolute local path.
            exe=str(Path(os.environ['SystemRoot'])/'System32'/'msiexec.exe')
            cmdline=subprocess.list2cmdline([exe,'/a',str(files[-1]),'/qn','/norestart'])+' TARGETDIR="'+str(image)+'"'
            proc=subprocess.run(cmdline,executable=exe,shell=False,timeout=240)
            if proc.returncode!=0:raise ValueError('Hugin 解包失败，Windows Installer 返回 '+str(proc.returncode))
            hugin=image/'Hugin';bindir=hugin/'bin'
            if not all((bindir/(t+'.exe')).is_file() for t in TOOLS):raise ValueError('Hugin 工具不齐；不会启动相机')
            # Vendor MSI normally installs these CRT libraries to System32. Keep them beside its EXEs instead.
            for dll in (image/'System64').glob('*.dll'):
                if not (bindir/dll.name).is_file():shutil.copy2(dll,bindir/dll.name)
                # The interpreter's application directory is a DLL search location on clean Windows.
                # Only known vendor CRT filenames; never overwrite CPython's shipped runtimes.
                if re.fullmatch(r'(?:msvcp140(?:_1|_2|_atomic_wait|_codecvt_ids)?|concrt140|vccorlib140|vcomp140|vcruntime140(?:_1|_threads)?)\.dll',dll.name,re.I):
                    appdll=ROOT/'runtime'/dll.name
                    if not appdll.is_file():shutil.copy2(dll,appdll)
            for q in (ROOT/'runtime'/'packages',ROOT/'Hugin'):
                if q.exists():
                    # Do not overwrite user-installed files or delete data.
                    if q.is_dir() and (q/'.pocket360-portable-managed').is_file():
                        old=q.with_name(q.name+'.previous-'+str(time.time_ns()));q.rename(old)
                    else:raise ValueError('已有非本工具管理的目录，未覆盖：'+str(q))
            for q,to in ((packages,ROOT/'runtime'/'packages'),(hugin,ROOT/'Hugin')):
                (q/'.pocket360-portable-managed').touch(); q.rename(to)
        subprocess.run([sys.executable,'-B','-c','import PIL.Image, av, numpy, cv2, bleak, winrt.windows.devices.bluetooth'],check=True)
        subprocess.run([str(ROOT/'Hugin'/'bin'/'nona.exe'),'--help'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
        proof=ROOT/'runtime'/'installed.sha256';proof.write_text(sha(LOCK)+'\n',encoding='ascii')
        print('组件已准备好。下次启动不需要联网。',flush=True)
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--cache',type=Path);ap.add_argument('--download-only',action='store_true');a=ap.parse_args()
    install(a.cache,a.download_only)
