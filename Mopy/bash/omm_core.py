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
  * deleting / replacing a read-only file never clears the shared read-only
    flag (omm_fsops.remove_entry / replace_entry);
  * a date change on a Core file first gives this image its own copy
    (before_date_change), unless the value is the same in every image;
  * only SHARE_EXT files from an archive kept in the Core installer library
    are shared; plugins, inis, OBSE files, Bash files... never are;
  * archive paths that climb out of Data, Windows reserved names and
    reparse points are refused (unsafe_rel_path / check_dest).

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

import json
import os
import re
import shutil
import threading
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

_lock = threading.RLock()
_roots_cache: dict[str, str | None] = {}
_lib_cache: dict = {}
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

def store_dir(path):
    r = root_for(path)
    return r and os.path.join(r, 'store')

def library_dir(path):
    r = root_for(path)
    return r and os.path.join(r, LIBRARY_FOLDER)

if _IS_NT:
    import ctypes
    from ctypes import wintypes
    _GetLongPathNameW = ctypes.WinDLL('kernel32').GetLongPathNameW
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

def _inside(path, folder):
    n = os.path.normcase(_long(path))
    f = os.path.normcase(_long(folder)).rstrip('\\/') + os.sep
    return n.startswith(f)

def nlink(path):
    return fsops.nlink(path)

def _linked_into(path, folder):
    """True if one of this file's other names is directly in `folder`.  Uses
    the list of names when Windows gives it, else (some folders / filters
    refuse FindFirstFileNameW) compares file identity with the folder's
    files of the same size."""
    names = link_names(path)
    if any(_inside(x, folder) for x in names):
        return True
    if len(names) >= fsops.nlink(path) or not os.path.isdir(folder):
        return False
    try:
        size = os.path.getsize(path)
        with os.scandir(folder) as it:
            for e in it:
                if (e.is_file(follow_symlinks=False) and
                        e.stat(follow_symlinks=False).st_size == size and
                        fsops.same_file(e.path, path)):
                    return True
    except OSError:
        pass
    return False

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
    for x in link_names(archive_path):
        if _inside(x, lib):
            return os.path.basename(x)
    try:
        with os.scandir(lib) as it:
            for e in it:
                if e.is_file() and fsops.same_file(e.path, archive_path):
                    return e.name
    except OSError:
        pass
    return None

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

def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & 0x400) or os.path.islink(path)

class UnsafePath(OSError):
    """A path an archive must never write to."""

def check_dest(base_dir, dst, src=None):
    """Raise OSError if dst is not safely inside base_dir: outside it, a
    reserved name, or any existing folder/file on the way is a junction /
    symlink / reparse point.  src (if given) must not be a reparse point."""
    base = os.path.abspath(os.fspath(base_dir))
    dst = os.path.abspath(os.fspath(dst))
    if not _inside(dst, base):
        raise UnsafePath(f'Refused: {dst} is outside {base}')
    why = unsafe_rel_path(os.path.relpath(dst, base))
    if why:
        raise UnsafePath(f'Refused: {dst} ({why})')
    p = dst
    while _inside(p, base):
        if os.path.lexists(p) and _is_reparse(p):
            raise UnsafePath(f'Refused: {p} is a junction / link')
        p = os.path.dirname(p)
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

def _clear_tmp(tmp):
    if os.path.lexists(tmp):
        fsops.remove_entry(tmp)

def _same_drive(a, b):
    return _drive(a) == _drive(b)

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
    reference Deep Verify uses, so it must be right.  Returns the store path."""
    tmp = os.path.join(sdir, '%08x_%d_%d%s' % (crc, size, os.getpid(), TMP))
    _clear_tmp(tmp)
    if move and _same_drive(src, sdir):
        os.replace(src, tmp)
    else:
        shutil.copy2(src, tmp)
    try:
        if os.path.getsize(tmp) != size or crc_file(tmp) != crc:
            if move and _same_drive(src, sdir):
                os.replace(tmp, src) # give it back untouched
            raise OSError('the file does not match the CRC in its archive')
        for p in _store_names(sdir, size, crc):
            if os.path.exists(p):
                if files_equal(p, tmp):
                    return p # someone stored it meanwhile
                continue
            try:
                os.link(tmp, p) # fails if p appeared meanwhile: never
            except FileExistsError: # overwrites a store file
                continue
            return p
    finally:
        if os.path.lexists(tmp):
            fsops.remove_entry(tmp)

# ---------------------------------------------------------------- writing ---
def _swap_in(tmp, dst):
    fsops.replace_entry(tmp, dst)

def place(src, dst, *, move=False, size=None, crc=None, shareable=False,
          base_dir=None):
    """Put src's bytes at dst without ever writing into an existing dst.
    shareable + a Core for dst's drive + a SHARE_EXT file -> dst becomes a
    link to the Core store (added there if new).  Returns 'linked' or
    'placed'.  With move=True src is consumed (unless it was linked from the
    store, in which case it is left for the caller's temp clean-up)."""
    src, dst = os.fspath(src), os.fspath(dst)
    if base_dir is not None:
        check_dest(base_dir, dst, src)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + TMP
    if (shareable and size is not None and crc is not None and size > 0
            and os.path.splitext(dst)[1].lower() in SHARE_EXT):
        sdir = store_dir(dst)
        if sdir and _same_drive(sdir, dst):
            try:
                entry = store_find(sdir, src, size, crc)
                if entry is None:
                    entry = store_add(sdir, src, size, crc, move=move)
                if not (os.path.exists(dst) and fsops.same_file(dst, entry)):
                    _clear_tmp(tmp)
                    os.link(entry, tmp)
                    _swap_in(tmp, dst)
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
        os.replace(src, tmp)
        moved = True
    else:
        shutil.copy2(src, tmp)
    try:
        if os.path.getsize(tmp) != want:
            raise OSError(f'copy of {src} has the wrong size')
        _swap_in(tmp, dst)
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
           progress=None, fallback=None):
    """Install files: {src: dest or {dests}}.  Every file goes through
    place().  size_crc: {dest (normcased str): (size, crc)} from BAIN.
    fallback(sources_dests) is called for files that could not be written
    with plain Python (e.g. UAC-protected folders) - only for destinations
    that are not shared.  Returns {'linked': n, 'placed': n, 'refused':
    [dests refused as unsafe]}."""
    size_crc = size_crc or {}
    res = {'linked': 0, 'placed': 0, 'refused': []}
    later = {}
    for src, dests in sources_dests.items():
        dests = [dests] if isinstance(dests, (str, os.PathLike)) else list(
            dests)
        for i, dst in enumerate(dests):
            last = i + 1 == len(dests)
            sc = size_crc.get(os.path.normcase(os.fspath(dst)))
            try:
                how = place(src, dst, move=move and last,
                            size=sc and sc[0], crc=sc and sc[1],
                            shareable=shareable, base_dir=base_dir)
                res[how] += 1
            except UnsafePath as e:
                _log(str(e))
                res['refused'].append(dst)
            except PermissionError:
                if fallback and fsops.nlink(os.fspath(dst)) < 2:
                    later.setdefault(src, []).append(dst)
                else:
                    raise
            if progress:
                progress()
    if later:
        fallback({s: (d[0] if len(d) == 1 else d) for s, d in later.items()})
    return res

@contextmanager
def open_for_write(dst, mode='w', **kwargs):
    """Like open(dst, mode) for writing a whole file, but the text goes into
    a temp file beside dst that is swapped in at the end (dst, which may be
    hard-linked, is never written into)."""
    dst = os.fspath(dst)
    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
    tmp = dst + TMP
    _clear_tmp(tmp)
    f = open(tmp, mode, **kwargs)
    try:
        yield f
        f.close()
        _swap_in(tmp, dst)
    except BaseException:
        f.close()
        if os.path.lexists(tmp):
            try: fsops.remove_entry(tmp)
            except OSError: pass
        raise

def write_bytes_safely(dst, data: bytes):
    dst = os.fspath(dst)
    tmp = dst + TMP
    _clear_tmp(tmp)
    with open(tmp, 'wb') as f:
        f.write(data)
    _swap_in(tmp, dst)

def copy_file(src, dst, set_time=None):
    """copy2 src -> dst through a temp name; dst is never written into."""
    src, dst = os.fspath(src), os.fspath(dst)
    tmp = dst + TMP
    _clear_tmp(tmp)
    shutil.copy2(src, tmp)
    if set_time is not None:
        os.utime(tmp, (os.path.getatime(tmp), set_time))
    if os.path.getsize(tmp) != os.path.getsize(src):
        fsops.remove_entry(tmp)
        raise OSError(f'copy of {src} has the wrong size')
    _swap_in(tmp, dst)

def move_file(src, dst):
    """Move a file over dst without writing into dst's bytes."""
    src, dst = os.fspath(src), os.fspath(dst)
    if _same_drive(src, dst):
        fsops.replace_entry(src, dst)
    else:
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
            if os.path.exists(temp_path) is False:
                raise
    copy_file(temp_path, dst)
    try:
        os.remove(temp_path)
    except OSError:
        pass

# ---------------------------------------------------------------- unshare ---
def unshare(path):
    """Give this name its own copy (checked, swapped in in one step).
    Returns True if it was shared and now is not."""
    path = os.fspath(path)
    if fsops.nlink(path) < 2:
        return False
    tmp = path + TMP
    _clear_tmp(tmp)
    shutil.copy2(path, tmp)
    if fsops.same_file(path, tmp) or not files_equal(path, tmp):
        fsops.remove_entry(tmp)
        raise OSError(f'own copy of {path} did not match')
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

# ---------------------------------------------------------------- library ---
def move_to_library(archive_path):
    """Put this archive into the Core library and leave a hard link to it in
    its place (the image keeps it exactly as it was).  Returns the library
    path.  Refuses if the library already has a different file of that
    name."""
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
            tmp = archive_path + TMP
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

def make_independent(paths):
    """Real copies replace the Core links for these Data files.  Returns
    (copied, [(path, why)])."""
    done, skipped = 0, []
    for p in paths:
        try:
            if is_core_file(p) and unshare(p):
                done += 1
        except OSError as e:
            skipped.append((os.fspath(p), str(e)))
    return done, skipped

def convert_to_links(pairs, shareable_check=True):
    """After Move to Core: turn these installed Data files into links to the
    store.  pairs = [(data_path, size, crc)] - only files this package is the
    current winner for, with the size and CRC from its archive.  Each file is
    checked (size + CRC of the Data file itself) before it is swapped.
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
                linked += 1
                continue
            tmp = path + TMP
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
                 f'({size / 1048576:.1f} MB)')
    for p in shared[:40]:
        lines.append(f'  {p}  (used {fsops.nlink(p) - 1} time(s) besides '
                     f'the store)')
    if len(shared) > 40:
        lines.append(f'  ... and {len(shared) - 40} more')
    return '\n'.join(lines)
