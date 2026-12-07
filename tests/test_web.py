import os, tempfile, unittest, io, time, threading
from unittest.mock import patch
import cv2, numpy as np
from app import create_app
from camera import Camera
from storage import Store
class FakeFaces:
    def __init__(self): self.lock=threading.RLock()
    def load(self): pass
    def extract(self,frame): return [((0,0,50,50),np.array([1.,0.]))]
    def quality(self,frame,box): return True,''
    def detect(self,frame): return []
class FakeCamera:
    def __init__(self): self.started=[]; self.browser_started=[]; self.browser_token=''
    def status(self): return {'status':'Connected','view':'normal'}
    def get_snapshot(self): return cv2.imencode('.jpg',np.full((80,80,3),128,np.uint8))[1].tobytes()
    def start(self,source,objects): self.started.append((source,objects)); return True
    def start_browser(self,objects,token): self.browser_started.append((objects,token)); self.browser_token=token; return True
    def submit_browser_frame(self,jpeg,token): return (token==self.browser_token and jpeg==b'jpeg','Invalid browser camera session' if token!=self.browser_token else '')
    def stop(self): pass
    def stream_ready(self): return False

class BlockingFaces:
    def __init__(self):
        self.lock=threading.RLock()
        self.entered=threading.Event()
        self.resume=threading.Event()
    def load(self): pass
    def detect(self,frame):
        self.entered.set()
        self.resume.wait(3)
        return []

class TestCapture:
    def __init__(self): self.released=False
    def isOpened(self): return True
    def set(self,_property,_value): return True
    def read(self):
        time.sleep(.005)
        return not self.released,np.zeros((80,120,3),dtype=np.uint8)
    def release(self): self.released=True

class Web(unittest.TestCase):
    def test_only_current_sidebar_page_is_active(self):
        with tempfile.TemporaryDirectory() as d:
            app=create_app(store=Store(d),faces=FakeFaces(),camera=FakeCamera()); app.testing=True; c=app.test_client()
            for page in ('dashboard','register','persons','events','robot','settings'):
                response=c.get('/'+page)
                self.assertEqual(response.status_code,200)
                active_link=b'<a href="/'+page.encode()+b'" class="active">'
                self.assertEqual(response.data.count(active_link),1,page)

    def test_dashboard_does_not_open_camera_and_settings_allow_pending_esp32_url(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); camera=FakeCamera()
            person=store.register('Existing person',b'jpeg',[1.,0.])
            event=store.event('Existing alert','Preserve this record')
            app=create_app(store=store,faces=FakeFaces(),camera=camera); app.testing=True; c=app.test_client()
            page=c.get('/dashboard')
            self.assertEqual(page.status_code,200)
            self.assertIn(b'Connecting to server',page.data)
            self.assertNotIn(b'Dashboard ready',page.data)
            self.assertNotIn(b'src="/video_feed"',page.data)
            self.assertEqual(camera.started,[])
            self.assertEqual(c.get('/video_feed').status_code,409)
            with c.session_transaction() as s: token=s['csrf']
            headers={'X-CSRF-Token':token}
            result=c.post('/api/settings',json={'camera_source':'esp32','webcam_index':'0','esp32_url':'','robot_url':'','objects_enabled':False},headers=headers)
            self.assertEqual(result.status_code,200)
            self.assertEqual(c.get('/api/settings').json['esp32_url'],'')
            self.assertEqual(c.post('/api/start',json={},headers=headers).status_code,400)
            self.assertEqual(camera.started,[])
            result=c.post('/api/settings',json={'camera_source':'webcam','webcam_index':'0','esp32_url':'','robot_url':'http://controller.example','objects_enabled':True},headers=headers)
            self.assertEqual(result.status_code,200)
            browser_token='b'*48
            self.assertEqual(c.post('/api/start',json={'browser_session':browser_token},headers=headers).json['started'],True)
            self.assertEqual(camera.browser_started,[(True,browser_token)])
            self.assertEqual(camera.started,[])
            self.assertEqual(store.settings()['robot_url'],'http://controller.example')
            self.assertEqual(store.persons()[0]['id'],person['id'])
            self.assertEqual(store.events()[0]['id'],event['id'])

    def test_browser_camera_session_requires_token_and_accepts_only_session_frames(self):
        with tempfile.TemporaryDirectory() as d:
            camera=FakeCamera()
            app=create_app(store=Store(d),faces=FakeFaces(),camera=camera); app.testing=True; client=app.test_client()
            client.get('/dashboard')
            with client.session_transaction() as state: token=state['csrf']
            headers={'X-CSRF-Token':token}
            self.assertEqual(client.post('/api/start',json={},headers=headers).status_code,400)
            browser_token='f'*48
            started=client.post('/api/start',json={'browser_session':browser_token},headers=headers)
            self.assertEqual(started.status_code,200)
            self.assertEqual(camera.started,[])
            self.assertEqual(camera.browser_started,[(False,browser_token)])
            wrong=client.post('/api/camera/frame',data=b'jpeg',headers=headers|{'X-Camera-Session':'x'*48,'Content-Type':'image/jpeg'})
            self.assertEqual(wrong.status_code,409)
            good=client.post('/api/camera/frame',data=b'jpeg',headers=headers|{'X-Camera-Session':browser_token,'Content-Type':'image/jpeg'})
            self.assertEqual(good.status_code,202)
            invalid=client.post('/api/camera/frame',data=b'not-jpeg',headers=headers|{'X-Camera-Session':browser_token,'Content-Type':'image/jpeg'})
            self.assertEqual(invalid.status_code,400)

    def test_rover_ip_builds_camera_and_control_urls_and_telemetry_commands(self):
        import json
        from robot import Robot
        class Reply:
            def __init__(self,payload): self.payload=payload
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,*args): return self.payload
        telemetry={'camera_ready':True,'network_ready':True,'video_recent':True,'distance_cm':85.0,'mode':'manual','movement':'stop','emergency':False,'temperature_status':'DISABLED','temperature_c':None,'lcd_ready':True,'status':'STOPPED','last_command':'stop','frames_sent':5,'auto_available':True,'control_revision':12,'sonar_misses':0,'last_valid_echo_age_ms':60,'auto_right_turns':0,'sonar_enabled':True,'expander_enabled':False,'expander_ok':False,'temperature_enabled':False,'metal_enabled':False,'metal_status':'STANDALONE - NOT MONITORED','buzzer_enabled':False,'buzzer_on':None}
        calls=[]
        def fake_urlopen(req,timeout):
            calls.append(req)
            if req.get_method()=='GET': return Reply(json.dumps(telemetry).encode())
            return Reply(b'{"ok":true,"mode":"manual","movement":"forward","emergency":false,"control_revision":13}')
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); camera=FakeCamera(); robot=Robot()
            app=create_app(store=store,faces=FakeFaces(),camera=camera,robot=robot); app.testing=True; client=app.test_client()
            client.get('/settings')
            with client.session_transaction() as state: token=state['csrf']
            headers={'X-CSRF-Token':token}
            saved=client.post('/api/settings',json={'camera_source':'esp32','webcam_index':'0','esp32_ip':'192.168.4.1','objects_enabled':True},headers=headers)
            self.assertEqual(saved.status_code,200)
            self.assertEqual(store.settings()['esp32_url'],'http://192.168.4.1:81/stream')
            self.assertEqual(store.settings()['robot_url'],'http://192.168.4.1/api/command')
            self.assertEqual(client.post('/api/start',json={},headers=headers).status_code,200)
            self.assertEqual(camera.started,[('http://192.168.4.1:81/stream',True)])
            with patch('robot.urllib.request.urlopen',side_effect=fake_urlopen):
                # The status page remains disconnected until the operator explicitly connects.
                status=client.get('/api/robot')
                self.assertFalse(status.json['connected'])
                status_response=client.post('/api/robot/connect',json={},headers={'X-CSRF-Token':token})
                status=status_response
                self.assertTrue(status.json['connected'])
                self.assertEqual(status.json['telemetry']['distance_cm'],85.0)
                direct=client.get('/api/telemetry')
                self.assertEqual(direct.json['distance_cm'],85.0)
                self.assertTrue(direct.json['camera_ready'])
                move=client.post('/api/robot',json={'command':'forward'},headers=headers)
                self.assertEqual(move.status_code,200)
                payload=json.loads(calls[-1].data)
                self.assertEqual(payload['expected_revision'],12)
                self.assertTrue(payload['continuous'])
                self.assertEqual(payload['duration_ms'],500)
            robot.close()

    def test_invalid_esp32_ip_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            app=create_app(store=Store(d),faces=FakeFaces(),camera=FakeCamera()); app.testing=True; client=app.test_client()
            client.get('/settings')
            with client.session_transaction() as state: token=state['csrf']
            result=client.post('/api/settings',json={'camera_source':'esp32','esp32_ip':'not-an-ip','webcam_index':'0','objects_enabled':False},headers={'X-CSRF-Token':token})
            self.assertEqual(result.status_code,400)
            self.assertIn('IPv4',result.json['error'])

    def test_separate_hardware_urls_save_while_webcam_remains_selected(self):
        from robot import Robot
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); robot=Robot()
            app=create_app(store=store,faces=FakeFaces(),camera=FakeCamera(),robot=robot); app.testing=True; client=app.test_client()
            client.get('/settings')
            with client.session_transaction() as state: token=state['csrf']
            result=client.post('/api/settings',json={'camera_source':'webcam','webcam_index':'0','esp32_url':'http://camera.local:81/stream','robot_url':'http://rover.local/api/command','esp32_ip':'','objects_enabled':False},headers={'X-CSRF-Token':token})
            self.assertEqual(result.status_code,200)
            self.assertEqual(store.settings()['esp32_url'],'http://camera.local:81/stream')
            self.assertEqual(store.settings()['robot_url'],'http://rover.local/api/command')
            self.assertEqual(robot.url,'http://rover.local')
            self.assertEqual(store.settings()['webcam_index'],'0')
            robot.close()

    def test_webcam_and_settings_work_with_both_hardware_urls_empty(self):
        from robot import Robot
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); camera=FakeCamera(); robot=Robot()
            app=create_app(store=store,faces=FakeFaces(),camera=camera,robot=robot); app.testing=True; client=app.test_client()
            page=client.get('/settings')
            for control in (b'id="sourceType"',b'id="esp32Source"',b'id="robotUrl"',b'id="testRobot"',b'id="settings"'):
                self.assertIn(control,page.data)
            for removed_control in (b'id="esp32Ip"',b'id="hazardModel"',b'id="poseModel"',b'id="connectRobot"',b'id="disconnectRobot"'):
                self.assertNotIn(removed_control,page.data)
            with client.session_transaction() as state: token=state['csrf']
            headers={'X-CSRF-Token':token}
            saved=client.post('/api/settings',json={'camera_source':'webcam','webcam_index':'0','esp32_url':'','robot_url':'','esp32_ip':'','objects_enabled':False},headers=headers)
            self.assertEqual(saved.status_code,200)
            self.assertEqual(robot.url,'')
            self.assertEqual(client.get('/api/settings').json['esp32_url'],'')
            with patch('robot.urllib.request.urlopen') as network:
                browser_token='e'*48
                started=client.post('/api/start',json={'browser_session':browser_token},headers=headers)
                self.assertEqual(started.status_code,200)
                self.assertEqual(camera.browser_started[-1],(False,browser_token))
                self.assertEqual(camera.started,[])
                frame=client.post('/api/camera/frame',data=b'jpeg',headers={'X-CSRF-Token':token,'X-Camera-Session':browser_token,'Content-Type':'image/jpeg'})
                self.assertEqual(frame.status_code,202)
                self.assertFalse(client.get('/api/robot').json['connected'])
                test_result=client.post('/api/robot/test',json={},headers=headers)
                self.assertEqual(test_result.status_code,409,test_result.get_data(as_text=True))
                network.assert_not_called()
            saved=client.post('/api/settings',json={'camera_source':'esp32','esp32_url':'192.168.4.1','robot_url':''},headers=headers)
            self.assertEqual(saved.status_code,200)
            self.assertEqual(store.settings()['esp32_url'],'http://192.168.4.1:81/stream')
            self.assertEqual(store.settings()['robot_url'],'http://192.168.4.1/api/command')
            robot.close()

    def test_camera_start_request_returns_while_capture_initializes(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); faces=FakeFaces(); camera=Camera(store,faces,d)
            app=create_app(store=store,faces=faces,camera=camera); app.testing=True; c=app.test_client()
            self.assertEqual(c.get('/dashboard').status_code,200)
            with c.session_transaction() as s: token=s['csrf']
            browser_token='c'*48
            started=time.monotonic()
            with patch('camera.cv2.VideoCapture',side_effect=AssertionError('browser capture must not open OpenCV camera')):
                response=c.post('/api/start',json={'browser_session':browser_token},headers={'X-CSRF-Token':token})
            elapsed=time.monotonic()-started
            self.assertEqual(response.status_code,200)
            self.assertLess(elapsed,.3)
            encoded=cv2.imencode('.jpg',np.full((96,160,3),100,np.uint8))[1].tobytes()
            uploaded=c.post('/api/camera/frame',data=encoded,headers={'X-CSRF-Token':token,'X-Camera-Session':browser_token,'Content-Type':'image/jpeg'})
            self.assertEqual(uploaded.status_code,202)
            deadline=time.monotonic()+2
            while camera.status()['status']!='Connected' and time.monotonic()<deadline: time.sleep(.02)
            self.assertEqual(camera.status()['status'],'Connected')
            camera.stop()
            camera.thread.join(timeout=3)
            camera.render_thread.join(timeout=3)

    def test_api_remains_responsive_while_face_inference_is_busy(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d); faces=BlockingFaces(); camera=Camera(store,faces,d)
            app=create_app(store=store,faces=faces,camera=camera); app.testing=True; c=app.test_client()
            self.assertEqual(c.get('/dashboard').status_code,200)
            with c.session_transaction() as s: token=s['csrf']
            response=c.post('/api/start',json={'browser_session':'d'*48},headers={'X-CSRF-Token':token})
            self.assertEqual(response.status_code,200)
            frame=cv2.imencode('.jpg',np.zeros((80,120,3),np.uint8))[1].tobytes()
            self.assertEqual(c.post('/api/camera/frame',data=frame,headers={'X-CSRF-Token':token,'X-Camera-Session':'d'*48,'Content-Type':'image/jpeg'}).status_code,202)
            self.assertTrue(faces.entered.wait(2))
            started=time.monotonic()
            status=c.get('/api/status')
            events=c.get('/api/events')
            elapsed=time.monotonic()-started
            self.assertEqual(status.status_code,200)
            self.assertEqual(events.status_code,200)
            self.assertLess(elapsed,.5)
            camera.stop()
            faces.resume.set()
            camera.thread.join(timeout=3)
            camera.render_thread.join(timeout=3)

    def test_delete_all_events_requires_csrf_and_explicit_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d)
            person=store.register('Preserved person',b'portrait',[1.,0.])
            event=store.event('Alert','Keep until confirmed',.4,b'captured alert')
            app=create_app(store=store,faces=FakeFaces(),camera=FakeCamera()); app.testing=True; c=app.test_client()
            self.assertEqual(c.get('/events').status_code,200)
            self.assertEqual(c.post('/api/events/delete-all',json={'confirm':True}).status_code,403)
            with c.session_transaction() as s: token=s['csrf']
            headers={'X-CSRF-Token':token}
            response=c.post('/api/events/delete-all',json={'confirm':False},headers=headers)
            self.assertEqual(response.status_code,400)
            self.assertEqual(len(store.events()),1)
            response=c.post('/api/events/delete-all',json={'confirm':True},headers=headers)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json,{'deleted_count':1,'image_errors':0})
            self.assertEqual(c.get('/api/events').json,[])
            self.assertFalse((store.root/'unregistered'/(event['id']+'.jpg')).exists())
            self.assertEqual(store.persons(private=True)[0]['id'],person['id'])
            self.assertTrue((store.root/'authorized'/(person['id']+'.jpg')).exists())

    def test_registration(self):
        with tempfile.TemporaryDirectory() as d:
            app=create_app(store=Store(d),faces=FakeFaces(),camera=FakeCamera()); app.testing=True; c=app.test_client(); self.assertEqual(c.get('/').status_code,200); self.assertEqual(c.get('/api/persons').status_code,200); self.assertEqual(c.post('/api/stop').status_code,403)
            with c.session_transaction() as s: token=s['csrf']
            h={'X-CSRF-Token':token}; _,jpg=cv2.imencode('.jpg',np.zeros((60,60,3),np.uint8)); r=c.post('/api/persons',data={'name':'Test','consent':'yes','image':(io.BytesIO(jpg.tobytes()),'a.jpg')},headers=h); self.assertEqual(r.status_code,201); p=r.json; self.assertEqual(c.get('/api/persons').json[0]['name'],'Test'); image=c.get('/images/authorized/'+p['id']+'.jpg'); self.assertEqual(image.status_code,200); image.close()
            self.assertEqual(c.post('/api/persons/live/start',json={'name':'Live','consent':True},headers=h).status_code,200); progress=c.post('/api/persons/live/step',json={},headers=h); self.assertEqual(progress.status_code,200); self.assertEqual(progress.json['progress'],1); self.assertEqual(c.post('/api/persons/live/cancel',json={},headers=h).status_code,200)
            self.assertEqual(c.post('/api/persons/'+p['id']+'/remove',headers=h).status_code,200); self.assertEqual(c.get('/api/persons').json,[])
