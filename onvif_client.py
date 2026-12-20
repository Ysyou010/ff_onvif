"""외부 라이브러리 없이 동작하는 최소 ONVIF 클라이언트 (WS-Discovery + Device/Media/PTZ SOAP)"""
import base64
import datetime
import hashlib
import os
import re
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

NS_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NS_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
NS_SCHEMA = "http://www.onvif.org/ver10/schema"

SOAP_TIMEOUT = 8


class OnvifError(Exception):
    pass


class OnvifAuthError(OnvifError):
    pass


# ---------------------------------------------------------------------------
# XML 헬퍼 (네임스페이스 무시하고 local-name으로 찾기)
# ---------------------------------------------------------------------------
def _local(tag):
    return tag.rsplit('}', 1)[-1]


def _find(elem, *names):
    """하위 요소 중 local-name 경로(names)를 따라 첫 번째 요소 반환"""
    cur = [elem]
    for name in names:
        nxt = []
        for e in cur:
            for c in e.iter():
                if c is not e and _local(c.tag) == name:
                    nxt.append(c)
        if not nxt:
            return None
        cur = nxt
    return cur[0]


def _findall(elem, name):
    return [c for c in elem.iter() if _local(c.tag) == name]


def _text(elem, *names):
    e = _find(elem, *names) if names else elem
    return (e.text or '').strip() if e is not None else ''


# ---------------------------------------------------------------------------
# WS-Discovery
# ---------------------------------------------------------------------------
PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
<e:Header><w:MessageID>uuid:{msgid}</w:MessageID><w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To><w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"""


def discover(timeout=3.0):
    """LAN에서 ONVIF 카메라 검색. [{host, port, xaddr, name, hardware, address}]"""
    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.5)
        msg = PROBE.format(msgid=uuid.uuid4()).encode('utf-8')
        for _ in range(2):  # UDP라 유실 대비 2회 전송
            sock.sendto(msg, ("239.255.255.250", 3702))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                continue
            xaddrs = _text(root, 'XAddrs').split()
            if not xaddrs:
                continue
            # 응답한 IP와 같은 호스트의 xaddr 우선 (IPv6/다른 대역 주소 제외)
            xaddr = next((x for x in xaddrs if urlsplit(x).hostname == addr[0]), xaddrs[0])
            scopes = _text(root, 'Scopes').split()
            info = {'name': '', 'hardware': ''}
            for s in scopes:
                m = re.match(r'onvif://www\.onvif\.org/(name|hardware)/(.+)', s)
                if m:
                    info[m.group(1)] = requests.utils.unquote(m.group(2))
            u = urlsplit(xaddr)
            found[xaddr] = {
                'host': u.hostname or addr[0],
                'port': u.port or 80,
                'xaddr': xaddr,
                'name': info['name'],
                'hardware': info['hardware'],
                'address': _text(root, 'EndpointReference', 'Address'),
            }
    finally:
        sock.close()
    return sorted(found.values(), key=lambda x: socket.inet_aton(x['host']) if re.match(r'^\d+\.\d+\.\d+\.\d+$', x['host']) else b'')


# ---------------------------------------------------------------------------
# SOAP 클라이언트
# ---------------------------------------------------------------------------
class OnvifCamera:
    def __init__(self, host, port=80, username='', password=''):
        self.host = host
        self.port = int(port or 80)
        self.username = username or ''
        self.password = password or ''
        self.device_url = f"http://{host}:{self.port}/onvif/device_service"
        self.media_url = None
        self.time_offset = datetime.timedelta(0)
        self.http_auth = None  # 401이 나오면 HTTP Digest/Basic도 같이 시도
        self.session = requests.Session()

    # --- 보안 헤더 (WS-UsernameToken PasswordDigest) ---
    def _security_header(self):
        if not self.username:
            return ''
        nonce = os.urandom(16)
        created = (datetime.datetime.utcnow() + self.time_offset).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        return (
            '<s:Header><wsse:Security s:mustUnderstand="1" '
            'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
            'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            '<wsse:UsernameToken>'
            f'<wsse:Username>{_xml_escape(self.username)}</wsse:Username>'
            '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f'{digest}</wsse:Password>'
            '<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
            f'{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f'<wsu:Created>{created}</wsu:Created>'
            '</wsse:UsernameToken></wsse:Security></s:Header>'
        )

    def _call(self, url, body, auth=True):
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            f'xmlns:tds="{NS_DEVICE}" xmlns:trt="{NS_MEDIA}" xmlns:tptz="{NS_PTZ}" xmlns:tt="{NS_SCHEMA}">'
            f'{self._security_header() if auth else ""}'
            f'<s:Body>{body}</s:Body></s:Envelope>'
        )
        headers = {'Content-Type': 'application/soap+xml; charset=utf-8'}

        def post(http_auth):
            return self.session.post(url, data=envelope.encode('utf-8'), headers=headers,
                                     timeout=SOAP_TIMEOUT, auth=http_auth)

        try:
            r = post(self.http_auth)
            if r.status_code == 401 and auth and self.username and self.http_auth is None:
                for a in (HTTPDigestAuth(self.username, self.password), HTTPBasicAuth(self.username, self.password)):
                    r = post(a)
                    if r.status_code != 401:
                        self.http_auth = a
                        break
        except requests.RequestException as e:
            raise OnvifError(f"카메라에 연결할 수 없습니다: {url} ({e.__class__.__name__})")

        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            raise OnvifError(f"ONVIF 응답 해석 실패 (HTTP {r.status_code}): {r.text[:200]}")
        fault = _find(root, 'Fault')
        if fault is not None:
            reason = _text(fault, 'Reason', 'Text') or _text(fault, 'faultstring') or 'unknown'
            subcode = ' / '.join(_text(e) for e in _findall(fault, 'Value') if _text(e))
            # 프리셋 개수 초과, 잘못된 값 등은 HTTP 400이어도 인증 문제가 아님
            not_auth = re.search(r'InvalidArgVal|NotSupported|NoProfile|NoToken|NoPTZProfile|TooManyPresets|PresetExist', subcode)
            if 'NotAuthorized' in subcode or r.status_code == 401 or (r.status_code == 400 and not not_auth):
                raise OnvifAuthError(f"인증 실패: 아이디/비밀번호를 확인하세요. ({reason})")
            raise OnvifError(f"ONVIF 오류: {reason} [{subcode}]")
        if r.status_code == 401:
            raise OnvifAuthError("인증 실패 (HTTP 401): 아이디/비밀번호를 확인하세요.")
        return _find(root, 'Body')

    # --- Device ---
    def sync_time(self):
        """카메라 시계와의 차이를 보정 (시간 차이가 크면 인증이 실패함)"""
        try:
            body = self._call(self.device_url, '<tds:GetSystemDateAndTime/>', auth=False)
            utc = _find(body, 'UTCDateTime')
            if utc is None:
                return
            d, t = _find(utc, 'Date'), _find(utc, 'Time')
            cam = datetime.datetime(int(_text(d, 'Year')), int(_text(d, 'Month')), int(_text(d, 'Day')),
                                    int(_text(t, 'Hour')), int(_text(t, 'Minute')), int(_text(t, 'Second')))
            self.time_offset = cam - datetime.datetime.utcnow()
        except Exception:
            pass

    def get_device_information(self):
        body = self._call(self.device_url, '<tds:GetDeviceInformation/>')
        return {k: _text(body, k) for k in ('Manufacturer', 'Model', 'FirmwareVersion', 'SerialNumber')}

    def _resolve_media_url(self):
        if self.media_url:
            return self.media_url
        try:
            body = self._call(self.device_url,
                              '<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>')
            xaddr = _text(body, 'Media', 'XAddr')
        except OnvifError:
            xaddr = ''
        self.media_url = self._fix_host(xaddr) if xaddr else self.device_url
        return self.media_url

    def _fix_host(self, url):
        """카메라가 알려준 주소의 호스트가 접속한 주소와 다르면(NAT/포트포워딩) 접속 주소로 교체"""
        u = urlsplit(url)
        if u.hostname and u.hostname != self.host:
            netloc = f"{self.host}:{u.port or self.port}"
            return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))
        return url

    # --- Media ---
    def get_profiles(self):
        body = self._call(self._resolve_media_url(), '<trt:GetProfiles/>')
        profiles = []
        for p in _findall(body, 'Profiles'):
            venc = _find(p, 'VideoEncoderConfiguration')
            aenc = _find(p, 'AudioEncoderConfiguration')
            width = height = ''
            if venc is not None:
                width, height = _text(venc, 'Resolution', 'Width'), _text(venc, 'Resolution', 'Height')
            profiles.append({
                'token': p.get('token', ''),
                'name': _text(p, 'Name'),
                'video': _text(venc, 'Encoding') if venc is not None else '',
                'width': width,
                'height': height,
                'fps': _text(venc, 'RateControl', 'FrameRateLimit') if venc is not None else '',
                'audio': _text(aenc, 'Encoding') if aenc is not None else '',
            })
        return profiles

    def get_stream_uri(self, token):
        body = self._call(self._resolve_media_url(), (
            '<trt:GetStreamUri><trt:StreamSetup>'
            '<tt:Stream>RTP-Unicast</tt:Stream><tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport>'
            f'</trt:StreamSetup><trt:ProfileToken>{_xml_escape(token)}</trt:ProfileToken></trt:GetStreamUri>'))
        return self._fix_rtsp_host(_text(body, 'MediaUri', 'Uri'))

    def get_snapshot_uri(self, token):
        try:
            body = self._call(self._resolve_media_url(),
                              f'<trt:GetSnapshotUri><trt:ProfileToken>{_xml_escape(token)}</trt:ProfileToken></trt:GetSnapshotUri>')
            uri = _text(body, 'MediaUri', 'Uri')
            return self._fix_host(uri) if uri else ''
        except OnvifError:
            return ''

    # --- PTZ ---
    def ptz_info(self, prefer_token=''):
        """PTZ 지원 여부와 가능한 동작 조회"""
        info = {'supported': False, 'url': '', 'token': '', 'pan_tilt': False, 'zoom': False,
                'home': False, 'max_presets': 0}
        body = self._call(self.device_url,
                          '<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>')
        xaddr = _text(body, 'PTZ', 'XAddr')
        if not xaddr:
            return info
        info['url'] = self._fix_host(xaddr)

        # PTZ 설정이 붙어 있는 프로필로만 제어할 수 있음 (메인 프로필 우선)
        body = self._call(self._resolve_media_url(), '<trt:GetProfiles/>')
        nodes = {p.get('token', ''): _text(p, 'PTZConfiguration', 'NodeToken')
                 for p in _findall(body, 'Profiles') if _find(p, 'PTZConfiguration') is not None}
        if not nodes:
            return info
        info['token'] = prefer_token if prefer_token in nodes else next(iter(nodes))

        body = self._call(info['url'], '<tptz:GetNodes/>')
        node = next((n for n in _findall(body, 'PTZNode') if n.get('token') == nodes[info['token']]), None)
        if node is None:
            return info
        info['pan_tilt'] = _find(node, 'ContinuousPanTiltVelocitySpace') is not None
        info['zoom'] = _find(node, 'ContinuousZoomVelocitySpace') is not None
        info['home'] = _text(node, 'HomeSupported').lower() in ('true', '1')
        info['max_presets'] = int(_text(node, 'MaximumNumberOfPresets') or 0)
        info['supported'] = info['pan_tilt'] or info['zoom'] or info['max_presets'] > 0
        return info

    def _ptz(self, info, command, body=''):
        return self._call(info['url'], f"<tptz:{command}><tptz:ProfileToken>{_xml_escape(info['token'])}"
                                       f"</tptz:ProfileToken>{body}</tptz:{command}>")

    def ptz_move(self, info, x, y, zoom, timeout):
        """속도 -1.0~1.0 (x+ 오른쪽, y+ 위, zoom+ 확대). timeout초 뒤 카메라가 스스로 정지"""
        velocity = ''
        if info['pan_tilt'] and (x or y):
            velocity += f'<tt:PanTilt x="{x:.3f}" y="{y:.3f}"/>'
        if info['zoom'] and zoom:
            velocity += f'<tt:Zoom x="{zoom:.3f}"/>'
        if not velocity:
            raise OnvifError('이 카메라가 지원하지 않는 동작입니다.')
        self._ptz(info, 'ContinuousMove', f'<tptz:Velocity>{velocity}</tptz:Velocity>'
                                          f'<tptz:Timeout>PT{int(timeout)}S</tptz:Timeout>')

    def ptz_stop(self, info):
        self._ptz(info, 'Stop', '<tptz:PanTilt>true</tptz:PanTilt><tptz:Zoom>true</tptz:Zoom>')

    def ptz_presets(self, info):
        body = self._ptz(info, 'GetPresets')
        return [{'token': p.get('token', ''), 'name': _text(p, 'Name') or p.get('token', '')}
                for p in _findall(body, 'Preset')]

    def ptz_goto_preset(self, info, token):
        self._ptz(info, 'GotoPreset', f'<tptz:PresetToken>{_xml_escape(token)}</tptz:PresetToken>')

    def ptz_set_preset(self, info, name):
        body = self._ptz(info, 'SetPreset', f'<tptz:PresetName>{_xml_escape(name)}</tptz:PresetName>')
        return _text(body, 'PresetToken')

    def ptz_remove_preset(self, info, token):
        self._ptz(info, 'RemovePreset', f'<tptz:PresetToken>{_xml_escape(token)}</tptz:PresetToken>')

    def ptz_goto_home(self, info):
        self._ptz(info, 'GotoHomePosition')

    def _fix_rtsp_host(self, url):
        u = urlsplit(url)
        if u.hostname and u.hostname != self.host:
            netloc = self.host + (f":{u.port}" if u.port else '')
            return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))
        return url

    def probe_all(self):
        """장치 정보 + 프로필별 RTSP/스냅샷 주소를 한 번에 조회"""
        self.sync_time()
        info = self.get_device_information()
        profiles = self.get_profiles()
        for p in profiles:
            try:
                p['rtsp'] = self.get_stream_uri(p['token'])
            except OnvifError as e:
                p['rtsp'] = ''
                p['error'] = str(e)
            p['snapshot'] = self.get_snapshot_uri(p['token'])
        return {'info': info, 'profiles': profiles}


def _xml_escape(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            .replace('"', '&quot;').replace("'", '&apos;'))


def rtsp_with_auth(url, username, password):
    """RTSP 주소에 계정 정보를 넣는다 (이미 있으면 그대로)"""
    if not url or not username:
        return url
    u = urlsplit(url)
    if u.username:
        return url
    netloc = f"{quote(username, safe='')}:{quote(password or '', safe='')}@{u.netloc}"
    return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


def mask_url(url):
    """로그용: 주소의 비밀번호 가리기"""
    return re.sub(r'://([^:/@]+):([^@]*)@', r'://\1:****@', url or '')
