# -*- coding: utf-8 -*-
#
# GPL License and Copyright Notice ============================================
#  This file is part of Wrye Bash (FattPatched fork).
#
#  Wrye Bash is free software: you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation, either version 3
#  of the License, or (at your option) any later version.
#
#  Wrye Bash copyright (C) 2005-2009 Wrye, 2010-2026 Wrye Bash Team
#  https://github.com/wrye-bash
#
# =============================================================================
"""FattPatched: support for the OMM Core (OMM CORE.md, WB-CORE-BRIEF.md).

The OMM Core keeps ONE copy of identical files per drive and shares it
between game images with NTFS hard links.  Wrye Bash still decides which file
wins; this module only decides where files are stored and makes every write
into the Data folder safe for shared files.

Rules kept here:
  * never write INTO an existing file: new file under a temp name in the same
    folder -> check -> one-step rename over the destination (place());
  * Core store files are read-only (build 06), so other programs that save
    in place (texture / mesh editors) cannot change every image at once;
    deleting / replacing a read-only file never clears that shared flag
    (omm_fsops.remove_entry / replace_entry); copies made from a shared
    file are the image's own and writable again;
  * a date change on a Core file first gives this image its own copy
    (before_date_change), unless the value is the same in every image;
  * only SHARE_EXT files from an archive kept in the Core installer library
    are shared; plugins, inis, OBSE files, Bash files... never are;
  * archive paths that climb out of Data, Windows reserved names and
    reparse points are refused (unsafe_rel_path / check_dest);
  * temp names carry the process id (two programs never share one), and
    temp files left by a crashed program are swept (is_stale_tmp).

Where the Core is (OMM creates it, Wrye Bash never does):
  1. environment variable OMM_CORE_ROOTS: a JSON {"C:": "<root>", ...} or a
     ';'-separated list of roots;
  2. %LOCALAPPDATA%\\OMM\\core-roots.json  {"C:": "<root>", ...}  (OMM writes);
  3. an "OMM Core" folder up to three levels above the path (OMM's rule for
     drives other than its own data drive).
A root is used only if it has a "store" folder.  Layout (same as OMM's
imgmgr_corestore.CoreStore):  <root>\\store\\<crc08x>_<size>[_<n>]  and the
installer library <root>\\Installers.  OMM stays the only writer of the
store's bookkeeping (crccache.json, job files); this module only adds store
files and links."""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import threading
import time
import zlib
from contextlib import contextmanager

from . import omm_fsops as fsops

SHARE_EXT = frozenset(('.bsa', '.dds', '.tga', '.nif', '.kf', '.wav', '.mp3',
                       '.ogg', '.lip'))
TMP = '.omm-core-tmp'
STORE_FOLDER = 'OMM Core'
LIBRARY_FOLDER = 'Installers'
CHUNK = 1 << 20
_IS_NT = os.name == 'nt'
_OLD_TMP_SECS = 10 * 60 # a temp name without a process id (build 05 and
                        # older) is left alone this long
# copy_file's copy: a reflink (copy-on-write, instant) where the file system
# can make one (ReFS / Windows 11 Dev Drive) - bolt sets its
# copy_or_reflink2 here, as it owns that code; plain copy2 otherwise
copy_function = shutil.copy2

_lock = threading.RLock()
_roots_cache: dict[str, str | None] = {}
_lib_cache: dict = {}
_id_maps: dict = {} # folder -> (folder mtime_ns, {(dev, ino): name})
_local = threading.local()
log_lines: list[str] = []

def _log(msg):
    log_lines.append(msg)
    del log_lines[:-200]
    try:
        from .bolt import deprint
        deprint(f'OMM Core: {msg}')
    except Exception:
        pass

# ---------------------------------------------------------------- where -----
def _drive(path):
    return os.path.splitdrive(os.path.abspath(path))[0].upper()

def _pointer_map():
    out = {}
    env = os.environ.get('OMM_CORE_ROOTS', '').strip()
    if env:
        try:
            j = json.loads(env)
            if isinstance(j, dict):
                out.update({k.upper().rstrip('\\/'): v for k, v in j.items()})
        except ValueError:
            for r in filter(None, (x.strip() for x in env.split(';'))):
                out.setdefault(_drive(r), r)
    base = os.environ.get('LOCALAPPDATA')
    if base:
        try:
            with open(os.path.join(base, 'OMM', 'core-roots.json'),
                      encoding='utf-8') as f:
                j = json.load(f)
            for k, v in (j.items() if isinstance(j, dict) else ()):
                out.setdefault(k.upper().rstrip('\\/'), v)
        except (OSError, ValueError, AttributeError):
            pass
    return out

def _valid(root):
    return bool(root) and os.path.isdir(os.path.join(root, 'store'))

def root_for(path) -> str | None:
    """The Core root for the drive `path` is on, or None (Core not set up)."""
    path = os.path.abspath(os.fspath(path))
    key = os.path.normcase(os.path.dirname(path))
    with _lock:
        if key in _roots_cache:
            return _roots_cache[key]
        found = None
        cand = _pointer_map().get(_drive(path))
        if _valid(cand) and _drive(cand) == _drive(path):
            found = os.path.abspath(cand)
        else:
            p = os.path.dirname(path)
            for _i in range(4):
                c = os.path.join(p, STORE_FOLDER)
                if _valid(c):
                    found = c
                    break
                up = os.path.dirname(p)
                if up == p:
                    break
                p = up
        _roots_cache[key] = found
        return found

def reset_cache():
    with _lock:
        _roots_cache.clear()
        _lib_cache.clear()
        _id_maps.clear()

def store_dir(path):
    r = root_for(path)
    return r and os.path.join(r, 'store')

def library_dir(path):
    r = root_for(path)
    return r and os.path.join(r, LIBRARY_FOLDER)

if _IS_NT:
    import ctypes
    from ctypes import wintypes
    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _GetLongPathNameW = _k32.GetLongPathNameW
    _GetLongPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR,
                                  wintypes.DWORD]
    _GetLongPathNameW.restype = wintypes.DWORD

def _long(path):
    """Full long form of an existing path (8.3 short names like YUNGFA~1
    expanded) - FindFirstFileNameW refuses short names."""
    path = os.path.abspath(os.fspath(path))
    if not _IS_NT:
        return path
    buf = ctypes.create_unicode_buffer(1024)
    n = _GetLongPathNameW(path, buf, 1024)
    if 0 < n < 1024:
        return buf.value
    head, tail = os.path.split(path) # path itself may not exist yet
    if tail and head != path:
        return os.path.join(_long(head), tail)
    return path

def link_names(path):
    """Every full path naming this hard-linked file."""
    return fsops.link_names(_long(path))

def _starts(path, folder):
    """Lexical check: path is inside folder (no disk access)."""
    n = os.path.normcase(os.path.abspath(path))
    f = os.path.normcase(os.path.abspath(folder)).rstrip('\\/')
    return n.startswith(f + os.sep)

def _inside(path, folder):
    if _starts(path, folder): # the usual case - no disk access needed
        return True
    # short (8.3) and long names of the same folder compare equal
    n = os.path.normcase(_long(path))
    f = os.path.normcase(_long(folder)).rstrip('\\/') + os.sep
    return n.startswith(f)

def _file_id(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino

def _id_map(folder):
    """{(volume, file id): file name} of the files directly in folder - one
    stat per file, rebuilt only when the folder's contents change."""
    try:
        mtime = os.stat(folder).st_mtime_ns
    except OSError:
        return {}
    with _lock:
        cached = _id_maps.get(folder)
        if cached and cached[0] == mtime:
            return cached[1]
    ids = {}
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.is_file(follow_symlinks=False) and not e.name.endswith(
                        TMP):
                    try:
                        ids[_file_id(e.path)] = e.name
                    except OSError:
                        pass
    except OSError:
        return {}
    with _lock:
        _id_maps[folder] = (mtime, ids)
    return ids

def _linked_name_in(path, folder):
    """The name this hard-linked file has directly in `folder`, or None.
    Uses the list of names when Windows gives it, else (some folders /
    filters refuse FindFirstFileNameW) looks the file's identity up in a
    cached map of the folder (one map per folder, not one scan per file)."""
    names = link_names(path)
    for x in names:
        if _inside(x, folder):
            return os.path.basename(x)
    if len(names) >= fsops.nlink(path) or not os.path.isdir(folder):
        return None
    try:
        return _id_map(folder).get(_file_id(path))
    except OSError:
        return None

def _linked_into(path, folder):
    """True if one of this file's other names is directly in `folder`."""
    return _linked_name_in(path, folder) is not None

def is_core_file(path) -> bool:
    """True if this file is shared through a Core store."""
    path = os.fspath(path)
    if fsops.nlink(path) < 2:
        return False
    sd = store_dir(path)
    return bool(sd) and _linked_into(path, sd)

def in_library(archive_path) -> bool:
    """True if this archive is kept in the Core installer library (it is in
    the library folder, or is a hard link to a file there)."""
    archive_path = os.fspath(archive_path)
    try:
        st = os.stat(archive_path)
    except OSError:
        return False
    key = (os.path.normcase(archive_path), st.st_ino, st.st_mtime_ns,
           st.st_nlink)
    with _lock:
        if key in _lib_cache:
            return _lib_cache[key]
    lib = library_dir(archive_path)
    res = False
    if lib and os.path.isdir(lib):
        res = _inside(archive_path, lib) or (st.st_nlink > 1 and
                                             _linked_into(archive_path, lib))
    with _lock:
        _lib_cache[key] = res
    return res

def library_name_of(archive_path):
    """The library file name of a Core archive (may differ from the local
    name if the user renamed it), or None."""
    lib = library_dir(archive_path)
    if not lib:
        return None
    archive_path = os.fspath(archive_path)
    if _inside(archive_path, lib):
        return os.path.basename(archive_path)
    return _linked_name_in(archive_path, lib)

def library_archives(installers_dir):
    """[(name, full path)] of every archive in the Core library for the drive
    of `installers_dir`."""
    lib = library_dir(os.path.join(os.fspath(installers_dir), 'x'))
    if not lib or not os.path.isdir(lib):
        return []
    out = []
    with os.scandir(lib) as it:
        for e in it:
            if e.is_file(follow_symlinks=False) and not e.name.endswith(TMP):
                out.append((e.name, e.path))
    return sorted(out, key=lambda t: t[0].lower())

# ---------------------------------------------------------------- safety ----
_RESERVED = re.compile(r'^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$',
                       re.I)

def unsafe_rel_path(rel) -> str | None:
    """Why an archive / Data relative path is refused, or None if it is fine.
    Refuses paths that climb out (..), absolute paths, drive letters, Windows
    reserved names and names ending in a dot or space."""
    s = os.fspath(rel).replace('/', '\\')
    if not s or s.startswith('\\') or ':' in s:
        return 'absolute path'
    for part in s.split('\\'):
        if part in ('', '.'):
            continue
        if part == '..':
            return 'climbs out of its folder (..)'
        if _RESERVED.match(part):
            return 'Windows reserved name'
        if part[-1] in ' .':
            return 'name ends with a dot or space'
    return None

def _reparse_st(st):
    if getattr(st, 'st_file_attributes', 0) & 0x400:
        return True # junction, symlink, other reparse point (Windows)
    return stat.S_ISLNK(st.st_mode)

def _is_reparse(path):
    try:
        return _reparse_st(os.lstat(path))
    except OSError:
        return False

class UnsafePath(OSError):
    """A path an archive must never write to."""

def check_dest(base_dir, dst, src=None, seen=None):
    """Raise UnsafePath if dst is not safely inside base_dir: outside it, a
    reserved name, or any existing folder/file on the way is a junction /
    symlink / reparse point.  src (if given) must not be a reparse point.
    seen: a set kept by the caller over one install - folders already
    checked are not checked again (one lstat per folder, not per file)."""
    base = os.path.abspath(os.fspath(base_dir))
    dst = os.path.abspath(os.fspath(dst))
    if _starts(dst, base):
        rel = os.path.relpath(dst, base)
    elif _inside(dst, base): # the same folder under a short (8.3) name
        rel = os.path.relpath(_long(dst), _long(base))
    else:
        raise UnsafePath(f'Refused: {dst} is outside {base}')
    why = unsafe_rel_path(rel)
    if why:
        raise UnsafePath(f'Refused: {dst} ({why})')
    parts = [x for x in rel.split(os.sep) if x not in ('', '.')]
    p = base
    for i, part in enumerate(parts):
        p = os.path.join(p, part)
        is_file = i == len(parts) - 1
        key = os.path.normcase(p)
        if not is_file and seen is not None and key in seen:
            continue
        if _is_reparse(p):
            raise UnsafePath(f'Refused: {p} is a junction / link')
        if not is_file and seen is not None and os.path.isdir(p):
            seen.add(key) # only folders that exist - a new one is made
                          # by us right after, a plain folder
    if src is not None and _is_reparse(os.fspath(src)):
        raise UnsafePath(f'Refused: {src} is a link / reparse point')

# ---------------------------------------------------------------- bytes -----
def crc_file(path):
    crc = 0
    with open(path, 'rb') as f:
        while block := f.read(CHUNK):
            crc = zlib.crc32(block, crc)
    return crc & 0xFFFFFFFF

def files_equal(a, b):
    if fsops.same_file(a, b):
        return True
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, 'rb') as fa, open(b, 'rb') as fb:
            while True:
                x, y = fa.read(CHUNK), fb.read(CHUNK)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False

def _tmp(dst):
    """This process's temp name beside dst."""
    return f'{dst}.{os.getpid()}{TMP}'

def _clear_tmp(tmp):
    if os.path.lexists(tmp):
        fsops.remove_entry(tmp)

def _same_drive(a, b):
    return _drive(a) == _drive(b)

def _cross_volume(e):
    """True if os.replace failed because the two paths are on different
    volumes (e.g. a drive mounted into a folder of the same drive letter)."""
    return e.errno == errno.EXDEV or getattr(e, 'winerror', None) == 17

def _protect(path):
    """Make a Core store file read-only (the flag is shared by every name of
    the file, so the Data copies in every image are read-only too)."""
    if not path:
        return
    try:
        if os.stat(path).st_mode & stat.S_IWRITE:
            os.chmod(path, stat.S_IREAD)
    except OSError as e:
        _log(f'could not make {path} read-only ({e})')

def _writable(path):
    """Clear the read-only flag of a file that has only this one name (a new
    private copy of a shared, read-only file)."""
    try:
        if (not os.stat(path).st_mode & stat.S_IWRITE and
                fsops.nlink(path) < 2):
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass

def _pid_alive(pid):
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if _IS_NT:
        h = _k32.OpenProcess(0x1000, False, pid) # QUERY_LIMITED_INFORMATION
        if not h:
            # access denied = it exists (e.g. an elevated program)
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if _k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259 # STILL_ACTIVE
            return True
        finally:
            _k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True

if _IS_NT:
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                 wintypes.DWORD]
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(wintypes.DWORD)]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]

def is_stale_tmp(path) -> bool:
    """True for a temp file of ours that no running program is writing: its
    process is gone (or, for an old name without a process id, it is older
    than ten minutes)."""
    name = os.path.basename(os.fspath(path))
    if not name.endswith(TMP):
        return False
    pid_part = name[:-len(TMP)].rsplit('.', 1)[-1]
    if pid_part.isdigit() and '.' in name[:-len(TMP)]:
        return not _pid_alive(int(pid_part))
    try:
        return time.time() - os.path.getmtime(path) > _OLD_TMP_SECS
    except OSError:
        return False

def remove_stale_tmp(path) -> bool:
    """Delete path if it is a stale temp file. True if it was deleted."""
    try:
        if is_stale_tmp(path):
            fsops.remove_entry(os.fspath(path))
            _log(f'removed a temp file left behind: {path}')
            return True
    except OSError:
        pass
    return False

# ---------------------------------------------------------------- store -----
def _store_names(sdir, size, crc):
    base = '%08x_%d' % (crc & 0xFFFFFFFF, size)
    yield os.path.join(sdir, base)
    n = 1
    while True:
        yield os.path.join(sdir, f'{base}_{n}')
        n += 1

def store_find(sdir, src, size, crc):
    """The store file with exactly src's bytes, or None (byte compare)."""
    for p in _store_names(sdir, size, crc):
        if not os.path.exists(p):
            return None
        if files_equal(p, src):
            return p

def store_add(sdir, src, size, crc, move=False):
    """Put src's bytes into the store under its content name.  The bytes are
    checked against (size, crc) first: the store name is the independent
    reference Deep Verify uses, so it must be right.  Returns the store path
    (read-only)."""
    tmp = os.path.join(sdir, '%08x_%d_%d%s' % (crc, size, os.getpid(), TMP))
    _clear_tmp(tmp)
    moved = move and _same_drive(src, sdir)
    if moved:
        os.replace(src, tmp)
    else:
        shutil.copy2(src, tmp)
    entry = None
    try:
        if os.path.getsize(tmp) != size or crc_file(tmp) != crc:
            if moved:
                os.replace(tmp, src) # give it back untouched
            raise OSError('the file does not match the CRC in its archive')
        for p in _store_names(sdir, size, crc):
            if os.path.exists(p):
                if files_equal(p, tmp):
                    entry = p # someone stored it meanwhile
                    break
                continue
            try:
                os.link(tmp, p) # fails if p appeared meanwhile: never
            except FileExistsError: # overwrites a store file
                continue
            entry = p
            break
    finally:
        if os.path.lexists(tmp):
            fsops.remove_entry(tmp)
    _protect(entry)
    return entry

def _make_folder(folder, base_dir, seen):
    """FATTB13: os.makedirs once per folder per install, not once per file.
    The folders made here are new plain folders, so they join `seen` (the
    folders check_dest already passed) and are not checked again for every
    file that goes into them.  Folders that were there before the install
    are still checked once each, by check_dest."""
    key = os.path.normcase(folder)
    if seen is not None and key in seen:
        return
    os.makedirs(folder, exist_ok=True)
    if seen is None or base_dir is None:
        return
    base = os.path.normcase(os.path.abspath(os.fspath(base_dir)))
    p = os.path.abspath(folder)
    while True:
        k = os.path.normcase(p)
        if k == base or not k.startswith(base) or k in seen:
            break
        seen.add(k)
        up = os.path.dirname(p)
        if up == p:
            break
        p = up

def _link_into_place(entry, dst, tmp):
    """dst becomes a hard link to the store file `entry`.  FATTB13: an empty
    spot in Data gets the link straight under its own name (a link appears
    whole or not at all; Windows refuses if the name exists).  A file that is
    already there is never written into: the link is made under a temp name
    and swapped in, as before."""
    try:
        os.link(entry, dst)
        return
    except FileExistsError:
        pass
    except FileNotFoundError: # the folder went away meanwhile
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            os.link(entry, dst)
            return
        except FileExistsError:
            pass
    if fsops.same_file(dst, entry):
        return
    _clear_tmp(tmp)
    os.link(entry, tmp)
    fsops.replace_entry(tmp, dst)

# ---------------------------------------------------------------- writing ---
# ---- profiles (FATTB14) ---------------------------------------------------
# An OMM profile is a light install inside an image: its own Data folder
# (plugins, inis, BSAs and other small files as real files) plus a LIST of
# the bulk files (LIST_EXT: textures, meshes, sounds...), each pointing at
# its file in the Core store.  Nothing is copied or linked for a listed file:
# OMM shows them to the game through a virtual file system when the profile
# is played.  Wrye Bash runs a profile when OMM starts it with the
# OMM_PROFILE environment variable (initialization.py moves Data, the load
# order, the ini, the saves and Wrye Bash's own state into the profile).
PROFILE_LIST = 'omm-profile-list.json'
LIST_EXT = SHARE_EXT - {'.bsa'}
_STORE_NAME = re.compile(r'^([0-9a-f]{8})_(\d+)(?:_\d+)?$')
_profile: dict | None = None

def profile_open(profile_dir, data_dir):
    """Wrye Bash runs this profile: load its list."""
    global _profile
    data = os.path.normcase(os.path.abspath(os.fspath(data_dir)))
    entries = {}
    lp = os.path.join(os.fspath(profile_dir), PROFILE_LIST)
    try:
        with open(lp, encoding='utf-8') as f:
            for rel, store, mtime in json.load(f).get('files', []):
                entries[os.path.normcase(rel)] = [rel, store, float(mtime)]
    except FileNotFoundError:
        pass
    _profile = {'dir': os.fspath(profile_dir), 'data': data,
                'entries': entries, 'dirty': False}
    _log(f'profile {profile_dir}: {len(entries)} listed files')

def profile_active() -> bool:
    return _profile is not None

def _profile_rel(path):
    """path relative to the profile's Data folder, or None."""
    if _profile is None:
        return None
    full = os.path.abspath(os.fspath(path))
    base = _profile['data'] + os.sep
    if os.path.normcase(full).startswith(base):
        return full[len(base):]
    return None

def _store_size_crc(store_path):
    m = _STORE_NAME.match(os.path.basename(store_path))
    if not m:
        return None
    return int(m.group(2)), int(m.group(1), 16)

def profile_entry(rel):
    """(size, crc, mtime) of a listed Data file (rel to Data), or None."""
    if _profile is None:
        return None
    e = _profile['entries'].get(os.path.normcase(os.fspath(rel)))
    if e is None:
        return None
    sc = _store_size_crc(e[1])
    return None if sc is None else (sc[0], sc[1], e[2])

def listed_mtime(path):
    """The date Wrye Bash records for a listed file (full path), or None."""
    rel = _profile_rel(path)
    e = rel is not None and _profile['entries'].get(os.path.normcase(rel))
    return e[2] if e else None

def profile_scan(new_size_crc_date):
    """Add every listed file to Wrye Bash's picture of Data (a real file of
    the same name wins - there should be none)."""
    if _profile is None:
        return
    for rel, store, mtime in _profile['entries'].values():
        if rel not in new_size_crc_date:
            sc = _store_size_crc(store)
            if sc:
                new_size_crc_date[rel] = (sc[0], sc[1], mtime)

def profile_remove(rel) -> bool:
    """Uninstall: take a listed file off the list.  True if it was listed."""
    if _profile is None:
        return False
    with _lock:
        if _profile['entries'].pop(os.path.normcase(os.fspath(rel)), None):
            _profile['dirty'] = True
            return True
    return False

def _profile_set(rel, store_path):
    try:
        mtime = os.stat(store_path).st_mtime
    except OSError:
        mtime = 0.0
    with _lock:
        _profile['entries'][os.path.normcase(rel)] = [rel, store_path, mtime]
        _profile['dirty'] = True

def profile_save():
    """Write the list (temp name + swap) if it changed."""
    if _profile is None or not _profile['dirty']:
        return
    with _lock:
        files = sorted(_profile['entries'].values(), key=lambda e: e[0].lower())
        lp = os.path.join(_profile['dir'], PROFILE_LIST)
        tmp = f'{lp}.{os.getpid()}{TMP}'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'files': files}, f, indent=0)
        for i in range(25): # a virus scanner may hold the list for a moment:
            try:            # wait up to 5 seconds
                os.replace(tmp, lp)
                break
            except PermissionError:
                if i == 24: raise
                time.sleep(0.2)
        _profile['dirty'] = False

def profile_materialize(rel_prefix):
    """FATTB15: turn the listed files under Data\\<rel_prefix> into real
    files of the profile's Data (hard links to their store files, or copies
    on another drive) and take them off the list - for tools that rename or
    edit loose files themselves (OMM's ESL voice fix).  Returns how many."""
    if _profile is None:
        return 0
    pre = os.path.normcase(os.fspath(rel_prefix)).rstrip(os.sep) + os.sep
    done = 0
    with _lock:
        for key, (rel, store, mtime) in list(_profile['entries'].items()):
            if not key.startswith(pre):
                continue
            dst = os.path.join(_profile['data'], rel)
            if not os.path.lexists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    os.link(store, dst)
                except OSError:
                    shutil.copy2(store, dst)
                    _writable(dst)
                    try:
                        os.utime(dst, (mtime, mtime))
                    except OSError:
                        pass
            del _profile['entries'][key]
            _profile['dirty'] = True
            done += 1
    profile_save()
    return done

def _list_into_profile(src, dst, rel, size, crc, move):
    """place() for a LIST_EXT file of a profile: the bytes go to the Core
    store (if not there already), dst is only listed.  Returns the store
    path, or None when this drive has no Core (then dst is installed as a
    real file)."""
    sdir = store_dir(dst)
    if not sdir:
        return None
    from_store = _is_store_file(src, sdir)
    entry = src if from_store else store_find(sdir, src, size, crc)
    if entry is None:
        entry = store_add(sdir, src, size, crc, move=move)
    elif not from_store:
        _protect(entry)
    if os.path.lexists(dst): # a real file of this name (the profile's own
        fsops.remove_entry(dst) # name; a vanilla file it had): the list wins
    _profile_set(rel, entry)
    if move and os.path.exists(src) and not fsops.same_file(src, entry):
        try:
            fsops.remove_entry(src)
        except OSError:
            pass
    return entry

def place(src, dst, *, move=False, size=None, crc=None, shareable=False,
          base_dir=None, seen=None, mtime_ns=None):
    """Put src's bytes at dst without ever writing into an existing dst.
    shareable + a Core for dst's drive + a SHARE_EXT file -> dst becomes a
    link to the (read-only) Core store (added there if new).  Returns
    'linked' or 'placed'.  With move=True src is consumed (unless it was
    linked from the store, in which case it is left for the caller's temp
    clean-up).  seen: see check_dest.  FATTB14: in a profile a LIST_EXT
    file is only listed ('listed'), its bytes kept in the Core store."""
    src, dst = os.fspath(src), os.fspath(dst)
    if base_dir is not None:
        check_dest(base_dir, dst, src, seen)
    _make_folder(os.path.dirname(dst), base_dir, seen)
    tmp = _tmp(dst)
    if (_profile is not None and size is not None and crc is not None
            and size > 0 and os.path.splitext(dst)[1].lower() in LIST_EXT
            and (rel := _profile_rel(dst)) is not None):
        try:
            if _list_into_profile(src, dst, rel, size, crc, move):
                return 'listed'
        except OSError as e:
            _log(f'could not list {dst} ({e}); installed a real file')
            if not os.path.exists(src):
                raise
    if (shareable and size is not None and crc is not None and size > 0
            and os.path.splitext(dst)[1].lower() in SHARE_EXT):
        sdir = store_dir(dst)
        if sdir and _same_drive(sdir, dst):
            try:
                # FATTB12 (fast install): installing straight from the
                # store - src IS the store file, nothing to compare.
                # FATTB13: and nothing to flag read-only again (the unpack
                # did; Quick Verify re-flags a store file that lost it)
                from_store = _is_store_file(src, sdir)
                entry = src if from_store else store_find(
                    sdir, src, size, crc)
                if entry is None:
                    entry = store_add(sdir, src, size, crc, move=move)
                elif not from_store:
                    _protect(entry) # a store made before build 06
                _link_into_place(entry, dst, tmp)
                if move and os.path.exists(src) and not fsops.same_file(
                        src, entry):
                    try:
                        fsops.remove_entry(src)
                    except OSError:
                        pass
                return 'linked'
            except OSError as e:
                _log(f'could not share {dst} ({e}); installed a private copy')
                if os.path.lexists(tmp):
                    try: fsops.remove_entry(tmp)
                    except OSError: pass
                if not os.path.exists(src): # moved into the store, then
                    raise # failed: nothing left to install from
    _clear_tmp(tmp)
    want = size if size is not None else os.path.getsize(src)
    moved = False
    if move and _same_drive(src, dst):
        try:
            os.replace(src, tmp)
            moved = True
        except OSError as e:
            if not _cross_volume(e):
                raise
    if not moved:
        shutil.copy2(src, tmp)
        # FATTB12: a copy of a store file (plugins, inis... installed
        # from the store, or a file that could not be linked) is this
        # image's own: writable, and dated like the file in its archive
        _writable(tmp)
        if mtime_ns is not None:
            try:
                os.utime(tmp, ns=(os.stat(tmp).st_atime_ns, mtime_ns))
            except OSError:
                pass
    try:
        if os.path.getsize(tmp) != want:
            raise OSError(f'copy of {src} has the wrong size')
        fsops.replace_entry(tmp, dst)
    except BaseException:
        if os.path.lexists(tmp):
            if moved:
                try: os.replace(tmp, src)
                except OSError: pass
            else:
                try: fsops.remove_entry(tmp)
                except OSError: pass
        raise
    if move and not moved:
        try:
            fsops.remove_entry(src)
        except OSError:
            pass
    return 'placed'

def deploy(sources_dests, *, move, base_dir, size_crc=None, shareable=False,
           progress=None, fallback=None, times=None):
    """Install files: {src: dest or {dests}}.  Every file goes through
    place().  size_crc: {dest (normcased str): (size, crc)} from BAIN.
    fallback(sources_dests) is called for files that could not be written
    with plain Python (e.g. UAC-protected folders) - only for destinations
    that are not shared.  A file that cannot be written is left out and
    the rest still installed (build 06).  Returns {'linked': n, 'placed': n,
    'refused': [dests refused as unsafe], 'failed': [(dest, why)]}.
    times: {src: mtime_ns} (FATTB12) - the date a copy of src gets (files
    installed from the store keep their own archive's date)."""
    size_crc = size_crc or {}
    times = times or {}
    res = {'linked': 0, 'placed': 0, 'listed': 0, 'refused': [],
           'failed': []}
    later = {}
    seen = set() # folders already checked by check_dest
    for src, dests in sources_dests.items():
        dests = [dests] if isinstance(dests, (str, os.PathLike)) else list(
            dests)
        for i, dst in enumerate(dests):
            last = i + 1 == len(dests)
            sc = size_crc.get(os.path.normcase(os.fspath(dst)))
            try:
                how = place(src, dst, move=move and last,
                            size=sc and sc[0], crc=sc and sc[1],
                            shareable=shareable, base_dir=base_dir,
                            seen=seen, mtime_ns=times.get(src))
                res[how] += 1
            except UnsafePath as e:
                _log(str(e))
                res['refused'].append(dst)
            except PermissionError as e:
                if fallback and fsops.nlink(os.fspath(dst)) < 2:
                    later.setdefault(src, []).append(dst)
                else:
                    _log(f'could not write {dst} ({e})')
                    res['failed'].append((dst, str(e)))
            except OSError as e:
                _log(f'could not write {dst} ({e})')
                res['failed'].append((dst, e.strerror or str(e)))
            if progress:
                progress()
    if later:
        fallback({s: (d[0] if len(d) == 1 else d) for s, d in later.items()})
    profile_save()
    return res

@contextmanager
def open_for_write(dst, mode='w', **kwargs):
    """Like open(dst, mode) for writing a whole file, but the text goes into
    a temp file beside dst that is swapped in at the end (dst, which may be
    hard-linked, is never written into)."""
    dst = os.fspath(dst)
    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
    tmp = _tmp(dst)
    _clear_tmp(tmp)
    f = open(tmp, mode, **kwargs)
    try:
        yield f
        f.close()
        fsops.replace_entry(tmp, dst)
    except BaseException:
        f.close()
        if os.path.lexists(tmp):
            try: fsops.remove_entry(tmp)
            except OSError: pass
        raise

def write_bytes_safely(dst, data: bytes):
    dst = os.fspath(dst)
    tmp = _tmp(dst)
    _clear_tmp(tmp)
    with open(tmp, 'wb') as f:
        f.write(data)
    fsops.replace_entry(tmp, dst)

def copy_file(src, dst, set_time=None):
    """copy2 src -> dst through a temp name; dst is never written into.  A
    copy of a shared (read-only) file is the destination's own, writable."""
    src, dst = os.fspath(src), os.fspath(dst)
    tmp = _tmp(dst)
    _clear_tmp(tmp)
    copy_function(src, tmp)
    if fsops.nlink(src) > 1:
        _writable(tmp)
    if set_time is not None:
        os.utime(tmp, (os.path.getatime(tmp), set_time))
    if os.path.getsize(tmp) != os.path.getsize(src):
        fsops.remove_entry(tmp)
        raise OSError(f'copy of {src} has the wrong size')
    fsops.replace_entry(tmp, dst)

def move_file(src, dst):
    """Move a file over dst without writing into dst's bytes."""
    src, dst = os.fspath(src), os.fspath(dst)
    if _same_drive(src, dst):
        try:
            fsops.replace_entry(src, dst)
            return
        except OSError as e:
            if not _cross_volume(e):
                raise
    copy_file(src, dst)
    fsops.remove_entry(src)

def replace_with(temp_path, dst):
    """Swap a finished temp file in over dst (any drive)."""
    temp_path, dst = os.fspath(temp_path), os.fspath(dst)
    if _same_drive(temp_path, dst):
        try:
            fsops.replace_entry(temp_path, dst)
            return
        except OSError:
            if not os.path.exists(temp_path):
                raise
    try:
        copy_file(temp_path, dst)
    except PermissionError:
        # Windows can't rename over a file another program has open, but it
        # may allow writing into it - never done to a shared (Core) file
        _clear_tmp(_tmp(dst))
        if fsops.nlink(dst) != 1:
            raise
        _writable(dst)
        shutil.copy2(temp_path, dst)
    try:
        os.remove(temp_path)
    except OSError:
        pass

# ---------------------------------------------------------------- unshare ---
def unshare(path):
    """Give this name its own copy (checked, swapped in in one step, and
    writable).  Returns True if it was shared and now is not."""
    path = os.fspath(path)
    if fsops.nlink(path) < 2:
        return False
    tmp = _tmp(path)
    _clear_tmp(tmp)
    shutil.copy2(path, tmp)
    if fsops.same_file(path, tmp) or not files_equal(path, tmp):
        fsops.remove_entry(tmp)
        raise OSError(f'own copy of {path} did not match')
    _writable(tmp)
    fsops.replace_entry(tmp, path)
    return True

class same_value_everywhere:
    """with same_value_everywhere(): date changes that every image makes the
    same way (e.g. the game's fixed BSA date) keep a Core file shared."""
    def __enter__(self):
        _local.same = getattr(_local, 'same', 0) + 1
    def __exit__(self, *a):
        _local.same -= 1

def before_date_change(path, new_time):
    """Called before a file's date is changed: a Core file gets its own copy
    first, so the other images keep their date (CORE.md 7)."""
    if getattr(_local, 'same', 0):
        return
    path = os.fspath(path)
    try:
        if fsops.nlink(path) < 2:
            return
        if abs(os.path.getmtime(path) - new_time) < 1e-6:
            return
        if is_core_file(path) and unshare(path):
            _log(f'{path}: own copy made before its date was changed')
    except OSError as e:
        _log(f'could not unshare {path} before a date change ({e})')
        raise

def remove_shared_first(paths):
    """Delete (by name only) every hard-linked file in paths and in the
    folders in paths, so a later shell delete never touches a shared file's
    read-only flag.  Returns the paths that are left to delete."""
    left = []
    for p in paths:
        s = os.fspath(p)
        try:
            if os.path.isdir(s) and not _is_reparse(s):
                for root, _dirs, files in os.walk(s):
                    for fn in files:
                        fp = os.path.join(root, fn)
                        if fsops.nlink(fp) > 1:
                            fsops.remove_entry(fp)
                left.append(p)
            elif os.path.isfile(s) and fsops.nlink(s) > 1:
                fsops.remove_entry(s)
            else:
                left.append(p)
        except OSError:
            left.append(p)
    return left

# ------------------------------------------------------------------ dates ---
# (FATTB07, OMM build 95 review) Files whose DATE matters: Oblivion orders
# BSAs and plugins by date, and Bash Installers sees a re-dated archive as
# changed.  A hard link has ONE date, so linking two copies with different
# dates silently re-dates one of them.  Same rule as OMM's
# imgmgr_corestore.swap_to_link: those files are only linked when the dates
# match (2 s slack: FAT/zip time resolution); other files may take the new
# date and are counted.
DATE_EXT = frozenset(('.bsa', '.esp', '.esm', '.esl', '.7z', '.zip', '.rar'))
_DATE_SLACK_NS = 2_000_000_000

class DateDiffers(OSError):
    pass

def _date_check(entry, path, rep=None):
    """Before `path` becomes a link to `entry`: raise DateDiffers for a
    date-sensitive file whose date is not the entry's; count any other file
    that will take a new date in rep['redated']."""
    try:
        d = abs(os.stat(entry).st_mtime_ns - os.stat(path).st_mtime_ns)
    except OSError:
        return
    if d <= _DATE_SLACK_NS:
        return
    if os.path.splitext(path)[1].lower() in DATE_EXT:
        raise DateDiffers('same bytes as the Core\'s copy but a different '
                          'date (sharing would change its date, and for '
                          'this kind of file the date matters) - kept as '
                          'its own copy')
    if rep is not None:
        rep['redated'] = rep.get('redated', 0) + 1

# ---------------------------------------------------------------- library ---
def move_to_library(archive_path):
    """Put this archive into the Core library and leave a hard link to it in
    its place (the image keeps it exactly as it was).  Returns the library
    path.  Refuses if the library already has a different file of that
    name, or the same bytes with another date (DateDiffers: linking would
    re-date one of the two copies)."""
    archive_path = os.fspath(archive_path)
    lib = library_dir(archive_path)
    if not lib:
        raise OSError('There is no OMM Core for this drive. Set it up in '
                      'OMM first.')
    if not _same_drive(lib, archive_path):
        raise OSError('The Core for this drive is on another drive.')
    os.makedirs(lib, exist_ok=True)
    if in_library(archive_path):
        return os.path.join(lib, library_name_of(archive_path) or
                            os.path.basename(archive_path))
    target = os.path.join(lib, os.path.basename(archive_path))
    if os.path.exists(target):
        if files_equal(target, archive_path):
            _date_check(target, archive_path)
            tmp = _tmp(archive_path)
            _clear_tmp(tmp)
            os.link(target, tmp)
            fsops.replace_entry(tmp, archive_path)
            reset_cache()
            return target
        raise OSError(f'The Core library already has a different '
                      f'"{os.path.basename(target)}". Rename this package '
                      f'first (e.g. add its version).')
    os.link(archive_path, target)
    reset_cache()
    return target

def link_from_library(lib_path, installers_dir):
    """Make a Core library archive available in this image's Bash Installers
    folder (a hard link: costs no space).  Returns the new path."""
    lib_path = os.fspath(lib_path)
    dst = os.path.join(os.fspath(installers_dir), os.path.basename(lib_path))
    if os.path.exists(dst):
        if fsops.same_file(dst, lib_path):
            return dst
        raise OSError(f'"{os.path.basename(dst)}" already exists in Bash '
                      f'Installers and is a different file.')
    if not _same_drive(lib_path, dst):
        raise OSError('The Core library is on another drive than Bash '
                      'Installers.')
    os.link(lib_path, dst)
    return dst

_lib_not_there: dict = {} # (path, size, mtime_ns) -> True: no library twin

def link_copy_to_library(archive_path):
    """FATTB12: an archive copied into Bash Installers (by Explorer, a
    browser...) whose exact bytes the Core library already holds becomes a
    hard link to the library's file - under its own name, no button needed.
    Nothing is added to the Core.  Returns the library path, or None (not a
    Core archive, a different date - see _date_check - or no Core here).
    A file found not to be in the library is not compared again until its
    size or date changes."""
    archive_path = os.fspath(archive_path)
    key = None
    try:
        st = os.stat(archive_path)
        key = (os.path.normcase(archive_path), st.st_size, st.st_mtime_ns)
        if key in _lib_not_there or in_library(archive_path):
            return None
        lib = library_dir(archive_path)
        if not lib or not os.path.isdir(lib) or not _same_drive(
                lib, archive_path):
            _lib_not_there[key] = True
            return None
        with os.scandir(lib) as it:
            twins = [e.path for e in it if e.is_file(follow_symlinks=False)
                     and not e.name.endswith(TMP)
                     and e.stat().st_size == st.st_size]
        for p in twins:
            if not files_equal(p, archive_path):
                continue
            _date_check(p, archive_path)
            tmp = _tmp(archive_path)
            _clear_tmp(tmp)
            os.link(p, tmp)
            fsops.replace_entry(tmp, archive_path)
            reset_cache()
            _log(f'{os.path.basename(archive_path)} is already in the Core '
                 f'library ({os.path.basename(p)}): now a link to it')
            return p
        _lib_not_there[key] = True
    except DateDiffers:
        _log(f'{os.path.basename(archive_path)}: same bytes as a Core '
             f'archive but another date - kept as its own copy')
        if key:
            _lib_not_there[key] = True
    except OSError as e:
        _log(f'could not link {archive_path} to the Core library ({e})')
    return None

# ---------------------------------------------------------------- records ---
# FATTB12 (OMM build 98, fast install).  OMM unpacks a Core library
# archive ONCE into the store and writes a record of which store file holds
# each file of that archive:
#   <root>\records\<library file name>.json
#   {"v": 1, "size": <archive size>,
#    "files": {"<path in the archive, lower case, \\>":
#              [size, crc, "<store file name>", mtime_ns]}}
# An install from that archive then takes every file straight from the
# store (links for shareable files, copies for plugins / inis...): no 7-Zip,
# no temp folder, no reading of file contents.  Wrye Bash still decides
# what goes where - only where the bytes come from changes.
# <root>\records\want\<library file name> = "please unpack this one" (an
# install found no usable record); OMM's background unpacker reads it.
RECORDS_FOLDER = 'records'
WANT_FOLDER = 'want'

def record_key(path_in_archive):
    """How a path inside an archive is written in a record."""
    return os.fspath(path_in_archive).replace('/', '\\').strip(
        '\\').lower()

def _is_store_file(path, sdir):
    try:
        return os.path.normcase(os.path.dirname(os.path.abspath(
            path))) == os.path.normcase(os.path.abspath(sdir))
    except (TypeError, ValueError):
        return False

def _record_paths(archive_path):
    """(Core root, record file) for a Core archive, else (None, None)."""
    r = root_for(archive_path)
    name = library_name_of(archive_path) if r else None
    if not r or not name:
        return None, None
    return r, os.path.join(r, RECORDS_FOLDER, name + '.json')

def record_sources(archive_path, wanted):
    """wanted: {path in the archive: (size, crc)} from Wrye Bash's own
    listing of the archive.  Returns {record_key: (store file, mtime_ns)}
    when OMM's record of this archive holds every wanted file with the same
    size and CRC and each store file is there with that size - else None,
    and the archive is installed the normal way (unpacked)."""
    try:
        archive_path = os.fspath(archive_path)
        r, rec = _record_paths(archive_path)
        if not rec or not os.path.isfile(rec):
            return None
        with open(rec, encoding='utf-8') as f:
            j = json.load(f)
        if j.get('v') != 1 or j.get('size') != os.path.getsize(
                archive_path):
            return None
        files = j.get('files') or {}
        sdir = os.path.join(r, 'store')
        out = {}
        for src, (size, crc) in wanted.items():
            k = record_key(src)
            if k in out:
                continue
            e = files.get(k)
            if (not e or e[0] != size or
                    (e[1] & 0xFFFFFFFF) != (crc & 0xFFFFFFFF)):
                return None
            p = os.path.join(sdir, e[2])
            if os.path.getsize(p) != size: # a missing file raises OSError
                return None
            out[k] = (p, e[3] if len(e) > 3 else None)
        return out
    except (OSError, ValueError, TypeError, KeyError, IndexError,
            AttributeError):
        return None

def want_record(archive_path):
    """Ask OMM to unpack this Core archive into the store (it had no usable
    record).  Never fails."""
    try:
        r, rec = _record_paths(os.fspath(archive_path))
        if not rec:
            return
        d = os.path.join(r, RECORDS_FOLDER, WANT_FOLDER)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, os.path.basename(rec)[:-len('.json')])
        if not os.path.exists(p):
            with open(p, 'w', encoding='utf-8'):
                pass
    except OSError:
        pass

def make_independent(paths):
    """Real (writable) copies replace the Core links for these Data files.
    Returns (copied, [(path, why)])."""
    done, skipped = 0, []
    for p in paths:
        try:
            if is_core_file(p) and unshare(p):
                done += 1
        except OSError as e:
            skipped.append((os.fspath(p), str(e)))
    return done, skipped

def convert_to_links(pairs, shareable_check=True, rep=None):
    """After Move to Core: turn these installed Data files into links to the
    store.  pairs = [(data_path, size, crc)] - only files this package is the
    current winner for, with the size and CRC from its archive.  Each file is
    checked (size + CRC of the Data file itself) before it is swapped.
    A file whose date differs from the store copy's follows _date_check
    (FATTB07): BSAs are kept as their own copy, others take the store's date
    and are counted in rep['redated'].
    Returns (linked, [(path, why)])."""
    linked, skipped = 0, []
    for path, size, crc in pairs:
        path = os.fspath(path)
        try:
            if os.path.splitext(path)[1].lower() not in SHARE_EXT:
                continue
            sdir = store_dir(path)
            if not sdir or not _same_drive(sdir, path):
                skipped.append((path, 'no Core on this drive'))
                continue
            st = os.stat(path)
            if st.st_size != size or crc_file(path) != crc:
                skipped.append((path, 'differs from the archive'))
                continue
            entry = store_find(sdir, path, size, crc)
            if entry is None: # this file's own record becomes the store
                for p in _store_names(sdir, size, crc): # file: no copy
                    if os.path.exists(p):
                        continue
                    os.link(path, p)
                    entry = p
                    break
            if fsops.same_file(entry, path):
                _protect(entry)
                linked += 1
                continue
            _date_check(entry, path, rep)
            _protect(entry)
            tmp = _tmp(path)
            _clear_tmp(tmp)
            os.link(entry, tmp)
            fsops.replace_entry(tmp, path)
            linked += 1
        except OSError as e:
            skipped.append((path, str(e)))
    return linked, skipped

def core_info_text(archive_path, data_files):
    """Plain text for View Core Information."""
    archive_path = os.fspath(archive_path)
    root = root_for(archive_path)
    lines = []
    if not root:
        return 'There is no OMM Core for this drive.'
    lines.append(f'Core folder: {root}')
    if in_library(archive_path):
        lines.append(f'This package is in the Core library as '
                     f'"{library_name_of(archive_path) or "?"}".')
        n = fsops.nlink(archive_path)
        lines.append(f'Images (and the library) using this archive: {n}')
    else:
        lines.append('This package is NOT in the Core library (its files '
                     'are never shared).')
    shared = [p for p in data_files if os.path.exists(p) and is_core_file(p)]
    size = sum(os.path.getsize(p) for p in shared)
    lines.append(f'Installed files shared through the Core: {len(shared)} '
                 f'({size / 1048576:.1f} MB, read-only)')
    for p in shared[:40]:
        lines.append(f'  {p}  (used {fsops.nlink(p) - 1} time(s) besides '
                     f'the store)')
    if len(shared) > 40:
        lines.append(f'  ... and {len(shared) - 40} more')
    return '\n'.join(lines)
