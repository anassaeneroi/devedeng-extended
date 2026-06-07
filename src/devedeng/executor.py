#!/usr/bin/env python3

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

from gi.repository import GLib, GObject
import subprocess
import os
import signal
import threading
import devedeng.configuration_data

# how often (ms) the main loop drains the reader threads' buffers
_IO_POLL_MS = 150
# cap on retained stdout/stderr text kept for the final log dump (bytes of
# text); the child's output is still streamed to process_*/the UI in full, this
# only bounds memory for the end-of-job log of very chatty processes
_LOG_RETAIN_CHARS = 200000


class executor(GObject.GObject):
    """ This class encapsulates everything needed for launching processes """

    __gsignals__ = {'ended': (GObject.SIGNAL_RUN_FIRST, None, (int,))}

    def __init__(self):

        GObject.GObject.__init__(self)

        self.config = devedeng.configuration_data.configuration.get_config()
        self.text = ""
        self.stdout_data = ""
        self.stderr_data = ""
        self.stdin_file = None
        self.stdout_file = None

        self.dependencies = None
        self.childs = []
        self.progress_bar = None
        self.killed = False
        self.pulse_mode = False
        self.use_pulse_mode = False
        self.pulse_text = None
        self.handle = None

        # --- background pipe draining state (see launch_process) -------------
        # Reader threads drain the child's stdout/stderr into these buffers so
        # the child can NEVER block on a full pipe, even if the GTK main loop
        # stalls. A GLib timer on the main thread consumes the buffers and does
        # all parsing/UI work (threads never touch GObject/GTK).
        self._io_lock = threading.Lock()
        self._io_buffers = {}     # key -> bytearray of undrained bytes
        self._io_eof = {}         # key -> True once that stream hits EOF
        self._io_line_buf = {}    # key -> str carry of a partial last line
        self._io_threads = []
        self._io_keys = []        # which streams are being drained
        self._io_poll_id = None
        self._io_finished = False

    def add_dependency(self, dep):

        self.add_dependency2(dep)

        for child in dep.childs:
            self.add_dependency2(child)

    def add_dependency2(self, dep):

        if (self.dependencies is None):
            self.dependencies = []

        if (self.dependencies.count(dep) == 0):
            self.dependencies.append(dep)

        # the childs have the same dependencies than the parent process
        # because, from outside, it is viewed as a single process
        for child in self.childs:
            child.add_dependency(dep)

    def remove_dependency(self, process):
        # dependencies are removed only in the parent because the running class have all the processes, parents and childs, and calls
        # this method on all of them
        if (self.dependencies is not None):
            tmp2 = []
            for dep in self.dependencies:
                if dep != process:
                    tmp2.append(dep)
            if (len(tmp2) != 0):
                self.dependencies = tmp2
            else:
                self.dependencies = None

    def add_child_process(self, child):

        # the childs have the same dependencies than the parent process
        # because, from outside, it is viewed as a single process
        if self.dependencies is not None:
            for dep in self.dependencies:
                child.add_dependency(dep)

        if (self.childs.count(child) == 0):
            self.childs.append(child)

    def run(self, progress_bar):

        self.progress_bar = progress_bar
        self.progress_bar[0].set_label(self.text)
        self.progress_bar[1].set_fraction(0.0)
        self.progress_bar[0].show_all()
        # call the pre-function if this process defines one
        if hasattr(self, "pre_function"):
            try:
                self.pre_function()
            except Exception as e:
                self.config.append_static_log(
                    "pre_function failed for %s: %s" % (self.text, e))
        self.launch_process(self.command_var)
        if self.use_pulse_mode != self.pulse_mode:
            self.set_pulse_mode(self.use_pulse_mode)
        # let subclasses start any timer-based progress polling (e.g. ffmpeg
        # reads its -progress file on a GLib timer). No-op by default.
        if hasattr(self, "start_progress_polling"):
            self.start_progress_polling()

    def remove_ansi(self, line):

        output = ""
        while True:
            pos = line.find("\033[")  # try with double-byte ESC
            jump = 2
            if pos == -1:
                pos = line.find("\233")  # if not, try with single-byte ESC
                jump = 1
            if pos == -1:  # no ANSI characters; we ended
                output += line
                break

            output += line[:pos]
            line = line[pos + jump:]

            while True:
                if len(line) == 0:
                    break
                if (ord(line[0]) < 64) or (ord(line[0]) > 126):
                    line = line[1:]
                else:
                    line = line[1:]
                    break
        return output

    def launch_process(self, command, redirect_output=True):

        if command is not None:
            self.launch_command = "\n\nLaunching:"
            for e in command:
                self.launch_command += (" " + e)
            self.launch_command += "\n"

        self.config.append_log(self.text)
        if command is not None:
            self.config.append_log(self.launch_command)

        if not redirect_output:
            # synchronous path (used by the analyzers): communicate() drains
            # both pipes itself, so there is no deadlock risk here
            try:
                self.handle = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception as error_launch:
                self.handle = None
                self.stderr_data += str(error_launch)
                self.wait_end()
                return
            (stdout_r, stderr_r) = self.handle.communicate()
            self.handle = None
            self.config.append_log(self.launch_command)
            try:
                self.config.append_log(stdout_r.decode("utf-8"))
            except UnicodeDecodeError:
                self.config.append_log(stdout_r.decode("latin-1"))
            try:
                self.config.append_log(stderr_r.decode("utf-8"))
            except UnicodeDecodeError:
                self.config.append_log(stderr_r.decode("latin-1"))
            return (stdout_r, stderr_r)

        # asynchronous path: a process whose output we stream to the UI.
        # stdout may be redirected straight to a file (the child writes it, so
        # it never blocks); stderr (and stdout when parsed) are drained by
        # background threads so a stalled main loop can't deadlock the child.
        stdout_target = subprocess.PIPE
        self._out_file = None
        if self.stdout_file is not None:
            self._out_file = open(self.stdout_file, "wb")
            stdout_target = self._out_file
        try:
            if self.stdin_file is not None:
                self.handle = subprocess.Popen(
                    command, stdin=subprocess.PIPE,
                    stdout=stdout_target, stderr=subprocess.PIPE)
            else:
                self.handle = subprocess.Popen(
                    command, stdout=stdout_target, stderr=subprocess.PIPE)
        except Exception as error_launch:
            self.handle = None
            if self._out_file is not None:
                try:
                    self._out_file.close()
                except OSError:
                    pass
            self.stderr_data += str(error_launch)
            self.wait_end()
            return

        # feed stdin from a file in a thread (writing can block if the child
        # stops reading; blocking a worker thread is harmless)
        if self.stdin_file is not None:
            t = threading.Thread(target=self._stdin_writer, daemon=True)
            self._io_threads.append(t)
            t.start()

        # start a draining thread for each pipe we own
        if self.stdout_file is None:
            self._start_reader("stdout", self.handle.stdout)
        self._start_reader("stderr", self.handle.stderr)

        # consume the drained buffers on the main loop
        self._io_poll_id = GLib.timeout_add(_IO_POLL_MS, self._io_poll)

    def _start_reader(self, key, fileobj):
        self._io_keys.append(key)
        self._io_buffers[key] = bytearray()
        self._io_eof[key] = False
        self._io_line_buf[key] = ""
        t = threading.Thread(target=self._reader, args=(key, fileobj),
                             daemon=True)
        self._io_threads.append(t)
        t.start()

    def _reader(self, key, fileobj):
        """ Runs in a background thread: drains a pipe with blocking reads into
            a buffer until EOF. Never touches GObject/GTK. """
        fd = fileobj.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)  # returns b"" at EOF
                if not chunk:
                    break
                with self._io_lock:
                    self._io_buffers[key].extend(chunk)
        except OSError:
            pass
        finally:
            with self._io_lock:
                self._io_eof[key] = True

    def _stdin_writer(self):
        try:
            with open(self.stdin_file, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.handle.stdin.write(chunk)
                    self.handle.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.handle.stdin.close()
            except (OSError, ValueError):
                pass

    def _io_poll(self):
        """ Main-thread timer: pull whatever the reader threads have buffered,
            split into lines, and dispatch to process_stdout/process_stderr.
            Finishes the job once every stream has hit EOF. """
        self._io_drain()
        with self._io_lock:
            all_eof = all(self._io_eof.get(k, True) for k in self._io_keys)
        if all_eof:
            self._io_drain(final=True)
            self._io_poll_id = None
            self._finish_io()
            return False  # remove the timer
        return True

    def _io_drain(self, final=False):
        for key in self._io_keys:
            with self._io_lock:
                if not self._io_buffers[key]:
                    data_bytes = b""
                else:
                    data_bytes = bytes(self._io_buffers[key])
                    self._io_buffers[key] = bytearray()
            if not data_bytes and not final:
                continue
            try:
                text = data_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text = data_bytes.decode("latin-1")
            self._dispatch_lines(key, text, final)

    def _dispatch_lines(self, key, text, final):
        line_data = self._io_line_buf[key] + text
        # accumulate a bounded copy for the end-of-job log
        if key == "stdout":
            self.stdout_data = (self.stdout_data + line_data)[-_LOG_RETAIN_CHARS:]
        else:
            self.stderr_data = (self.stderr_data + line_data)[-_LOG_RETAIN_CHARS:]
        parts = line_data.replace("\r", "\n").split("\n")
        if final:
            complete = [p for p in parts if p != ""]
            self._io_line_buf[key] = ""
        elif len(parts) == 1:
            complete = []
            self._io_line_buf[key] = parts[0]
        else:
            complete = parts[:-1]
            self._io_line_buf[key] = parts[-1]
        if complete:
            if key == "stdout":
                self.process_stdout(complete)
            else:
                self.process_stderr(complete)

    def _finish_io(self):
        # reader threads have signalled EOF; join them briefly then finish once
        for t in self._io_threads:
            t.join(timeout=1.0)
        self._io_threads = []
        if self._out_file is not None:
            try:
                self._out_file.close()
            except OSError:
                pass
            self._out_file = None
        self.wait_end()

    def set_pulse_mode(self, pulse_mode):

        if pulse_mode == self.pulse_mode:
            return

        self.pulse_mode = pulse_mode

        if pulse_mode:
            self.timer_pulse = GLib.timeout_add(250, self.run_pulse)
        else:
            GLib.source_remove(self.timer_pulse)

    def run_pulse(self, v=None):

        if self.progress_bar is None:
            return

        if self.pulse_text is not None:
            self.progress_bar[1].set_text(self.pulse_text)
        self.progress_bar[1].pulse()
        return True

    def cancel(self):
        """ Called to kill this process. """

        if self.handle is None:
            return

        self.killed = True
        os.kill(self.handle.pid, signal.SIGKILL)

    def wait_end(self):

        # guard against being entered twice (e.g. launch error + io finish)
        if self._io_finished:
            return
        self._io_finished = True

        if self.handle is not None:
            retval = self.handle.wait()
            self.handle = None
        else:
            retval = -1

        self.set_pulse_mode(False)
        # stop any subclass progress polling timer
        if hasattr(self, "stop_progress_polling"):
            self.stop_progress_polling()

        # call the post-function if this process defines one
        if hasattr(self, "post_function"):
            try:
                self.post_function(retval, self.killed)
            except Exception as e:
                self.config.append_static_log(
                    "post_function failed for %s: %s" % (self.text, e))

        if self.killed:
            retval = 0
        else:
            self.config.append_log(self.stdout_data)
            self.config.append_log(self.stderr_data)

        self.emit("ended", retval)

    def expand_xml(self, text):

        text = text.replace('&', '&amp;')
        text = text.replace('<', '&lt;')
        text = text.replace('>', '&gt;')
        text = text.replace('"', '&quot;')
        text = text.replace("'", '&apos;')
        return text

    def get_division(self, data):

        pos = data.find("/")
        pos2 = data.find(":")

        if (pos == -1):
            pos = pos2

        if (pos == -1):
            try:
                return float(data)
            except (ValueError, TypeError):
                return 0
        else:
            try:
                data1 = float(data[:pos])
                data2 = float(data[pos + 1:])
            except (ValueError, TypeError):
                return 0
            if (data2 == 0):
                return 0
            else:
                return (float(int((data1 / data2) * 1000.0))) / 1000.0

    def get_time(self, line):

        time_string = ""

        for letter in line.strip():
            if (letter == ':') or (letter == '.') or (letter.isdigit()):
                time_string += letter
            else:
                break

        elements = time_string.split(":")

        if (len(elements) == 0):
            return -1

        value = 0
        for element in elements:
            if (element == ''):
                continue
            value *= 60
            value += int(0.5 + float(element))
        return value
