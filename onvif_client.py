"""외부 라이브러리 없이 동작하는 최소 ONVIF 클라이언트 (WS-Discovery + Device/Media/PTZ SOAP)"""
import base64
import datetime
import hashlib
import os
import re
import select
import socket
import struct
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlsplit, urlunsplit

import requests
import urllib3
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # 카메라 HTTPS는 대부분 자체 서명 인증서

NS_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NS_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
NS_MEDIA2 = "http://www.onvif.org/ver20/media/wsdl"
NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
NS_EVENTS = "http://www.onvif.org/ver10/events/wsdl"
NS_WSA = "http://www.w3.org/2005/08/addressing"
NS_WSNT = "http://docs.oasis-open.org/wsn/b-2"
NS_SCHEMA = "http://www.onvif.org/ver10/schema"

SOAP_TIMEOUT = 8
# 장치 서비스 경로를 모를 때 차례로 시도 (대부분 첫 번째)
DEVICE_PATHS = ('/onvif/device_service', '/onvif/services', '/onvif/device', '/onvif/Device')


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
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:dn="http://www.onvif.org/ver10/network/wsdl" xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<e:Header><w:MessageID>uuid:{msgid}</w:MessageID><w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To><w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
<e:Body><d:Probe>{types}</d:Probe></e:Body></e:Envelope>"""
# 카메라마다 응답하는 검색 형식이 달라 세 가지를 모두 보낸다 (중복 응답은 주소로 합침)
PROBE_TYPES = ('<d:Types>dn:NetworkVideoTransmitter</d:Types>', '<d:Types>tds:Device</d:Types>', '')


def _local_ipv4s():
    """멀티캐스트를 보낼 로컬 IPv4 주소들 (랜카드가 여러 개인 서버 대응). 실패하면 [None] = 기본 경로"""
    ips = []
    if sys.platform.startswith('linux'):
        try:
            import fcntl
            for _, name in socket.if_nameindex():
                if name == 'lo':
                    continue
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    packed = fcntl.ioctl(s.fileno(), 0x8915, struct.pack('256s', name[:15].encode()))  # SIOCGIFADDR
                    ips.append(socket.inet_ntoa(packed[20:24]))
                except OSError:
                    pass
                finally:
                    s.close()
        except Exception:
            ips = []
    else:
        try:
            ips = [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            ips = []
    ips = [ip for ip in dict.fromkeys(ips) if not ip.startswith('127.')]
    return ips or [None]


def _pick_xaddr(xaddrs, responder):
    """여러 주소 중 응답한 IP와 같은 IPv4 주소 우선, 그다음 IPv4, 그다음 아무거나"""
    def score(x):
        host = urlsplit(x).hostname or ''
        return (host == responder, bool(re.match(r'^\d+\.\d+\.\d+\.\d+$', host)), x.startswith('http:'))
    return max(xaddrs, key=score)


def discover(timeout=3.0):
    """LAN에서 ONVIF 카메라 검색. [{host, port, xaddr, name, hardware, address}]"""
    found = {}
    socks = []
    for ip in _local_ipv4s():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            if ip:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                sock.bind((ip, 0))
            sock.setblocking(False)
            socks.append(sock)
        except OSError:
            sock.close()
    try:
        for _ in range(2):  # UDP라 유실 대비 2회 전송
            for sock in socks:
                for types in PROBE_TYPES:
                    try:
                        sock.sendto(PROBE.format(msgid=uuid.uuid4(), types=types).encode('utf-8'),
                                    ("239.255.255.250", 3702))
                    except OSError:
                        pass
        end = time.time() + timeout
        while socks and time.time() < end:
            ready, _, _ = select.select(socks, [], [], 0.5)
            for sock in ready:
                try:
                    data, addr = sock.recvfrom(65535)
                except OSError:
                    continue
                try:
                    root = ET.fromstring(data)
                except ET.ParseError:
                    continue
                xaddrs = _text(root, 'XAddrs').split()
                if not xaddrs:
                    continue
                scopes = _text(root, 'Scopes').split()
                # 프린터/윈도우 PC 등 ONVIF가 아닌 WS-Discovery 장치 제외
                if 'NetworkVideoTransmitter' not in _text(root, 'Types') and \
                        not any(sc.lower().startswith('onvif://www.onvif.org') for sc in scopes):
                    continue
                xaddr = _pick_xaddr(xaddrs, addr[0])
                info = {'name': '', 'hardware': ''}
                for sc in scopes:
                    m = re.match(r'onvif://www\.onvif\.org/(name|hardware)/(.+)', sc)
                    if m:
                        info[m.group(1)] = requests.utils.unquote(m.group(2))
                u = urlsplit(xaddr)
                host = u.hostname or addr[0]
                if host != addr[0] and not re.match(r'^\d+\.\d+\.\d+\.\d+$', host):
                    host = addr[0]
                found[(host, u.port)] = {
                    'host': host,
                    'port': u.port or (443 if u.scheme == 'https' else 80),
                    'xaddr': xaddr,
                    'name': info['name'],
                    'hardware': info['hardware'],
                    'address': _text(root, 'EndpointReference', 'Address'),
                }
    finally:
        for sock in socks:
            sock.close()
    return sorted(found.values(), key=lambda x: socket.inet_aton(x['host']) if re.match(r'^\d+\.\d+\.\d+\.\d+$', x['host']) else b'')


# ---------------------------------------------------------------------------
# SOAP 클라이언트
# ---------------------------------------------------------------------------
class OnvifCamera:
    def __init__(self, host, port=80, username='', password='', xaddr=''):
        self.host = host
        self.port = int(port or 80)
        self.username = username or ''
        self.password = password or ''
        self.scheme = 'https' if self.port in (443, 8443) else 'http'
        # 검색에서 받은 장치 주소가 입력한 IP/포트와 같으면 그 경로(+https 여부)를 그대로 사용
        self.device_url = ''
        if xaddr:
            u = urlsplit(xaddr)
            if u.hostname == host and (u.port or (443 if u.scheme == 'https' else 80)) == self.port and u.path:
                self.device_url = xaddr
                self.scheme = u.scheme
        self.device_url_known = bool(self.device_url)
        self.device_url = self.device_url or f"{self.scheme}://{host}:{self.port}{DEVICE_PATHS[0]}"
        self.media_url = None
        self.media2_url = None
        self.ptz_url = None
        self._services = None
        self.time_offset = datetime.timedelta(0)
        self.http_auth = None  # 401이 나오면 HTTP Digest/Basic도 같이 시도
        self.session = requests.Session()
        self.session.verify = False

    # --- 보안 헤더 (WS-UsernameToken PasswordDigest) ---
    def _security_header(self):
        if not self.username:
            return ''
        nonce = os.urandom(16)
        created = (datetime.datetime.utcnow() + self.time_offset).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        return (
            '<wsse:Security s:mustUnderstand="1" '
            'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
            'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            '<wsse:UsernameToken>'
            f'<wsse:Username>{_xml_escape(self.username)}</wsse:Username>'
            '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f'{digest}</wsse:Password>'
            '<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
            f'{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f'<wsu:Created>{created}</wsu:Created>'
            '</wsse:UsernameToken></wsse:Security>'
        )

    def _call(self, url, body, auth=True, header='', timeout=SOAP_TIMEOUT):
        header += self._security_header() if auth else ''
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            f'xmlns:tds="{NS_DEVICE}" xmlns:trt="{NS_MEDIA}" xmlns:tr2="{NS_MEDIA2}" '
            f'xmlns:tptz="{NS_PTZ}" xmlns:tt="{NS_SCHEMA}">'
            f'{"<s:Header>" + header + "</s:Header>" if header else ""}'
            f'<s:Body>{body}</s:Body></s:Envelope>'
        )
        headers = {'Content-Type': 'application/soap+xml; charset=utf-8'}

        def post(http_auth):
            return self.session.post(url, data=envelope.encode('utf-8'), headers=headers,
                                     timeout=timeout, auth=http_auth)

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
        body = _find(root, 'Body')
        if body is None:   # 웹 페이지 등 SOAP이 아닌 응답 (잘못된 경로)
            raise OnvifError(f"ONVIF 응답이 아닙니다 (HTTP {r.status_code}): {url}")
        return body

    # --- Device ---
    def _find_device_url(self):
        """장치 서비스 경로 찾기: 기본 경로가 응답하지 않으면 다른 경로/https도 시도"""
        if self.device_url_known:
            return self.device_url
        candidates = [f"{self.scheme}://{self.host}:{self.port}{p}" for p in DEVICE_PATHS]
        other = 'http' if self.scheme == 'https' else 'https'
        candidates.append(f"{other}://{self.host}:{self.port}{DEVICE_PATHS[0]}")
        last = None
        for url in candidates:
            try:
                body = self._call(url, '<tds:GetSystemDateAndTime/>', auth=False)
                self.device_url = url
                self.device_url_known = True
                return body
            except OnvifAuthError:     # 인증 요구도 "여기가 맞다"는 뜻
                self.device_url = url
                self.device_url_known = True
                return None
            except OnvifError as e:
                last = last or e
        raise last or OnvifError('ONVIF 장치 서비스를 찾을 수 없습니다.')

    def sync_time(self):
        """카메라 시계와의 차이를 보정 (시간 차이가 크면 인증이 실패함)"""
        try:
            body = None if self.device_url_known else self._find_device_url()
            if body is None:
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

    def _resolve_services(self):
        """서비스 주소 조회: 최신 규격 GetServices 우선, 안 되면 GetCapabilities"""
        if self._services is not None:
            return self._services
        services = {}
        try:
            body = self._call(self.device_url,
                              '<tds:GetServices><tds:IncludeCapability>false</tds:IncludeCapability></tds:GetServices>')
            for svc in _findall(body, 'Service'):
                ns, xaddr = _text(svc, 'Namespace'), _text(svc, 'XAddr')
                if ns and xaddr:
                    services[ns] = self._fix_host(xaddr)
        except OnvifError:   # 미지원 카메라는 400/401을 돌려주기도 하므로 인증 판단은 아래 GetCapabilities에 맡김
            pass
        if NS_MEDIA not in services or NS_PTZ not in services:
            try:
                body = self._call(self.device_url,
                                  '<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>')
                for name, ns in (('Media', NS_MEDIA), ('PTZ', NS_PTZ)):
                    xaddr = _text(body, name, 'XAddr')
                    if xaddr and ns not in services:
                        services[ns] = self._fix_host(xaddr)
            except OnvifAuthError:
                raise
            except OnvifError:
                pass
        self._services = services
        return services

    def _resolve_media_url(self):
        if not self.media_url:
            self.media_url = self._resolve_services().get(NS_MEDIA) or self.device_url
        return self.media_url

    def _resolve_media2_url(self):
        """Media2 서비스 (H.265 프로필은 여기서만 보이는 카메라가 있음). 없으면 ''"""
        if self.media2_url is None:
            self.media2_url = self._resolve_services().get(NS_MEDIA2, '')
        return self.media2_url

    def _fix_host(self, url):
        """카메라가 알려준 주소의 호스트가 접속한 주소와 다르면(NAT/포트포워딩) 접속 주소로 교체"""
        u = urlsplit(url)
        if u.hostname and u.hostname != self.host:
            default = 443 if u.scheme == 'https' else 80
            # 내부 주소로 알려주면 포트도 내부 기준일 수 있음: 포트가 없으면 접속한 포트 사용
            netloc = f"{self.host}:{u.port or (self.port if u.scheme == self.scheme else default)}"
            return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))
        return url

    # --- Media ---
    def get_profiles(self):
        """Media1 프로필 + (있으면) Media2 프로필. Media2가 실제 코덱(H265)을 알려주므로 정보는 Media2 우선"""
        profiles = []
        try:
            profiles = self._get_profiles_media1()
        except OnvifAuthError:
            raise
        except OnvifError:
            if not self._resolve_media2_url():
                raise
        try:
            m2 = self._get_profiles_media2() if self._resolve_media2_url() else []
        except OnvifError:
            m2 = []
        if m2:
            by_token = {p['token']: p for p in profiles}
            for p in m2:
                old = by_token.get(p['token'])
                if old:
                    old.update({k: v for k, v in p.items() if v and k != 'media2'})
                else:
                    profiles.append(p)   # Media1에 없는 프로필 (대개 H.265)
        return profiles

    def _get_profiles_media2(self):
        body = self._call(self._resolve_media2_url(), '<tr2:GetProfiles><tr2:Type>All</tr2:Type></tr2:GetProfiles>')
        profiles = []
        for p in _findall(body, 'Profiles'):
            venc = _find(p, 'VideoEncoder')
            aenc = _find(p, 'AudioEncoder')
            enc = ''
            if venc is not None:
                enc = (venc.get('Encoding') or _text(venc, 'Encoding')).upper().replace('H.26', 'H26')
            profiles.append({
                'token': p.get('token', ''),
                'name': _text(p, 'Name'),
                'video': enc,
                'width': _text(venc, 'Resolution', 'Width') if venc is not None else '',
                'height': _text(venc, 'Resolution', 'Height') if venc is not None else '',
                'fps': _text(venc, 'RateControl', 'FrameRateLimit') if venc is not None else '',
                'audio': _text(aenc, 'Encoding') if aenc is not None else '',
                'media2': True,
            })
        return [p for p in profiles if p['video']]

    def _get_profiles_media1(self):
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

    def get_stream_uri(self, token, media2=False):
        if media2 or not self._resolve_services().get(NS_MEDIA):
            try:
                body = self._call(self._resolve_media2_url() or self.device_url,
                                  '<tr2:GetStreamUri><tr2:Protocol>RTSP</tr2:Protocol>'
                                  f'<tr2:ProfileToken>{_xml_escape(token)}</tr2:ProfileToken></tr2:GetStreamUri>')
                uri = _text(body, 'Uri')
                if uri:
                    return self._fix_rtsp_host(uri)
            except OnvifAuthError:
                raise
            except OnvifError:
                if media2 and not self._resolve_services().get(NS_MEDIA):
                    raise
        body = self._call(self._resolve_media_url(), (
            '<trt:GetStreamUri><trt:StreamSetup>'
            '<tt:Stream>RTP-Unicast</tt:Stream><tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport>'
            f'</trt:StreamSetup><trt:ProfileToken>{_xml_escape(token)}</trt:ProfileToken></trt:GetStreamUri>'))
        return self._fix_rtsp_host(_text(body, 'MediaUri', 'Uri'))

    def get_snapshot_uri(self, token, media2=False):
        calls = [(self._resolve_media_url(), f'<trt:GetSnapshotUri><trt:ProfileToken>{_xml_escape(token)}'
                                              '</trt:ProfileToken></trt:GetSnapshotUri>')]
        if self._resolve_media2_url():
            m2 = (self._resolve_media2_url(), f'<tr2:GetSnapshotUri><tr2:ProfileToken>{_xml_escape(token)}'
                                              '</tr2:ProfileToken></tr2:GetSnapshotUri>')
            calls.insert(0 if media2 else 1, m2)
        for url, body in calls:
            try:
                uri = _text(self._call(url, body), 'Uri')
                if uri:
                    return self._fix_host(uri)
            except OnvifError:
                pass
        return ''

    # --- PTZ ---
    def ptz_info(self, prefer_token=''):
        """PTZ 지원 여부와 가능한 동작 조회"""
        info = {'supported': False, 'url': '', 'token': '', 'pan_tilt': False, 'zoom': False,
                'home': False, 'max_presets': 0, 'continuous': False, 'relative': False}
        xaddr = self._resolve_services().get(NS_PTZ)
        if not xaddr:
            return info
        info['url'] = xaddr

        # PTZ 설정이 붙어 있는 프로필로만 제어할 수 있음 (메인 프로필 우선)
        nodes = {}
        if self._resolve_services().get(NS_MEDIA):
            body = self._call(self._resolve_media_url(), '<trt:GetProfiles/>')
            nodes = {p.get('token', ''): _text(p, 'PTZConfiguration', 'NodeToken')
                     for p in _findall(body, 'Profiles') if _find(p, 'PTZConfiguration') is not None}
        if not nodes and self._resolve_media2_url():
            body = self._call(self._resolve_media2_url(), '<tr2:GetProfiles><tr2:Type>PTZ</tr2:Type></tr2:GetProfiles>')
            for p in _findall(body, 'Profiles'):
                conf = _find(p, 'PTZ')
                if conf is not None:
                    nodes[p.get('token', '')] = _text(conf, 'NodeToken')
        if not nodes:
            return info
        info['token'] = prefer_token if prefer_token in nodes else next(iter(nodes))

        body = self._call(info['url'], '<tptz:GetNodes/>')
        node = next((n for n in _findall(body, 'PTZNode') if n.get('token') == nodes[info['token']]), None)
        if node is None:
            return info
        cont_pt = _find(node, 'ContinuousPanTiltVelocitySpace') is not None
        cont_z = _find(node, 'ContinuousZoomVelocitySpace') is not None
        rel_pt = _find(node, 'RelativePanTiltTranslationSpace') is not None
        rel_z = _find(node, 'RelativeZoomTranslationSpace') is not None
        info['continuous'] = cont_pt or cont_z
        # 연속 이동(누르는 동안 이동)이 없는 카메라는 상대 이동(한 번에 조금씩)으로 대체
        info['relative'] = not info['continuous'] and (rel_pt or rel_z)
        info['pan_tilt'] = cont_pt or (info['relative'] and rel_pt)
        info['zoom'] = cont_z or (info['relative'] and rel_z)
        info['home'] = _text(node, 'HomeSupported').lower() in ('true', '1')
        info['max_presets'] = int(_text(node, 'MaximumNumberOfPresets') or 0)
        info['supported'] = info['pan_tilt'] or info['zoom'] or info['max_presets'] > 0
        return info

    def _ptz(self, info, command, body=''):
        return self._call(info['url'], f"<tptz:{command}><tptz:ProfileToken>{_xml_escape(info['token'])}"
                                       f"</tptz:ProfileToken>{body}</tptz:{command}>")

    RELATIVE_STEP = 0.1    # 상대 이동 1회 이동량 (전체 범위 -1~1 기준, 속도에 비례)

    def ptz_move(self, info, x, y, zoom, timeout):
        """속도 -1.0~1.0 (x+ 오른쪽, y+ 위, zoom+ 확대). timeout초 뒤 카메라가 스스로 정지"""
        if info.get('relative'):
            move = ''
            if info['pan_tilt'] and (x or y):
                move += f'<tt:PanTilt x="{x * self.RELATIVE_STEP:.3f}" y="{y * self.RELATIVE_STEP:.3f}"/>'
            if info['zoom'] and zoom:
                move += f'<tt:Zoom x="{zoom * self.RELATIVE_STEP:.3f}"/>'
            if not move:
                raise OnvifError('이 카메라가 지원하지 않는 동작입니다.')
            self._ptz(info, 'RelativeMove', f'<tptz:Translation>{move}</tptz:Translation>')
            return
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
        try:
            self._ptz(info, 'Stop', '<tptz:PanTilt>true</tptz:PanTilt><tptz:Zoom>true</tptz:Zoom>')
        except OnvifAuthError:
            raise
        except OnvifError:
            if not info.get('relative'):   # 상대 이동 카메라는 Stop을 지원하지 않아도 스스로 멈춤
                raise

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

    # --- 이벤트 (PullPoint) ---
    def _events_url(self):
        url = self._resolve_services().get(NS_EVENTS)
        if not url:
            body = self._call(self.device_url, '<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>')
            url = _text(body, 'Events', 'XAddr')
            if not url:
                raise OnvifError('이 카메라는 ONVIF 이벤트(움직임 감지)를 지원하지 않습니다.')
            url = self._services[NS_EVENTS] = self._fix_host(url)
        return url

    @staticmethod
    def _wsa_header(url, action, params=''):
        return (f'<wsa:Action xmlns:wsa="{NS_WSA}">{action}</wsa:Action>'
                f'<wsa:To xmlns:wsa="{NS_WSA}">{_xml_escape(url)}</wsa:To>{params}')

    def create_pull_point(self, seconds):
        url = self._events_url()
        body = self._call(url, f'<tev:CreatePullPointSubscription xmlns:tev="{NS_EVENTS}"><tev:InitialTerminationTime>'
                               f'PT{int(seconds)}S</tev:InitialTerminationTime></tev:CreatePullPointSubscription>',
                          header=self._wsa_header(url, f'{NS_EVENTS}/EventPortType/CreatePullPointSubscriptionRequest'))
        # 구독을 구분하는 값을 헤더로 돌려줘야 하는 카메라가 있음
        ref = _find(body, 'ReferenceParameters')
        params = ''.join(ET.tostring(e, encoding='unicode') for e in ref) if ref is not None else ''
        try:
            fmt = '%Y-%m-%dT%H:%M:%S'
            granted = (datetime.datetime.strptime(_text(body, 'TerminationTime')[:19], fmt)
                       - datetime.datetime.strptime(_text(body, 'CurrentTime')[:19], fmt)).total_seconds()
        except ValueError:
            granted = 60
        address = _text(body, 'SubscriptionReference', 'Address')
        return {'url': self._fix_host(address) if address else url, 'address': address or url, 'params': params,
                'seconds': min(seconds, granted) if granted > 0 else 60}

    def pull_events(self, sub, wait):
        """[(이벤트 이름, 발생 위치/규칙, 참/거짓)]. 새 이벤트가 없으면 wait초까지 기다림"""
        body = self._call(sub['url'], f'<tev:PullMessages xmlns:tev="{NS_EVENTS}"><tev:Timeout>PT{int(wait)}S</tev:Timeout>'
                                      '<tev:MessageLimit>50</tev:MessageLimit></tev:PullMessages>', timeout=wait + 15,
                          header=self._wsa_header(sub['address'], f'{NS_EVENTS}/PullPointSubscription/PullMessagesRequest', sub['params']))
        out = []
        for msg in _findall(body, 'NotificationMessage'):
            def items(name):
                e = _find(msg, name)
                return [(i.get('Name', ''), i.get('Value', '')) for i in _findall(e, 'SimpleItem')] if e is not None else []
            values = [v.lower() for _, v in items('Data') if v.lower() in ('true', 'false', '1', '0')]
            if values:
                out.append((_text(msg, 'Topic'), str(sorted(items('Source'))), any(v in ('true', '1') for v in values)))
        return out

    def unsubscribe(self, sub):
        try:
            self._call(sub['url'], f'<wsnt:Unsubscribe xmlns:wsnt="{NS_WSNT}"/>', timeout=3,
                       header=self._wsa_header(sub['address'], 'http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/UnsubscribeRequest',
                                               sub['params']))
        except OnvifError:
            pass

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
                p['rtsp'] = self.get_stream_uri(p['token'], media2=p.get('media2', False))
            except OnvifError as e:
                p['rtsp'] = ''
                p['error'] = str(e)
            p['snapshot'] = self.get_snapshot_uri(p['token'], media2=p.get('media2', False))
            p.pop('media2', None)
        return {'info': info, 'profiles': profiles, 'xaddr': self.device_url}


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
