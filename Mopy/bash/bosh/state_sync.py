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
  Which half runs where: bain._bain_op takes the lock around every BAIN
  operation in every program running this code (Wrye Bash, OMM's headless
  engine); the once-a-second tick that adopts other programs' changes and
  writes the heartbeat is Wrye Bash's GUI only (basher BashFrame.
  start_state_sync) - OMM polls lock_holder / read_heartbeat instead.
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
    # build 06: a live holder is never 'stale', however long its operation
    # takes (a holder keeps the file open, see ActionLock)
    if not _pid_alive(info.get('pid')):
        return None
    return info

# Who this program is, written into the lock and the heartbeat - a program
# that runs this code headless (OMM's engine) sets its own name here
who = 'Wrye Bash'
_held_fds: dict[str, int] = {} # lock path -> the open handle we hold

class ActionLock:
    """Context manager: hold the action lock for folder while changing the
    Data folder. Waits (up to timeout seconds) if another program holds it.

    FattPatched build 06: the holder keeps the lock file OPEN until it is
    done. Windows does not let anybody delete a file that is open without
    delete sharing, so a live holder's lock can never be taken away - not
    after 20 minutes of a long Anneal, and not by two waiters that both
    thought it stale. A crashed holder's handle is closed by Windows, so its
    lock can be cleared at once. default_timeout: the GUI sets it short
    (start_state_sync), so the window never hangs on a sleep loop - the
    user is told to try again instead."""
    default_timeout = 90.0

    def __init__(self, folder, who=None, timeout=None):
        self._path = os.path.join(folder, LOCK_NAME)
        self._who = who or globals()['who']
        try: # tests shorten the wait
            self._timeout = float(os.environ['WB_ACTION_LOCK_TIMEOUT'])
        except (KeyError, ValueError):
            self._timeout = (ActionLock.default_timeout if timeout is None
                             else timeout)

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
                    try: # fails while a live holder has it open
                        os.remove(self._path) # stale - owner is gone
                        continue
                    except OSError:
                        pass
                if time.time() > deadline:
                    holder = (info or {}).get('who') or 'Another program'
                    raise StateError(f'{holder} is installing or removing '
                                     f'files right now. Try again in a '
                                     f'moment.')
                time.sleep(0.2)
                continue
            try:
                os.write(fd, json.dumps({'pid': os.getpid(), 'who': self._who,
                    'time': time.time()}).encode('utf-8'))
            except OSError:
                pass # the open handle is the lock, the text is a courtesy
            _held_fds[self._path] = fd # kept open until __exit__
            _held[self._path] = 1
            return self

    def __exit__(self, *exc):
        depth = _held.get(self._path, 0) - 1
        if depth > 0:
            _held[self._path] = depth
            return False
        _held.pop(self._path, None)
        fd = _held_fds.pop(self._path, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try: # ours: nobody could delete or replace it while we held it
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

_merged: dict[int, tuple] = {} # id(store) -> (column, file token) last saved

def merge_installer_props_to_disk(stores):
    """Write only the 'installer' column of each store's Table.dat, leaving
    every other column exactly as the file has it (another program may have
    saved those since we loaded). build 06: a store whose column and file
    are both unchanged since our last save is skipped (no read, no write)."""
    for store in stores:
        path = _table_path(store)
        column = {fn: val for fn, info in store.items() if (
            val := info.get_table_prop(_PROP)) is not None}
        if _merged.get(id(store)) == (column, token(path.s)):
            continue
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
        _merged[id(store)] = (column, token(path.s))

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
