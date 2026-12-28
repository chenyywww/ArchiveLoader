"""Keeps a login session on disk, encrypted by Windows for this user account."""
import ctypes
import os
from ctypes import wintypes

from .config import DATA_DIR


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _crypt(function: str, data: bytes) -> bytes:
    source = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)),
                                          ctypes.POINTER(ctypes.c_char)))
    result = _Blob()
    # 1: never show a prompt
    if not getattr(ctypes.windll.crypt32, function)(
            ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError(f"{function} failed")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def _path(name: str) -> str:
    return os.path.join(DATA_DIR, name + ".bin")


def save_secret(name: str, value: str) -> None:
    """An empty value deletes it. Outside Windows nothing is written."""
    if not value:
        try:
            os.remove(_path(name))
        except FileNotFoundError:
            pass
    elif os.name == "nt":
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(_path(name), "wb") as fh:
            fh.write(_crypt("CryptProtectData", value.encode()))


def load_secret(name: str) -> str:
    try:
        with open(_path(name), "rb") as fh:
            return _crypt("CryptUnprotectData", fh.read()).decode()
    except (OSError, ValueError, AttributeError):
        return ""
