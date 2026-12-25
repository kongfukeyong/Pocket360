"""Pocket360 portable supervisor; starts only its own helper and dashboard processes."""
import argparse,importlib.util,os,socket,subprocess,sys,time,webbrowser
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
PY=ROOT/'runtime'/'python.exe'
def free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        try:s.bind(('127.0.0.1',port))
        except OSError:raise ValueError(f'本机端口 {port} 被其他程序占用。请先关闭旧窗口；不会终止你已有的进程。')
def wait_for(p,port):
    until=time.monotonic()+15
    while time.monotonic()<until:
        if p.poll() is not None:raise ValueError('服务启动失败，请查看上方错误记录。')
        try:
            with socket.create_connection(('127.0.0.1',port),.2):return
        except OSError:time.sleep(.15)
    raise ValueError(f'等待本地服务 {port} 超时。')
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--offline-test',action='store_true');ap.add_argument('--no-open',action='store_true');ap.add_argument('--port',type=int,default=8100);ap.add_argument('--qa-seconds',type=int,default=0);args=ap.parse_args()
    if args.qa_seconds and not args.offline_test:raise ValueError('Self-test requires offline mode')
    free(args.port)
    if not args.offline_test:
        free(8091)
        mod=importlib.util.spec_from_file_location('firstuse',Path(__file__).with_name('firstuse.py'))
        dep=importlib.util.module_from_spec(mod);mod.loader.exec_module(dep)
        if not dep.ready():dep.install()
        (ROOT/'Photos').mkdir(exist_ok=True)
    env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',POCKET360_PANNELLUM_DIR=str(ROOT/'Panorama-viewer'),POCKET360_HUGIN_BIN=str(ROOT/'Hugin'/'bin'),POCKET360_STITCH_PYTHON=str(PY))
    children=[]
    try:
        if not args.offline_test:
            osmo=ROOT/'osmo-client-1.7.0'
            p=subprocess.Popen([PY,'-B','-X','utf8',osmo/'osmo_client.py','--off','--no-browser','--no-delete','--downloads',ROOT/'Photos'],cwd=osmo,env=env)
            children.append(p);wait_for(p,8091)
            print('相机配对：http://127.0.0.1:8091/ （需要你手动选择设备）',flush=True)
            if not args.no_open:webbrowser.open('http://127.0.0.1:8091/')
        cmd=[PY,'-B','-X','utf8',ROOT/'Pocket360-Control'/'dashboard.py','--no-open','--port',str(args.port)]
        if args.offline_test:cmd.append('--offline-test')
        p=subprocess.Popen(cmd,cwd=ROOT,env=env);children.append(p);wait_for(p,args.port)
        url=f'http://127.0.0.1:{args.port}/'
        print('Pocket360 已就绪：'+url+'   Ctrl+C 退出。',flush=True)
        if not args.no_open:webbrowser.open(url)
        if args.qa_seconds:time.sleep(args.qa_seconds)
        else:
            while all(z.poll() is None for z in children):time.sleep(.4)
            if any(z.poll() not in (None,0) for z in children):raise ValueError('服务意外退出。')
    except KeyboardInterrupt:pass
    finally:
        for z in reversed(children):
            if z.poll() is None:z.terminate()
        for z in children:
            try:z.wait(5)
            except subprocess.TimeoutExpired:z.kill();z.wait()
if __name__=='__main__':
    try:main()
    except Exception as exc:print('未能开始：',exc,file=sys.stderr);sys.exit(1)
