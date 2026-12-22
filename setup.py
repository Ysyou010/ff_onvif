import traceback
from plugin import *  # noqa

setting = {
    "filepath": __file__,
    "use_db": True,
    "use_default_setting": True,
    "home_module": None,
    "menu": {
        "uri": __package__,
        "name": "ONVIF 카메라",
        "list": [
            {"uri": "main/view", "name": "보기"},
            {"uri": "main/capture", "name": "캡처"},
            {"uri": "main/record", "name": "녹화 재생"},
            {"uri": "main/record_setting", "name": "녹화 설정"},
            {"uri": "main/camera", "name": "카메라 관리"},
            {"uri": "main/setting", "name": "설정"},
            {"uri": "log", "name": "로그"},
        ],
    },
    "setting_menu": None,
    "default_route": "normal",
}

P = create_plugin_instance(setting)

try:
    from .mod_main import ModuleMain
    P.set_module_list([ModuleMain])
except Exception as e:
    P.logger.error(f"Exception:{str(e)}")
    P.logger.error(traceback.format_exc())
