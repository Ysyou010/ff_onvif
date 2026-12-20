"""외부 플레이어(TVHeadend, VLC, IPTV 앱 등)용 M3U 목록과 HLS 재생 주소. 인증은 FlaskFarm API KEY 사용"""
import re
from collections import Counter
from urllib.parse import urlencode

from flask import Response

from .setup import P


def _attr(value):
    """M3U 속성/제목에 쓸 수 없는 문자 제거"""
    return re.sub(r'[\r\n",]+', ' ', str(value or '')).strip()


def _names(cams):
    """이름이 같은 카메라는 뒤에 IP 끝자리(없으면 id)를 붙여 구분"""
    count = Counter(c.get('name') for c in cams)
    out = {}
    for c in cams:
        name = c.get('name') or 'camera'
        if count[c.get('name')] > 1:
            name += f" ({(c.get('host') or '').rsplit('.', 1)[-1] or c['id']})"
        out[c['id']] = name
    return out


def make(cams, req):
    kind = req.args.get('kind') or P.ModelSetting.get('m3u_kind') or 'main'
    kind = 'sub' if kind == 'sub' else 'main'
    group = _attr(P.ModelSetting.get('m3u_group')) or 'CCTV'
    base = f"{req.host_url.rstrip('/')}/{P.package_name}/api/play.m3u8"
    names = _names(cams)
    lines = ['#EXTM3U']
    for no, c in enumerate(cams, 1):
        name = _attr(names[c['id']])
        query = urlencode({'id': c['id'], 'kind': kind, 'apikey': req.args.get('apikey', '')})
        lines.append(f'#EXTINF:-1 tvg-id="{P.package_name}.{c["id"]}" tvg-name="{name}" '
                     f'tvg-chno="{no}" group-title="{group}",{name}')
        lines.append(f'{base}?{query}')
    resp = Response('\n'.join(lines) + '\n', content_type='audio/x-mpegurl; charset=utf-8')
    resp.headers['Content-Disposition'] = 'inline; filename="ff_onvif.m3u"'
    resp.headers['Cache-Control'] = 'no-store'
    return resp
