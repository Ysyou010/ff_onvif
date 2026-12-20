"""PTZ(팬/틸트/줌) 제어: 카메라별 ONVIF 연결을 재사용하고, 정지 명령이 유실돼도 자동으로 멈춘다"""
import threading

from .onvif_client import OnvifAuthError, OnvifCamera, OnvifError
from .setup import P

MAX_MOVE_SEC = 10     # 버튼을 계속 누르고 있어도 이 시간이 지나면 정지

_sessions = {}
_sessions_lock = threading.Lock()


class _Session:
    def __init__(self, cam):
        self.cam = cam
        self.lock = threading.RLock()
        self.client = None
        self.info = None
        self.timer = None
        self.move_id = 0

    def connect(self):
        if self.client is None:
            client = OnvifCamera(self.cam['host'], self.cam.get('port') or 80,
                                 self.cam.get('username'), self.cam.get('password'), self.cam.get('xaddr', ''))
            client.sync_time()
            self.info = client.ptz_info(self.cam.get('main_token'))
            self.client = client
        return self.client, self.info

    def run(self, func):
        """func(client, info) 실행. 카메라 재부팅/시계 변경으로 인증이 풀리면 1회 재접속"""
        with self.lock:
            try:
                return func(*self.connect())
            except OnvifAuthError:
                self.client = None
                return func(*self.connect())
            except OnvifError:
                self.client = None     # 다음 명령 때 새로 접속
                raise

    def cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def auto_stop(self, move_id):
        try:
            with self.lock:
                if move_id != self.move_id:
                    return
                self.timer = None
                self.run(lambda c, i: c.ptz_stop(i))
            P.logger.info(f"[PTZ] {self.cam.get('name')} 자동 정지 ({MAX_MOVE_SEC}초)")
        except Exception as e:
            P.logger.error(f"[PTZ] {self.cam.get('name')} 자동 정지 실패: {e}")


def _session(cam):
    if not cam.get('host'):
        raise OnvifError('ONVIF 주소(IP)가 없는 카메라입니다.')
    keys = ('host', 'port', 'username', 'password', 'main_token', 'xaddr')
    with _sessions_lock:
        s = _sessions.get(cam['id'])
        if s is None or any(s.cam.get(k) != cam.get(k) for k in keys):   # 카메라 정보가 바뀌면 새로 접속
            s = _sessions[cam['id']] = _Session(dict(cam))
        return s


def _need(info):
    if not info['supported']:
        raise OnvifError('PTZ를 지원하지 않는 카메라입니다.')


def _clamp(v):
    v = float(v or 0)
    if v != v:
        raise ValueError('잘못된 속도 값')
    return max(-1.0, min(1.0, v))


def info(cam):
    return _session(cam).run(lambda c, i: dict(i, presets=c.ptz_presets(i) if i['max_presets'] else []))


def move(cam, x=0, y=0, zoom=0):
    x, y, zoom = _clamp(x), _clamp(y), _clamp(zoom)
    if not (x or y or zoom):
        return stop(cam)
    s = _session(cam)

    def func(c, i):
        _need(i)
        c.ptz_move(i, x, y, zoom, MAX_MOVE_SEC)

    with s.lock:
        s.run(lambda c, i: _need(i))
        s.cancel_timer()
        s.move_id += 1
        # 응답만 유실되고 카메라는 움직일 수 있으므로 명령 전에 타이머부터 건다
        s.timer = threading.Timer(MAX_MOVE_SEC, s.auto_stop, args=(s.move_id,))
        s.timer.daemon = True
        s.timer.start()
        s.run(func)


def stop(cam):
    s = _session(cam)

    def func(c, i):
        _need(i)
        c.ptz_stop(i)

    with s.lock:
        s.run(func)            # 실패하면 자동 정지 타이머를 남겨 둔다
        s.move_id += 1
        s.cancel_timer()


def _command(cam, method, *args):
    def func(c, i):
        _need(i)
        return getattr(c, method)(i, *args)
    return _session(cam).run(func)


def goto_preset(cam, token):
    _command(cam, 'ptz_goto_preset', token)


def goto_home(cam):
    _command(cam, 'ptz_goto_home')


def save_preset(cam, name):
    _command(cam, 'ptz_set_preset', name)
    return _command(cam, 'ptz_presets')


def remove_preset(cam, token):
    _command(cam, 'ptz_remove_preset', token)
    return _command(cam, 'ptz_presets')
