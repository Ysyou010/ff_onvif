import base64
import json
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid

import requests
from flask import Response, jsonify, render_template
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

from .setup import *  # noqa
from . import capture, ffutil, m3u, ptz, record, stream
from .onvif_client import OnvifCamera, OnvifError, discover, mask_url, rtsp_with_auth

SNAPSHOT_CACHE_SEC = 1.0
_snap_cache = {}          # cam_id -> (time, bytes, mimetype)
_snap_locks = {}
_snap_auth = {}           # cam_id -> 성공한 HTTP 인증 방식


class ModuleMain(PluginModuleBase):
    def __init__(self, P):
        super(ModuleMain, self).__init__(P, name='main', first_menu='view')
        self.db_default = {
            f'{self.name}_db_version': '1',
            'cameras': '[]',
            'use_audio': 'True',
            'rtsp_transport': 'tcp',
            'hls_time': '1',
            'hls_list_size': '4',
            'idle_timeout': '30',
            'max_streams': '6',
            'snapshot_interval': '3',
            'grid_columns': '3',
            'm3u_kind': 'main',
            'm3u_group': 'CCTV',
            'capture_enabled': 'False',
            'capture_times': '',
            'capture_interval': '0',
            'capture_schedule': '',     # 요일·시간대별 일정 JSON. 비어 있으면 예전 capture_times/interval을 이어받음
            'capture_cameras': 'all',
            'capture_cam_modes': '',    # 카메라별 설정 JSON. 비어 있으면 예전 capture_cameras 선택을 이어받음
            'capture_source': 'main',
            'capture_path': capture.DEFAULT_PATH,
            'capture_keep_days': '30',
            'record_modes': '',         # 카메라별 설정 JSON. 비어 있으면 예전 공통 설정(record_mode, schedule, cameras, source)을 이어받음
            'record_mode': 'off',
            'record_schedule': '',
            'record_cameras': 'all',
            'record_motion_pre': '5',
            'record_motion_post': '10',
            'record_source': 'main',
            'record_audio': 'True',
            'record_segment_min': '10',
            'record_manual_max': '60',
            'record_path': record.DEFAULT_PATH,
            'record_keep_days': '7',
            'record_max_gb': '100',
            'record_min_free_gb': '10',
            'hevc_mode': 'transcode',
            'transcode_max_height': '1080',
        }

    # ------------------------------------------------------------------
    # 카메라 저장소 (ModelSetting의 cameras 키에 JSON으로 저장)
    # ------------------------------------------------------------------
    @staticmethod
    def get_cameras():
        try:
            return json.loads(P.ModelSetting.get('cameras') or '[]')
        except Exception:
            return []

    @staticmethod
    def save_cameras(cams):
        P.ModelSetting.set('cameras', json.dumps(cams, ensure_ascii=False))

    def get_camera(self, cam_id):
        return next((c for c in self.get_cameras() if c.get('id') == cam_id), None)

    @staticmethod
    def public_camera(c):
        """화면 표시용 (비밀번호 제외)"""
        return {k: v for k, v in c.items() if k != 'password'} | {
            'has_password': bool(c.get('password')),
            'rtsp_main': mask_url(c.get('rtsp_main', '')),
            'rtsp_sub': mask_url(c.get('rtsp_sub', '')),
        }

    # ------------------------------------------------------------------
    def plugin_load(self):
        stream.ensure_watchdog()
        capture.start_scheduler(self.get_cameras)
        record.start_supervisor(self.get_cameras)

    def plugin_unload(self):
        record.shutdown()
        stream.stop_all()

    def process_menu(self, sub, req):
        try:
            arg = P.ModelSetting.to_dict() or {}
            for k, v in self.db_default.items():
                arg.setdefault(k, v)
            arg.pop('cameras', None)
            cams = [self.public_camera(c) for c in self.get_cameras()]
            arg['cameras_json'] = json.dumps(cams, ensure_ascii=False).replace('<', '\\u003c')
            if sub == 'record_setting':
                conf = record.cam_settings([c['id'] for c in cams])
                arg['record_modes_json'] = json.dumps(conf, ensure_ascii=False).replace('<', '\\u003c')
            if sub == 'capture':
                arg['capture_rules_json'] = json.dumps(capture.schedule_rules(), ensure_ascii=False).replace('<', '\\u003c')
                conf = capture.cam_settings([c['id'] for c in cams])
                arg['capture_cam_modes_json'] = json.dumps(conf, ensure_ascii=False).replace('<', '\\u003c')
            if sub == 'setting':
                use_apikey = F.SystemModelSetting.get_bool('use_apikey')
                arg['apikey'] = F.SystemModelSetting.get('apikey') if use_apikey else ''
            return render_template(f'{P.package_name}_{self.name}_{sub}.html', arg=arg)
        except Exception:
            P.logger.error(traceback.format_exc())
            return f"<pre>{traceback.format_exc()}</pre>"

    def process_command(self, command, arg1, arg2, arg3, req):
        try:
            if command == 'discover':
                devices = discover(timeout=3.0)
                known = {(c['host'], int(c.get('port', 80))) for c in self.get_cameras()}
                for d in devices:
                    d['registered'] = (d['host'], int(d['port'])) in known
                return jsonify({'ret': 'success', 'list': devices,
                                'msg': f'{len(devices)}대 발견' if devices else
                                '발견된 카메라가 없습니다. 카메라의 ONVIF 기능이 켜져 있는지 확인하세요. '
                                'FlaskFarm을 도커 bridge 네트워크로 실행 중이면 검색이 되지 않으니 IP를 직접 입력하세요.'})

            if command == 'probe':
                data = json.loads(arg1)
                password = data.get('password', '')
                if not password and data.get('id'):   # 수정 시 비밀번호 칸을 비워두면 기존 값 사용
                    old = self.get_camera(data['id'])
                    password = old.get('password', '') if old else ''
                xaddr = data.get('xaddr', '')
                if not xaddr and data.get('id'):
                    old = self.get_camera(data['id'])
                    xaddr = old.get('xaddr', '') if old else ''
                cam = OnvifCamera(data['host'].strip(), data.get('port') or 80, data.get('username', '').strip(),
                                  password, xaddr)
                result = cam.probe_all()
                for p in result['profiles']:
                    p['rtsp'] = p.get('rtsp', '')
                return jsonify({'ret': 'success', 'data': result})

            if command == 'preview':
                return jsonify(self.preview(json.loads(arg1), arg2))

            if command == 'save_camera':
                data = json.loads(arg1)
                cams = self.get_cameras()
                cam = next((c for c in cams if data.get('id') and c['id'] == data['id']), None)
                if cam is None:
                    cam = {'id': uuid.uuid4().hex[:8]}
                    cams.append(cam)
                for k in ('name', 'host', 'port', 'username', 'main_token', 'sub_token', 'xaddr',
                          'snapshot_uri', 'manufacturer', 'model', 'main_desc', 'sub_desc'):
                    if k in data:
                        cam[k] = str(data[k]).strip()
                # 화면에는 비밀번호가 가려진 RTSP 주소가 가므로, 가려진 값이 그대로 오면 기존 값 유지
                for k in ('rtsp_main', 'rtsp_sub'):
                    v = str(data.get(k, '')).strip()
                    if '****' not in v:
                        cam[k] = v
                if data.get('password'):
                    cam['password'] = data['password']
                cam.setdefault('password', '')
                if not cam.get('name'):
                    cam['name'] = cam.get('host', 'camera')
                if not cam.get('rtsp_main'):
                    return jsonify({'ret': 'warning', 'msg': '메인 RTSP 주소가 없습니다. ONVIF 조회를 먼저 하세요.'})
                self.save_cameras(cams)
                stream.stop(f"{cam['id']}_main")
                stream.stop(f"{cam['id']}_sub")
                _snap_cache.pop(cam['id'], None)
                _snap_auth.pop(cam['id'], None)
                return jsonify({'ret': 'success', 'msg': '저장했습니다.',
                                'list': [self.public_camera(c) for c in cams]})

            if command == 'delete_camera':
                cams = [c for c in self.get_cameras() if c['id'] != arg1]
                self.save_cameras(cams)
                stream.stop(f"{arg1}_main")
                stream.stop(f"{arg1}_sub")
                return jsonify({'ret': 'success', 'msg': '삭제했습니다.',
                                'list': [self.public_camera(c) for c in cams]})

            if command == 'move_camera':
                cams = self.get_cameras()
                idx = next((i for i, c in enumerate(cams) if c['id'] == arg1), -1)
                j = idx + (-1 if arg2 == 'up' else 1)
                if idx >= 0 and 0 <= j < len(cams):
                    cams[idx], cams[j] = cams[j], cams[idx]
                    self.save_cameras(cams)
                return jsonify({'ret': 'success', 'list': [self.public_camera(c) for c in cams]})

            if command == 'get_camera':
                cam = self.get_camera(arg1)
                return jsonify({'ret': 'success', 'data': self.public_camera(cam) if cam else None})

            if command == 'play':
                # arg1=cam_id, arg2=main|sub
                cam = self.get_camera(arg1)
                if not cam:
                    return jsonify({'ret': 'error', 'msg': '카메라 없음'})
                key, kind, err = self.start_stream(cam, arg2)
                if err:
                    return jsonify({'ret': 'error', 'msg': err})
                return jsonify({'ret': 'success', 'key': key, 'kind': kind,
                                'url': f"/{P.package_name}/ajax/{self.name}/hls?key={key}"})

            if command == 'stop':
                stream.stop(arg1)
                return jsonify({'ret': 'success'})

            if command == 'status':
                return jsonify({'ret': 'success', 'list': stream.status()})

            # ---------------- PTZ ----------------
            if command.startswith('ptz_'):
                return self.ptz_command(command, arg1, arg2)

            # ---------------- 캡처 ----------------
            if command == 'capture_now':
                cams = self.get_cameras()
                if arg1 and arg1 != 'all':
                    cams = [c for c in cams if c['id'] == arg1]
                results = capture.capture_cameras(cams, tag=' 수동')
                ok = sum(1 for r in results if r['ok'])
                fails = [f"{r['name']}: {r['result']}" for r in results if not r['ok']]
                return jsonify({'ret': 'success' if not fails else 'warning', 'results': results,
                                'msg': f'{ok}/{len(results)}대 캡처 완료' + ('<br>' + '<br>'.join(fails) if fails else '')})

            if command == 'capture_next':
                return jsonify({'ret': 'success', 'list': capture.next_runs(self.get_cameras())})

            if command == 'capture_dates':
                cam = self.get_camera(arg1)
                return jsonify({'ret': 'success', 'list': capture.list_dates(cam) if cam else []})

            if command == 'capture_files':
                cam = self.get_camera(arg1)
                return jsonify({'ret': 'success', 'list': capture.list_files(cam, arg2) if cam else []})

            if command == 'capture_delete':
                cam = self.get_camera(arg1)
                ok = bool(cam) and capture.delete_file(cam, arg2, arg3)
                return jsonify({'ret': 'success' if ok else 'error', 'msg': None if ok else '삭제 실패'})

            if command == 'capture_delete_date':
                cam = self.get_camera(arg1)
                ok = bool(cam) and capture.delete_date(cam, arg2)
                return jsonify({'ret': 'success' if ok else 'error', 'msg': '삭제했습니다.' if ok else '삭제 실패'})

            # ---------------- 녹화 ----------------
            if command in ('record_start', 'record_stop'):
                cam = self.get_camera(arg1)
                if not cam:
                    return jsonify({'ret': 'error', 'msg': '카메라 없음'})
                record.set_manual(cam['id'], command == 'record_start')
                return jsonify({'ret': 'success'})

            if command == 'record_status':
                ret = {'ret': 'success', 'list': record.status(self.get_cameras())}
                if arg1 == 'usage':
                    ret['usage'] = record.usage()
                return jsonify(ret)

            if command == 'record_dates':
                cam = self.get_camera(arg1)
                return jsonify({'ret': 'success', 'list': record.list_dates(cam) if cam else []})

            if command == 'record_files':
                cam = self.get_camera(arg1)
                return jsonify({'ret': 'success', 'list': record.list_files(cam, arg2) if cam else []})

            if command == 'record_delete':
                cam = self.get_camera(arg1)
                ok = bool(cam) and record.delete_file(cam, arg2, arg3)
                return jsonify({'ret': 'success' if ok else 'error', 'msg': None if ok else '삭제 실패'})

            if command == 'record_delete_date':
                cam = self.get_camera(arg1)
                ok = bool(cam) and record.delete_date(cam, arg2)
                return jsonify({'ret': 'success' if ok else 'error', 'msg': '삭제했습니다.' if ok else '삭제 실패'})

            if command == 'stop_all':
                stream.stop_all()
                return jsonify({'ret': 'success', 'msg': '모든 스트림을 중지했습니다.'})

            return jsonify({'ret': 'error', 'msg': f'알 수 없는 명령: {command}'})
        except OnvifError as e:
            return jsonify({'ret': 'error', 'msg': str(e)})
        except Exception as e:
            P.logger.error(traceback.format_exc())
            return jsonify({'ret': 'error', 'msg': str(e)})

    @staticmethod
    def start_stream(cam, kind):
        """(key, 실제 kind, 에러 메시지 또는 None)"""
        kind = 'sub' if kind == 'sub' and cam.get('rtsp_sub') else 'main'
        url = rtsp_with_auth(cam.get(f'rtsp_{kind}'), cam.get('username'), cam.get('password'))
        key = f"{cam['id']}_{kind}"
        # 녹화 중이면 카메라에 또 접속하지 않고 녹화 영상을 나눠 쓴다 (녹화 쪽에서 이미 AAC로 변환됨)
        shared = record.live_source(cam['id'], kind)
        if shared:
            return key, kind, stream.start(key, shared, 'AAC')
        # 프로필 설명 '코덱 / 해상도 / fps / 오디오'로 오디오 코덱 판단 (빈 칸은 빠지므로 전체에서 찾음)
        return key, kind, stream.start(key, url, cam.get(f'{kind}_desc') or '')

    def ptz_command(self, command, cam_id, value):
        cam = self.get_camera(cam_id)
        if not cam:
            return jsonify({'ret': 'error', 'msg': '카메라 없음'})
        ret = {'ret': 'success'}
        if command == 'ptz_info':
            info = ptz.info(cam)
            ret['data'] = {k: v for k, v in info.items() if k not in ('url', 'token')}
        elif command == 'ptz_move':
            v = json.loads(value)
            ptz.move(cam, v.get('x'), v.get('y'), v.get('zoom'))
        elif command == 'ptz_stop':
            ptz.stop(cam)
        elif command == 'ptz_home':
            ptz.goto_home(cam)
        elif command == 'ptz_goto':
            ptz.goto_preset(cam, value)
        elif command == 'ptz_preset_save':
            name = (value or '').strip()
            if not name:
                return jsonify({'ret': 'warning', 'msg': '프리셋 이름을 입력하세요.'})
            ret['presets'] = ptz.save_preset(cam, name)
        elif command == 'ptz_preset_delete':
            ret['presets'] = ptz.remove_preset(cam, value)
        else:
            return jsonify({'ret': 'error', 'msg': f'알 수 없는 명령: {command}'})
        return jsonify(ret)

    # /ff_onvif/api/<sub>?apikey=... (외부 플레이어용, API KEY는 프레임워크가 검사)
    def process_api(self, sub, req):
        try:
            # API KEY를 끄면 프레임워크가 검사 없이 통과시키므로, 카메라 영상이 공개되지 않게 막는다
            if not F.SystemModelSetting.get_bool('use_apikey'):
                return Response('FlaskFarm 시스템 설정에서 API KEY 사용을 켜야 합니다.', status=403)
            if sub in ('m3u', 'list.m3u'):
                return m3u.make(self.get_cameras(), req)
            extra = {'apikey': req.args.get('apikey', '')}
            if sub == 'play.m3u8':
                cam = self.get_camera(req.args.get('id', ''))
                if not cam:
                    return Response('no camera', status=404)
                key, _, err = self.start_stream(cam, req.args.get('kind', 'main'))
                if err:
                    return Response(err, status=502)
                return stream.playlist(key, seg_url='seg.ts', extra=extra)
            if sub == 'seg.ts':
                return stream.segment(req.args.get('key', ''), req.args.get('name', ''))
            return Response('not found', status=404)
        except Exception as e:
            P.logger.error(traceback.format_exc())
            return Response(str(e), status=500)

    # /ff_onvif/ajax/main/<sub> (로그인 필요)
    def process_ajax(self, sub, req):
        try:
            if sub == 'hls':
                return stream.playlist(req.args.get('key', ''))
            if sub == 'seg':
                return stream.segment(req.args.get('key', ''), req.args.get('name', ''))
            if sub == 'snapshot':
                return self.snapshot(req.args.get('id', ''))
            if sub == 'record_video':
                cam = self.get_camera(req.args.get('id', ''))
                if not cam:
                    return Response('no camera', status=404)
                return record.send_video(cam, req.args.get('date', ''), req.args.get('name', ''),
                                         download=req.args.get('dl') == '1')
            if sub == 'capture_img':
                cam = self.get_camera(req.args.get('id', ''))
                if not cam:
                    return Response('no camera', status=404)
                return capture.send_image(cam, req.args.get('date', ''), req.args.get('name', ''),
                                          download=req.args.get('dl') == '1')
            return Response('not found', status=404)
        except Exception as e:
            P.logger.error(traceback.format_exc())
            return Response(str(e), status=500)

    # ------------------------------------------------------------------
    # 스냅샷: ONVIF 스냅샷 주소 → 실패 시 ffmpeg로 서브스트림에서 1프레임 추출
    # ------------------------------------------------------------------
    def snapshot(self, cam_id):
        cam = self.get_camera(cam_id)
        if not cam:
            return Response('no camera', status=404)
        lock = _snap_locks.setdefault(cam_id, threading.Lock())
        with lock:
            cached = _snap_cache.get(cam_id)
            if cached and time.time() - cached[0] < SNAPSHOT_CACHE_SEC:
                data, mime = cached[1], cached[2]
            else:
                data, mime = self._fetch_snapshot(cam)
                if data is None and cached and stream.in_use(cam_id):
                    data, mime = cached[1], cached[2]     # 스트림 시작 중에는 직전 화면 유지
                if data is None:
                    return Response('snapshot failed', status=502)
                _snap_cache[cam_id] = (time.time(), data, mime)
        resp = Response(data, mimetype=mime)
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    def preview(self, data, kind):
        """저장 전 미리보기: 입력한 계정으로 메인/서브 RTSP 또는 스냅샷 주소에서 사진 1장"""
        old = self.get_camera(data.get('id')) if data.get('id') else None
        user = str(data.get('username', '')).strip()
        pw = data.get('password') or (old.get('password', '') if old else '')   # 수정 시 빈칸이면 기존 값
        if kind == 'snapshot':
            uri = str(data.get('snapshot_uri', '')).strip()
            if not uri:
                return {'ret': 'error', 'msg': '스냅샷 주소 없음'}
            t = time.time()
            last = ''
            for a in ([HTTPDigestAuth(user, pw), HTTPBasicAuth(user, pw)] if user else [None]):
                try:
                    r = requests.get(uri, auth=a, timeout=8, verify=False)
                except requests.RequestException as e:
                    return {'ret': 'error', 'msg': f'연결 실패 ({e.__class__.__name__})'}
                if r.status_code == 200 and r.content[:2] == b'\xff\xd8':
                    return {'ret': 'success', 'image': base64.b64encode(r.content).decode(),
                            'elapsed': round(time.time() - t, 1)}
                last = '인증 실패 (아이디/비밀번호 확인)' if r.status_code == 401 else \
                    f'HTTP {r.status_code}' + ('' if r.status_code != 200 else ' (JPEG 아님)')
            return {'ret': 'error', 'msg': last}

        kind = 'sub' if kind == 'sub' else 'main'
        url = str(data.get(f'rtsp_{kind}', '')).strip()
        if '****' in url:   # 화면에는 가려진 주소가 가므로 저장된 주소 사용
            url = old.get(f'rtsp_{kind}', '') if old else ''
        if not url:
            return {'ret': 'error', 'msg': 'RTSP 주소 없음'}
        # 이미 재생 중인 카메라는 동시 접속을 거부할 수 있어 재생 영상에서 추출
        if old and old.get(f'rtsp_{kind}') == url and f"{old['id']}_{kind}" in stream.in_use(old['id']):
            frame = stream.grab_frame(f"{old['id']}_{kind}")
            if frame:
                return {'ret': 'success', 'image': base64.b64encode(frame).decode(), 'elapsed': 0, 'note': '재생 중인 영상'}
        ffmpeg = ffutil.ffmpeg_bin()
        if not ffmpeg:
            return {'ret': 'error', 'msg': 'ffmpeg가 설치되어 있지 않습니다.'}
        t = time.time()
        try:
            r = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                                '-rtsp_transport', P.ModelSetting.get('rtsp_transport') or 'tcp',
                                *ffutil.rtsp_timeout_args(8), '-i', rtsp_with_auth(url, user, pw),
                                '-an', '-frames:v', '1', '-vf', "scale='min(960,iw)':-2", '-q:v', '5',
                                '-f', 'image2', '-c:v', 'mjpeg', 'pipe:1'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        except subprocess.TimeoutExpired:
            return {'ret': 'error', 'msg': '시간 초과 (주소/네트워크 확인)'}
        if r.stdout[:2] == b'\xff\xd8':
            return {'ret': 'success', 'image': base64.b64encode(r.stdout).decode(), 'elapsed': round(time.time() - t, 1)}
        err = mask_url(r.stderr.decode('utf-8', 'ignore')).strip()
        if '401' in err:
            msg = '인증 실패 (아이디/비밀번호 확인)'
        elif re.search(r'404|Not Found', err):
            msg = '주소가 잘못됐습니다 (404)'
        elif re.search(r'Connection refused|No route|timed out|Operation timed out', err):
            msg = '카메라에 연결할 수 없습니다'
        else:
            msg = err.splitlines()[-1][-200:] if err else f'exit {r.returncode}'
        return {'ret': 'error', 'msg': msg}

    def _fetch_snapshot(self, cam):
        uri = cam.get('snapshot_uri')
        user, pw = cam.get('username', ''), cam.get('password', '')
        if uri:
            auths = [_snap_auth[cam['id']]] if cam['id'] in _snap_auth else \
                ([HTTPDigestAuth(user, pw), HTTPBasicAuth(user, pw)] if user else [None])
            for a in auths:
                try:
                    r = requests.get(uri, auth=a, timeout=5)
                    if r.status_code == 200 and r.content[:2] == b'\xff\xd8':
                        _snap_auth[cam['id']] = a
                        return r.content, 'image/jpeg'
                except requests.RequestException:
                    pass
            _snap_auth.pop(cam['id'], None)

        # 같은 스트림의 동시 접속을 거부하는 카메라가 있어, 재생 중이면 재생 영상에서 추출
        keys = stream.in_use(cam['id'])
        if keys:
            data = next(filter(None, map(stream.grab_frame, keys)), None)
            return (data, 'image/jpeg') if data else (None, None)

        ffmpeg = shutil.which('ffmpeg')
        rtsp = cam.get('rtsp_sub') or cam.get('rtsp_main')
        if not ffmpeg or not rtsp:
            return None, None
        try:
            r = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error',
                                '-rtsp_transport', P.ModelSetting.get('rtsp_transport') or 'tcp',
                                *ffutil.rtsp_timeout_args(5), '-i', rtsp_with_auth(rtsp, user, pw),
                                '-frames:v', '1', '-q:v', '5', '-f', 'image2', '-c:v', 'mjpeg', 'pipe:1'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            if r.stdout:
                return r.stdout, 'image/jpeg'
            P.logger.warning(f"[snapshot] ffmpeg 실패 {cam.get('name')}: {mask_url(r.stderr.decode('utf-8', 'ignore'))[-300:]}")
        except subprocess.TimeoutExpired:
            P.logger.warning(f"[snapshot] ffmpeg 시간 초과 {cam.get('name')}")
        return None, None
