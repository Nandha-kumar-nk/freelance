"""Local SQLite storage. Images are files, biometric vectors are JSON text in SQLite."""
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3, json, threading, uuid

class Store:
    def __init__(self, root):
        self.root=Path(root); self.lock=threading.RLock()
        for name in ('authorized','unregistered'):
            (self.root/name).mkdir(parents=True,exist_ok=True)
        self.db=self.root/'surveillance.db'
        with self.connection() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS persons (
              id TEXT PRIMARY KEY, name TEXT NOT NULL, feature TEXT NOT NULL, time TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS person_embeddings (
              id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
              feature TEXT NOT NULL, time TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
              id TEXT PRIMARY KEY, category TEXT NOT NULL, detail TEXT NOT NULL,
              score REAL, time TEXT NOT NULL, image INTEGER NOT NULL CHECK(image IN (0,1)),
              reviewed INTEGER NOT NULL DEFAULT 0 CHECK(reviewed IN (0,1)));
            CREATE TABLE IF NOT EXISTS settings (
              key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_time ON events(time DESC);
            ''')
            # Preserve the original feature column and copy it once into the multi-sample gallery.
            db.execute('INSERT INTO person_embeddings(person_id,feature,time) SELECT id,feature,time FROM persons WHERE NOT EXISTS (SELECT 1 FROM person_embeddings e WHERE e.person_id=persons.id)')
            db.execute('PRAGMA foreign_keys=ON')
            try:
                db.execute('PRAGMA journal_mode=WAL')
            except sqlite3.Error:
                pass
    def settings(self):
        with self.connection() as db:
            values=dict(db.execute('SELECT key,value FROM settings').fetchall())
        return {
            'operating_mode':values.get('operating_mode','live_camera_sim'),
            'camera_source':values.get('camera_source','webcam'),
            'webcam_index':values.get('webcam_index','0'),
            'esp32_url':values.get('esp32_url',''),
            'esp32_ip':values.get('esp32_ip',''),
            'robot_url':values.get('robot_url',''),
            'objects_enabled':values.get('objects_enabled','false')=='true',
            'hazard_model_path':values.get('hazard_model_path',''),
            'pose_model_path':values.get('pose_model_path',''),
        }
    def save_settings(self,values):
        with self.connection() as db:
            db.executemany(
                'INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                values.items())
    @contextmanager
    def connection(self):
        with self.lock:
            db=sqlite3.connect(self.db,timeout=15,check_same_thread=False); db.row_factory=sqlite3.Row
            db.execute('PRAGMA busy_timeout=5000')
            try:
                with db: yield db
            finally: db.close()
    def persons(self,private=False):
        with self.connection() as db:
            rows=[dict(r) for r in db.execute('SELECT id,name,time,feature FROM persons ORDER BY time DESC')]
        if private:
            for r in rows:
                r['feature']=json.loads(r['feature'])
                with self.connection() as db: extra=[json.loads(x[0]) for x in db.execute('SELECT feature FROM person_embeddings WHERE person_id=? ORDER BY id',(r['id'],))]
                r['features']=extra or [r['feature']]
        else:
            for r in rows: r.pop('feature',None)
        return rows
    def register(self,name,jpeg,feature,features=None):
        ident=uuid.uuid4().hex; stamp=datetime.now(timezone.utc).isoformat(); p=self.root/'authorized'/f'{ident}.jpg'
        features=features or [feature]
        with self.lock:
            p.write_bytes(jpeg)
            try:
                with self.connection() as db:
                    db.execute('INSERT INTO persons VALUES (?,?,?,?)',(ident,name,json.dumps(feature),stamp))
                    db.executemany('INSERT INTO person_embeddings(person_id,feature,time) VALUES (?,?,?)',[(ident,json.dumps(v),stamp) for v in features])
            except Exception: p.unlink(missing_ok=True); raise
        return {'id':ident,'name':name,'time':stamp}
    def add_embeddings(self,ident,features):
        stamp=datetime.now(timezone.utc).isoformat()
        with self.connection() as db:
            if not db.execute('SELECT 1 FROM persons WHERE id=?',(ident,)).fetchone(): return False
            db.executemany('INSERT INTO person_embeddings(person_id,feature,time) VALUES (?,?,?)',[(ident,json.dumps(v),stamp) for v in features])
        return True
    def remove(self,ident):
        with self.lock:
            with self.connection() as db:
                db.execute('DELETE FROM person_embeddings WHERE person_id=?',(ident,)); changed=db.execute('DELETE FROM persons WHERE id=?',(ident,)).rowcount
            if changed: (self.root/'authorized'/f'{ident}.jpg').unlink(missing_ok=True)
            return bool(changed)
    def events(self):
        with self.connection() as db: rows=[dict(r) for r in db.execute('SELECT * FROM events ORDER BY time DESC')]
        for r in rows: r['image']=bool(r['image']); r['reviewed']=bool(r['reviewed'])
        return rows
    def event(self,category,detail,score=None,jpeg=None):
        ident=uuid.uuid4().hex; stamp=datetime.now(timezone.utc).isoformat(); p=self.root/'unregistered'/f'{ident}.jpg'
        with self.lock:
            if jpeg is not None: p.write_bytes(jpeg)
            try:
                with self.connection() as db:
                    db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,0)',(ident,category,detail,score,stamp,int(jpeg is not None)))
                    expired=[r['id'] for r in db.execute('SELECT id FROM events ORDER BY time DESC LIMIT -1 OFFSET 500')]
                    db.executemany('DELETE FROM events WHERE id=?',[(x,) for x in expired])
            except Exception: p.unlink(missing_ok=True); raise
            for x in expired: (self.root/'unregistered'/f'{x}.jpg').unlink(missing_ok=True)
        return {'id':ident,'category':category,'detail':detail,'score':score,'time':stamp,'image':jpeg is not None,'reviewed':False}
    def review(self,ident):
        with self.connection() as db: return bool(db.execute('UPDATE events SET reviewed=1 WHERE id=?',(ident,)).rowcount)
    def delete_event(self,ident):
        with self.lock:
            with self.connection() as db: changed=db.execute('DELETE FROM events WHERE id=?',(ident,)).rowcount
            if changed: (self.root/'unregistered'/f'{ident}.jpg').unlink(missing_ok=True)
            return bool(changed)
    def delete_all_events(self):
        with self.lock:
            with self.connection() as db:
                identifiers=[row[0] for row in db.execute('SELECT id FROM events')]
                db.execute('DELETE FROM events')
            image_errors=[]
            image_root=(self.root/'unregistered').resolve()
            for ident in identifiers:
                if not isinstance(ident,str) or len(ident)!=32 or any(char not in '0123456789abcdef' for char in ident):
                    image_errors.append(str(ident))
                    continue
                image_path=image_root/(ident+'.jpg')
                if image_path.parent!=image_root: 
                    image_errors.append(ident)
                    continue
                try:
                    image_path.unlink(missing_ok=True)
                except OSError:
                    image_errors.append(ident)
            return {'deleted_count':len(identifiers),'image_errors':image_errors}
