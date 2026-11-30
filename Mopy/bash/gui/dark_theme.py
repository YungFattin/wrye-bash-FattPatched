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
"""BBC Edition: colour themes for wx's own Windows dark mode (wx 3.3).

wx draws everything dark by itself - we only answer the colours it asks for
through wx.DarkModeSettings, so native controls and menus follow the chosen
theme without any per-widget painting. The theme is a boot setting
(Boot.dark_theme) because dark mode is switched on before any window - and
before the game's settings - exist."""
from __future__ import annotations

import weakref

# Each theme gives four base colours, the rest is derived from them.
#  bg: panels, dialogs, buttons, menus - input: lists, text boxes
#  fg: text - header: list headers, hot menu items, selected rows
PALETTES = {
    'Charcoal': dict(bg=(38, 38, 38), input=(28, 28, 28),
                     fg=(232, 232, 232), header=(48, 48, 48)),
    'Solarized Dark': dict(bg=(0, 43, 54), input=(0, 35, 45),
                           fg=(147, 161, 161), header=(7, 54, 66)),
    'Blue Grey': dict(bg=(38, 50, 56), input=(28, 38, 43),
                      fg=(225, 232, 236), header=(55, 71, 79)),
    'Purple': dict(bg=(40, 32, 56), input=(30, 24, 44),
                   fg=(236, 230, 246), header=(58, 47, 80)),
    'Dark Green': dict(bg=(28, 44, 36), input=(20, 33, 27),
                       fg=(228, 240, 232), header=(40, 62, 50)),
}
# wx's own dark grey colours - the upstream look
DEFAULT_THEME = 'default'
THEME_CHOICES = [DEFAULT_THEME, *PALETTES]

_active = None # the palette in use, set by make_dark_settings
_is_dark = None # cached: is dark mode really on (Follow Windows may be light)

# native list control -> the colors its rows use, see theme_list
_lists = weakref.WeakKeyDictionary()

def _themed():
    """Whether a theme other than the default one is in use right now."""
    global _is_dark
    if _active is None: return False
    if _is_dark is None:
        import wx
        _is_dark = wx.SystemSettings.GetAppearance().IsDark()
    return _is_dark

def theme_list(native_list, colors_dict):
    """Give the empty part of a UIList's list control the background of its
    rows, which the user may have changed in the Colors settings."""
    if not _themed(): return
    _lists[native_list] = colors_dict
    _paint_list(native_list, colors_dict)

def repaint_lists():
    """Call after the Colors settings changed."""
    for native_list, colors_dict in list(_lists.items()):
        if native_list: # wx makes the destroyed ones False
            _paint_list(native_list, colors_dict)
            native_list.Refresh()

def _paint_list(native_list, colors_dict):
    native_list.SetBackgroundColour(
        colors_dict['default.bkgd'].to_rgba_tuple())

def style_widget(widget):
    """The things that ignore wx's dark mode colours but can be set: the
    empty part of list controls and the title bar (Windows 11). Column
    headers and the status bar are drawn by Windows' own dark theme and
    ignore any colour (checked on wx 4.3.2), so they stay wx's grey. Only
    with a theme - the default one keeps upstream's look."""
    if not _themed(): return
    import wx
    pal = _active
    if isinstance(widget, wx.ListCtrl):
        widget.SetBackgroundColour(wx.Colour(*pal['input']))
    elif isinstance(widget, wx.TopLevelWindow):
        _caption_colors(widget.GetHandle(), pal['header'], pal['fg'])

def _caption_colors(hwnd, bg, fg):
    """Title bar colours - Windows 11 only, ignored elsewhere."""
    import ctypes
    for attr, (r, g, b) in ((35, bg), (36, fg)): # DWMWA_CAPTION/TEXT_COLOR
        val = ctypes.c_uint(r | g << 8 | b << 16)
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd),
                attr, ctypes.byref(val), ctypes.sizeof(val))
        except (AttributeError, OSError):
            return

def theme_label(theme):
    return theme if theme in PALETTES else _('Windows Default')

def _shade(rgb, delta):
    return tuple(max(0, min(255, v + delta)) for v in rgb)

def _mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))

def make_dark_settings(wx, theme):
    """Return the wx.DarkModeSettings instance for theme."""
    pal = PALETTES.get(theme)
    if pal is None: # upstream: wx's colours, selected rows grey
        sys_cols = {wx.SYS_COLOUR_HIGHLIGHT: (51, 51, 51)}
        menu_cols = {}
    else:
        bg, inp, fg, head = (pal['bg'], pal['input'], pal['fg'],
                             pal['header'])
        # selected rows stay grey-ish (as upstream), so the coloured text of
        # mods and installers stays readable
        sel = _shade(head, 28)
        sys_cols = {}
        for names, rgb in (
                (('WINDOW', 'LISTBOX', 'APPWORKSPACE'), inp),
                (('BTNFACE', '3DFACE', 'MENU', 'INFOBK', 'ACTIVECAPTION',
                  'INACTIVECAPTION'), bg),
                (('WINDOWTEXT', 'BTNTEXT', 'LISTBOXTEXT', 'MENUTEXT',
                  'CAPTIONTEXT', 'INFOTEXT', 'HIGHLIGHTTEXT',
                  'LISTBOXHIGHLIGHTTEXT'), fg),
                (('BTNHIGHLIGHT', '3DLIGHT'), head),
                (('SCROLLBAR',), _shade(bg, 30)),
                (('MENUBAR',), _shade(head, 40)),
                (('HIGHLIGHT',), sel),
                (('HOTLIGHT',), _mix(fg, (90, 160, 255), 0.6)),
                (('GRAYTEXT',), _mix(fg, bg, 0.5)),
                (('BTNSHADOW',), _shade(bg, -20))):
            for n in names:
                sys_cols[getattr(wx, f'SYS_COLOUR_{n}')] = rgb
        menu_cols = {wx.MenuColour.StandardBg: bg,
                     wx.MenuColour.StandardFg: fg,
                     wx.MenuColour.HotBg: _shade(head, 12),
                     wx.MenuColour.DisabledFg: _mix(fg, bg, 0.55)}

    global _active
    _active = pal

    class _DarkSettings(wx.DarkModeSettings):
        def GetColour(self, index):
            if (rgb := sys_cols.get(index)) is not None:
                return wx.Colour(*rgb)
            return super().GetColour(index)

        def GetMenuColour(self, which):
            if (rgb := menu_cols.get(which)) is not None:
                return wx.Colour(*rgb)
            return super().GetMenuColour(which)
    return _DarkSettings()
