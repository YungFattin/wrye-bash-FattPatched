# -*- coding: utf-8 -*-
#
# GPL License and Copyright Notice ============================================
#  This file is part of Wrye Bash.
#
#  Wrye Bash is free software: you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation, either version 3
#  of the License, or (at your option) any later version.
#
#  Wrye Bash is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Wrye Bash.  If not, see <https://www.gnu.org/licenses/>.
#
# =============================================================================
"""Helpers that let Wrye Bash and other programs (OIM+) work on the same BAIN
state at the same time:

- ActionLock: a lock file held only while files are being installed or
  removed, so two programs never change the Data folder at once. It is not a
  'close the other program' lock - it is held for seconds.
- heartbeat: a small file a running Wrye Bash refreshes every couple of
  seconds so other programs know a *synced* Wrye Bash is open.
- token(): (mtime_ns, size) of a file, used to notice that someone else
  saved it.
- merge_installer_props_to_disk / sync_installer_props_from_disk: share the
  'installer' column of the Mods/INIs/BSAs tables (the 'Installer' column of
  the Mods tab) without touching any other column."""
import json
import os
import time

from .. import bolt
from ..exception import StateError

LOCK_NAME = 'wb-action.lock'
BEAT_NAME = 'wb-sync-heartbeat.json'
_STALE_LOCK_SECS = 20 * 60
_held: dict[str, int] = {} # lock path -> depth (re-entrant inside a process)

def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid) # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return code.value == 259 # STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True

def token(path):
    """(mtime_ns, size) of path or None if it does not exist."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size

def _read_json(path):
    try:
        with open(path, encoding='utf-8') as ins:
            return json.load(ins)
    except (OSError, ValueError):
        return None

def lock_holder(folder):
    """Return the info dict of whoever holds the action lock in folder, or
    None if it is free (stale locks are ignored)."""
    path = os.path.join(folder, LOCK_NAME)
    if path in _held:
        return None # it is us
    info = _read_json(path)
    if info is None:
        return None
    try:
        age = time.time() - os.stat(path).st_mtime
    except OSError:
        return None
    if age > _STALE_LOCK_SECS or not _pid_alive(info.get('pid')):
        return None
    return info

class ActionLock:
    """Context manager: hold the action lock for folder while changing the
    Data folder. Waits (up to timeout seconds) if another program holds it."""
    def __init__(self, folder, who='Wrye Bash', timeout=90.0):
        self._path = os.path.join(folder, LOCK_NAME)
        self._who = who
        try: # tests shorten the wait
            self._timeout = float(os.environ['WB_ACTION_LOCK_TIMEOUT'])
        except (KeyError, ValueError):
            self._timeout = timeout

    def __enter__(self):
        if self._path in _held:
            _held[self._path] += 1
            return self
        deadline = time.time() + self._timeout
        while True:
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = _read_json(self._path)
                try:
                    age = time.time() - os.stat(self._path).st_mtime
                except OSError:
                    continue # vanished meanwhile, retry
                if (info is None and age > 5) or age > _STALE_LOCK_SECS or (
                        info is not None and not _pid_alive(info.get('pid'))):
                    try:
                        os.remove(self._path) # stale - owner is gone
                    except OSError:
                        pass
                    continue
                if time.time() > deadline:
                    who = (info or {}).get('who', 'another program')
                    raise StateError(f'{who} is still installing or '
                                     f'removing files. Try again in a moment.')
                time.sleep(0.2)
                continue
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump({'pid': os.getpid(), 'who': self._who,
                           'time': time.time()}, out)
            _held[self._path] = 1
            return self

    def __exit__(self, *exc):
        depth = _held.get(self._path, 0) - 1
        if depth > 0:
            _held[self._path] = depth
            return False
        _held.pop(self._path, None)
        try:
            os.remove(self._path)
        except OSError:
            pass
        return False

# Heartbeat -------------------------------------------------------------------
def write_heartbeat(folder, who, version, installers_loaded=True):
    """installers_loaded tells other programs whether our package list
    (Installers.dat) is loaded yet - the file itself is written from startup,
    so a running synced Wrye Bash is seen at once."""
    path = os.path.join(folder, BEAT_NAME)
    tmp = f'{path}.{os.getpid()}.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as out:
            json.dump({'pid': os.getpid(), 'who': who, 'version': version,
                       'installers_loaded': bool(installers_loaded),
                       'time': time.time()}, out)
        os.replace(tmp, path)
    except OSError:
        pass # never let a heartbeat problem disturb the program

def read_heartbeat(folder):
    """Return the heartbeat dict plus 'age' (seconds), or None if there is no
    heartbeat from a live process."""
    path = os.path.join(folder, BEAT_NAME)
    info = _read_json(path)
    if not info:
        return None
    try:
        age = time.time() - os.stat(path).st_mtime
    except OSError:
        return None
    if not _pid_alive(info.get('pid')):
        return None
    info['age'] = age
    return info

# 'installer' column of the Table.dat files -------------------------------------
_PROP = 'installer'

def _table_path(store):
    return store.bash_dir.join('Table.dat')

def tables_token(stores):
    return tuple(token(_table_path(s).s) for s in stores)

def merge_installer_props_to_disk(stores):
    """Write only the 'installer' column of each store's Table.dat, leaving
    every other column exactly as the file has it (another program may have
    saved those since we loaded)."""
    for store in stores:
        path = _table_path(store)
        table = bolt.DataTable(path, load_pickle=True)
        rows, changed = table.pickled_data, False
        for fn, info in store.items():
            val = info.get_table_prop(_PROP)
            row = rows.get(fn)
            if val is not None:
                if row is None:
                    row = rows[fn] = {}
                if row.get(_PROP) != val:
                    row[_PROP] = val
                    changed = True
            elif row is not None and _PROP in row:
                del row[_PROP]
                changed = True
        if changed:
            table.save()

def sync_installer_props_from_disk(stores):
    """Adopt the 'installer' column other programs saved. Returns {store:
    set of changed file names}."""
    out = {}
    for store in stores:
        rows = bolt.DataTable(_table_path(store), load_pickle=True
                              ).pickled_data
        changed = set()
        for fn, info in store.items():
            disk = rows.get(fn, {}).get(_PROP)
            cur = info.get_table_prop(_PROP)
            if (None if disk is None else str(disk)) != (
                    None if cur is None else str(cur)):
                info.set_table_prop(_PROP, disk)
                changed.add(fn)
        if changed:
            out[store] = changed
    return out
