from pathlib import Path
import contextlib, io, json, tempfile, unittest
from PIL import Image
from test_sector_capture import Model, plan, CORE, make
from sector_capture import Capture, Stop, fingerprint
class TransferModel(Model):
    def __init__(self,folder,mode):
        super().__init__()
        self.folder=str(folder);self.mode=mode;self.posts=0;self.tried_read=False
        self.item={'storage':1,'path':'/DCIM/candidate.JPG','name':'candidate.JPG','size':32_768_000}
    def call(self,path,timeout=3):
        if path=='/api/status':
            s=super().call(path,timeout)
            if self.posts and self.mode=='device_changes':s['active']['address']='different-mock'
            return s
        if path=='/api/media/downloads':
            old=dict(self.item,id=7,folder=self.folder,state='done',done=self.item['size'])
            entries=[old]
            if self.posts:
                elapsed=self.t-self.started
                if self.mode=='ack_lost' and not self.tried_read:
                    self.tried_read=True;raise TimeoutError('read timeout')
                if self.mode!='stale_only':
                    if self.mode=='stall':sent=0
                    else:sent=min(self.item['size'],int(elapsed*80_000))
                    n=dict(self.item,id=8,folder=self.folder,state='done' if sent==self.item['size'] else 'downloading',done=sent)
                    if self.mode=='size_changes':n['size']+=1
                    entries.append(n)
            return {'items':entries,'folder':self.folder}
        return super().call(path,timeout)
    def post(self,path,payload=None,timeout=3):
        if path!='/api/media/download':raise AssertionError('unexpected command')
        self.posts+=1;self.started=self.t
        assert payload=={'items':[self.item]}
        if self.mode=='ack_lost':raise TimeoutError('POST reply was lost')
        return {'ok':True,'queued':1}

class Verify(unittest.TestCase):
    def transfer(self,mode,reason=None):
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            folder=Path(d).resolve()
            m=TransferModel(folder,mode)
            c=Capture(CORE,m,plan([('front',8,0)]),folder,folder/'cancel',35,clock=m.clock,sleep=m.sleep,mock=False)
            c.state['camera']=fingerprint(m.call('/api/status'))
            c.state['pending_download']={'items':[m.item],'from':0}
            if reason:
                with self.assertRaisesRegex(Stop,reason):c.observe_download([m.item],folder)
            else:
                c.observe_download([m.item],folder)
                self.assertGreater(m.t-m.started,360)
            self.assertEqual(m.posts,1)
            if mode in ('stall','stale_only'):self.assertGreaterEqual(m.t-m.started,180)
    def test_long_progressing_download(self):self.transfer('slow')
    def test_ack_timeout_never_resend(self):self.transfer('ack_lost')
    def test_stall_bound(self):self.transfer('stall','stalled')
    def test_stale_queue_not_counted(self):self.transfer('stale_only','stalled')
    def test_camera_change(self):self.transfer('device_changes','Active camera changed')
    def test_size_change(self):self.transfer('size_changes','identity changed')
    def test_valid_decoded_jpeg(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d).resolve();f=p/'local.jpg'
            Image.new('RGB',(32,32),(80,100,140)).save(f)
            rows=[{'name':f.name,'size':f.stat().st_size}]
            Capture.verify_originals(None,p,rows)
            self.assertEqual(len(rows[0]['sha256']),64)
            # Preserve SOI marker but make payload invalid; must not accept.
            bad=p/'truncated.jpg';bad.write_bytes(f.read_bytes()[:100])
            with self.assertRaises(Exception):Capture.verify_originals(None,p,[{'name':bad.name,'size':bad.stat().st_size}])
    def test_shutter_read_timeout_after_ack(self):
        class M(Model):
            reads=0
            def call(self,path,timeout=3):
                if path=='/api/status' and self.photo_count:
                    self.reads+=1
                    if self.reads<=2:raise TimeoutError('one temporary read failure')
                return super().call(path,timeout)
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=M();c=make(d,m,plan([('front',0,0)]))
            c.state['photo_settings']={'iso':200,'shutter':'1/160','kelvin':5000}
            m.settings.update(mode='manual',wb='manual')
            c.shutter(c.plan['shots'][0],(0,0))
            self.assertEqual(m.photo_count,1)
            self.assertIsNone(c.state['pending_shutter'])
            self.assertEqual(len(c.state['captured']),1)

    def test_confirmed_local_only_recovery(self):
        # Capture is already acknowledged and media queue completed. If
        # local import fails, recovery must not query or move the camera.
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=Model();c=make(d,m,plan([('front',8,0)]))
            def fail():
                raise OSError('local import interrupted')
            c.finish_local_download=fail
            self.assertEqual(c.run(),1)
            state=json.loads((Path(d)/'state.json').read_text('utf8'))
            self.assertTrue(state['pending_download']['transfer_confirmed'])
            self.assertEqual(state['completed'],0)
            count=len(m.calls)
            def deny(*a,**k):raise AssertionError('no camera use in local recovery')
            m.call=m.post=deny
            again=make(d,m,c.plan);again.state=state
            self.assertEqual(again.recover('download'),0)
            self.assertEqual(again.state['completed'],1)
            self.assertEqual(again.state['state'],'complete')
            self.assertEqual(len(m.calls),count)
    def test_unconfirmed_transfer_not_recoverable(self):
        with tempfile.TemporaryDirectory() as d,contextlib.redirect_stdout(io.StringIO()):
            m=Model();c=make(d,m,plan([('front',8,0)]))
            def fail(*a):raise Stop('no queue confirmation')
            c.observe_download=fail
            self.assertEqual(c.run(),1)
            state=json.loads((Path(d)/'state.json').read_text('utf8'))
            again=make(d,m,c.plan);again.state=state
            with self.assertRaises(Stop):again.recover('download')
            self.assertEqual(m.photo_count,1)

if __name__=='__main__':unittest.main()
