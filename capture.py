"""설정된 시각/간격마다 카메라 화면을 JPG로 저장"""
import datetime
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from flask import Response, send_file

from . import ffutil, stream
from .setup import P
from .onvif_client import mask_url, rtsp_with_auth

try:
    from .setup import F
    _PATH_DATA = F.config['path_data']
except Exception:
    _PATH_DATA = '/data'

DEFAULT_PATH = os.path.join(_PATH_DATA, 'ff_onvif_capture')
TIME_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
FILE_RE = re.compile(r'^\d{6}(_\d+)?\.jpg$')

_thread_started = False
_run_lock = threading.Lock()
_last_cleanup = 0


# ---------------------------------------------------------------- 설정
def _get(name, default=''):
    try:
        v = P.ModelSetting.get(name)
        return default if v is None else v
    except Exception:
        return default


def capture_root():
    return (_get('capture_path') or DEFAULT_PATH).strip() or DEFAULT_PATH


def parse_times(text):
    times = set()
    for t in re.split(r'[,\s]+', text or ''):
        m = TIME_RE.match(t.strip())
        if m:
            times.add(f"{int(m.group(1)):02d}:{m.group(2)}")
    return sorted(times)


def _interval_min():
    try:
        return max(0, int(_get('capture_interval', '0') or 0))
    except ValueError:
        return 0


def _target_cameras(all_cams):
    sel = [x for x in (_get('capture_cameras') or '').split(',') if x]
    if not sel:
        return []
    if 'all' in sel:
        return all_cams
    return [c for c in all_cams if c['id'] in sel]


def cam_dirname(cam, root=None):
    """폴더 이름: 카메라 이름(파일명에 못 쓰는 문자 제거) + id.
    이미 같은 id로 끝나는 폴더가 있으면 그걸 계속 사용 (카메라 이름을 바꿔도 이어서 저장)"""
    root = root or capture_root()
    suffix = f"_{cam['id']}"
    if os.path.isdir(root):
        for d in os.listdir(root):
            if d.endswith(suffix) and os.path.isdir(os.path.join(root, d)):
                return d
    name = re.sub(r'[\\/:*?"<>|\s]+', '_', cam.get('name') or '').strip('._') or 'camera'
    return f"{name}{suffix}"


# ---------------------------------------------------------------- 캡처
def capture_one(cam, source=None, tag=''):
    """카메라 1대 캡처. (성공여부, 파일경로 또는 에러메시지)"""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return False, 'ffmpeg 없음'
    source = source or _get('capture_source', 'main')
    kind = 'sub' if source == 'sub' and cam.get('rtsp_sub') else 'main'
    url = cam.get(f'rtsp_{kind}')
    if not url:
        return False, 'RTSP 주소 없음'
    url = rtsp_with_auth(url, cam.get('username'), cam.get('password'))

    now = datetime.datetime.now()
    directory = os.path.join(capture_root(), cam_dirname(cam), now.strftime('%Y-%m-%d'))
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, now.strftime('%H%M%S') + '.jpg')
    n = 1
    while os.path.exists(path):
        path = os.path.join(directory, f"{now.strftime('%H%M%S')}_{n}.jpg")
        n += 1

    # 녹화 중이면 카메라에 새로 접속하지 않고 녹화 영상에서 추출
    key = f"{cam['id']}_{kind}"
    data = stream.grab_frame(key, quality=2) if stream.shared(key) else None
    if data:
        with open(path, 'wb') as f:
            f.write(data)
        P.logger.info(f"[캡처]{tag} {cam.get('name')} → {path} (녹화 영상에서 추출)")
        return True, path

    err = ''
    for attempt in range(2):   # 카메라 동시 접속 제한 등으로 실패하면 1회 재시도
        cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
               '-rtsp_transport', _get('rtsp_transport', 'tcp') or 'tcp',
               *ffutil.rtsp_timeout_args(8), '-i', url,
               '-an', '-frames:v', '1', '-q:v', '2', path]
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, timeout=20)
            if r.returncode == 0 and os.path.isfile(path) and os.path.getsize(path) > 0:
                P.logger.info(f"[캡처]{tag} {cam.get('name')} → {path}")
                return True, path
            err = mask_url(r.stderr.decode('utf-8', 'ignore')).strip()[-300:] or f'exit {r.returncode}'
        except subprocess.TimeoutExpired:
            err = '시간 초과'
        # 재생 중이라 카메라가 접속을 거부한 경우: 재생 중인 같은 화질의 영상에서 추출
        data = stream.grab_frame(key, quality=2)
        if data:
            with open(path, 'wb') as f:
                f.write(data)
            P.logger.info(f"[캡처]{tag} {cam.get('name')} → {path} (재생 영상에서 추출)")
            return True, path
        if attempt == 0:
            time.sleep(2)
    try:
        if os.path.isfile(path) and os.path.getsize(path) == 0:
            os.remove(path)
    except OSError:
        pass
    P.logger.error(f"[캡처]{tag} 실패 {cam.get('name')}: {err}")
    return False, err


def capture_cameras(cams, tag=''):
    """여러 대 동시 캡처 (최대 4대씩). [{id, name, ok, result}]"""
    if not cams:
        return []
    with _run_lock:
        with ThreadPoolExecutor(max_workers=min(4, len(cams))) as ex:
            results = list(ex.map(lambda c: (c, capture_one(c, tag=tag)), cams))
    return [{'id': c['id'], 'name': c.get('name'), 'ok': ok, 'result': res} for c, (ok, res) in results]


# ---------------------------------------------------------------- 오래된 파일 정리
def cleanup_old():
    try:
        days = int(_get('capture_keep_days', '30') or 0)
    except ValueError:
        days = 30
    if days <= 0:
        return
    root = capture_root()
    if not os.path.isdir(root):
        return
    limit = (datetime.date.today() - datetime.timedelta(days=days)).strftime('%Y-%m-%d')
    for cam_dir in os.listdir(root):
        cam_path = os.path.join(root, cam_dir)
        if not os.path.isdir(cam_path):
            continue
        for d in os.listdir(cam_path):
            if DATE_RE.match(d) and d < limit:
                shutil.rmtree(os.path.join(cam_path, d), ignore_errors=True)
                P.logger.info(f"[캡처] 보관 기간 지남 삭제: {cam_dir}/{d}")


# ---------------------------------------------------------------- 스케줄러
def _scheduler(get_cameras):
    global _last_cleanup
    done = set()   # 이미 실행한 'YYYYMMDDHHMM'
    while True:
        try:
            time.sleep(10)
            if not P.ModelSetting.get_bool('capture_enabled'):
                continue
            now = datetime.datetime.now()
            minute_key = now.strftime('%Y%m%d%H%M')
            if minute_key in done:
                continue
            hhmm = now.strftime('%H:%M')
            interval = _interval_min()
            minute_of_day = now.hour * 60 + now.minute
            reason = ''
            if hhmm in parse_times(_get('capture_times')):
                reason = f'지정 시각 {hhmm}'
            elif interval > 0 and minute_of_day % interval == 0:
                reason = f'{interval}분 간격'
            if not reason:
                continue
            done.add(minute_key)
            if len(done) > 100:
                done = {k for k in done if k >= minute_key[:8]}
            cams = _target_cameras(get_cameras())
            if cams:
                P.logger.info(f"[캡처] 예약 실행 ({reason}) {len(cams)}대")
                threading.Thread(target=capture_cameras, args=(cams, ' 예약'), daemon=True).start()
            if time.time() - _last_cleanup > 3600:
                _last_cleanup = time.time()
                cleanup_old()
        except Exception:
            P.logger.error(traceback.format_exc())


def start_scheduler(get_cameras):
    global _thread_started
    if not _thread_started:
        _thread_started = True
        threading.Thread(target=_scheduler, args=(get_cameras,), daemon=True, name='ff_onvif_capture').start()


def next_runs(count=5):
    """다음 예약 시각 미리보기"""
    if not P.ModelSetting.get_bool('capture_enabled'):
        return []
    times = parse_times(_get('capture_times'))
    interval = _interval_min()
    if not times and not interval:
        return []
    now = datetime.datetime.now().replace(second=0, microsecond=0)
    out, t = [], now + datetime.timedelta(minutes=1)
    for _ in range(60 * 48):
        m = t.hour * 60 + t.minute
        if t.strftime('%H:%M') in times or (interval and m % interval == 0):
            out.append(t.strftime('%m-%d %H:%M'))
            if len(out) >= count:
                break
        t += datetime.timedelta(minutes=1)
    return out


# ---------------------------------------------------------------- 갤러리
def _cam_dir_for(cam):
    return os.path.join(capture_root(), cam_dirname(cam))


def list_dates(cam):
    d = _cam_dir_for(cam)
    if not os.path.isdir(d):
        return []
    out = []
    for x in sorted(os.listdir(d), reverse=True):
        if DATE_RE.match(x):
            out.append({'date': x, 'count': len([f for f in os.listdir(os.path.join(d, x)) if FILE_RE.match(f)])})
    return out


def list_files(cam, date):
    if not DATE_RE.match(date or ''):
        return []
    d = os.path.join(_cam_dir_for(cam), date)
    if not os.path.isdir(d):
        return []
    files = sorted([f for f in os.listdir(d) if FILE_RE.match(f)], reverse=True)
    return [{'name': f, 'time': f"{f[0:2]}:{f[2:4]}:{f[4:6]}",
             'size': os.path.getsize(os.path.join(d, f))} for f in files]


def _safe_file(cam, date, name):
    if not DATE_RE.match(date or '') or not FILE_RE.match(name or ''):
        return None
    path = os.path.join(_cam_dir_for(cam), date, name)
    return path if os.path.isfile(path) else None


def send_image(cam, date, name, download=False):
    path = _safe_file(cam, date, name)
    if not path:
        return Response('없음', status=404)
    resp = send_file(path, mimetype='image/jpeg', as_attachment=download,
                     download_name=f"{cam_dirname(cam)}_{date}_{name}")
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


def delete_file(cam, date, name):
    path = _safe_file(cam, date, name)
    if not path:
        return False
    os.remove(path)
    day_dir = os.path.dirname(path)
    if not os.listdir(day_dir):
        os.rmdir(day_dir)
    return True


def delete_date(cam, date):
    if not DATE_RE.match(date or ''):
        return False
    d = os.path.join(_cam_dir_for(cam), date)
    if os.path.isdir(d):
        shutil.rmtree(d)
        return True
    return False
