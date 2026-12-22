"""ONVIF 이벤트(PullPoint)로 카메라의 움직임 감지 상태를 받아온다"""
import re
import threading
import time

from .onvif_client import OnvifAuthError, OnvifCamera, OnvifError
from .setup import P

# 카메라마다 이름이 다른 움직임 계열 이벤트 (가림 감지, 소리 감지 등은 제외)
TOPIC_RE = re.compile(r'Motion|People|Human|Person|Vehicle|Pet|LineCross|Intrusion|FieldDetector|ObjectsInside', re.I)
SUBSCRIBE_SEC = 300
PULL_SEC = 3                 # 길게 기다리면 10초쯤에 연결을 끊는 카메라가 있음 (Tapo C210)
PULL_RETRY = 3               # 연결이 끊겨도 구독은 살아 있으므로 이만큼은 다시 요청
RETRY_DELAYS = [5, 10, 30, 60]
AUTH_RETRY = 300             # 인증 실패를 자주 반복하면 계정이 잠길 수 있음

_watchers = {}               # cam_id -> _Watcher
_lock = threading.Lock()


def _signature(cam):
    return tuple(str(cam.get(k) or '') for k in ('host', 'port', 'username', 'password', 'xaddr'))


class _Watcher:
    def __init__(self, cam):
        self.cam = cam
        self.signature = _signature(cam)
        self.stopped = threading.Event()
        self.on = set()          # 지금 감지 중인 (이벤트, 규칙)
        self.since = 0           # 이번 감지가 시작된 시각
        self.last = 0            # 마지막으로 감지 중이던 시각
        self.connected = False
        self.error = ''
        threading.Thread(target=self.run, daemon=True, name=f"ff_onvif_motion_{cam['id']}").start()

    def update(self, key, value):
        now = time.time()
        if value:
            if not self.on:
                self.since = now
            self.on.add(key)
            self.last = now
        elif key in self.on:
            self.last = now
            self.on.discard(key)

    def clear(self):
        if self.on:
            self.last = time.time()
            self.on.clear()

    def pull_loop(self):
        cam = self.cam
        client = OnvifCamera(cam['host'], cam.get('port') or 80, cam.get('username'), cam.get('password'), cam.get('xaddr', ''))
        client.sync_time()
        while not self.stopped.is_set():
            sub = client.create_pull_point(SUBSCRIBE_SEC)
            if not self.connected:
                P.logger.info(f"[움직임] 감시 시작: {cam.get('name')}")
            self.connected, self.error = True, ''
            until = time.time() + max(20, sub['seconds'] - PULL_SEC - 10)
            first, broken = True, 0
            try:
                while time.time() < until and not self.stopped.is_set():
                    started = time.time()
                    seen = set()
                    try:
                        events = client.pull_events(sub, PULL_SEC)
                    except OnvifAuthError:
                        raise
                    except OnvifError:
                        broken += 1
                        if broken >= PULL_RETRY:
                            raise
                        self.stopped.wait(1)
                        continue
                    broken = 0
                    for topic, source, value in events:
                        if TOPIC_RE.search(topic):
                            seen.add((topic, source))
                            self.update((topic, source), value)
                    if first:
                        # 새로 구독하면 현재 상태를 알려준다. 안 알려준 감지는 끝난 것 ('끝' 이벤트를 놓쳐도 계속 녹화되지 않게)
                        for key in list(self.on - seen):
                            self.update(key, False)
                        first = False
                    if time.time() - started < 1:     # 같은 상태를 쉬지 않고 돌려주는 카메라가 있음
                        self.stopped.wait(1)
            finally:
                client.unsubscribe(sub)

    def run(self):
        fails = 0
        while not self.stopped.is_set():
            started = time.time()
            try:
                self.pull_loop()
            except Exception as e:
                if self.stopped.is_set():
                    break
                fails = 1 if time.time() - started > 120 else fails + 1
                delay = AUTH_RETRY if isinstance(e, OnvifAuthError) else RETRY_DELAYS[min(fails, len(RETRY_DELAYS)) - 1]
                self.connected, self.error = False, str(e)[:200]
                self.clear()
                P.logger.warning(f"[움직임] {self.cam.get('name')} 감시 끊김, {delay}초 후 다시 시도: {self.error}")
                self.stopped.wait(delay)


def sync(cams):
    """감시할 카메라 목록에 맞춰 시작/중지"""
    want = {c['id']: c for c in cams}
    with _lock:
        for cam_id, w in list(_watchers.items()):
            if cam_id not in want or w.signature != _signature(want[cam_id]):
                w.stopped.set()
                del _watchers[cam_id]
        for cam_id, cam in want.items():
            if cam_id not in _watchers:
                _watchers[cam_id] = _Watcher(cam)


def state(cam_id):
    """(감지 중인지, 감지 시작 시각, 마지막 감지 시각)"""
    w = _watchers.get(cam_id)
    return (bool(w.on), w.since, w.last) if w else (False, 0, 0)


def error(cam_id):
    w = _watchers.get(cam_id)
    return w.error if w else ''
