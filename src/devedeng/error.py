# Copyright 2014 (C) Raster Software Vigo (Sergio Costas)
#
# This file is part of DeVeDe-NG
#
# DeVeDe-NG is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 3
# as published by the Free Software Foundation.
#
# DeVeDe-NG is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>

from gi.repository import Gtk, Gdk, GLib
import os
import devedeng.configuration_data


class error_window:

    def __init__(self, process=None):

        self.config = devedeng.configuration_data.configuration.get_config()

        builder = Gtk.Builder()
        builder.set_translation_domain(self.config.gettext_domain)

        builder.add_from_file(os.path.join(self.config.glade, "werror.ui"))
        builder.connect_signals(self)
        werror_window = builder.get_object("dialog_error")
        wdebug_buffer = builder.get_object("debug_buffer")
        wdebug_buffer.set_text(self.config.get_log())

        # lead with a focused summary of what actually failed, so the cause is
        # visible without digging through the full log in the expander
        wlabel = builder.get_object("label1")
        if (wlabel is not None) and (process is not None):
            wlabel.set_line_wrap(True)
            wlabel.set_max_width_chars(80)
            wlabel.set_selectable(True)
            wlabel.set_markup(error_window.build_summary(process))

        werror_window.show_all()
        werror_window.run()
        werror_window.destroy()

    @staticmethod
    def build_summary(process):
        esc = GLib.markup_escape_text
        parts = ["<b>" + esc(_("The disc could not be created.")) + "</b>"]

        step = getattr(process, "text", "") or ""
        if step:
            parts.append("")
            parts.append(esc(_("Failed step: %s") % step))

        command = getattr(process, "command_var", None)
        if command:
            cmd_str = " ".join(str(c) for c in command)
            if len(cmd_str) > 400:
                cmd_str = cmd_str[:400] + " ..."
            parts.append(esc(_("Command: %s") % cmd_str))

        tail = error_window._stderr_tail(process)
        if tail:
            parts.append("")
            parts.append(esc(_("Last messages:")))
            parts.append("<tt>" + esc(tail) + "</tt>")

        parts.append("")
        parts.append(esc(_("See the full log below for details.")))
        return "\n".join(parts)

    @staticmethod
    def _stderr_tail(process, max_lines=12, max_line_len=200):
        raw = getattr(process, "stderr_data", "") or ""
        if not raw:
            raw = getattr(process, "stdout_data", "") or ""
        if not raw:
            return ""
        lines = [l.strip() for l in raw.replace("\r", "\n").split("\n")]
        lines = [l for l in lines if l]
        tail = lines[-max_lines:]
        tail = [(l[:max_line_len] + " ...") if len(l) > max_line_len else l
                for l in tail]
        return "\n".join(tail)

    def on_copy_clicked(self, b):

        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        data = self.config.get_log()
        clipboard.set_text(data, len(data))
        return
