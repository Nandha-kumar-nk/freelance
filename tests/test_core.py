import tempfile, unittest, os
import numpy as np
from pathlib import Path
from unittest.mock import patch
from storage import Store
from robot import Robot
from vision import Faces
class Tests(unittest.TestCase):
    def test_store(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(d); p=s.register('Test',b'jpeg',[1.,2.]); self.assertNotIn('feature',s.persons()[0]); self.assertEqual(Store(d).persons(private=True)[0]['feature'],[1.,2.]); self.assertTrue(s.remove(p['id'])); self.assertFalse(s.persons()); self.assertFalse((Path(d)/'authorized'/ (p['id']+'.jpg')).exists())
    def test_event(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(d); e=s.event('Not registered','Review',.2,b'jpeg'); self.assertTrue(Store(d).events()[0]['image']); self.assertTrue(s.review(e['id'])); self.assertTrue(s.events()[0]['reviewed'])
    def test_delete_all_events_preserves_person_data_and_unrelated_images(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(d)
            person=s.register('Keep this person',b'portrait',[1.,0.])
            first=s.event('Alert','Reviewed alert',.2,b'first image')
            second=s.event('Alert','Unreviewed alert',.3,b'second image')
            s.review(first['id'])
            unrelated=s.root/'unregistered'/'unrelated.jpg'
            unrelated.write_bytes(b'not linked to an alert')

            result=s.delete_all_events()

            self.assertEqual(result,{'deleted_count':2,'image_errors':[]})
            self.assertEqual(s.events(),[])
            self.assertFalse((s.root/'unregistered'/(first['id']+'.jpg')).exists())
            self.assertFalse((s.root/'unregistered'/(second['id']+'.jpg')).exists())
            self.assertTrue(unrelated.exists())
            self.assertEqual(s.persons(private=True)[0]['id'],person['id'])
            self.assertEqual(s.persons(private=True)[0]['features'],[[1.,0.]])
            self.assertTrue((s.root/'authorized'/(person['id']+'.jpg')).exists())
    def test_robot(self):
        r=Robot(); r.url=''; self.assertFalse(r.status()['connected']); self.assertRaisesRegex(RuntimeError,'Configure the controller',r.command,'forward'); r.close()
    def test_robot_connection_and_stop_override(self):
        class Acknowledged:
            def __init__(self, payload): self.payload=payload
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,*args): return self.payload
        robot=Robot(); robot.url='http://controller.example'
        telemetry={'camera_ready':True,'network_ready':True,'video_recent':True,'distance_cm':100,'mode':'manual','movement':'stop','emergency':False,'temperature_status':'DISABLED','lcd_ready':True,'status':'STOPPED','last_command':'stop','frames_sent':10,'auto_available':True,'control_revision':7}
        def response(req,timeout):
            if req.get_method()=='GET': return Acknowledged(__import__('json').dumps(telemetry).encode())
            body=__import__('json').loads(req.data)
            if body['command']=='autonomous': return Acknowledged(b'{"ok":true,"mode":"autonomous","movement":"stop","emergency":false,"control_revision":8}')
            if body['command']=='manual': return Acknowledged(b'{"ok":true,"mode":"manual","movement":"stop","emergency":false,"control_revision":9}')
            if body['command']=='forward': return Acknowledged(b'{"ok":true,"mode":"manual","movement":"forward","emergency":false,"control_revision":10}')
            return Acknowledged(b'{"ok":true,"mode":"manual","movement":"stop","emergency":false,"control_revision":11}')
        with patch('robot.urllib.request.urlopen',side_effect=response) as request:
            self.assertRaisesRegex(RuntimeError,'Connect hardware explicitly',robot.command,'forward')
            self.assertFalse(robot.test_connection()['connected'])
            self.assertTrue(robot.connect()['connected'])
            robot.command('autonomous')
            self.assertRaises(ValueError,robot.command,'left')
            robot.command('manual')
            robot.command('forward')
            self.assertEqual(robot.command('stop')['last'],'stop')
            commands=[call.args[0].data for call in request.call_args_list if call.args[0].data]
            self.assertEqual(__import__('json').loads(commands[0])['expected_revision'],7)
            self.assertEqual(__import__('json').loads(commands[0])['command'],'autonomous')
            forward=__import__('json').loads(commands[2])
            self.assertTrue(forward['continuous'])
            self.assertEqual(forward['duration_ms'],500)
            self.assertEqual(forward['expected_revision'],9)
        self.assertEqual(len(commands),4)
    def test_explicit_disconnect_sends_safe_stop_and_disables_polling(self):
        class Acknowledged:
            def __init__(self, payload): self.payload=payload
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,*args): return self.payload
        import json
        telemetry={'camera_ready':True,'network_ready':True,'video_recent':True,'distance_cm':100,'mode':'manual','movement':'stop','emergency':False,'temperature_status':'DISABLED','lcd_ready':True,'status':'STOPPED','last_command':'stop','frames_sent':10,'auto_available':True,'control_revision':7}
        robot=Robot(); robot.set_url('http://controller.example/api/command')
        with patch('robot.urllib.request.urlopen',side_effect=lambda req,timeout: Acknowledged(json.dumps(telemetry).encode()) if req.get_method()=='GET' else Acknowledged(b'{"ok":true}')) as request:
            self.assertTrue(robot.connect()['connected'])
            self.assertTrue(robot.disconnect()['configured'])
            self.assertFalse(robot.status()['connected'])
            self.assertEqual(request.call_count,2)
            stop=json.loads(request.call_args_list[-1].args[0].data)
            self.assertEqual(stop,{'command':'stop','duration_ms':0})
            self.assertFalse(robot.refresh_telemetry()['connected'])
            self.assertEqual(request.call_count,2)
        robot.close()
    def test_legacy_migration_and_multi_embedding_gallery(self):
        with tempfile.TemporaryDirectory() as d:
            import sqlite3, json
            db=sqlite3.connect(Path(d)/'surveillance.db'); db.execute('CREATE TABLE persons(id TEXT PRIMARY KEY,name TEXT NOT NULL,feature TEXT NOT NULL,time TEXT NOT NULL)'); db.execute('INSERT INTO persons VALUES(?,?,?,?)',('legacy','Legacy',json.dumps([1.,0.]),'2025-01-01T00:00:00+00:00')); db.commit(); db.close()
            s=Store(d); p=s.persons(private=True)[0]; self.assertEqual(p['features'],[[1.,0.]])
            self.assertTrue(s.add_embeddings('legacy',[[0.,1.]])); self.assertEqual(len(s.persons(private=True)[0]['features']),2)
            f=Faces.__new__(Faces); name,score,decision=f.match(np.array([0.,1.]),s.persons(private=True)); self.assertEqual((name,decision),('Legacy','authorized')); self.assertAlmostEqual(score,1.)
