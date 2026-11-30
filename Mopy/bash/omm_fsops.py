"""Low-level file operations that are safe for hard-linked (shared) files.  Stdlib + ctypes, Windows-first.

Why this exists (CORE.md section 6/7): a hard-linked file shares its bytes AND its attributes with every other name
for it.  Clearing the read-only flag so a file can be replaced or deleted would clear it for every image sharing that
file.  Windows 10 1809+ can delete / replace a read-only file WITHOUT touching the attribute
(FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE / FILE_RENAME_FLAG_IGNORE_READONLY_ATTRIBUTE); that is used here.
Other systems / older Windows fall back to the old chmod way, but only when the file has no other names.

    remove_entry(path)        delete this NAME only (other links keep the file)
    replace_entry(src, dst)   rename src over dst (dst may be read-only); never writes into dst's bytes
    link_names(path)          every full path of a hard-linked file (FindFirstFileNameW)
    same_file(a, b)           True if a and b are the same file record
"""
from __future__ import annotations

import os
import stat

_IS_NT = os.name == "nt"

if _IS_NT:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.HANDLE]
    _k32.SetFileInformationByHandle.restype = wintypes.BOOL
    _k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.FindFirstFileNameW.restype = wintypes.HANDLE
    _k32.FindFirstFileNameW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                        wintypes.LPWSTR]
    _k32.FindNextFileNameW.restype = wintypes.BOOL
    _k32.FindNextFileNameW.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR]
    _k32.FindClose.argtypes = [wintypes.HANDLE]

    _INVALID = wintypes.HANDLE(-1).value
    _DELETE = 0x00010000
    _SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _FLAGS = 0x00200000 | 0x02000000          # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    _FileDispositionInfoEx = 21
    _FileRenameInfoEx = 22
    _DISP_DELETE, _DISP_POSIX, _DISP_IGNORE_RO = 0x1, 0x2, 0x10
    _REN_REPLACE, _REN_POSIX, _REN_IGNORE_RO = 0x1, 0x2, 0x40

    class _DispEx(ctypes.Structure):
        _fields_ = [("Flags", wintypes.ULONG)]

    def _open_delete(path):
        h = _k32.CreateFileW("\\\\?\\" + os.path.abspath(path), _DELETE, _SHARE_ALL, None, _OPEN_EXISTING, _FLAGS,
                             None)
        if h in (None, _INVALID):
            raise ctypes.WinError(ctypes.get_last_error())
        return h

    def _rename_struct(target):
        n = len(target)

        class _Ren(ctypes.Structure):
            _fields_ = [("Flags", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                        ("FileNameLength", wintypes.ULONG), ("FileName", ctypes.c_wchar * (n + 1))]
        r = _Ren()
        r.Flags = _REN_REPLACE | _REN_POSIX | _REN_IGNORE_RO
        r.RootDirectory = None
        r.FileNameLength = n * 2
        r.FileName = target
        return r


def _readonly(path):
    try:
        return not (os.stat(path, follow_symlinks=False).st_mode & stat.S_IWRITE)
    except OSError:
        return False


def nlink(path):
    try:
        return os.stat(path, follow_symlinks=False).st_nlink
    except OSError:
        return 0


def remove_entry(path):
    """Delete this one name.  A read-only file is deleted without clearing the shared read-only attribute."""
    try:
        os.remove(path)
        return
    except PermissionError:
        if not _readonly(path):
            raise
    if _IS_NT:
        try:
            h = _open_delete(path)
        except OSError:
            h = None
        if h is not None:
            try:
                info = _DispEx(_DISP_DELETE | _DISP_POSIX | _DISP_IGNORE_RO)
                if _k32.SetFileInformationByHandle(h, _FileDispositionInfoEx, ctypes.byref(info), ctypes.sizeof(info)):
                    return
            finally:
                _k32.CloseHandle(h)
    if nlink(path) > 1:
        raise PermissionError("%s is read-only and shared with other images; it was left as it is." % path)
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    os.remove(path)


def replace_entry(src, dst):
    """Rename src over dst in one step.  dst's bytes are never written; a read-only dst is replaced without
    clearing the read-only attribute it may share with other images."""
    try:
        os.replace(src, dst)
        return
    except PermissionError:
        if not (os.path.exists(dst) and _readonly(dst)):
            raise
    if _IS_NT:
        try:
            h = _open_delete(src)
        except OSError:
            h = None
        if h is not None:
            try:
                info = _rename_struct("\\\\?\\" + os.path.abspath(dst))
                if _k32.SetFileInformationByHandle(h, _FileRenameInfoEx, ctypes.byref(info), ctypes.sizeof(info)):
                    return
            finally:
                _k32.CloseHandle(h)
    if nlink(dst) > 1:
        raise PermissionError("%s is read-only and shared with other images; it was left as it is." % dst)
    os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
    os.replace(src, dst)


def _tmp_beside(path):
    d, n = os.path.split(os.path.abspath(path))
    i = 0
    while True:
        t = os.path.join(d, ".%s.omm-tmp%d" % (n, i))
        if not os.path.exists(t):
            return t
        i += 1


def write_atomic(path, data, encoding=None, newline=None):
    """(build 95, review B1) Write a whole file the safe way: a temp file next to it, then ONE rename over the old one.
    The old file's bytes are never written into, so every hard link to it (Core, snapshots) keeps the old content, and a
    crash half-way leaves the old file whole.  data: bytes, or str (with `encoding`, default utf-8)."""
    tmp = _tmp_beside(path)
    try:
        if isinstance(data, bytes):
            with open(tmp, "wb") as f:
                f.write(data)
        else:
            with open(tmp, "w", encoding=encoding or "utf-8", newline=newline) as f:
                f.write(data)
        replace_entry(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def copy_over(src, dst):
    """(build 95, review B1) shutil.copy2 the safe way: copy to a temp file next to dst, then one rename over dst."""
    import shutil
    tmp = _tmp_beside(dst)
    try:
        shutil.copy2(src, tmp)
        replace_entry(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


_SEEK = {}


def seek_penalty(path):
    """(build 95, review C) True when `path` is on a spinning hard disk (Windows says the drive 'incurs a seek
    penalty'), False on an SSD, None when it cannot be asked.  Cached per drive."""
    if not _IS_NT:
        return None
    drv = os.path.splitdrive(os.path.abspath(path))[0].upper()
    if not drv or not drv.endswith(":"):
        return None
    if drv in _SEEK:
        return _SEEK[drv]
    res = None
    try:
        class _Query(ctypes.Structure):
            _fields_ = [("PropertyId", wintypes.DWORD), ("QueryType", wintypes.DWORD), ("Extra", ctypes.c_ubyte * 1)]

        class _Seek(ctypes.Structure):
            _fields_ = [("Version", wintypes.DWORD), ("Size", wintypes.DWORD), ("IncursSeekPenalty", ctypes.c_ubyte)]
        h = _k32.CreateFileW("\\\\.\\" + drv, 0, _SHARE_ALL, None, _OPEN_EXISTING, 0, None)
        if h not in (None, _INVALID):
            try:
                q, out, got = _Query(7, 0), _Seek(), wintypes.DWORD(0)       # StorageDeviceSeekPenaltyProperty
                _k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                                 wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                 wintypes.LPVOID]
                if _k32.DeviceIoControl(h, 0x2D1400, ctypes.byref(q), ctypes.sizeof(q), ctypes.byref(out),
                                        ctypes.sizeof(out), ctypes.byref(got), None):
                    res = bool(out.IncursSeekPenalty)
            finally:
                _k32.CloseHandle(h)
    except Exception:                                    # noqa: BLE001 - unknown = the old behaviour
        res = None
    _SEEK[drv] = res
    return res


def copy_workers(*paths):
    """(build 95, review C) Copy threads: 8 on SSDs (fast), 2 when any of the paths is on a spinning disk (8 threads
    make a hard disk jump between files and copy slower)."""
    return 2 if any(seek_penalty(p) for p in paths if p) else 8


def long_path(path):
    """(build 08) The long form of a path (8.3 short names such as YUNGFA~1 expanded).  FindFirstFileNameW refuses
    short names (error 50) - found by the Wyre Bash chat (FATTB02 omm_core._long).  A path that does not exist yet
    gets its existing part expanded."""
    path = os.path.abspath(path)
    if not _IS_NT or "~" not in path:
        return path
    buf = ctypes.create_unicode_buffer(1024)
    n = _k32.GetLongPathNameW(path, buf, 1024)
    if 0 < n < 1024:
        return buf.value
    head, tail = os.path.split(path)
    if tail and head != path:
        return os.path.join(long_path(head), tail)
    return path


def link_names(path):
    """Every full path that names this file (hard links).  [path] if it cannot be asked.  May still be incomplete
    in some folders (the user Temp folder): callers compare len() with nlink() and fall back to same_file."""
    path = long_path(path)
    if not _IS_NT:
        return [path]
    drive = os.path.splitdrive(path)[0]
    out = []
    size = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(1024)
    h = _k32.FindFirstFileNameW(path, 0, ctypes.byref(size), buf)
    if h in (None, _INVALID):
        return [path]
    try:
        while True:
            out.append(drive + buf.value)
            size = wintypes.DWORD(1024)
            if not _k32.FindNextFileNameW(h, ctypes.byref(size), buf):
                break
    finally:
        _k32.FindClose(h)
    return out


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False
