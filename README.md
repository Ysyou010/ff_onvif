# ONVIF 카메라 (ff_onvif)

FlaskFarm 플러그인. ONVIF 카메라를 검색·등록하고, RTSP 스트림을 HLS로 변환해 웹에서 볼 수 있습니다.

## 기능
- ONVIF 카메라 검색 및 등록 (메인/서브 스트림 선택)
- RTSP → HLS 변환 (ffmpeg), 웹 그리드 보기
- PTZ 제어 및 프리셋
- 외부 플레이어용 M3U 제공 (API KEY 사용)
- 정해진 시간/간격으로 스냅샷 캡처, 보관 기간 지나면 자동 삭제

## 요구 사항
- FlaskFarm
- ffmpeg

## 설치
FlaskFarm 플러그인 설치 화면에서 이 저장소 주소를 입력합니다.

## 참고
카메라 목록과 계정 정보는 FlaskFarm 설정 DB에 저장되며 이 저장소에는 포함되지 않습니다.
