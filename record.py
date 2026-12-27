"""카메라 녹화 (수동 / 상시 / 시간대 예약 / 움직임 감지)

같은 스트림의 동시 접속을 거부하는 카메라가 있어, 녹화 중에는 녹화용 ffmpeg 1개만 카메라에 접속한다.
이 ffmpeg가 녹화 파일과 함께 짧은 로컬 HLS를 만들고, 실시간 보기/스냅샷/캡처는 그 HLS를 나눠 쓴다.

녹화 중에는 <저장 경로>/<카메라>/.rec/*.ts 로 쓰고(갑자기 꺼져도 안 깨짐), 파일이 끝나면
<저장 경로>/<카메라>/<날짜>/<시분초>.mp4 로 옮겨 담는다(화질 변화 없음).

움직임 감지 녹화는 감지 직전 장면도 담기 위해 .motion/ 에 짧은 조각을 계속 받아두고,
감지 앞뒤 조각만 모아 <시분초>_m.mp4 로 만든다. 나머지 조각은 바로 지운다.
"""
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from flask import Response, send_file

from . import capture, ffutil, motion, stream
from .onvif_client import mask_url, rtsp_with_auth
from .setup import P

DEFAULT_PATH = os.path.join(capture._PATH_DATA, 'ff_onvif_record')
LIVE_ROOT = os.path.join(capture._PATH_DATA, 'tmp', 'ff_onvif_rec')
MODES = ('off', 'always', 'schedule', 'motion')
WORK_DIR = '.rec'
MOTION_DIR = '.motion'
MOTION_SEG_SEC = 5
MOTION_KEEP_SEC = 20         # 감지 신호가 늦게 올 수 있어 조각을 이만큼 더 남겨둠
DATE_RE = capture.DATE_RE
FILE_RE = re.compile(r'^\d{6}(_m)?(_\d+)?\.mp4$')
TS_RE = re.compile(r'^(\d{8})_(\d{6})\.ts$')
CAM_DIR_RE = re.compile(r'_[0-9a-f]{8}$')
RANGE_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)[-~](?:([01]?\d|2[0-3]):([0-5]\d)|24:00)$')
STALL_SEC = 40               # 이 시간 동안 새 영상이 없으면 다시 접속
RETRY_DELAYS = [3, 5, 10, 30, 60]
CLEANUP_SEC = 300

_recs = {}                   # cam_id -> 실행 중인 녹화 정보
_manual = {}                 # cam_id -> 수동 녹화 종료 시각
_fails = {}                  # cam_id -> {'count', 'next', 'error'}
_finalizing = set()
_lock = threading.RLock()
_wake = threading.Event()
_stop = threading.Event()
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ff_onvif_remux')
_thread = None
_low_disk = False


# ---------------------------------------------------------------- 설정
def _num(name, default):
    try:
        return max(0, float(capture._get(name, default)))
    except (TypeError, ValueError):
        return float(default)


def record_root():
    root = (capture._get('record_path') or DEFAULT_PATH).strip() or DEFAULT_PATH
    # 캡처 폴더와 같으면 캡처 정리 기능이 날짜 폴더째 지우므로 분리
    if os.path.abspath(root) == os.path.abspath(capture.capture_root()):
        root = os.path.join(root, 'record')
    return root


def parse_ranges(text):
    """'09:00-18:00, 56@22:00-07:00' → [(매일, 540, 1080), ({5, 6}, 1320, 420)]
    '@' 앞은 요일(0=월 … 6=일). 없으면 매일, 비어 있으면 어느 요일도 아님"""
    out = []
    for part in re.split(r'[,\n]+', text or ''):
        days, at, times = re.sub(r'\s+', '', part).rpartition('@')
        m = RANGE_RE.match(times)
        if not m or (days and not re.match(r'^[0-6]+$', days)):
            continue
        start = int(m.group(1)) * 60 + int(m.group(2))
        end = int(m.group(3)) * 60 + int(m.group(4)) if m.group(3) else 1440
        out.append((frozenset(map(int, days)) if at else capture.ALL_DAYS, start, end))
    return out


def in_ranges(ranges, weekday, minute):
    # 끝이 시작보다 이르면 자정을 넘기는 시간대(요일은 시작하는 날 기준), 같으면 그 요일 하루 종일
    for days, s, e in ranges:
        if s < e:
            if weekday in days and s <= minute < e:
                return True
        elif s == e:
            if weekday in days:
                return True
        elif (weekday in days and minute >= s) or ((weekday - 1) % 7 in days and minute < e):
            return True
    return False


def cam_settings(cam_ids):
    """카메라별 자동 녹화 설정 {cam_id: {'mode': off|always|schedule|motion, 'schedule': '시간대', 'source': main|sub}}"""
    saved = None
    try:
        saved = json.loads(capture._get('record_modes') or 'null')
    except ValueError:
        P.logger.error('[녹화] 카메라별 설정을 읽을 수 없습니다. 녹화 설정에서 다시 저장하세요.')
        saved = {}
    if not isinstance(saved, dict):
        # 카메라별 설정을 저장하기 전: 예전의 공통 설정(방식 1개 + 선택한 카메라)을 이어받음
        sel = [x for x in (capture._get('record_cameras') or '').split(',') if x]
        old = {'mode': capture._get('record_mode', 'off'), 'schedule': capture._get('record_schedule')}
        saved = {i: old for i in cam_ids if 'all' in sel or i in sel}
    out = {}
    for i in cam_ids:
        v = saved.get(i) if isinstance(saved.get(i), dict) else {}
        mode, source = v.get('mode'), v.get('source') or capture._get('record_source', 'main')   # 화질이 없으면 예전 공통 설정
        out[i] = {'mode': mode if mode in MODES else 'off', 'schedule': str(v.get('schedule') or '').strip(),
                  'source': 'sub' if source == 'sub' else 'main'}
    return out


def _reason(cam_id, conf, now):
    """지금 녹화해야 하는 이유. 아니면 ''"""
    if _manual.get(cam_id, 0) > time.time():
        return 'manual'
    mode, schedule = conf['mode'], conf['schedule']
    if mode == 'always':
        return 'always'
    inside = in_ranges(parse_ranges(schedule), now.weekday(), now.hour * 60 + now.minute)
    if mode == 'schedule' and inside:
        return 'schedule'
    # 시간대를 비워두면 하루 종일 (잘못 적은 경우는 제외)
    if mode == 'motion' and (inside or not schedule):
        return 'motion'
    return ''


def _config(cam, reason, source):
    """바뀌면 녹화를 다시 시작해야 하는 값들"""
    kind = 'sub' if source == 'sub' and cam.get('rtsp_sub') else 'main'
    return {
        'kind': kind,
        'motion': reason == 'motion',
        'url': rtsp_with_auth(cam.get(f'rtsp_{kind}'), cam.get('username'), cam.get('password')),
        'desc': cam.get(f'{kind}_desc') or '',
        'audio': str(capture._get('record_audio', 'True')) == 'True',
        'minutes': int(min(60, max(1, _num('record_segment_min', 10)))),
        'transport': capture._get('rtsp_transport', 'tcp') or 'tcp',
        'root': record_root(),
    }


# ---------------------------------------------------------------- 녹화 프로세스
def _build_cmd(ffmpeg, conf, work, live):
    if not conf['audio']:
        audio = ['-an']
    elif stream.audio_is_aac(conf['desc']):
        audio = ['-map', '0:a:0?', '-c:a', 'copy']
    else:
        audio = ['-map', '0:a:0?', '-c:a', 'aac', '-ar', '16000', '-ac', '1', '-b:a', '48k']
    common = ['-map', '0:v:0', *audio, '-c:v', 'copy']
    if conf['motion']:      # 시각이 이어지는 짧은 조각 (나중에 그대로 이어 붙임)
        split = ['-segment_time', str(MOTION_SEG_SEC)]
    else:
        split = ['-segment_time', str(conf['minutes'] * 60), '-segment_atclocktime', '1', '-reset_timestamps', '1']
    return [ffmpeg, '-hide_banner', '-loglevel', 'warning', '-nostdin',
            '-rtsp_transport', conf['transport'], *ffutil.rtsp_timeout_args(10),
            # 카메라가 보내는 시각이 들쭉날쭉한 기종이 있어(재생이 끊기고 길이가 늘어남) 받은 시각을 기준으로 함
            '-use_wallclock_as_timestamps', '1', '-fflags', '+discardcorrupt', '-i', conf['url'],
            # 1) 녹화 파일: 정각 기준으로 나눔
            *common, '-f', 'segment', *split, '-segment_format', 'mpegts', '-strftime', '1',
            os.path.join(work, '%Y%m%d_%H%M%S.ts'),
            # 2) 실시간 보기/스냅샷이 나눠 쓰는 짧은 HLS
            *common, '-f', 'hls', '-hls_time', '1', '-hls_list_size', '5',
            '-hls_flags', 'delete_segments+omit_endlist+temp_file+independent_segments',
            '-hls_segment_filename', os.path.join(live, 'seg_%d.ts'), os.path.join(live, 'index.m3u8')]


def _alive(rec):
    return rec is not None and rec['proc'].poll() is None


def _launch(cam, conf, reason):
    ffmpeg = ffutil.ffmpeg_bin()
    if not ffmpeg:
        raise RuntimeError('ffmpeg가 설치되어 있지 않습니다.')
    key = f"{cam['id']}_{conf['kind']}"
    cam_dir = os.path.join(conf['root'], capture.cam_dirname(cam, conf['root']))
    work = os.path.join(cam_dir, MOTION_DIR if conf['motion'] else WORK_DIR)
    live = os.path.join(LIVE_ROOT, f'{key}_{int(time.time() * 1000)}')
    os.makedirs(work, exist_ok=True)
    os.makedirs(live, exist_ok=True)
    # 재생이 카메라 연결을 잡고 있으면 녹화가 거부되므로 끊고, 녹화가 시작되면 이어 준다
    watching = stream.active(key)
    if watching:
        stream.stop(key)
    log_path = os.path.join(live, 'ffmpeg.log')
    with open(log_path, 'wb') as log_file:
        proc = subprocess.Popen(_build_cmd(ffmpeg, conf, work, live), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=log_file)
    rec = {'proc': proc, 'conf': conf, 'key': key, 'work': work, 'live': live, 'log': log_path,
           'started': time.time(), 'reason': reason, 'name': cam.get('name'), 'ready': False, 'watching': watching,
           'clips': [], 'motion_done': time.time(), 'clip_end': 0}
    with _lock:
        _recs[cam['id']] = rec
    P.logger.info(f"[녹화] 시작: {cam.get('name')} ({conf['kind']}, {reason})")


def _terminate(cam_id, why):
    with _lock:
        rec = _recs.pop(cam_id, None)
    if not rec:
        return None
    stream.set_shared(rec['key'], None)
    if _alive(rec):
        rec['proc'].terminate()
        try:
            rec['proc'].wait(timeout=5)
        except subprocess.TimeoutExpired:
            rec['proc'].kill()
            rec['proc'].wait(timeout=5)
    shutil.rmtree(rec['live'], ignore_errors=True)
    if rec['conf']['motion']:
        _motion_tick(cam_id, rec, closing=True)
    else:
        _queue_finalize(rec['work'])
    P.logger.info(f"[녹화] 종료: {rec['name']} ({why})")
    return rec


def _last_log(rec):
    try:
        with open(rec['log'], 'r', encoding='utf-8', errors='ignore') as f:
            return mask_url(f.read()[-1500:]).strip()[-300:]
    except OSError:
        return ''


def _failed(cam_id, error):
    count = _fails.get(cam_id, {}).get('count', 0) + 1
    delay = RETRY_DELAYS[min(count, len(RETRY_DELAYS)) - 1]
    _fails[cam_id] = {'count': count, 'next': time.time() + delay, 'error': error}
    P.logger.error(f"[녹화] 중단됨, {delay}초 후 다시 시도 ({count}회): {error}")


def _resume_live(key, url, audio_codec):
    """보던 사람이 있던 재생을 새 영상 원본으로 이어 준다"""
    def run():
        err = stream.start(key, url, audio_codec)
        if err:
            P.logger.warning(f'[녹화] 재생 이어가기 실패: {key} {err}')
    threading.Thread(target=run, daemon=True).start()


def _check(cam_id, rec):
    """실행 중인 녹화 점검. 문제가 있으면 에러 메시지"""
    playlist = os.path.join(rec['live'], 'index.m3u8')
    if not _alive(rec):
        return _last_log(rec) or f"ffmpeg 종료 (exit {rec['proc'].returncode})"
    try:
        last = os.path.getmtime(playlist)
    except OSError:
        last = 0
    if time.time() - max(last, rec['started']) > STALL_SEC:
        return f'{STALL_SEC}초 동안 영상이 들어오지 않음'
    if last and not rec['ready']:
        rec['ready'] = True
        _fails.pop(cam_id, None)
        stream.set_shared(rec['key'], playlist)
        if rec['watching'] or stream.active(rec['key']):
            _resume_live(rec['key'], playlist, 'AAC')
    return ''


def _tick(get_cameras):
    global _low_disk
    now = datetime.datetime.now()
    cams = {c['id']: c for c in get_cameras()}
    for cam_id in [k for k, until in list(_manual.items()) if until <= time.time()]:
        _manual.pop(cam_id, None)

    settings = cam_settings(cams)
    wanted = {i: r for i, r in ((i, _reason(i, conf, now)) for i, conf in settings.items()) if r}
    if wanted:
        root = record_root()
        os.makedirs(root, exist_ok=True)
        low = shutil.disk_usage(root).free < _num('record_min_free_gb', 10) * 1024 ** 3
        if low != _low_disk:
            _low_disk = low
            P.logger.warning('[녹화] 디스크 여유 공간 부족으로 녹화를 멈춥니다.' if low else '[녹화] 디스크 여유 공간 확보, 녹화 재개')
    else:
        _low_disk = False

    motion.sync([] if _low_disk else [cams[i] for i, r in wanted.items() if r == 'motion'])
    for cam_id, rec in list(_recs.items()):
        reason = '' if _low_disk else wanted.get(cam_id, '')
        if not reason:
            old = _terminate(cam_id, '디스크 부족' if _low_disk else '녹화 조건 끝')
            cam = cams.get(cam_id)
            if cam and stream.active(old['key']):
                conf = old['conf']
                _resume_live(old['key'], conf['url'], conf['desc'])
        elif _config(cams[cam_id], reason, settings[cam_id]['source']) != rec['conf']:
            _terminate(cam_id, '설정 변경')
        else:
            rec['reason'] = reason
            error = _check(cam_id, rec)
            if error:
                _terminate(cam_id, '오류')
                _failed(cam_id, f"{rec['name']}: {error}")
            elif rec['conf']['motion']:
                _motion_tick(cam_id, rec)

    for cam_id in list(_fails):
        if cam_id not in wanted:
            _fails.pop(cam_id, None)
    if _low_disk:
        return
    for cam_id, reason in wanted.items():
        if cam_id in _recs or _fails.get(cam_id, {}).get('next', 0) > time.time():
            continue
        try:
            _launch(cams[cam_id], _config(cams[cam_id], reason, settings[cam_id]['source']), reason)
        except Exception as e:
            _failed(cam_id, f"{cams[cam_id].get('name')}: {e}")


def _supervisor(get_cameras):
    last_cleanup = 0
    while not _stop.is_set():
        try:
            _tick(get_cameras)
            _scan_finished()
            if time.time() - last_cleanup > CLEANUP_SEC:
                last_cleanup = time.time()
                cleanup_old()
        except Exception:
            P.logger.error(traceback.format_exc())
        _wake.wait(2)
        _wake.clear()
    for cam_id in list(_recs):
        _terminate(cam_id, '플러그인 종료')
    motion.sync([])


def _kill_leftovers():
    """FlaskFarm이 비정상 종료되어 남은 녹화 ffmpeg 정리 (카메라 연결을 계속 잡고 있음)"""
    mark = (LIVE_ROOT + os.sep).encode()
    for pid in filter(str.isdigit, os.listdir('/proc') if os.path.isdir('/proc') else []):
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                args = f.read().split(b'\0')
            if os.path.basename(args[0]) == b'ffmpeg' and any(a.startswith(mark) for a in args):
                os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def start_supervisor(get_cameras):
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _kill_leftovers()
    shutil.rmtree(LIVE_ROOT, ignore_errors=True)
    _thread = threading.Thread(target=_supervisor, args=(get_cameras,), daemon=True, name='ff_onvif_record')
    _thread.start()


def shutdown():
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout=20)


# ---------------------------------------------------------------- 움직임 감지 조각 모으기
def _seg_time(name):
    return datetime.datetime.strptime(name[:15], '%Y%m%d_%H%M%S').timestamp()


def _segs(directory):
    try:
        return sorted(n for n in os.listdir(directory) if TS_RE.match(n))
    except OSError:
        return []


def _motion_tick(cam_id, rec, closing=False):
    now = time.time()
    pre, post = _num('record_motion_pre', 5), _num('record_motion_post', 10)
    on, since, last = motion.state(cam_id)
    clips = rec['clips']

    def open_clip(start):
        name = datetime.datetime.now().strftime('clip_%Y%m%d_%H%M%S_%f')
        clips.append({'start': start, 'end': None, 'dir': os.path.join(rec['work'], name)})

    if not (clips and clips[-1]['end'] is None) and (on or last > rec['motion_done']) and not closing:
        open_clip(max(since - pre, rec['clip_end']))
        P.logger.info(f"[움직임] 감지: {rec['name']}")
    if clips and clips[-1]['end'] is None:
        cur = clips[-1]
        if closing:
            cur['end'] = now
        elif not on and now > last + post:
            cur['end'] = rec['clip_end'] = last + post
            rec['motion_done'] = last
        elif now - cur['start'] > rec['conf']['minutes'] * 60:
            cur['end'] = rec['clip_end'] = now
            open_clip(now)

    # 다 쓴 조각을 해당하는 녹화로 옮기고, 필요 없는 조각은 지운다
    names = _segs(rec['work'])
    for name in names if closing else names[:-1]:
        path = os.path.join(rec['work'], name)
        start = _seg_time(name)
        end = os.path.getmtime(path)         # 마지막으로 쓴 시각 = 조각의 끝
        clip = next((c for c in clips if end > c['start'] and (c['end'] is None or start < c['end'])), None)
        if clip:
            os.makedirs(clip['dir'], exist_ok=True)
            os.replace(path, os.path.join(clip['dir'], name))
        elif closing or end < now - pre - MOTION_KEEP_SEC:
            os.remove(path)
    newest = _seg_time(names[-1]) if names else 0
    for clip in [c for c in clips if c['end'] is not None and (closing or newest >= c['end'])]:
        clips.remove(clip)
        _queue_clip(clip['dir'])


def _queue_clip(directory):
    with _lock:
        if directory in _finalizing or not os.path.isdir(directory):
            return
        _finalizing.add(directory)
    _pool.submit(_build_clip, directory)


def _build_clip(directory):
    try:
        names = [n for n in _segs(directory) if os.path.getsize(os.path.join(directory, n))]
        if names:
            ended = os.path.getmtime(os.path.join(directory, names[-1]))
            _to_mp4('concat:' + '|'.join(names), directory, os.path.dirname(os.path.dirname(directory)), names[0], ended, '_m')
        shutil.rmtree(directory, ignore_errors=True)
    except Exception as e:
        P.logger.error(f'[움직임] mp4 변환 실패, 원본을 남겨둡니다: {directory} {e}')
        try:
            os.replace(directory, os.path.join(os.path.dirname(directory), 'failed_' + os.path.basename(directory)))
        except OSError:
            pass
    finally:
        with _lock:
            _finalizing.discard(directory)


def _scan_motion(work, rec):
    """비정상 종료로 남은 움직임 녹화를 마무리"""
    mine = {c['dir'] for c in rec['clips']} if rec else set()
    for name in os.listdir(work):
        path = os.path.join(work, name)
        if name.startswith('clip_') and path not in mine:
            _queue_clip(path)
        elif not rec and TS_RE.match(name):
            os.remove(path)


# ---------------------------------------------------------------- 끝난 파일을 mp4로
def _queue_finalize(work, skip_newest=False):
    try:
        names = sorted(n for n in os.listdir(work) if TS_RE.match(n))
    except OSError:
        return
    for name in names[:-1] if skip_newest else names:
        path = os.path.join(work, name)
        with _lock:
            if path in _finalizing:
                continue
            _finalizing.add(path)
        _pool.submit(_finalize, path)


def _scan_finished():
    root = record_root()
    if not os.path.isdir(root):
        return
    with _lock:
        active = {r['work']: r for r in _recs.values()}
    for d in os.listdir(root):
        work = os.path.join(root, d, WORK_DIR)
        if CAM_DIR_RE.search(d) and os.path.isdir(work):
            _queue_finalize(work, skip_newest=work in active)
        work = os.path.join(root, d, MOTION_DIR)
        if CAM_DIR_RE.search(d) and os.path.isdir(work):
            _scan_motion(work, active.get(work))


def _to_mp4(source, cwd, cam_dir, first_name, ended, suffix=''):
    """TS를 화질 변화 없이 <cam_dir>/<날짜>/<시분초><suffix>.mp4 로. first_name(조각 이름)이 시작 시각"""
    day, hms = TS_RE.match(first_name).groups()
    tmp = os.path.join(cwd, first_name[:-3] + '.part')
    try:
        cmd = [ffutil.ffmpeg_bin(), '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
               '-fflags', '+genpts', '-i', source, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy']
        if ffutil.video_codec(os.path.join(cwd, first_name)) == 'hevc':
            cmd += ['-tag:v', 'hvc1']        # 이 태그가 있어야 사파리 등에서 H.265 재생 가능
        cmd += ['-movflags', '+faststart', '-f', 'mp4', tmp]
        r = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=1800)
        if r.returncode != 0 or os.path.getsize(tmp) == 0:
            raise RuntimeError(r.stderr.decode('utf-8', 'ignore')[-300:] or f'exit {r.returncode}')
        day_dir = os.path.join(cam_dir, f'{day[:4]}-{day[4:6]}-{day[6:]}')
        os.makedirs(day_dir, exist_ok=True)
        dest, n = os.path.join(day_dir, f'{hms}{suffix}.mp4'), 1
        while os.path.exists(dest):
            dest = os.path.join(day_dir, f'{hms}{suffix}_{n}.mp4')
            n += 1
        os.utime(tmp, (ended, ended))        # 수정 시각 = 녹화 끝 시각 (목록에서 길이 계산에 사용)
        os.replace(tmp, dest)
        P.logger.info(f'[녹화] 저장: {dest}')
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _finalize(path):
    try:
        if os.path.getsize(path):
            work = os.path.dirname(path)
            _to_mp4(path, work, os.path.dirname(work), os.path.basename(path), os.path.getmtime(path))
        os.remove(path)
    except Exception as e:
        P.logger.error(f'[녹화] mp4 변환 실패, 원본을 남겨둡니다: {path} {e}')
        try:
            if os.path.exists(path):
                os.replace(path, path + '.failed')
        except OSError:
            pass
    finally:
        with _lock:
            _finalizing.discard(path)


# ---------------------------------------------------------------- 오래된 녹화 정리
def _all_files():
    """이 플러그인이 만든 녹화 파일만 [(날짜, 파일명, 경로, 크기)], 오래된 순"""
    root, out = record_root(), []
    if not os.path.isdir(root):
        return out
    for cam_dir in os.listdir(root):
        cam_path = os.path.join(root, cam_dir)
        if not CAM_DIR_RE.search(cam_dir) or not os.path.isdir(cam_path):
            continue
        for d in os.listdir(cam_path):
            if not DATE_RE.match(d):
                continue
            for f in os.listdir(os.path.join(cam_path, d)):
                if FILE_RE.match(f):
                    path = os.path.join(cam_path, d, f)
                    try:
                        out.append((d, f, path, os.path.getsize(path)))
                    except OSError:
                        pass
    return sorted(out)


def _remove(path):
    os.remove(path)
    try:
        os.rmdir(os.path.dirname(path))      # 비었을 때만 지워짐
    except OSError:
        pass


def cleanup_old():
    files = _all_files()
    days, max_bytes = int(_num('record_keep_days', 7)), _num('record_max_gb', 100) * 1024 ** 3
    limit = (datetime.date.today() - datetime.timedelta(days=days)).strftime('%Y-%m-%d') if days else ''
    total = sum(f[3] for f in files)
    count = 0
    for d, _, path, size in files:
        if not (d < limit or (max_bytes and total > max_bytes)):
            break
        try:
            _remove(path)
            total -= size
            count += 1
        except OSError as e:
            P.logger.error(f'[녹화] 삭제 실패: {e}')
    if count:
        P.logger.info(f'[녹화] 보관 기간/용량 초과로 {count}개 삭제')


# ---------------------------------------------------------------- 외부에서 쓰는 기능
def set_manual(cam_id, on):
    if on:
        _manual[cam_id] = time.time() + max(1, _num('record_manual_max', 60)) * 60
        _fails.pop(cam_id, None)
    else:
        _manual.pop(cam_id, None)
    _wake.set()


def live_source(cam_id, kind, timeout=12):
    """이 화질을 녹화 중이면 나눠 쓸 로컬 HLS 경로, 아니면 None (막 시작했으면 준비될 때까지 기다림)"""
    deadline = time.time() + timeout
    while True:
        rec = _recs.get(cam_id)
        if not _alive(rec) or rec['key'] != f'{cam_id}_{kind}':
            return None
        if rec['ready']:
            return os.path.join(rec['live'], 'index.m3u8')
        if time.time() > deadline:
            return None
        time.sleep(0.3)


def status(cams):
    out = []
    settings = cam_settings([c['id'] for c in cams])
    for c in cams:
        rec = _recs.get(c['id'])
        fail = _fails.get(c['id'])
        ready = bool(_alive(rec) and rec['ready'])
        standby = ready and rec['conf']['motion'] and not rec['clips']      # 움직임을 기다리는 중
        out.append({'id': c['id'], 'name': c.get('name'), 'mode': settings[c['id']]['mode'], 'standby': standby, 'motion_error': motion.error(c['id']),
                    'recording': ready and not standby, 'starting': bool(_alive(rec) and not rec['ready']),
                    'manual': _manual.get(c['id'], 0) > time.time(),
                    'reason': rec['reason'] if rec else '', 'kind': rec['conf']['kind'] if rec else '',
                    'uptime': int(time.time() - rec['started']) if rec else 0,
                    'error': fail['error'] if fail else ''})
    return out


def usage():
    root = record_root()
    path = root
    while not os.path.isdir(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return {'used': sum(f[3] for f in _all_files()), 'free': shutil.disk_usage(path).free, 'low_disk': _low_disk}


# ---------------------------------------------------------------- 목록/재생/삭제
def _cam_dir(cam):
    root = record_root()
    return os.path.join(root, capture.cam_dirname(cam, root))


def list_dates(cam):
    d = _cam_dir(cam)
    if not os.path.isdir(d):
        return []
    out = [{'date': x, 'count': len([f for f in os.listdir(os.path.join(d, x)) if FILE_RE.match(f)])}
           for x in sorted(os.listdir(d), reverse=True) if DATE_RE.match(x)]
    return [x for x in out if x['count']]


def list_files(cam, date):
    d = os.path.join(_cam_dir(cam), date) if DATE_RE.match(date or '') else ''
    if not os.path.isdir(d):
        return []
    out = []
    for f in sorted((f for f in os.listdir(d) if FILE_RE.match(f)), reverse=True):
        st = os.stat(os.path.join(d, f))
        start = datetime.datetime.strptime(date + f[:6], '%Y-%m-%d%H%M%S').timestamp()
        out.append({'name': f, 'time': f'{f[0:2]}:{f[2:4]}:{f[4:6]}', 'size': st.st_size, 'motion': '_m' in f,
                    'duration': max(0, int(st.st_mtime - start))})
    return out


def _safe_file(cam, date, name):
    if not DATE_RE.match(date or '') or not FILE_RE.match(name or ''):
        return None
    path = os.path.join(_cam_dir(cam), date, name)
    return path if os.path.isfile(path) else None


def send_video(cam, date, name, download=False):
    path = _safe_file(cam, date, name)
    if not path:
        return Response('없음', status=404)
    # conditional: 브라우저의 구간 요청(Range)을 처리해야 탐색이 된다
    return send_file(path, mimetype='video/mp4', as_attachment=download, conditional=True,
                     download_name=f'{capture.cam_dirname(cam, record_root())}_{date}_{name}')


def delete_file(cam, date, name):
    path = _safe_file(cam, date, name)
    if not path:
        return False
    _remove(path)
    return True


def delete_date(cam, date):
    files = list_files(cam, date)
    for f in files:
        delete_file(cam, date, f['name'])
    return bool(files)
