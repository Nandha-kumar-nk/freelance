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
            detector=cv2.FaceDetectorYN.create(str(d),'',(320,320),float(os.getenv('FACE_DETECT_CONFIDENCE','0.80')),.3,5000)
            recognizer=cv2.FaceRecognizerSF.create(str(r),''); self.detector=detector; self.recognizer=recognizer
    @staticmethod
    def _nms_boxes(items, iou_threshold=0.35):
        if len(items) <= 1:
            return items
        # Sort by YuNet confidence score descending (index 14 if present, else box area).
        scored = []
        for box, raw in items:
            conf = float(raw[14]) if len(raw) > 14 else float((box[2] - box[0]) * (box[3] - box[1]))
            scored.append((conf, box, raw))
        scored.sort(key=lambda item: item[0], reverse=True)
        kept = []
        for conf, box, raw in scored:
            x1, y1, x2, y2 = box
            area1 = max(1, (x2 - x1) * (y2 - y1))
            overlap = False
            for _, kbox, _ in kept:
                kx1, ky1, kx2, ky2 = kbox
                ix1, iy1 = max(x1, kx1), max(y1, ky1)
                ix2, iy2 = min(x2, kx2), min(y2, ky2)
                if ix2 > ix1 and iy2 > iy1:
                    inter = (ix2 - ix1) * (iy2 - iy1)
                    area2 = max(1, (kx2 - kx1) * (ky2 - ky1))
                    if inter / float(area1 + area2 - inter) > iou_threshold:
                        overlap = True
                        break
            if not overlap:
                kept.append((conf, box, raw))
        return [(box, raw) for _, box, raw in kept]

    def detect(self, frame):
        with self.lock:
            self.load(); h,w=frame.shape[:2]; self.detector.setInputSize((w,h)); _,faces=self.detector.detect(frame)
            min_size=int(os.getenv('FACE_MIN_SIZE_PX','40'))
            out=[]
            if faces is not None:
                for f in faces:
                    x,y,a,b=map(int,f[:4]); box=(max(0,x),max(0,y),min(w,x+a),min(h,y+b))
                    if box[2]-box[0]<min_size or box[3]-box[1]<min_size: continue
                    out.append((box,f.copy()))
            return self._nms_boxes(out)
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
