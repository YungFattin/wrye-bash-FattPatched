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


def link_names(path):
    """Every full path that names this file (hard links).  [path] if it cannot be asked."""
    path = os.path.abspath(path)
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
