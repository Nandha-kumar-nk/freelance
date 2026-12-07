"""Download published weights only after the operator explicitly selects optional modules."""
import argparse, urllib.request, shutil, hashlib
from config import MODELS
SOURCES={
'yolov8n.pt':'https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt',
'yolov8n-pose.pt':'https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n-pose.pt',
'gun.pt':'https://huggingface.co/Zcket/gun_dtct/resolve/14270ddcff1296dbd973140c2217dd9c01ad4bd6/best.pt',
'face_detection_yunet_2023mar.onnx':'https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx',
'face_recognition_sface_2021dec.onnx':'https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx'}
def download(name):
    path=MODELS/name; MODELS.mkdir(exist_ok=True)
    if path.exists(): print('Already exists:',path); return
    temp=path.with_suffix(path.suffix+'.part')
    try:
        req=urllib.request.Request(SOURCES[name],headers={'User-Agent':'SentinelVision/1.0'})
        with urllib.request.urlopen(req,timeout=120) as src,temp.open('wb') as dst: shutil.copyfileobj(src,dst)
        if temp.stat().st_size<10000: raise RuntimeError('Downloaded file is too small to be a model')
        digest=hashlib.sha256(temp.read_bytes()).hexdigest(); temp.replace(path); print(name,'SHA256:',digest)
    finally: temp.unlink(missing_ok=True)
if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--gun',action='store_true',help='Opt into third-party PyTorch checkpoint; review source and trust before loading'); p.add_argument('--face',action='store_true'); p.add_argument('--pose',action='store_true',help='Download official Ultralytics YOLOv8n pose weights for wrist proximity review'); args=p.parse_args()
    download('yolov8n.pt')
    if args.gun: download('gun.pt')
    if args.pose: download('yolov8n-pose.pt')
    if args.face:
        for name in SOURCES:
            if name.endswith('.onnx'): download(name)
