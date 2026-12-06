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
  * the game button -> renamed back first if it is still off and no CS runs.
Only a d3d9.dll that IS DXVK is ever renamed - an ENB / Oblivion Reloaded proxy
d3d9.dll is never touched. The name and the rules are the same as OMM's
(OMM\\omm_dxvk.py), so either program puts back what the other switched off."""
import os
import subprocess
import threading
import time

from .bolt import deprint, os_name

DLL = 'd3d9.dll'
OFF = DLL + '.OMM-off-for-CS'
CS_EXES = ('tesconstructionset.exe',)
_lock = threading.Lock()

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
    """Rename DXVK's d3d9.dll out of the way. True if renamed now."""
    if os_name != 'nt':
        return False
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

def cs_running():
    """True when a Construction Set process runs (any folder)."""
    if os_name != 'nt':
        return False
    try:
        out = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    out = out.lower()
    return any(f'"{e}"' in out for e in CS_EXES)

def watch(game_dir, popen):
    """Once the started CS (or its OBSE loader) and every CS have closed, put
    DXVK back. Runs in a daemon thread - never blocks the GUI."""
    def _wait():
        try:
            popen.wait()
        except Exception: # noqa - the process may be gone already
            pass
        time.sleep(3) # the OBSE loader hands over to the CS
        while cs_running():
            time.sleep(3)
        turn_on(game_dir)
    threading.Thread(target=_wait, daemon=True, name='dxvk-cs-watch').start()

def before_game(game_dir):
    """The game is about to start: DXVK back on, unless a CS still runs."""
    if is_off(game_dir) and not cs_running():
        turn_on(game_dir)
