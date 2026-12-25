"""Extraction + loopback smoke test; does not open Osmo or access camera ports."""
import argparse,hashlib,json,os,re,shutil,socket,subprocess,sys,tempfile,time,urllib.request,urllib.error,zipfile
from pathlib import Path
from datetime import datetime,timezone
def main():
    p=argparse.ArgumentParser();p.add_argument('archive',type=Path);p.add_argument('--workspace',type=Path,required=True);p.add_argument('--dependency-cache',type=Path);a=p.parse_args()
    root=Path(tempfile.mkdtemp(prefix='portable smoke UTF8 测试 ',dir=a.workspace));results={}
    with zipfile.ZipFile(a.archive) as z:
        assert not z.testzip()
        z.extractall(root);results['archive_files']=len(z.namelist())
    base=root/'Pocket360';py=base/'runtime'/'python.exe'
    def call(cmd,**kwargs):
        c=subprocess.run(cmd,env=env,cwd=base,capture_output=True,timeout=300,**kwargs)
        if c.returncode:raise RuntimeError(c.stderr.decode('utf-8','replace')[-3500:] or c.stdout.decode('utf-8','replace')[-3500:])
        return c.stdout.decode('utf-8','replace').strip()
    for line in (base/'FILES.sha256').read_text('utf8').splitlines():
        h,name=line.split('  ',1);assert hashlib.sha256((base/name).read_bytes()).hexdigest()==h,name
    results['allowlist_hashes']='verified'
    env=dict(os.environ,PATH=str(Path(os.environ['SystemRoot'])/'System32'),PYTHONHOME='X:\\no-python',PYTHONPATH='X:\\no-python',HTTP_PROXY='http://127.0.0.1:1',HTTPS_PROXY='http://127.0.0.1:1',ALL_PROXY='http://127.0.0.1:1',NO_PROXY='127.0.0.1,localhost')
    results['runtime']=call([py,'-c','import sys,platform,struct;print(sys.version.split()[0],platform.machine(),struct.calcsize("P")*8)'])
    # Do not run the full launcher here, even if the owner left their camera connected.
    with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    assert port not in (8091,8100)
    proc=subprocess.Popen([str(base/'Offline-Preview.cmd'),'--no-open','--port',str(port),'--qa-seconds','4'],env=env,cwd=base,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL)
    client=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for _ in range(60):
            if proc.poll() is not None:raise RuntimeError(proc.stdout.read().decode('utf-8','replace'))
            try:
                page=client.open(f'http://127.0.0.1:{port}/',timeout=.3).read();break
            except OSError:time.sleep(.15)
        else:raise ValueError('Dashboard did not start')
        assert b'Pocket360' in page and len(page)>4000 and b'ho-start' in page and b'/calibration' in page
        for path in ('pannellum.js','pannellum.css','manual-hold.js','planner-worker.js','capture-handoff.js','calibration','calibration.js'):
            with client.open(f'http://127.0.0.1:{port}/'+path) as response:
                assert response.status==200 and len(response.read())>100
        endpoint=f'http://127.0.0.1:{port}/api/free-calibration'
        with client.open(f'http://127.0.0.1:{port}/calibration') as response:
            html=response.read().decode('utf-8')
        token=re.search(r'const calibrationToken="([^"]+)"',html).group(1)
        try:client.open(endpoint)
        except urllib.error.HTTPError as e:assert e.code==403
        else:raise AssertionError('Unauthenticated calibration request must fail')
        headers={'X-Pocket-Token':token}
        with client.open(urllib.request.Request(endpoint,headers=headers)) as response:
            data=json.loads(response.read())
        assert data['profiles']==[] and data['live']['ready'] is False
        body=json.dumps({'confirmed':True,'action':'new','label':'test','firmware':''}).encode()
        try:
            client.open(urllib.request.Request(endpoint,data=body,headers={**headers,'Content-Type':'application/json','Origin':f'http://127.0.0.1:{port}'}))
        except urllib.error.HTTPError as e:assert e.code==400
        else:raise AssertionError('Offline route must not create profile from absent telemetry')
        assert not (base/'CalibrationProfiles').exists()
        results['calibration']='offline read-only page and token validation; no profile created without telemetry'
        assert proc.wait(15)==0
    finally:
        if proc.poll() is None:proc.terminate();proc.wait()
    with socket.socket() as s:assert s.connect_ex(('127.0.0.1',port))!=0
    results.update(dashboard='HTTP 200, includes Pocket360',assets='7/7',clean_exit='port released',accessed_camera=False)
    if a.dependency_cache:
        call([py,'-B','-X','utf8',base/'portable'/'firstuse.py','--cache',a.dependency_cache])
        results['import_versions']=call([py,'-c','import numpy,cv2,PIL,av,bleak;print(numpy.__version__,cv2.__version__,PIL.__version__,av.__version__)'])
        results['Osmo_help']='PASS' if 'usage:' in call([py,base/'osmo-client-1.7.0'/'osmo_client.py','--help']) else 'FAIL'
        results['stitch_help']='PASS' if 'usage:' in call([py,base/'Pocket360-Control'/'stitch'/'circular_stitch.py','--help']) else 'FAIL'
        results['sector_help']='PASS' if 'usage:' in call([py,base/'Pocket360-Two-Sector'/'sector_capture.py','--help']) else 'FAIL'
        results['hugin']=call([base/'Hugin'/'bin'/'nona.exe','--help'])[:110]
        rr=call([py,'-c','from capture_handoff import Handoff; import types,pathlib; r=pathlib.Path.cwd();p,c=Handoff.dependencies(types.SimpleNamespace(home=r/"Pocket360-Control",root=r));assert p.resolve()==(r/"runtime"/"python.exe").resolve();print(p.name,c.name)']);results['handoff_uses_portable_python']=rr
    results['built_from']=a.archive.name
    results['sha256']=hashlib.sha256(a.archive.read_bytes()).hexdigest()
    results['when']=datetime.now(timezone.utc).isoformat()
    (root/'smoke-report.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),'utf-8');print(root/'smoke-report.json');print(json.dumps(results,ensure_ascii=True))
if __name__=='__main__':main()
