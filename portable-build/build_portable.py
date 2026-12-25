"""Build a minimal Windows-x64 *bootstrap* ZIP. Clean allowlist; never copies an installed venv or personal data."""
import argparse,datetime,hashlib,json,re,shutil,tarfile,tempfile,zipfile
from pathlib import Path
HERE=Path(__file__).resolve().parent
ALLOW="""Pocket360-Sweep-MVP-v8-continuous-thermal.py
Pocket360-Control/dashboard.py
Pocket360-Control/free_calibration.py
Pocket360-Control/calibration.html
Pocket360-Control/calibration.js
Pocket360-Control/index.html
Pocket360-Control/capture_handoff.py
Pocket360-Control/capture-handoff.js
Pocket360-Control/manual.py
Pocket360-Control/manual_hold.py
Pocket360-Control/manual-hold.js
Pocket360-Control/planner-worker.js
Pocket360-Control/area_batch.py
Pocket360-Control/range_probe.py
Pocket360-Control/stitch/circular_stitch.py
Panorama-workflow/stitch.py
Panorama-workflow/stitch_exposure_lock.py
Pocket360-Two-Sector/common.py
Pocket360-Two-Sector/plan_import.py
Pocket360-Two-Sector/profile.json
Pocket360-Two-Sector/sector_capture.py
Pocket360-Two-Sector/sector_stitch_input.py
LICENSE
LICENSE-PROPOSAL.md
README.md
THIRD_PARTY.md
docs/horizontal-sector-diagram.png
Pocket360-Control/stitch/README.md
Pocket360-Control/stitch/requirements.txt""".splitlines()
EMBED='python-3.12.10-embed-amd64.zip'
OSMO='osmo-client-1.7.0.zip'
PANN='pannellum-2.5.7.tgz'
VENDORS={
EMBED:('4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3','https://www.python.org/ftp/python/3.12.10/'+EMBED),
OSMO:('0095db35492bf63d72a517e8dcb192c8bddd14dbb336ddb5fe9b43c6657a7076','https://github.com/luisreysan/osmo-client/archive/refs/tags/v1.7.0.zip'),
PANN:('01a05cdc7d201fda3c8946f65426badd4676df45218d6da5d869c9fdb220150e','https://registry.npmjs.org/pannellum/-/pannellum-2.5.7.tgz')}
def digest(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def put(root,name,data):
    d=root/name;d.parent.mkdir(parents=True,exist_ok=True);d.write_bytes(data)
def cmd(arg):
    return ('@echo off\r\nsetlocal\r\nchcp 65001 >nul\r\ncd /d "%~dp0"\r\n"runtime\\python.exe" -B -X utf8 portable\\launch.py '+arg+' %*\r\nif errorlevel 1 (pause & exit /b 1)\r\n').encode('ascii')
def build(src,cache,out,extra):
    if out.exists():raise ValueError('Output already exists; select a fresh ZIP path')
    out.parent.mkdir(parents=True,exist_ok=True)
    files=ALLOW+extra
    forbidden=('private key-----','saved-plan.json" :')
    sensitive=re.compile(r'(?i)(?:[a-z]:[\\/]+Users[\\/]+\d{5,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:[0-9a-f]{2}:){5}[0-9a-f]{2})')
    for name in files:
        q=(src/name).resolve()
        if not q.is_relative_to(src.resolve()) or (name not in ALLOW and q.suffix.lower() not in ('.py','.js','.css','.html')):raise ValueError('Unexpected source: '+name)
        if q.is_symlink() or not q.is_file():raise ValueError('Missing release source: '+name)
        if name=='docs/horizontal-sector-diagram.png':
            if digest(q)!='92b54e4fe424c730875fdd48f1e016ef299e469122ffb0980b4420b4025b9c28':raise ValueError('Unexpected diagram source')
            continue
        txt=q.read_text('utf-8-sig').lower()
        if any(x in txt for x in forbidden) or sensitive.search(txt):raise ValueError('Review private literal: '+name)
    for name,(h,u) in VENDORS.items():
        if digest(cache/name)!=h:raise ValueError('Wrong upstream file: '+name)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        root=Path(tmp)/'Pocket360';root.mkdir()
        for name in files:put(root,name,(src/name).read_bytes())
        # Preserve upstream runtime notices; change just the import-path configuration.
        with zipfile.ZipFile(cache/EMBED) as z:
            for i in z.infolist():
                if i.is_dir():continue
                assert Path(i.filename).name==i.filename
                put(root,'runtime/'+i.filename,z.read(i))
        put(root,'runtime/python312._pth',b'python312.zip\n.\npackages\n../osmo-client-1.7.0\n../Pocket360-Two-Sector\n../Pocket360-Control\n../Pocket360-Control/stitch\n../portable\nimport site\n')
        # Exact original release sources and upstream notices, no locally edited UI or camera registry.
        with zipfile.ZipFile(cache/OSMO) as z:
            for i in z.infolist():
                if i.is_dir():continue
                names=i.filename.split('/')
                if len(names)<2 or names[0]!='osmo-client-1.7.0' or any(x in ('.','..') for x in names):raise ValueError('Unexpected upstream tree')
                if names[1] in ('LICENSE','NOTICE.md','README.md','osmo_client.py','requirements.txt','client','camlink'):
                    put(root,i.filename,z.read(i))
        with tarfile.open(cache/PANN) as t:
            for source,dest in [('package/COPYING','COPYING'),('package/build/pannellum.js','pannellum.js'),('package/build/pannellum.css','pannellum.css')]:
                put(root,'Panorama-viewer/'+dest,t.extractfile(source).read())
        for name in ('launch.py','firstuse.py','dependencies.json'):put(root,'portable/'+name,(HERE/name).read_bytes())
        put(root,'Start-Pocket360.cmd',cmd(''))
        put(root,'Offline-Preview.cmd',cmd('--offline-test'))
        put(root,'Prepare-Offline.cmd',b'@echo off\r\nsetlocal\r\nchcp 65001 >nul\r\ncd /d "%~dp0"\r\n"runtime\\python.exe" -B -X utf8 portable\\firstuse.py --download-only\r\nif errorlevel 1 (pause & exit /b 1)\r\necho Complete. Keep downloads-cache beside Start-Pocket360.cmd.\r\npause\r\n')
        put(root,'使用说明.txt',GUIDE.encode('utf-8-sig'))
        spec=json.loads((HERE/'dependencies.json').read_text('utf-8-sig'))
        notes=NOTICE+'\n\nBundled archives (SHA-256, source):\n'+'\n'.join(f'{n}  {h}\n{u}' for n,(h,u) in VENDORS.items())
        notes+='\n\nDirect-on-user-download archives, NOT present in ZIP:\n'+'\n'.join(f"{row['file']}  {row['sha256']}  {row.get('license','See full Hugin MSI doc directory')}\n{row['url']}" for row in spec['wheels']+[spec['hugin']])
        put(root,'THIRD-PARTY-NOTICES.txt',notes.encode('utf-8'))
        allfiles=sorted(root.rglob('*'))
        put(root,'FILES.sha256',('\n'.join(digest(x)+'  '+x.relative_to(root).as_posix() for x in allfiles if x.is_file())+'\n').encode('utf-8'))
        ziptemp=Path(tmp)/'artifact.zip'
        with zipfile.ZipFile(ziptemp,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            for x in sorted(root.rglob('*')):
                if x.is_file():z.write(x,'Pocket360/'+x.relative_to(root).as_posix())
        ziptemp.rename(out)
    print(out.name,out.stat().st_size,digest(out))
GUIDE="""Pocket360 v0.3.0-alpha.1 · 自由标定实验预发布
把 ZIP 完整解压到一个自己可写的普通文件夹，不要直接在压缩包里运行，也不要放在 Program Files。
① 想先看界面：双击 Offline-Preview.cmd。断网也能看选区界面，不连接相机。
② 要拍照 / 合成：先让电脑能上网，再双击 Start-Pocket360.cmd。首次自动准备约 142 MiB 的组件。
  无需单独安装 Python、pip 或 Hugin；若单位电脑禁用 Windows Installer，完整准备可能被策略阻止。
③ 显示准备完成后可切换到 Pocket 的 Wi-Fi，按原版 Osmo 的页面提示连接自己的相机。
  两个本机页面：8091 配对，8100 拍摄与合成。确保相机固件允许连接、无线网卡和蓝牙正常。
  保持命令窗口开启；完成后 Ctrl+C 关闭。端口冲突时只关闭你自己的旧程序，不会替你停止别的服务。
④ 首次下载失败可以重试，已校验文件会复用。首次设置完成后，带上整个文件夹，不靠系统 Python、pip、PATH 或网络来合成。
  Photos、结果、设备配对、下载缓存不是可发布文件。分享时请发原始 ZIP，不要发自己运行过的文件夹。
离线预备：可在另一台联网 Windows x64 电脑完成首次准备，或只双击 Prepare-Offline.cmd；
之后将原始 ZIP 和自己下载的完整 downloads-cache/ 拷到离线电脑解压目录。首次设置将逐项重新校验 SHA-256、从本地缓存配置，不安装系统软件。
相机从不自动配对。从相机下载的照片仅保存在本机。此版本为预发布测试版，Windows ARM64、32 位、macOS 均未验证。"""
NOTICE="""Pocket360 preview; self-authored code: MIT (see LICENSE); third-party parts retain upstream licenses. No DJI endorsement.
CPython 3.12.10 Windows embeddable AMD64: PSF License Agreement plus bundled notices in runtime/LICENSE.txt. Original upstream binaries; only python312._pth search paths changed. Source: https://www.python.org/downloads/release/python-31210/.
Osmo Client v1.7.0: bundled original Python and UI sources from the pristine upstream archive; LICENSE and NOTICE.md (including prior-work notices) in osmo-client-1.7.0/. No upstream modifications; pairing remains manual.
Pannellum 2.5.7: MIT, see Panorama-viewer/COPYING for full upstream text. Only compiled viewer JS and CSS are bundled.
Hugin 2026.0.0, Enblend, ExifTool and their dependencies are NOT bundled. Portable setup obtains the complete upstream Windows x64 MSI, leaves its docs/notices intact and extracts app-local binaries. Hugin source and distribution: https://sourceforge.net/projects/hugin/files/hugin/hugin-2026.0/. Full third-party licenses are those supplied by each component.
Python wheels including PyAV/FFmpeg, OpenCV, NumPy, Pillow and WinRT are NOT redistributed in this ZIP. The installer fetches the locked original wheels from PyPI, checks each SHA-256 then installs their contents and license metadata locally.
Never publish downloads-cache, an installed runtime or Hugin MSI without a new full redistribution/source audit. This is a preview. See LICENSE for our own source and the included upstream notices for third-party terms."""
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--source',type=Path,required=True);p.add_argument('--cache',type=Path,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--add-source',action='append',default=[]);a=p.parse_args();build(a.source,a.cache,a.out,a.add_source)
