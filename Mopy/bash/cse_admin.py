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
"""FattPatched: which Construction Set Extender needs administrator rights.

The official CSE (up to 11.0.5) refuses to start without them, and says so
only after it has loaded - too late for Windows to ask. So the CS button looks
at the installed one first and, if it needs them, starts the OBSE loader as
administrator: Windows asks, the CS opens. CSE FattPatched does not need them
(its ini has RequireElevatedPrivileges=0) and starts normally. Same rules as
OMM's omm_admin.py."""
import ctypes
import os
import re

from .bolt import deprint

CSE = os.path.join('Data', 'OBSE', 'Plugins', 'Construction Set Extender')
# a file the user can put in the game folder: the CSE then skips its check
OVERRIDE = 'BGSEE_ElevatedPrivilegesCheckOverride'
# what ShellExecute fails with when the user answers No
ERROR_CANCELLED = 1223

def cse_needs_admin(game_dir):
    """True when the CSE of this game folder refuses to run without
    administrator rights and we do not have them."""
    if os.name != 'nt' or ctypes.windll.shell32.IsUserAnAdmin():
        return False
    if os.path.exists(os.path.join(game_dir, OVERRIDE)):
        return False
    cse = os.path.join(game_dir, CSE)
    try:
        with open(f'{cse}.dll', 'rb') as f:
            dll = f.read()
    except FileNotFoundError:
        return False # no CSE: the plain CS
    except OSError:
        deprint(f'CSE: could not read {cse}.dll', traceback=True)
        return False
    if b'running with elevated privileges' not in dll:
        return False # no such check in this one
    if b'RequireElevatedPrivileges' not in dll:
        return True # the official one: always checks
    try:
        with open(f'{cse}.ini', encoding='utf-8', errors='replace') as f:
            found = re.search(r'^\s*RequireElevatedPrivileges\s*=\s*(\d+)',
                              f.read(), re.I | re.M)
    except OSError:
        return False # no ini yet: the default is 0
    return bool(found and int(found.group(1)))
