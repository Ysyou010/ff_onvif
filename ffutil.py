"""ffmpeg 버전/기능 차이를 흡수하는 도우미"""
import re
import shutil
import subprocess

_cache = {}


def ffmpeg_bin():
    return shutil.which('ffmpeg')


def _run(args, timeout=10):
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout)
        return r.stdout.decode('utf-8', 'ignore')
    except Exception:
        return ''


def ffmpeg_major():
    """ffmpeg 주 버전 (알 수 없으면 0)"""
    if 'major' not in _cache:
        ffmpeg = ffmpeg_bin()
        m = re.search(r'ffmpeg version n?(\d+)\.', _run([ffmpeg, '-version'])) if ffmpeg else None
        _cache['major'] = int(m.group(1)) if m else 0
    return _cache['major']


def rtsp_timeout_args(seconds):
    """RTSP 소켓 타임아웃 옵션.
    ffmpeg 4.x는 -stimeout, 5.0부터는 -stimeout이 삭제되고 -timeout(마이크로초)으로 바뀜"""
    if 'stimeout' not in _cache:
        ffmpeg = ffmpeg_bin()
        help_text = _run([ffmpeg, '-hide_banner', '-h', 'demuxer=rtsp']) if ffmpeg else ''
        if '-stimeout' in help_text:
            _cache['stimeout'] = True
        elif help_text:
            _cache['stimeout'] = False
        else:  # 도움말을 못 읽으면 버전으로 판단
            _cache['stimeout'] = 0 < ffmpeg_major() < 5
    opt = '-stimeout' if _cache['stimeout'] else '-timeout'
    return [opt, str(int(seconds * 1000000))]


def has_encoder(name):
    key = f'enc_{name}'
    if key not in _cache:
        ffmpeg = ffmpeg_bin()
        out = _run([ffmpeg, '-hide_banner', '-encoders']) if ffmpeg else ''
        _cache[key] = bool(re.search(rf'^\s*V\S*\s+{re.escape(name)}\s', out, re.M))
    return _cache[key]


def video_codec(path):
    """파일(HLS 조각 등)의 영상 코덱 이름 (h264, hevc ...). 실패 시 ''"""
    ffprobe = shutil.which('ffprobe')
    if ffprobe:
        out = _run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name',
                    '-of', 'csv=p=0', path]).strip().lower()
        if out and re.match(r'^[a-z0-9_]+$', out.splitlines()[0]):
            return out.splitlines()[0]
    ffmpeg = ffmpeg_bin()
    if ffmpeg:
        m = re.search(r'Video:\s*([a-z0-9_]+)', _run([ffmpeg, '-hide_banner', '-i', path]))
        if m:
            return m.group(1).lower()
    return ''
