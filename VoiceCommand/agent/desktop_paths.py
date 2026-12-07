"""Windows 바탕화면 실제 경로 해석.

바탕화면이 OneDrive 로 리디렉션되었거나 다른 드라이브로 옮겨진 PC 에서는
``%USERPROFILE%\\Desktop`` 이 존재하지 않거나, 같은 이름의 일반 파일일 수 있다.
셸의 Known Folder(FOLDERID_Desktop)를 우선 사용하고, 실패하면 기존 경로로
폴백한다.
"""
import ctypes
import os
import uuid

_FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _known_folder_desktop() -> str:
    if os.name != "nt":
        return ""
    try:
        folder_id = uuid.UUID(_FOLDERID_DESKTOP)
        guid = _GUID(
            folder_id.time_low,
            folder_id.time_mid,
            folder_id.time_hi_version,
            (ctypes.c_ubyte * 8)(*folder_id.bytes[8:]),
        )
        path_ptr = ctypes.c_wchar_p()
        result = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(guid), 0, None, ctypes.byref(path_ptr)
        )
        if result != 0 or not path_ptr.value:
            return ""
        path = path_ptr.value
        ctypes.windll.ole32.CoTaskMemFree(path_ptr)
        return path
    except Exception:
        return ""


def get_desktop_path() -> str:
    """존재하는 바탕화면 디렉터리를 돌려준다."""
    known = _known_folder_desktop()
    if known and os.path.isdir(known):
        return known
    candidate = os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")), "Desktop")
    if os.path.isdir(candidate):
        return candidate
    return os.path.expanduser("~")
