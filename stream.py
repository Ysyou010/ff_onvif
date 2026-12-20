"""RTSP -> 라이브 HLS 변환 관리 (카메라/스트림당 ffmpeg 1개를 여러 시청자가 공유)"""
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from collections import Counter
from urllib.parse import urlencode

from flask import Response, send_file

from .setup import P

try:
    from .setup import F
    _PATH_DATA = F.config['path_data']
except Exception:
    _PATH_DATA = '/data'

HLS_ROOT = os.path.join(_PATH_DATA, 'tmp', 'ff_onvif_hls')
START_TIMEOUT = 20          # 첫 조각이 나올 때까지 최대 대기(초)
START_RETRY = 3              # 카메라가 동시 접속을 거부했을 때 시도 횟수
RETRY_DELAY = 2
# 동시 접속 거부로 보이는 오류만 재시도 (인증 실패를 반복하면 계정이 잠길 수 있음)
BUSY_RE = re.compile(r'Operation not permitted|Connection refused|Connection reset|453 |503 ')
KEY_RE = re.compile(r'^[0-9a-zA-Z]{1,32}_(main|sub)$')
SEG_RE = re.compile(r'^seg_\d{1,9}\.ts$')

_jobs = {}
_starting = Counter()       # 시작(재시도) 중인 key
_lock = threading.Lock()
_watchdog_started = False


def _dir(key):
    return os.path.join(HLS_ROOT, key)


def _playlist_path(key):
    return os.path.join(_dir(key), 'index.m3u8')


def _read_playlist(key):
    try:
        with open(_playlist_path(key), 'r', encoding='utf-8') as f:
            return f.read()
    except OSError:
        return ''


def _alive(job):
    return job is not None and job['proc'].poll() is None


def _setting_int(name, default):
    try:
        return int(P.ModelSetting.get(name))
    except Exception:
        return default


def _stop_locked(key, reason=''):
    job = _jobs.pop(key, None)
    if job:
        if _alive(job):
            try:
                job['proc'].terminate()
                job['proc'].wait(timeout=3)
            except Exception:
                try:
                    job['proc'].kill()
                except Exception:
                    pass
        P.logger.info(f"[HLS] 중지: {key} {reason}")
    shutil.rmtree(_dir(key), ignore_errors=True)


def stop(key):
    with _lock:
        _stop_locked(key, '(수동)')


def stop_all():
    with _lock:
        for key in list(_jobs.keys()):
            _stop_locked(key, '(전체 중지)')
    shutil.rmtree(HLS_ROOT, ignore_errors=True)


def _watchdog():
    while True:
        time.sleep(5)
        try:
            idle = _setting_int('idle_timeout', 30)
            now = time.time()
            with _lock:
                for key, job in list(_jobs.items()):
                    if not _alive(job):
                        _stop_locked(key, '(ffmpeg 종료됨)')
                    elif now - job['last_access'] > idle:
                        _stop_locked(key, f'(시청자 없음 {idle}초)')
        except Exception:
            P.logger.error(traceback.format_exc())


def ensure_watchdog():
    global _watchdog_started
    if not _watchdog_started:
        _watchdog_started = True
        shutil.rmtree(HLS_ROOT, ignore_errors=True)  # 재시작 시 이전 찌꺼기 정리
        threading.Thread(target=_watchdog, daemon=True, name='ff_onvif_watchdog').start()


def _build_cmd(ffmpeg, rtsp_url, directory):
    audio = P.ModelSetting.get_bool('use_audio')
    seg_time = str(_setting_int('hls_time', 1))
    list_size = str(_setting_int('hls_list_size', 4))
    cmd = [ffmpeg, '-hide_banner', '-loglevel', 'warning', '-nostdin',
           '-rtsp_transport', P.ModelSetting.get('rtsp_transport') or 'tcp',
           '-stimeout', '10000000',          # ffmpeg 4.x: 소켓 타임아웃(마이크로초)
           '-fflags', '+genpts+discardcorrupt',
           '-i', rtsp_url,
           '-map', '0:v:0']
    if audio:
        cmd += ['-map', '0:a:0?']
    # H.264는 그대로 복사 (CPU 거의 안 씀)
    cmd += ['-c:v', 'copy']
    if audio:
        # G.711(PCMU/PCMA)은 브라우저가 못 읽으므로 AAC로 변환 (8kHz 모노라 부하 미미)
        cmd += ['-c:a', 'aac', '-ar', '16000', '-ac', '1', '-b:a', '48k']
    else:
        cmd += ['-an']
    # 재시작해도 조각 번호가 뒤로 가지 않게 시각 기준으로 시작 (번호가 줄면 외부 플레이어가 멈춤)
    start_number = str(int(time.time()) % 10 ** 9)
    cmd += ['-f', 'hls', '-start_number', start_number, '-hls_time', seg_time, '-hls_list_size', list_size,
            '-hls_flags', 'delete_segments+omit_endlist+temp_file+independent_segments',
            '-hls_allow_cache', '0',
            '-hls_segment_filename', os.path.join(directory, 'seg_%d.ts'),
            os.path.join(directory, 'index.m3u8')]
    return cmd


def start(key, rtsp_url):
    """변환 시작(이미 실행 중이면 재사용). 성공 시 None, 실패 시 에러 메시지 반환"""
    with _lock:
        _starting[key] += 1
    try:
        for attempt in range(1, START_RETRY + 1):
            err = _start_once(key, rtsp_url)
            if not err or attempt == START_RETRY or not BUSY_RE.search(err):
                return err
            P.logger.info(f"[HLS] 카메라가 연결 거부, 재시도 {attempt}/{START_RETRY - 1}: {key}")
            time.sleep(RETRY_DELAY)
    finally:
        with _lock:
            _starting[key] -= 1


def in_use(cam_id):
    """재생 중이거나 시작 중인 key 목록 (서브 우선)"""
    with _lock:
        return [k for k in (f'{cam_id}_sub', f'{cam_id}_main') if _starting[k] > 0 or _alive(_jobs.get(k))]


def grab_frame(key, quality=5):
    """재생 중인 스트림의 최신 조각에서 JPG 1장 추출 (카메라에 새로 접속하지 않음). 실패 시 None.
    시청으로 치지 않으므로 last_access는 갱신하지 않는다"""
    ffmpeg = shutil.which('ffmpeg')
    segs = [x.strip() for x in _read_playlist(key).splitlines() if x and not x.startswith('#')]
    if not ffmpeg or not segs or not _alive(_jobs.get(key)):
        return None
    try:
        r = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                            '-i', os.path.join(_dir(key), segs[-1]), '-an', '-frames:v', '1',
                            '-q:v', str(quality), '-f', 'image2', '-c:v', 'mjpeg', 'pipe:1'],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout or None


def _start_once(key, rtsp_url):
    ensure_watchdog()
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return 'ffmpeg가 설치되어 있지 않습니다.'

    with _lock:
        job = _jobs.get(key)
        if job and job['url'] != rtsp_url:
            _stop_locked(key, '(주소 변경)')
            job = None
        if _alive(job):
            job['last_access'] = time.time()
        else:
            if job:
                _stop_locked(key, '(재시작)')
            max_running = _setting_int('max_streams', 6)
            running = sorted(_jobs, key=lambda k: _jobs[k]['last_access'])
            while len(running) >= max_running:
                _stop_locked(running.pop(0), f'(동시 스트림 제한 {max_running}개)')

            directory = _dir(key)
            shutil.rmtree(directory, ignore_errors=True)
            os.makedirs(directory, exist_ok=True)
            log_path = os.path.join(directory, 'ffmpeg.log')
            with open(log_path, 'wb') as log_file:
                proc = subprocess.Popen(_build_cmd(ffmpeg, rtsp_url, directory), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=log_file)
            job = {'proc': proc, 'url': rtsp_url, 'last_access': time.time(), 'started': time.time()}
            _jobs[key] = job
            P.logger.info(f"[HLS] 시작: {key}")

    deadline = time.time() + START_TIMEOUT
    while time.time() < deadline:
        if _read_playlist(key).count('#EXTINF') >= 2:
            return None
        if not _alive(job):
            break
        time.sleep(0.3)

    try:
        with open(os.path.join(_dir(key), 'ffmpeg.log'), 'r', encoding='utf-8', errors='ignore') as f:
            log = f.read()[-800:]
    except OSError:
        log = ''
    from .onvif_client import mask_url
    log = mask_url(log)
    P.logger.error(f"[HLS] 시작 실패: {key}\n{log}")
    with _lock:
        _stop_locked(key, '(시작 실패)')
    return f"스트림 시작 실패. {log.strip()[-300:] or '시간 초과 (RTSP 주소/계정/네트워크 확인)'}"


def playlist(key, seg_url='seg', extra=None):
    if not KEY_RE.match(key or ''):
        return Response('잘못된 key', status=400)
    job = _jobs.get(key)
    text = _read_playlist(key)
    if not job or not text:
        return Response('스트림이 없습니다. 다시 재생해 주세요.', status=404)
    job['last_access'] = time.time()
    lines = []
    for line in text.splitlines():
        if line and not line.startswith('#'):
            # 상대 주소 → /ff_onvif/ajax/main/seg (외부 재생은 /ff_onvif/api/seg.ts)
            line = f"{seg_url}?{urlencode({'key': key, 'name': line.strip(), **(extra or {})})}"
        lines.append(line)
    resp = Response("\n".join(lines) + "\n", mimetype='application/vnd.apple.mpegurl')
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


def segment(key, name):
    if not KEY_RE.match(key or '') or not SEG_RE.match(name or ''):
        return Response('잘못된 요청', status=400)
    path = os.path.join(_dir(key), name)
    if not os.path.isfile(path):
        return Response('조각 없음', status=404)
    job = _jobs.get(key)
    if job:
        job['last_access'] = time.time()
    resp = send_file(path, mimetype='video/mp2t', conditional=False)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


def status():
    now = time.time()
    with _lock:
        return [{'key': k, 'running': _alive(j), 'uptime': int(now - j['started']),
                 'idle': int(now - j['last_access'])} for k, j in _jobs.items()]
