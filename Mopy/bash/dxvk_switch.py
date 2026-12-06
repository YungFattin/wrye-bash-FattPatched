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
#  Wrye Bash copyright (C) 2005-2009 Wrye, 2010-2026 Wrye Bash Team
#  https://github.com/wrye-bash
#
# =============================================================================
"""FattPatched: DXVK off while the Construction Set runs.

DXVK (a d3d9.dll next to the game's exe that runs Direct3D 9 on Vulkan) stops
the Construction Set from starting, so modders rename the file before using the
CS and forget to rename it back before playing. The CS buttons do it for them:
  * CS / CS + OBSE -> d3d9.dll is renamed to d3d9.dll.OMM-off-for-CS before the
    program starts and renamed back once the CS has closed (a watcher thread;
    for CS + OBSE the loader exits early, so it waits for the CS itself);
  * the game button -> renamed back first if it is still off and no CS runs;
  * Wrye Bash starting -> renamed back as soon as no CS is open.
A CS process that stayed behind without a window counts as closed.
Only a d3d9.dll that IS DXVK is ever renamed - an ENB / Oblivion Reloaded proxy
d3d9.dll is never touched. The name and the rules are the same as OMM's
(OMM\\omm_dxvk.py), so either program puts back what the other switched off."""
import csv
import ctypes
import os
import subprocess
import threading
import time
from ctypes import wintypes

from .bolt import deprint

DLL = 'd3d9.dll'
OFF = DLL + '.OMM-off-for-CS'
CS_EXES = ('tesconstructionset.exe',)
_lock = threading.Lock()
_launches = {} # game folder (normcase) -> how often a CS was started there

def is_dxvk(path):
    """True when path is a DXVK d3d9.dll (the name 'dxvk' is in its bytes)."""
    try:
        if os.path.getsize(path) > 64 * 1048576:
            return False
        with open(path, 'rb') as f:
            return b'dxvk' in f.read().lower()
    except OSError:
        return False

def turn_off(game_dir):
    """A CS is about to start: rename DXVK's d3d9.dll out of the way. True if
    renamed now."""
    if os.name != 'nt':
        return False
    key = os.path.normcase(game_dir)
    _launches[key] = _launches.get(key, 0) + 1
    p, q = os.path.join(game_dir, DLL), os.path.join(game_dir, OFF)
    with _lock:
        if not os.path.isfile(p) or os.path.exists(q) or not is_dxvk(p):
            return False
        try:
            os.replace(p, q)
        except OSError:
            deprint(f'DXVK: could not rename {p}', traceback=True)
            return False
    deprint(f'DXVK switched off for the Construction Set ({OFF})')
    return True

def turn_on(game_dir):
    """Put DXVK's d3d9.dll back. True if renamed back now."""
    p, q = os.path.join(game_dir, DLL), os.path.join(game_dir, OFF)
    with _lock:
        if not os.path.isfile(q) or os.path.exists(p):
            return False
        try:
            os.replace(q, p)
        except OSError:
            deprint(f'DXVK: could not rename {q} back', traceback=True)
            return False
    deprint('DXVK switched back on (d3d9.dll)')
    return True

def is_off(game_dir):
    return os.path.isfile(os.path.join(game_dir, OFF))

def _left_behind(pid):
    """True for a Construction Set that was closed (or failed to start) but
    whose process never ended: no visible window, started over 30 s ago. It
    has long loaded its own Direct3D, so DXVK can be put back."""
    k32 = ctypes.WinDLL('kernel32')
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + 4 * [
        ctypes.POINTER(wintypes.FILETIME)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    # PROCESS_QUERY_LIMITED_INFORMATION: also given for an elevated process
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    times = [wintypes.FILETIME() for _x in range(4)]
    try:
        if not k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return False
    finally:
        k32.CloseHandle(handle)
    made = (times[0].dwHighDateTime << 32) + times[0].dwLowDateTime
    if time.time() - (made / 1e7 - 11644473600) < 30: # still starting
        return False
    u32 = ctypes.WinDLL('user32')
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                   wintypes.LPARAM)
    u32.EnumWindows.argtypes = [proc_type, wintypes.LPARAM]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD)]
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    visible = []
    def _look(hwnd, _lparam):
        owner = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and u32.IsWindowVisible(hwnd):
            visible.append(hwnd)
        return True
    u32.EnumWindows(proc_type(_look), 0)
    return not visible

def cs_running():
    """True when a Construction Set is open (any folder). A process left
    behind by a closed CS does not count."""
    if os.name != 'nt':
        return False
    try:
        out = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    pids = [int(row[1]) for row in csv.reader(out.splitlines())
            if len(row) > 1 and row[0].lower() in CS_EXES and row[1].isdigit()]
    return any(not _left_behind(pid) for pid in pids)

def watch(game_dir, popen=None, *, started=True):
    """Once the started CS (or its OBSE loader) and every CS have closed, put
    DXVK back. Runs in a daemon thread - never blocks the GUI. popen is None
    when there is no process to look at (started as administrator); started is
    False when no CS was started now."""
    launch = _launches.get(os.path.normcase(game_dir), 0)
    def _wait():
        if started: # give it time to appear; the OBSE loader ends before that
            for sec in range(30):
                if cs_running() or (sec > 3 and popen is not None
                                    and popen.poll() is not None):
                    break
                time.sleep(1)
        while cs_running():
            time.sleep(3)
        # the CS was started again meanwhile: that start has its own watcher
        if launch == _launches.get(os.path.normcase(game_dir), 0):
            turn_on(game_dir)
    threading.Thread(target=_wait, daemon=True, name='dxvk-cs-watch').start()

def at_startup(game_dir):
    """Wrye Bash starts and DXVK is still off (it was closed before the CS
    was): back on as soon as no CS is open."""
    if os.name == 'nt' and is_off(game_dir):
        watch(game_dir, started=False)

def before_game(game_dir):
    """The game is about to start: DXVK back on, unless a CS still runs."""
    if is_off(game_dir) and not cs_running():
        turn_on(game_dir)
