import os,secrets,hmac,cv2,numpy as np,sqlite3,ipaddress
from pathlib import Path
from urllib.parse import urlsplit
from flask import Flask,request,session,render_template,jsonify,Response,send_from_directory,abort
from storage import Store
from vision import Faces
from camera import Camera
from robot import Robot
ROOT=Path(__file__).resolve().parent

def create_app(store=None,faces=None,camera=None,robot=None):
    app=Flask(__name__); app.secret_key=os.getenv('APP_SECRET') or secrets.token_hex(32); app.config.update(MAX_CONTENT_LENGTH=8*1024*1024,SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Strict')
    store=store or Store(ROOT/'data'); faces=faces or Faces(ROOT/'models'); camera=camera or Camera(store,faces,ROOT/'models'); robot=robot or Robot()
    saved_settings=store.settings()
    if saved_settings['robot_url'] and hasattr(robot,'set_url'): robot.set_url(saved_settings['robot_url'])
    live_sessions={}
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
        if not camera.stream_ready(): return jsonify(error='Camera stream is not ready'),409
        return Response(camera.frames(),mimetype='multipart/x-mixed-replace; boundary=frame',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    @app.get('/api/camera/snapshot')
    def snapshot():
        frame=camera.get_snapshot()
        return (Response(frame,mimetype='image/jpeg',headers={'Cache-Control':'no-store'}),200) if frame else (jsonify(error='Start the camera before live registration'),409)
    @app.get('/api/status')
    def status(): return jsonify(camera.status()|{'registered':len(store.persons()),'alerts':sum(not x['reviewed'] for x in store.events())})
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
            return jsonify(values)
        body=request.get_json() or {}
        camera_source=body.get('camera_source','webcam')
        webcam_index=str(body.get('webcam_index','0')).strip()
        previous=store.settings()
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
        objects_enabled=body.get('objects_enabled',str(previous.get('objects_enabled','false')).lower()=='true')
        if camera_source not in ('webcam','esp32'): return jsonify(error='Choose Laptop Webcam or ESP32-CAM'),400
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
        values={'camera_source':camera_source,'webcam_index':webcam_index,'esp32_url':esp32_url,'esp32_ip':esp32_ip,'robot_url':robot_url,'objects_enabled':str(objects_enabled).lower(),**model_paths}
        store.save_settings(values)
        if hasattr(robot,'set_url'): robot.set_url(robot_url)
        values['objects_enabled']=values['objects_enabled']=='true'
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
        return (jsonify(result),200) if result.get('connected') else (jsonify(result),409)
    @app.post('/api/robot/disconnect')
    def robot_disconnect():
        return jsonify(robot.disconnect())
    @app.get('/api/telemetry')
    def telemetry():
        result=robot.refresh_telemetry() if getattr(robot,'enabled',False) and getattr(robot,'url','') else robot.status()
        hardware=result.get('telemetry') or {}
        return jsonify(hardware|{key:result.get(key) for key in ('configured','connected','reachable','error','safety_ready','manual_available','autonomous_available')})
    @app.post('/api/view')
    def set_view():
        try: return jsonify(view=camera.set_view((request.get_json() or {}).get('view')))
        except ValueError as e: return jsonify(error=str(e)),400
    @app.post('/api/start')
    def start():
        body=request.get_json() or {}; settings=store.settings()
        source_type=settings['camera_source']
        if source_type=='esp32':
            source=settings['esp32_url']
            if not source: return jsonify(error='Add the ESP32-CAM streaming URL in Settings before starting the camera'),400
            started=camera.start(source,bool(body.get('objects',settings['objects_enabled'])))
        else:
            browser_session=str(body.get('browser_session',''))
            if len(browser_session)<24: return jsonify(error='Browser webcam permission and a valid camera session are required'),400
            started=camera.start_browser(bool(body.get('objects',settings['objects_enabled'])),browser_session)
        if not started:
            state=camera.status()
            return jsonify(started=False,error=state.get('error') or 'Camera is already running or stopping',status=state.get('status')),409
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
        if hasattr(robot,'touch_control_client'): robot.touch_control_client()
        result=robot.refresh_telemetry() if getattr(robot,'enabled',False) and getattr(robot,'url','') else robot.status()
        return jsonify(result)
    @app.post('/api/robot')
    def robot_command():
        try:
            if hasattr(robot,'touch_control_client'): robot.touch_control_client()
            return jsonify(robot.command((request.get_json() or {}).get('command')))
        except Exception as e: return jsonify(error=str(e)),400
    return app
if __name__=='__main__':
    try:
        port=int(os.getenv('APP_PORT','5100'))
    except ValueError as error:
        raise SystemExit('APP_PORT must be a number between 1 and 65535') from error
    if not 1<=port<=65535:
        raise SystemExit('APP_PORT must be a number between 1 and 65535')
    try:
        create_app().run(host='127.0.0.1',port=port,threaded=True,debug=False,use_reloader=False)
    except OSError as error:
        raise SystemExit(f'Unable to start the Flask server on 127.0.0.1:{port}: {error}. Check for another server using this port or set APP_PORT.') from error
