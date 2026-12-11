import os,secrets,hmac,cv2,numpy as np,sqlite3,ipaddress,time,threading
from pathlib import Path
from urllib.parse import urlsplit
from flask import Flask,request,session,render_template,jsonify,Response,send_from_directory,abort
from storage import Store
from vision import Faces
from camera import Camera
from robot import Robot
from simulation import SimulationController

try:
    import psutil
except Exception:
    psutil = None

ROOT=Path(__file__).resolve().parent

MODE_BADGES={
    'simulation':'SIMULATION',
    'live_camera_sim':'LIVE CAMERA + SIMULATION',
    'hardware':'LIVE HARDWARE',
}


def ensure_default_runtime_settings(store):
    """Initialize Mode 2 + ESP32-CAM 10.100.122.155 defaults on first run without altering existing user settings."""
    with store.connection() as db:
        existing=dict(db.execute('SELECT key,value FROM settings').fetchall())
    if existing:
        return
    store.save_settings({
        'operating_mode':'live_camera_sim',
        'camera_source':'esp32',
        'webcam_index':'0',
        'esp32_ip':'10.100.122.155',
        'esp32_url':'http://10.100.122.155:81/stream',
        'robot_url':'http://10.100.122.155/api/command',
        'objects_enabled':'true',
    })


def _memory_mb():
    if psutil is None:
        return None
    try:
        return round(psutil.Process(os.getpid()).memory_info().rss/(1024*1024),1)
    except Exception:
        return None


def create_app(store=None,faces=None,camera=None,robot=None,sim=None):
    app=Flask(__name__); app.secret_key=os.getenv('APP_SECRET') or secrets.token_hex(32); app.config.update(MAX_CONTENT_LENGTH=8*1024*1024,SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Strict')
    store=store or Store(ROOT/'data'); faces=faces or Faces(ROOT/'models'); camera=camera or Camera(store,faces,ROOT/'models'); robot=robot or Robot()
    sim=sim or SimulationController(store=store,snapshot_provider=camera.get_snapshot)
    saved_settings=store.settings()
    if saved_settings['robot_url'] and hasattr(robot,'set_url'): robot.set_url(saved_settings['robot_url'])
    live_sessions={}
    hw_anomaly_lock=threading.Lock()
    hw_anomaly_state={'recorded':False,'alert_until':0.0,'timestamp':None}

    def current_mode():
        mode=store.settings().get('operating_mode','live_camera_sim')
        return mode if mode in MODE_BADGES else 'live_camera_sim'

    def is_simulation_mode(mode=None):
        return (mode or current_mode()) in ('simulation','live_camera_sim')

    def track_hardware_anomaly(robot_status):
        now=time.monotonic()
        detected=robot_status.get('anomaly_detected')
        supported=bool(robot_status.get('anomaly_supported'))
        with hw_anomaly_lock:
            if supported and detected is True:
                hw_anomaly_state['alert_until']=max(hw_anomaly_state['alert_until'],now+5.0)
                if not hw_anomaly_state['recorded']:
                    hw_anomaly_state['recorded']=True
                    jpeg=camera.get_snapshot()
                    source=robot_status.get('anomaly_source') or 'SHARED GPIO15'
                    ev=store.event('Anomaly detected',f'ANOMALY DETECTED ({source}) [HARDWARE]',None,jpeg)
                    hw_anomaly_state['timestamp']=ev.get('time')
            elif supported and detected is False:
                hw_anomaly_state['recorded']=False
            banner_active=(detected is True) or (now<hw_anomaly_state['alert_until'])
            return {
                'anomaly_supported':supported,
                'anomaly_detected':detected,
                'anomaly_status':robot_status.get('anomaly_status','UNAVAILABLE'),
                'anomaly_banner_status':'ANOMALY DETECTED' if banner_active else (robot_status.get('anomaly_status','UNAVAILABLE') if supported else 'UNAVAILABLE'),
                'anomaly_source':robot_status.get('anomaly_source','UNAVAILABLE'),
                'anomaly_timestamp':hw_anomaly_state['timestamp'],
                'anomaly_alert_active':banner_active,
                'anomaly_alert_remaining_s':max(0.0,round(hw_anomaly_state['alert_until']-now,1)) if banner_active else 0.0,
            }

    # No login: restrict to this computer; retain per-browser CSRF protection.
    @app.before_request
    def guard():
        if request.remote_addr not in ('127.0.0.1','::1') or request.host.split(':')[0] not in ('127.0.0.1','localhost'): abort(403)
        if request.method=='POST':
            if request.headers.get('Origin') not in (None,request.host_url.rstrip('/')): abort(403)
            if not hmac.compare_digest(request.headers.get('X-CSRF-Token',''),session.get('csrf','!')): abort(403)
    @app.after_request
    def privacy(response):
        response.headers['Cache-Control']='no-store'
        response.headers['X-Frame-Options']='DENY'
        response.headers['X-Content-Type-Options']='nosniff'
        return response
    @app.get('/')
    @app.get('/<page>')
    def index(page='dashboard'):
        if page not in ('dashboard','register','persons','events','robot','settings'): abort(404)
        return render_template('index.html',page=page,csrf=session.setdefault('csrf',secrets.token_hex(24)))
    @app.get('/video_feed')
    def video():
        if not camera.stream_ready():
            if not (hasattr(camera,'wait_ready') and camera.status().get('status') in ('Connecting','Connected') and camera.wait_ready(1.5)):
                return jsonify(error='Camera stream is not ready'),409
        return Response(camera.frames(),mimetype='multipart/x-mixed-replace; boundary=frame',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    @app.get('/api/camera/snapshot')
    def snapshot():
        frame=camera.get_snapshot()
        return (Response(frame,mimetype='image/jpeg',headers={'Cache-Control':'no-store'}),200) if frame else (jsonify(error='Start the camera before live registration'),409)
    @app.get('/api/status')
    def status():
        mode=current_mode()
        sim_mode=is_simulation_mode(mode)
        if sim_mode:
            sim_state=sim.state()
            telemetry=sim_state['telemetry']
            anomaly_info={
                'anomaly_supported':True,
                'anomaly_detected':telemetry['anomaly_detected'],
                'anomaly_status':telemetry['anomaly_status'],
                'anomaly_banner_status':telemetry['anomaly_banner_status'],
                'anomaly_source':telemetry['anomaly_source'],
                'anomaly_timestamp':telemetry['anomaly_timestamp'],
                'anomaly_alert_active':telemetry['anomaly_alert_active'],
                'anomaly_alert_remaining_s':telemetry['anomaly_alert_remaining_s'],
                'lcd_lines':telemetry['lcd_lines'],
                'speed_percent':telemetry['speed_percent'],
                'pwm_duty':telemetry['pwm_duty'],
                'simulation_inputs':sim_state['simulation_inputs'],
            }
        else:
            r_status=robot.status()
            anomaly_info=track_hardware_anomaly(r_status)
        return jsonify(camera.status()|{
            'registered':len(store.persons()),
            'alerts':sum(not x['reviewed'] for x in store.events()),
            'operating_mode':mode,
            'mode_badge':MODE_BADGES[mode],
            'is_simulation':sim_mode,
            'memory_mb':_memory_mb(),
        }|anomaly_info)
    @app.post('/api/camera/frame')
    def browser_camera_frame():
        if not request.mimetype or request.mimetype.lower()!='image/jpeg':
            return jsonify(error='Browser camera frames must be JPEG images'),415
        accepted,error=camera.submit_browser_frame(request.get_data(cache=False),request.headers.get('X-Camera-Session',''))
        return (jsonify(accepted=True),202) if accepted else (jsonify(error=error),409 if 'session' in error.lower() else 400)
    @app.route('/api/settings',methods=['GET','POST'])
    def settings():
        if request.method=='GET':
            values=store.settings()
            if not values['robot_url']: values['robot_url']=getattr(robot,'url','')
            if not values['esp32_ip']:
                camera_host=urlsplit(values['esp32_url']).hostname if values['esp32_url'] else None
                robot_host=urlsplit(values['robot_url']).hostname if values['robot_url'] else None
                if camera_host and (not robot_host or camera_host==robot_host): values['esp32_ip']=camera_host
            values['mode_badge']=MODE_BADGES.get(values.get('operating_mode','live_camera_sim'),'LIVE CAMERA + SIMULATION')
            values['hardware_connected']=bool(robot.status().get('connected'))
            return jsonify(values)
        body=request.get_json() or {}
        previous=store.settings()
        operating_mode=str(body.get('operating_mode',previous.get('operating_mode','live_camera_sim'))).strip()
        if operating_mode not in MODE_BADGES:
            return jsonify(error='Choose a valid operating mode (simulation, live_camera_sim, or hardware)'),400
        camera_source=body.get('camera_source',previous.get('camera_source','webcam'))
        webcam_index=str(body.get('webcam_index',previous.get('webcam_index','0'))).strip()
        esp32_url=str(body.get('esp32_url',previous['esp32_url'])).strip()
        robot_url=str(body.get('robot_url',previous['robot_url'])).strip()
        esp32_ip=str(body.get('esp32_ip',previous['esp32_ip'])).strip()
        # Accept the simple IPv4 address used by the Settings form as well as
        # the legacy explicit esp32_ip field and full stream URLs.
        if esp32_url and '://' not in esp32_url:
            try:
                address=ipaddress.ip_address(esp32_url)
                if address.version != 4: raise ValueError
                esp32_ip=str(address)
                esp32_url=f'http://{address}:81/stream'
            except ValueError:
                return jsonify(error='Enter a valid ESP32 IPv4 address or HTTP(S) streaming URL'),400
        if esp32_ip:
            try:
                address=ipaddress.ip_address(esp32_ip)
                if address.version != 4: raise ValueError
            except ValueError: return jsonify(error='Enter a valid ESP32 IPv4 address'),400
            esp32_url=esp32_url or f'http://{esp32_ip}:81/stream'
            robot_url=robot_url or f'http://{esp32_ip}/api/command'
        objects_enabled=body.get('objects_enabled',previous.get('objects_enabled',False))
        if isinstance(objects_enabled,str): objects_enabled=objects_enabled.lower()=='true'
        if camera_source not in ('webcam','esp32','simulated'): return jsonify(error='Choose Simulated Camera, Laptop Webcam, or ESP32-CAM'),400
        if not webcam_index.isdecimal(): return jsonify(error='Enter a valid webcam index'),400
        if not isinstance(objects_enabled,bool): return jsonify(error='Object detection setting must be on or off'),400
        for label,value in (('ESP32-CAM',esp32_url),('Robot Controller',robot_url)):
            if value:
                parsed=urlsplit(value)
                if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:
                    return jsonify(error=f'Enter a valid HTTP or HTTPS {label} URL'),400
        model_paths={}
        for field,label in (('hazard_model_path','hazard detection'),('pose_model_path','pose estimation')):
            value=str(body.get(field,previous.get(field,''))).strip()
            if value and (Path(value).name!=value or not value.lower().endswith(('.pt','.onnx'))):
                return jsonify(error=f'Enter a model filename from the project models folder for {label}'),400
            model_paths[field]=value
        values={'operating_mode':operating_mode,'camera_source':camera_source,'webcam_index':webcam_index,'esp32_url':esp32_url,'esp32_ip':esp32_ip,'robot_url':robot_url,'objects_enabled':str(objects_enabled).lower(),**model_paths}
        store.save_settings(values)
        if hasattr(robot,'set_url'): robot.set_url(robot_url)
        if operating_mode!='hardware' and hasattr(robot,'disconnect'):
            robot.disconnect()
        values['objects_enabled']=values['objects_enabled']=='true'
        values['mode_badge']=MODE_BADGES[operating_mode]
        values['hardware_connected']=bool(robot.status().get('connected'))
        return jsonify(saved=True,settings=values)
    @app.post('/api/robot/test')
    def robot_test():
        try:
            result=robot.test_connection()
            return (jsonify(result),200) if result.get('reachable') else (jsonify(result|{'error':result.get('error') or 'Controller telemetry is unavailable'}),409)
        except Exception as e: return jsonify(error=f'Robot controller connection failed: {e}'),502
    @app.post('/api/robot/connect')
    def robot_connect():
        result=robot.connect()
        if result.get('connected'):
            store.save_settings({'operating_mode':'hardware'})
            return jsonify(result|{'operating_mode':'hardware','mode_badge':MODE_BADGES['hardware']}),200
        return jsonify(result|{'operating_mode':current_mode(),'mode_badge':MODE_BADGES[current_mode()]}),409
    @app.post('/api/robot/disconnect')
    def robot_disconnect():
        result=robot.disconnect()
        if current_mode()=='hardware':
            store.save_settings({'operating_mode':'live_camera_sim'})
        mode=current_mode()
        return jsonify(result|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode]})
    @app.get('/api/telemetry')
    def telemetry():
        mode=current_mode()
        if is_simulation_mode(mode):
            sim_state=sim.state()
            return jsonify(sim_state['telemetry']|{
                'configured':True,
                'connected':False,
                'sim_connected':sim_state['sim_connected'],
                'reachable':sim_state['reachable'],
                'error':sim_state['error'],
                'safety_ready':sim_state['safety_ready'],
                'manual_available':sim_state['manual_available'],
                'autonomous_available':sim_state['autonomous_available'],
                'operating_mode':mode,
                'mode_badge':MODE_BADGES[mode],
                'is_simulation':True,
            })
        result=robot.refresh_telemetry() if getattr(robot,'enabled',False) and getattr(robot,'url','') else robot.status()
        hardware=result.get('telemetry') or {}
        anomaly=track_hardware_anomaly(result)
        return jsonify(hardware|anomaly|{key:result.get(key) for key in ('configured','connected','reachable','error','safety_ready','manual_available','autonomous_available','camera_only_firmware')}|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':False,'simulated':False})
    @app.get('/api/simulation')
    def simulation_get():
        mode=current_mode()
        return jsonify(sim.state()|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':is_simulation_mode(mode)})
    @app.post('/api/simulation')
    def simulation_update():
        mode=current_mode()
        if not is_simulation_mode(mode):
            return jsonify(error='Simulation controls are disabled in Live Hardware mode'),409
        body=request.get_json() or {}
        allowed={'temp_anomaly','metal_detected','distance_cm','ultrasonic_failed','connection_failed','lcd_available','buzzer_enabled'}
        updates={k:v for k,v in body.items() if k in allowed}
        try:
            if 'speed_percent' in body:
                sim.set_speed(body.get('speed_percent'))
            state=sim.update_inputs(**updates)
            return jsonify(state|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':True})
        except ValueError as e:
            return jsonify(error=str(e)),400
    @app.post('/api/robot/speed')
    def robot_speed():
        mode=current_mode()
        body=request.get_json() or {}
        speed_percent=body.get('speed_percent')
        max_auto_turn=body.get('max_auto_turn_speed_percent')
        if is_simulation_mode(mode):
            try:
                state=sim.set_speed(speed_percent,max_auto_turn_speed=max_auto_turn)
                return jsonify(state|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':True})
            except ValueError as e:
                return jsonify(error=str(e)),400
        try:
            if hasattr(robot,'touch_control_client'): robot.touch_control_client()
            result=robot.set_speed(speed_percent)
            anomaly=track_hardware_anomaly(result)
            return jsonify(result|anomaly|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':False})
        except ValueError as e:
            return jsonify(error=str(e)),400
        except Exception as e:
            return jsonify(error=str(e)),409
    @app.post('/api/simulation/reset')
    def simulation_reset():
        mode=current_mode()
        if not is_simulation_mode(mode):
            return jsonify(error='Simulation controls are disabled in Live Hardware mode'),409
        state=sim.reset()
        return jsonify(state|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':True})
    @app.get('/api/diagnostics')
    def diagnostics():
        mode=current_mode()
        s=store.settings()
        cam=camera.status()
        rob=sim.state() if is_simulation_mode(mode) else robot.status()
        return jsonify({
            'operating_mode':mode,
            'mode_badge':MODE_BADGES[mode],
            'settings':s,
            'camera':cam,
            'robot':rob,
            'memory_mb':_memory_mb(),
            'counts':{'persons':len(store.persons()),'events':len(store.events())},
        })
    @app.post('/api/view')
    def set_view():
        try: return jsonify(view=camera.set_view((request.get_json() or {}).get('view')))
        except ValueError as e: return jsonify(error=str(e)),400
    @app.post('/api/display_size')
    def set_display_size():
        if not hasattr(camera,'set_display_size'):
            return jsonify(display_size=(request.get_json() or {}).get('display_size','fit'))
        try: return jsonify(display_size=camera.set_display_size((request.get_json() or {}).get('display_size')))
        except ValueError as e: return jsonify(error=str(e)),400
    @app.post('/api/start')
    def start():
        body=request.get_json() or {}; settings=store.settings()
        source_type=settings['camera_source']
        objects=bool(body.get('objects',settings['objects_enabled']))
        if source_type=='simulated':
            started=camera.start('simulated',objects)
        elif source_type=='esp32':
            source=settings['esp32_url']
            if not source: return jsonify(error='Add the ESP32-CAM streaming URL in Settings before starting the camera'),400
            started=camera.start(source,objects)
        else:
            browser_session=str(body.get('browser_session',''))
            if len(browser_session)<24: return jsonify(error='Browser webcam permission and a valid camera session are required'),400
            started=camera.start_browser(objects,browser_session)
        if not started:
            state=camera.status()
            return jsonify(started=False,error=state.get('error') or 'Camera is already running or stopping',status=state.get('status')),409
        return jsonify(started=True,status='Connecting')
    @app.post('/api/camera/reconnect')
    def reconnect_camera():
        body=request.get_json() or {}; settings=store.settings()
        source_type=settings['camera_source']
        objects=bool(body.get('objects',settings['objects_enabled']))
        if source_type=='simulated':
            started=camera.reconnect('simulated',objects)
        elif source_type=='esp32':
            source=settings['esp32_url']
            if not source: return jsonify(error='Add the ESP32-CAM streaming URL in Settings before starting the camera'),400
            started=camera.reconnect(source,objects)
        else:
            return jsonify(error='Use Stop and Start camera to restart browser webcam capture'),400
        if not started:
            state=camera.status()
            return jsonify(started=False,error=state.get('error') or 'Camera could not reconnect',status=state.get('status')),409
        return jsonify(started=True,status='Connecting')
    @app.post('/api/stop')
    def stop():
        stopped=camera.stop()
        if stopped is False:
            state=camera.status()
            return jsonify(ok=False,error=state.get('error') or 'Camera did not stop cleanly'),409
        return jsonify(ok=True,status='Disconnected')
    @app.route('/api/persons',methods=['GET','POST'])
    def persons():
        if request.method=='GET': return jsonify(store.persons())
        name=request.form.get('name','').strip(); image=request.files.get('image')
        if not name or len(name)>60 or not image or request.form.get('consent')!='yes': return jsonify(error='Name, photo and consent required'),400
        if not image.filename.lower().endswith(('.jpg','.jpeg','.png')): return jsonify(error='Choose a JPG or PNG image'),400
        try:
            frame=cv2.imdecode(np.frombuffer(image.read(),np.uint8),cv2.IMREAD_COLOR)
            if frame is None or frame.size>24_000_000: raise ValueError('Invalid image or image too large')
            result=faces.extract(frame)
            if len(result)!=1: raise ValueError('Upload exactly one clear face, looking toward the camera')
            ok,jpg=cv2.imencode('.jpg',frame)
            if not ok: raise ValueError('Cannot encode image')
            valid,reason=faces.quality(frame,result[0][0])
            if not valid: raise ValueError(reason)
            return jsonify(store.register(name,jpg.tobytes(),result[0][1].tolist())),201
        except Exception as e: return jsonify(error=str(e)),400
    @app.post('/api/persons/live/start')
    def live_start():
        body=request.get_json() or {}; name=str(body.get('name','')).strip()
        if not name or len(name)>60 or body.get('consent') is not True: return jsonify(error='Name and explicit consent are required'),400
        if camera.status().get('status')!='Connected': return jsonify(error='Start the live camera from the dashboard first'),409
        live_sessions[session['csrf']]={'name':name,'features':[],'images':[],'last':0}
        return jsonify(started=True,total=8)
    @app.post('/api/persons/live/step')
    def live_step():
        state=live_sessions.get(session.get('csrf'))
        if not state: return jsonify(error='Start registration first'),409
        now=__import__('time').monotonic()
        if now-state['last']<.35: return jsonify(progress=len(state['features']),total=8,skipped='Hold still while the camera samples frames')
        state['last']=now; raw=camera.get_snapshot()
        if not raw: return jsonify(error='Camera frame is not available'),409
        frame=cv2.imdecode(np.frombuffer(raw,np.uint8),cv2.IMREAD_COLOR); found=faces.extract(frame)
        if len(found)!=1: return jsonify(progress=len(state['features']),total=8,skipped='Keep exactly one face in view')
        valid,reason=faces.quality(frame,found[0][0])
        if not valid: return jsonify(progress=len(state['features']),total=8,skipped=reason)
        feature=found[0][1]; vector=feature/(np.linalg.norm(feature)+1e-12)
        if any(float(np.dot(vector,f/(np.linalg.norm(f)+1e-12)))>.995 for f in state['features']): return jsonify(progress=len(state['features']),total=8,skipped='Turn your head slightly for a different view')
        state['features'].append(feature.tolist()); state['images'].append(raw)
        progress=len(state['features'])
        if progress>=8:
            # Use the best (latest accepted) frame for the gallery thumbnail.
            result=store.register(state['name'],state['images'][-1],state['features'][0],state['features'])
            live_sessions.pop(session['csrf'],None)
            return jsonify(progress=8,total=8,complete=True,person=result),201
        return jsonify(progress=progress,total=8,skipped='')
    @app.post('/api/persons/live/cancel')
    def live_cancel(): live_sessions.pop(session.get('csrf'),None); return jsonify(ok=True)
    @app.post('/api/persons/<ident>/remove')
    def remove(ident): return (jsonify(ok=True),200) if store.remove(ident) else (jsonify(error='Not found'),404)
    @app.get('/api/events')
    def events(): return jsonify(store.events())
    @app.post('/api/events/delete-all')
    def delete_all_events():
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or body.get('confirm') is not True:
            return jsonify(error='Explicit confirmation is required to delete all detection records'),400
        try:
            result=store.delete_all_events()
        except sqlite3.Error:
            app.logger.exception('Unable to delete all detection records')
            return jsonify(error='Unable to delete detection records. Please try again.'),500
        if result['image_errors']:
            app.logger.error('Deleted %s alert records but failed to remove %s captured images',result['deleted_count'],len(result['image_errors']))
        return jsonify(deleted_count=result['deleted_count'],image_errors=len(result['image_errors']))
    @app.post('/api/events/<ident>/review')
    def review(ident): return (jsonify(ok=True),200) if store.review(ident) else (jsonify(error='Not found'),404)
    @app.post('/api/events/<ident>/delete')
    def delete_event(ident): return (jsonify(ok=True),200) if store.delete_event(ident) else (jsonify(error='Not found'),404)
    @app.get('/images/<kind>/<ident>.jpg')
    def image(kind,ident):
        if kind not in ('authorized','unregistered') or len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident): abort(404)
        response=send_from_directory(store.root/kind,ident+'.jpg'); response.headers['Cache-Control']='no-store'; return response
    @app.get('/api/robot')
    def robot_status():
        mode=current_mode()
        if is_simulation_mode(mode):
            return jsonify(sim.state()|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':True})
        if hasattr(robot,'touch_control_client'): robot.touch_control_client()
        result=robot.refresh_telemetry() if getattr(robot,'enabled',False) and getattr(robot,'url','') else robot.status()
        anomaly=track_hardware_anomaly(result)
        return jsonify(result|anomaly|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':False})
    @app.post('/api/robot')
    def robot_command():
        mode=current_mode()
        cmd=(request.get_json() or {}).get('command')
        if is_simulation_mode(mode):
            try:
                return jsonify(sim.command(cmd)|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':True})
            except ValueError as e: return jsonify(error=str(e)),400
            except Exception as e: return jsonify(error=str(e)),409
        try:
            if hasattr(robot,'touch_control_client'): robot.touch_control_client()
            result=robot.command(cmd)
            anomaly=track_hardware_anomaly(result)
            return jsonify(result|anomaly|{'operating_mode':mode,'mode_badge':MODE_BADGES[mode],'is_simulation':False})
        except Exception as e: return jsonify(error=str(e)),400
    return app


if __name__=='__main__':
    try:
        port=int(os.getenv('APP_PORT','5100'))
    except ValueError as error:
        raise SystemExit('APP_PORT must be a number between 1 and 65535') from error
    if not 1<=port<=65535:
        raise SystemExit('APP_PORT must be a number between 1 and 65535')
    ensure_default_runtime_settings(Store(ROOT/'data'))
    store=Store(ROOT/'data'); faces=Faces(ROOT/'models'); camera=Camera(store,faces,ROOT/'models')
    camera.warmup_async(objects=store.settings().get('objects_enabled',True))
    try:
        create_app(store=store,faces=faces,camera=camera).run(host='127.0.0.1',port=port,threaded=True,debug=False,use_reloader=False)
    except OSError as error:
        raise SystemExit(f'Unable to start the Flask server on 127.0.0.1:{port}: {error}. Check for another server using this port or set APP_PORT.') from error
