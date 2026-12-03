"""Protect local store credentials with the current Windows user account."""
import ctypes
from ctypes import wintypes


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _transform(value, decrypt=False):
    if not value:
        return b""
    raw = bytes(value)
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    source, result = _Blob(len(raw), buf), _Blob()
    crypt = ctypes.windll.crypt32
    kernel = ctypes.windll.kernel32
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result))
    if not ok:
        raise OSError("无法使用当前 Windows 账户保护店铺凭据")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def protect(value):
    return _transform(value.encode("utf-8"))


def unprotect(value):
    return _transform(value, decrypt=True).decode("utf-8")
