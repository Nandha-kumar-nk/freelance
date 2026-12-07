import cv2, numpy as np, threading
from pathlib import Path
import os
class Faces:
    def __init__(self, models):
        self.lock=threading.RLock(); self.models=Path(models); self.detector=None; self.recognizer=None
    def load(self):
        if self.detector is None:
            d=self.models/'face_detection_yunet_2023mar.onnx'; r=self.models/'face_recognition_sface_2021dec.onnx'
            if not d.is_file() or not r.is_file(): raise RuntimeError('Face models missing. Run python setup_models.py --face')
            detector=cv2.FaceDetectorYN.create(str(d),'',(320,320),float(os.getenv('FACE_DETECT_CONFIDENCE','0.85')),.3,5000)
            recognizer=cv2.FaceRecognizerSF.create(str(r),''); self.detector=detector; self.recognizer=recognizer
    def detect(self, frame):
        with self.lock:
            self.load(); h,w=frame.shape[:2]; self.detector.setInputSize((w,h)); _,faces=self.detector.detect(frame)
            out=[]
            if faces is not None:
                for f in faces:
                    x,y,a,b=map(int,f[:4]); box=(max(0,x),max(0,y),min(w,x+a),min(h,y+b))
                    if box[2]-box[0]<45 or box[3]-box[1]<45: continue
                    out.append((box,f.copy()))
            return out
    def feature(self, frame, face):
        with self.lock:
            self.load()
            return self.recognizer.feature(self.recognizer.alignCrop(frame,face)).reshape(-1)
    def extract(self, frame):
        return [(box,self.feature(frame,face)) for box,face in self.detect(frame)]
    def quality(self, frame, box):
        x,y,r,b=box; crop=frame[y:b,x:r]
        if crop.size==0: return False,'Invalid face crop'
        gray=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)
        if min(crop.shape[:2])<70: return False,'Face is too small; move closer'
        if float(np.mean(gray))<45: return False,'Frame is too dark'
        if float(np.mean(gray))>220: return False,'Frame is overexposed'
        if cv2.Laplacian(gray,cv2.CV_64F).var()<45: return False,'Frame is blurry; hold still'
        return True,''
    def match(self, feature, gallery, threshold=None):
        threshold=float(threshold if threshold is not None else os.getenv('FACE_MATCH_THRESHOLD','0.42'))
        candidates=[]
        for p in gallery:
            for sample in p.get('features',[p['feature']]):
                e=np.asarray(sample,dtype=np.float32).reshape(-1); denom=np.linalg.norm(e)*np.linalg.norm(feature)
                if denom>0 and e.shape==feature.shape: candidates.append((float(np.dot(e,feature)/denom),p['name']))
        score,name=max(candidates,default=(0.,'')); margin=float(os.getenv('FACE_UNCERTAIN_MARGIN','0.04'))
        if score>=threshold: return name,score,'authorized'
        if score>=threshold-margin: return None,score,'uncertain'
        return None,score,'unregistered'
