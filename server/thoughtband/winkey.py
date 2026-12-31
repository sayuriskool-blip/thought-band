"""The Groq key on Windows: a file only this user can open, encrypted with Windows' own DPAPI.

It uses the machine's key rather than the user's sign-in key, because the server starts with the PC,
when nobody has signed in and user-level secrets (Credential Manager included) are locked. The file is
useless on another computer; on this one the file permissions protect it. It lives in the data folder,
outside journal/, so it is never part of the optional git copy.
"""

import ctypes
import os
import subprocess
from typing import Optional

LOCAL_MACHINE, UI_FORBIDDEN = 0x4, 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _crypt(name: str, data: bytes) -> bytes:
    fn = getattr(ctypes.WinDLL("crypt32", use_last_error=True), name)
    fn.argtypes = [ctypes.POINTER(_Blob)] + [ctypes.c_void_p] * 4 + [ctypes.c_uint32, ctypes.POINTER(_Blob)]
    fn.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.cast(buf, ctypes.c_void_p)), _Blob()
    if not fn(ctypes.byref(src), None, None, None, None, LOCAL_MACHINE | UI_FORBIDDEN, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(out.data)


def path() -> str:
    return os.path.join(os.path.expanduser(os.environ.get("TB_DATA_DIR", "~/ThoughtBand")), "groq-key.dpapi")


def load() -> Optional[str]:
    try:
        with open(path(), "rb") as f:
            return _crypt("CryptUnprotectData", f.read()).decode("utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def save(key: str) -> str:
    p = path()
    with open(p, "wb"):  # empty until it is private
        pass
    make_private(p)
    with open(p, "wb") as f:
        f.write(_crypt("CryptProtectData", key.encode("utf-8")))
    return p


def make_private(p: str) -> None:
    """Only this user, administrators and Windows itself may open p (for a folder: and all inside it)."""
    who = "%s\\%s" % (os.environ.get("USERDOMAIN", "."), os.environ["USERNAME"])
    rights = "(OI)(CI)F" if os.path.isdir(p) else "F"
    r = subprocess.run(["icacls", p, "/inheritance:r", "/grant:r", "%s:%s" % (who, rights),
                        "*S-1-5-18:" + rights, "*S-1-5-32-544:" + rights],
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=0x08000000)
    if r.returncode != 0:
        raise OSError("could not restrict access to %s (icacls %d)" % (p, r.returncode))
