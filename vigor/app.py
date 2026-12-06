#!/usr/bin/env python3

import sys
import os
import signal
import shutil
import select
import time
import hashlib

from .commands import CommandMixin, OPTIONS
from .editing import EditingMixin
from .highlight import build_markdown_view, filetype_for_path
from .layout import RenderMixin
from .modes import ModeMixin
from .state import BufferState, Mode
from .terminal import Terminal

# ── Editor ─────────────────────────────────────────────────────────────────

def _state_property(name):
    """Delegate one Editor working attribute to the focused BufferState."""
    def get(editor):
        return getattr(editor.buffers[editor.buf_idx], name)
    def set_(editor, value):
        setattr(editor.buffers[editor.buf_idx], name, value)
    return property(get, set_)


class Editor(CommandMixin, ModeMixin, EditingMixin, RenderMixin):
    buf = _state_property("buf")
    cx = _state_property("cx")
    cy = _state_property("cy")
    scroll = _state_property("scroll")
    _wrap_skip = _state_property("wrap_skip")
    md_view = _state_property("md_view")
    md_lines = _state_property("md_lines")
    md_maps = _state_property("md_maps")
    md_languages = _state_property("md_languages")
    filetype_override = _state_property("filetype_override")
    buffer_autodetect = _state_property("autodetect")
    _undo_stack = _state_property("_undo_stack")
    _redo_stack = _state_property("_redo_stack")
    _undo_save_depth = _state_property("_undo_save_depth")
    _undo_branched = _state_property("_undo_branched")

    def __init__(self, paths=None):
        # Existing directories open one startup completion; other paths are buffers.
        file_paths, startup_dir = [], None
        for p in paths or ():
            resolved = self._resolve_startup_path(p)
            if os.path.isdir(resolved):
                if startup_dir is None:
                    startup_dir = resolved
            else:
                file_paths.append(resolved)
        self.buffers = [BufferState(p) for p in file_paths] if file_paths else [BufferState()]
        self.buf_idx = 0
        self.mode = Mode.NORMAL
        self.cmd = ""  # command-line input
        self.cmd_cx = 0  # command/search prompt cursor column
        self.cmd_history = []
        self.search_history = []
        self._hist_idx = None
        self._hist_draft = ""
        self._hist_matches = []
        self.comp_glob = None
        self.comp_active = False
        self.comp_filter = ""
        self.comp_hidden = False
        self.comp_matches = []
        self.comp_index = 0
        self.comp_head = ""
        self.comp_token = ""
        self.comp_base_dir = ""
        self.comp_shell = False
        self.msg = ""  # status message
        self.vx = 0  # visual anchor column
        self.vy = 0  # visual anchor row
        self.rows = 24
        self.cols = 80
        self.running = True
        self.count = 0  # pending count prefix (0 = no count)
        self.pending_op = ""  # operator-pending: 'd', 'y', 'c', or ""
        self.pending_count = 0  # count saving when entering operator-pending
        self.pending_extra_n = None  # raw count for G/gg motions
        self.register = ""  # unnamed register (last yank/delete text)
        self.reg_linewise = False  # was last register content linewise?
        self.reg_block_width = 0
        self._block_x = 0  # display-column endpoint, including positions inside tabs
        self.search_pattern = ""  # last / or ? search
        self.search_ignorecase = False  # smart-case flag for active search
        self.search_dir = 1  # 1=forward, -1=backward
        self._search_origin = None
        self._search_hscroll = None
        for _, attr, default, _, _ in OPTIONS.values():
            setattr(self, attr, default)
        self._insert_word_count = 0 # WORD boundaries since last snapshot
        self._insert_last_space = True  # for WORD boundary counting
        self._insert_snapshot_pending = False
        self.last_find = None       # (cmd, ch) for f/t/F/T repeat
        self._last_action = None    # (count, keys) for dot repeat
        self._recording_keys = []   # keys being recorded for dot
        self._recording = False     # currently recording for dot
        self._replaying_dot = False # currently replaying a dot action
        self._dot_count = 0         # count when recording started
        self._pending_g = False     # waiting for second key after 'g'
        self._sticky_cx = None      # desired column during vertical movement
        self._pending_space = False # space-leader: waiting for next key
        self._pending_space_count = 1
        self._pending_space_extra = None
        self._pending_space_e = False
        self._pending_g_op = False  # 'g' prefix inside operator-pending
        self._pending_find = None   # (cmd, count) for 'f'/'t'/'F'/'T' waiting for char
        self._pending_find_for_op = None  # (cmd, ch) find for operator
        self._pending_textobj = None  # 'i'/'a' waiting for object key
        self._pending_replace = 0    # count for normal-mode r{char}
        self._pending_ctrl_c = False # Ctrl-C prefix for quit-all shortcuts
        self._pending_flash = None   # flash context waiting for leader/target char
        self._flash_context = None   # active flash action context
        self._flash_targets = []     # transient visible jump targets: (label, y, x)
        self._flash_labels = {}      # rendered label cells keyed by (source_y, display_col)
        self._flash_pending_label = ""
        self._disk_dialog = None  # (path, close_after, observed signature)
        self._disk_reload_confirm = False
        self._pending_mkdir_write = None  # (path, close_after) waiting for y/n
        self._insert_literal = False       # Ctrl-V literal insertion prefix
        self._loaded_config_path = None
        self._mouse_anchor = None  # source position saved on a possible Visual drag
        self._mouse_dragged = False
        self._yank_flash = None     # (expires, sy, sx, ey, ex, linewise)
        self.mru_state = None
        self.quickfix_state = None  # BufferState holding last quickfix results
        self.quickfix_cwd = os.getcwd()
        self.last_key = ""  # last decoded key read from terminal
        self._protect_fallback_warned = False
        self._load_config()
        for state in self.buffers:
            self._initialize_buffer_detection(state)
            self._remember_file(state.buf.path)
        recovery = self._existing_recovery(self.buf.path) if self.buf.path else None
        if recovery:
            self.msg = self._recovery_message(self.buf.path, recovery)
        self.term = Terminal(self.opt_mouse)
        self._update_size()
        self._startup_completion = startup_dir is not None
        self._splash = not self._startup_completion
        self._splash_until = time.monotonic() + 2 if file_paths else None
        if startup_dir:
            self.mode = Mode.COMMAND
            self.cmd = "edit " + startup_dir.rstrip(os.sep) + os.sep
            self.cmd_cx = len(self.cmd)
            self._start_completion()

    def _format_exception_report(self, exc):
        """Build a plain-text crash report for unexpected exceptions."""
        lines = [
            "vig crash report",
            f"pid: {os.getpid()}",
            f"cwd: {os.getcwd()}",
            f"mode: {self.mode.value}",
            f"last_key: {self.last_key!r}",
            f"cursor: cy={self.cy} cx={self.cx}",
            f"exception: {exc.__class__.__name__}: {exc}",
            "traceback:",
        ]
        tb = exc.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            code = frame.f_code
            lines.append(
                f"  File \"{code.co_filename}\", line {tb.tb_lineno}, in {code.co_name}"
            )
            tb = tb.tb_next
        return "\n".join(lines) + "\n"

    def _write_crash_report(self, exc):
        """Persist crash report to disk. Returns report path or None."""
        report = self._format_exception_report(exc)
        candidates = [
            os.path.expanduser("~/.vig-crash.log"),
            os.path.abspath(".vig-crash.log"),
            "/tmp/vig-crash.log",
        ]
        for report_path in candidates:
            try:
                with open(report_path, "a") as f:
                    f.write(report)
                    f.write("\n")
                return report_path
            except Exception:
                continue
        return None

    @staticmethod
    def _resolve_startup_path(path):
        """Resolve command-line path with ~ and cwd semantics."""
        return os.path.abspath(os.path.expanduser(path))

    def _resolve_cmd_path(self, path):
        """Resolve a command path against the process working directory."""
        return os.path.abspath(os.path.expanduser(path.strip()))

    def _protection_dir(self, path, create=False):
        """Return artifact directory, central flag, and new-fallback notice."""
        if self.opt_protectdir == "file":
            return os.path.dirname(path) or ".", False, False
        auto = self.opt_protectdir == "auto"
        root = (os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                             "vigor", "files") if auto else self.opt_protectdir)
        digest = hashlib.sha256(os.fsencode(os.path.abspath(path))).hexdigest()[:20]
        directory = os.path.join(root, f"{os.path.basename(path)[:80]}.{digest}")
        if create:
            try:
                os.makedirs(root, mode=0o700, exist_ok=True)
                if auto:
                    os.chmod(root, 0o700)
                os.makedirs(directory, mode=0o700, exist_ok=True)
                os.chmod(directory, 0o700)
            except OSError:
                if not auto:
                    raise
                notice = not self._protect_fallback_warned
                self._protect_fallback_warned = True
                return os.path.dirname(path) or ".", False, notice
        return directory, True, False

    def _preserve_version(self, path):
        """Rotate prior-disk versions before an explicit overwrite."""
        count, base = self.opt_saveversions, os.path.basename(path)
        if not count or base.startswith(".vigor-bak.") or not os.path.isfile(path):
            return False
        with open(path, "r", newline="") as f:
            if f.read() == self.buf.serialized():
                return False
        parent, central, notice = self._protection_dir(path, create=True)
        if central:
            parent, prefix = os.path.join(parent, "versions"), ""
            os.makedirs(parent, mode=0o700, exist_ok=True)
        else:
            prefix = f".vigor-bak.{base}."
        temp = os.path.join(parent, prefix + f"tmp.{os.getpid()}")
        try:
            shutil.copy2(path, temp)
            for generation in range(count, 1, -1):
                older = os.path.join(parent, prefix + str(generation - 1))
                if os.path.exists(older):
                    os.replace(older, os.path.join(parent, prefix + str(generation)))
            os.replace(temp, os.path.join(parent, prefix + "1"))
            for name in os.listdir(parent):
                suffix = name[len(prefix):] if name.startswith(prefix) else ""
                if suffix.isdigit() and int(suffix) > count:
                    os.unlink(os.path.join(parent, name))
        except OSError:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        return notice

    def _write_buffer_to_path(self, path, close_after=False, manual=True, approved_signature=None):
        """Write only after explicit approval of an external disk change."""
        old_path = self.buf.path
        same_path = old_path and os.path.abspath(path) == os.path.abspath(old_path)
        if manual and same_path and self._disk_changed(self.buffers[self.buf_idx]):
            signature = self._disk_signature(path)
            if signature is None or signature != approved_signature:
                self._disk_dialog = (path, close_after, signature)
                self._disk_reload_confirm = False
                self.mode = Mode.NORMAL
                self.msg = "File changed on disk; choose a save action"
                return False
        parent = os.path.dirname(path) or "."
        if parent and not os.path.isdir(parent):
            self._pending_mkdir_write = (path, close_after)
            self.msg = f'Create directory "{parent}"? (y/n)'
            self.mode = Mode.NORMAL
            return False
        version_fallback = False
        if manual:
            try:
                version_fallback = self._preserve_version(path)
            except OSError as e:
                self.msg = f"Can't preserve prior version: {e.strerror or str(e)}"
                self.mode = Mode.NORMAL
                return False
        try:
            if self.buf.save(path):
                self._record_disk_signature(self.buffers[self.buf_idx])
                self._undo_save_depth = len(self._undo_stack)
                self._undo_branched = False
                if old_path:
                    self._delete_recovery_path(old_path)
                self._delete_recovery(self.buffers[self.buf_idx])
                self._refresh_readonly(self.buffers[self.buf_idx])
                if close_after:
                    if len(self.buffers) > 1:
                        self._close_buffer()
                    else:
                        self.running = False
                else:
                    n = len(self.buf.lines)
                    prefix = "protectdir fallback; " if version_fallback else ""
                    self.msg = prefix + f'"{self.buf.path}" {n}L written'
            else:
                self.msg = "No file name"
        except OSError as e:
            self.msg = f"Can't write \"{path}\": {e.strerror or str(e)}"
        self.mode = Mode.NORMAL
        return True

    def _answer_disk_dialog(self, key):
        path, close_after, signature = self._disk_dialog
        if key in ("ENTER", "ESC", "CTRL_C", "c"):
            self._disk_dialog = None
            self.msg = "Write cancelled"
            return
        if self._disk_reload_confirm:
            if key == "y":
                self._disk_dialog = None
                self._reload_current_buffer()
            return
        if key == "o":
            self._disk_dialog = None
            self._write_buffer_to_path(path, close_after, approved_signature=signature)
        elif key == "r":
            if self.buf.dirty:
                self._disk_reload_confirm = True
            else:
                self._disk_dialog = None
                self._reload_current_buffer()
        elif key == "s":
            self._disk_dialog = None
            self._reset_history_nav()
            self._clear_completion()
            self.mode = Mode.COMMAND
            self.cmd = "wq " if close_after else "w "
            self.cmd_cx = len(self.cmd)
            self.msg = "Enter a different filename"

    def _answer_mkdir_prompt(self, key):
        """Handle y/n answer for missing-directory write prompt."""
        if not self._pending_mkdir_write:
            return False
        path, close_after = self._pending_mkdir_write
        if key.lower() not in ("y", "n"):
            self.msg = "Create directory? (y/n)"
            return True
        self._pending_mkdir_write = None
        if key.lower() == "n":
            self.msg = "Write cancelled"
            return True
        parent = os.path.dirname(path) or "."
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as e:
            self.msg = f"Can't create \"{parent}\": {e.strerror or str(e)}"
            return True
        self._write_buffer_to_path(path, close_after=close_after)
        return True

    def _reload_current_buffer(self):
        """Reload current buffer from disk, discarding unsaved changes."""
        if not self.buf.path:
            self.msg = "No file name"
            self.mode = Mode.NORMAL
            return
        else:
            try:
                self.buf.lines = self.buf.read_lines(self.buf.path)
            except OSError as e:
                self.msg = f'Cannot reload "{self.buf.path}": {e.strerror or str(e)}'
                self.mode = Mode.NORMAL
                return
        self.buf.dirty = False
        self._record_disk_signature(self.buffers[self.buf_idx])
        self._delete_recovery(self.buffers[self.buf_idx])
        self._refresh_readonly(self.buffers[self.buf_idx])
        self.md_view, self.md_lines, self.md_maps, self.md_languages = False, None, None, None
        self.cx = self.cy = self.scroll = self._wrap_skip = 0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._undo_save_depth = 0
        self._undo_branched = False
        if self._effective_filetype() == "markdown":
            self._set_markdown_view(True)
        self.msg = f'"{self.buf.path}" reloaded' if self.buf.path else "[No Name] reloaded"
        self.mode = Mode.NORMAL

    def _update_size(self):
        sz = shutil.get_terminal_size()
        self.cols = sz.columns
        self.rows = sz.lines - 2  # reserve 2 lines: status + command

    def _config_paths(self):
        """Return the explicit or canonical startup config path."""
        explicit = os.environ.get("VIG_CONFIG")
        if explicit:
            return [os.path.expanduser(explicit)]
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        return [os.path.join(xdg, "vigor", "config")]

    def _vigfiles_path(self):
        explicit = os.environ.get("VIGFILES")
        if explicit:
            return os.path.abspath(os.path.expanduser(explicit))
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        return os.path.join(xdg, "vigor", "files")

    def _source_config_lines(self, lines, source="config"):
        """Interpret set-style config lines. Return True if all commands succeed."""
        ok = True
        for lineno, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(":"):
                line = line[1:].lstrip()
            if line.startswith("set "):
                line = line[4:].strip()
            if not self._exec_set(line):
                self.msg = f"{source}:{lineno}: {self.msg}"
                ok = False
        return ok

    def _load_config(self):
        """Load startup settings, tracking the file successfully read."""
        if os.environ.get("VIG_NO_CONFIG"):
            return
        for path in self._config_paths():
            try:
                with open(path, "r") as f:
                    lines = f.readlines()
            except FileNotFoundError:
                if os.environ.get("VIG_CONFIG"):
                    self.msg = f"Config error {path}: file not found"
                continue
            except OSError as e:
                self.msg = f"Config error {path}: {e.strerror or str(e)}"
                continue
            self._loaded_config_path = path
            self._source_config_lines(lines, path)

    def _suspend(self):
        """Suspend vig with Ctrl-Z, then restore raw mode on foreground."""
        self.term.suspend_restore()
        sys.stdout.write(f"\x1b[{self.rows + 2};1H\x1b[K")
        sys.stdout.flush()
        own_session = os.getsid(0)
        try:
            parent_session = os.getsid(os.getppid())
        except OSError:
            parent_session = None
        if parent_session == own_session:
            old_tstp = signal.getsignal(signal.SIGTSTP)
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(0, signal.SIGTSTP)
            signal.signal(signal.SIGTSTP, old_tstp)
        else:
            # PTY tests often run vig as an orphaned process group, where
            # SIGTSTP may be discarded. SIGSTOP keeps this path testable.
            os.kill(os.getpid(), signal.SIGSTOP)
        self.term.enter_raw()
        self._update_size()
        self._clamp_cursor()
        self._ensure_scroll()
        self.msg = ""

    def _handle_resize(self):
        """Called on SIGWINCH. Update size, re-clamp, and redraw."""
        self._update_size()
        self._clamp_cursor()
        self._ensure_scroll()
        self.render()

    def _cancel_pending(self):
        """Clear incomplete normal-mode input sequences."""
        self.count = 0
        self.pending_op = ""
        self.pending_count = 0
        self.pending_extra_n = None
        self._pending_g = self._pending_space = self._pending_g_op = False
        self._pending_space_count, self._pending_space_extra = 1, None
        self._pending_space_e = False
        self._pending_find = self._pending_find_for_op = self._pending_textobj = None
        self._pending_replace = 0
        self._pending_ctrl_c = False
        self._pending_mkdir_write = None
        self._insert_literal = False
        self._mouse_anchor = None
        self._mouse_dragged = False

    # ── Buffer management ──────────────────────────────────────────────

    @staticmethod
    def _adjacent_recovery_path(path):
        return os.path.join(os.path.dirname(path), ".vigor-recover." + os.path.basename(path))

    def _recovery_path(self, path, create=False):
        directory, central, notice = self._protection_dir(path, create)
        target = os.path.join(directory, "recovery" if central else ".vigor-recover." + os.path.basename(path))
        return (target, notice) if create else target

    def _recovery_candidates(self, path):
        paths = [self._recovery_path(path)]
        if self.opt_protectdir == "auto":
            paths.append(self._adjacent_recovery_path(path))
        return tuple(dict.fromkeys(paths))

    def _existing_recovery(self, path):
        return next((candidate for candidate in self._recovery_candidates(path)
                     if os.path.exists(candidate)), None)

    def _recovery_message(self, path, recovery=None):
        return f'Recovery file "{recovery or self._recovery_path(path)}" found for "{path}"'

    def _delete_recovery_path(self, path):
        for candidate in self._recovery_candidates(path):
            try:
                os.unlink(candidate)
            except (FileNotFoundError, OSError):
                pass

    def _delete_recovery(self, bs):
        if bs.buf.path:
            self._delete_recovery_path(bs.buf.path)

    @staticmethod
    def _disk_signature(path):
        try:
            st = os.stat(path)
            return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            return "missing"
        except OSError:
            return None

    def _record_disk_signature(self, bs):
        bs.disk_signature = self._disk_signature(bs.buf.path) if bs.buf.path else None
        bs.disk_warned = False

    def _disk_changed(self, bs):
        return bool(bs.buf.path and self._disk_signature(bs.buf.path) != bs.disk_signature)

    def _warn_disk_changed(self, bs):
        if self._disk_changed(bs) and not bs.disk_warned:
            bs.disk_warned = True
            self.msg = f'File changed on disk: "{bs.buf.path}"'
            return True
        return False

    def _refresh_readonly(self, bs):
        try:
            bs.readonly = bool(bs.buf.path and os.path.exists(bs.buf.path)
                               and (not os.stat(bs.buf.path).st_mode & 0o222
                                    or not os.access(bs.buf.path, os.W_OK, effective_ids=True)))
        except OSError:
            bs.readonly = False
        bs.readonly_warned = False

    def _dirty_changed(self, bs, dirty):
        """Schedule autosave and recovery deadlines for dirty buffers."""
        if dirty and bs.buf.path:
            now = time.monotonic()
            bs.autosave_deadline = now + self.opt_autosavedelay / 1000 if self.opt_autosave else None
            bs.recovery_deadline = now + self.opt_recoverydelay / 1000 if self.opt_recovery else None
        else:
            bs.autosave_deadline = None
            bs.recovery_deadline = None

    def _reschedule_autosaves(self):
        for bs in self.buffers:
            bs.autosave_deadline = (time.monotonic() + self.opt_autosavedelay / 1000
                                    if bs.buf.dirty and bs.buf.path and self.opt_autosave else None)

    def _reschedule_recovery(self):
        for bs in self.buffers:
            bs.recovery_deadline = (time.monotonic() + self.opt_recoverydelay / 1000
                                    if bs.buf.dirty and bs.buf.path and self.opt_recovery else None)

    def _autosave_state(self, bs):
        """Write one due buffer without version rotation or directory prompts."""
        bs.autosave_deadline = None
        if not (self.opt_autosave and bs.buf.dirty and bs.buf.path):
            return
        sig = self._disk_signature(bs.buf.path)
        if sig != bs.disk_signature:
            if not bs.disk_warned:
                bs.disk_warned = True
                self.msg = f'Autosave skipped; file changed on disk: "{bs.buf.path}"'
            return
        try:
            bs.buf.save()
            self._record_disk_signature(bs)
            self._delete_recovery(bs)
            self._refresh_readonly(bs)
            depth = len(bs._undo_stack)
            bs._undo_save_depth, bs._undo_branched = depth, False
            self.msg = f'"{bs.buf.path}" autosaved'
        except OSError as e:
            bs.autosave_deadline = None
            self.msg = f"Can't autosave \"{bs.buf.path}\": {e.strerror or str(e)}"

    def _run_due_autosaves(self, now):
        for bs in self.buffers:
            if bs.autosave_deadline is not None and bs.autosave_deadline <= now:
                self._autosave_state(bs)

    def _recovery_state(self, bs):
        """Write one due panic backup without touching the edited file."""
        bs.recovery_deadline = None
        if not (self.opt_recovery and bs.buf.dirty and bs.buf.path):
            return
        try:
            target, fallback = self._recovery_path(bs.buf.path, create=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(bs.buf.serialized())
            prefix = "protectdir fallback; " if fallback else ""
            self.msg = prefix + f'Panic backup: {target}'
        except OSError as e:
            self.msg = f"Can't write panic backup: {e.strerror or str(e)}"

    def _run_due_recovery(self, now):
        for bs in self.buffers:
            if bs.recovery_deadline is not None and bs.recovery_deadline <= now:
                self._recovery_state(bs)

    def _initialize_buffer_detection(self, bs):
        """Capture file policies and prepare automatic Markdown view."""
        bs.buf.dirty_callback = lambda dirty, state=bs: self._dirty_changed(state, dirty)
        self._refresh_readonly(bs)
        if bs.disk_signature is None:
            self._record_disk_signature(bs)
        if bs.autodetect is not None:
            return
        recovery = self._existing_recovery(bs.buf.path) if bs.buf.path else None
        if recovery:
            self.msg = self._recovery_message(bs.buf.path, recovery)
        bs.autodetect = self.opt_autodetect
        if bs.autodetect and filetype_for_path(bs.buf.path, bs.buf.lines[0]) == "markdown":
            bs.md_view = True
            bs.md_lines, bs.md_maps, bs.md_languages = build_markdown_view(bs.buf.lines)

    def _add_buffer(self, bs):
        """Add and switch to bs, replacing an untouched initial buffer."""
        self._initialize_buffer_detection(bs)
        self._remember_file(bs.buf.path)
        if (len(self.buffers) == 1 and self.buf.path is None
                and self.buf.lines == [""] and not self.buf.dirty):
            self.buffers[0] = bs
        else:
            self.buffers.insert(self.buf_idx + 1, bs)
            self.buf_idx += 1

    def _switch_buffer(self, idx):
        """Switch to buffer at idx, saving current state first."""
        if idx == self.buf_idx:
            return
        if idx < 0 or idx >= len(self.buffers):
            return
        self.buf_idx = idx
        self._warn_disk_changed(self.buffers[self.buf_idx])
        self._sticky_cx = None
        self._clamp_cursor()
        self._ensure_scroll()
        self.mode = Mode.NORMAL

    def _delete_buffer(self, force=False):
        self.mode = Mode.NORMAL
        if len(self.buffers) == 1 and self.buf.lines == [""]:
            self.msg = "Cannot delete last empty buffer"
        elif self.buf.dirty and not force:
            self.msg = "No write since last change (add ! to override)"
        else:
            self._close_buffer()

    def _close_buffer(self):
        """Remove current buffer and load an adjacent one."""
        old = self.buffers.pop(self.buf_idx)
        if old is self.quickfix_state:
            self.quickfix_state = None
        if old is self.mru_state:
            self.mru_state = None
        if not self.buffers:
            state = BufferState()
            self.buffers.append(state)
            self._initialize_buffer_detection(state)
        if self.buf_idx >= len(self.buffers):
            self.buf_idx = len(self.buffers) - 1
        self._sticky_cx = None
        self._clamp_cursor()
        self._ensure_scroll()
        self.mode = Mode.NORMAL

    def _find_buffer_path(self, path):
        """Return index of an open buffer for path, else None."""
        target = os.path.abspath(path)
        for i, bs in enumerate(self.buffers):
            if bs.buf.path and os.path.abspath(bs.buf.path) == target:
                return i
        return None

    def _goto_file_location(self, path, line=1, col=1):
        """Open or switch to path, then move to 1-based line/column."""
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.isdir(path):
            self.msg = f'Cannot edit directory: "{path}"'
            return False
        idx = self._find_buffer_path(path)
        if idx is None:
            try:
                bs = BufferState(path)
            except OSError as e:
                self.msg = f'Cannot edit "{path}": {e.strerror or str(e)}'
                return False
            self._add_buffer(bs)
        else:
            self._switch_buffer(idx)
            self._remember_file(path)
        self.cy = max(0, line - 1)
        self.cx = max(0, col - 1)
        self._clamp_cursor()
        self._ensure_scroll()
        self.mode = Mode.NORMAL
        return True

    def _quit_all(self, force=False):
        """Quit all buffers, respecting dirty buffers unless forced."""
        if not force:
            dirty = [bs for bs in self.buffers if bs.buf.dirty]
            if dirty:
                self.msg = f"{len(dirty)} buffer(s) have unsaved changes (add ! to override)"
                self.mode = Mode.NORMAL
                return False
        self.running = False
        return True

    # ── Cursor clamping ────────────────────────────────────────────────

    def _clamp_cursor(self):
        # cy bounds
        if self.cy < 0:
            self.cy = 0
        if self.cy >= len(self.buf.lines):
            self.cy = len(self.buf.lines) - 1
        # cx bounds — allow cursor past end-of-line in all modes
        line_len = len(self.buf.lines[self.cy])
        if self.cx < 0:
            self.cx = 0
        if self.cx > line_len:
            self.cx = line_len

    def _move_view_top(self, delta):
        """Move the viewport top by one displayed row."""
        self.scroll, self._wrap_skip, moved = self._viewport_layout().move_top(delta)
        return moved

    def _cursor_view_row(self):
        """Return the cursor's display row relative to the viewport top."""
        return self._viewport_layout().source_view_row(self.cy, self.cx, self._cursor_display_col())

    def _position_at_view_row(self, target, col):
        """Move cursor to a viewport display row, preserving column where possible."""
        position = self._viewport_layout().position_at_view_row(target, col)
        if position:
            self.cy, self.cx = position

    def _scroll_view(self, delta, n=1):
        """Scroll viewport by display rows, moving cursor only to keep it visible."""
        display_x = self._cursor_display_col()
        col = (self._viewport_layout().wrap_position(self.cy, display_x)[1]
               if self.opt_wrap else display_x)
        for _ in range(n):
            if not self._move_view_top(delta):
                break
        row = self._cursor_view_row()
        margin = min(self.opt_scrolloff, max(0, (self.rows - 1) // 2))
        if row < margin:
            self._position_at_view_row(margin, col)
        elif row > self.rows - 1 - margin:
            self._position_at_view_row(self.rows - 1 - margin, col)
        self._clamp_cursor()

    def _center_cursor(self):
        """Center cursor vertically as closely as file boundaries permit."""
        layout = self._viewport_layout()
        target = layout.nearest_visible(self.cy, 1)
        if target is None:
            return
        self.scroll = target
        self._wrap_skip = (self._cursor_wrap_row(self._wrap_cols())
                           if self.opt_wrap and target == self.cy else 0)
        for _ in range(self.rows // 2):
            if not self._move_view_top(-1):
                break

    def _ensure_scroll(self):
        """Adjust viewport only as far as needed to keep cursor visible."""
        layout = self._viewport_layout()
        origin, skip = layout.origin()
        if origin is None:
            return
        self.scroll, self._wrap_skip = origin, skip
        margin = min(self.opt_scrolloff, max(0, (self.rows - 1) // 2))
        row = self._cursor_view_row()
        if row < 0:
            self.scroll = layout.nearest_visible(self.cy, 1)
            self._wrap_skip = self._cursor_wrap_row(self._wrap_cols()) if self.opt_wrap else 0
        elif row >= self.rows:
            self.scroll = layout.nearest_visible(self.cy, 1)
            self._wrap_skip = self._cursor_wrap_row(self._wrap_cols()) if self.opt_wrap else 0
            for _ in range(self.rows - 1 - margin):
                if not self._move_view_top(-1):
                    break
        row = self._cursor_view_row()
        while row < margin and self._move_view_top(-1):
            row = self._cursor_view_row()
        bottom = self.rows - 1 - margin
        while row > bottom and self._move_view_top(1):
            row = self._cursor_view_row()

    # ── Main loop ──────────────────────────────────────────────────────

    def _mouse_position(self, x, y):
        """Map a content-area mouse cell to a source position."""
        if y < 0 or y >= self.rows:
            return None
        layout = self._viewport_layout()
        hscroll = 0 if self.opt_wrap else max(
            0, self._cursor_display_col() - layout.content_cols + 1,
        )
        return layout.screen_to_source(y, x, hscroll)

    def _handle_mouse(self, event):
        """Handle wheel, click-to-position, and characterwise Visual drag."""
        _, button, action, x, y, _modifiers = event
        if button == "wheel":
            self._scroll_view(-1 if action == "up" else 1, 3)
            return
        if self.opt_mouse not in ("cursor", "visual") or button != "left":
            return
        position = self._mouse_position(x, y)
        if not position:
            if action == "release":
                self._mouse_anchor = None
                self._mouse_dragged = False
            return
        if action == "press":
            self.cy, self.cx = position
            self._sticky_cx = None
            if self.mode == Mode.VISUAL_BLOCK:
                self._block_x = self._view_col(self.cy, self.cx)
            if self.opt_mouse == "visual":
                self._mouse_anchor = position
                self._mouse_dragged = False
        elif action == "drag" and self.opt_mouse == "visual" and self._mouse_anchor:
            if not self._mouse_dragged:
                if self.mode == Mode.INSERT:
                    self._save_dot()
                elif self.mode in (Mode.COMMAND, Mode.SEARCH):
                    self.cmd = ""
                    self.cmd_cx = 0
                    self._reset_history_nav()
                    self._clear_completion()
                self.vy, self.vx = self._mouse_anchor
                self.mode = Mode.VISUAL
                self._mouse_dragged = True
            self.cy, self.cx = position
        elif action == "release" and self._mouse_anchor:
            if self._mouse_dragged:
                self.cy, self.cx = position
            self._mouse_anchor = None
            self._mouse_dragged = False
        self._clamp_cursor()

    def run(self):
        self.term.enter_raw()
        signal.signal(signal.SIGWINCH, lambda *_: self._handle_resize())
        try:
            while self.running:
                self.render()
                deadlines = []
                if self._splash and self._splash_until is not None:
                    deadlines.append(self._splash_until)
                if self._yank_flash:
                    deadlines.append(self._yank_flash[0])
                deadlines.extend(bs.autosave_deadline for bs in self.buffers
                                 if bs.autosave_deadline is not None)
                deadlines.extend(bs.recovery_deadline for bs in self.buffers
                                 if bs.recovery_deadline is not None)
                if deadlines:
                    timeout = max(0.0, min(deadlines) - time.monotonic())
                    ready, _, _ = select.select([self.term.fd], [], [], timeout)
                    if not ready:
                        now = time.monotonic()
                        if self._splash_until is not None and self._splash_until <= now:
                            self._splash = False
                        if self._yank_flash and self._yank_flash[0] <= now:
                            self._yank_flash = None
                        self._run_due_autosaves(now)
                        self._run_due_recovery(now)
                        continue
                if self._splash:
                    self._splash = False
                key = self.term.read_key()
                if not key:
                    continue
                if self._disk_dialog and key != "CTRL_Z":
                    if isinstance(key, str):
                        self._answer_disk_dialog(key)
                    continue
                if isinstance(key, tuple):
                    if self.mode == Mode.INSERT:
                        self._clear_completion()
                    if key[0] == "PASTE":
                        self.last_key = "PASTE"
                        self.handle_paste(key[1])
                    elif key[0] == "MOUSE":
                        self.last_key = key
                        self._handle_mouse(key)
                    continue
                self.last_key = key
                if key == "CTRL_Z":
                    self._suspend()
                    continue
                if key == "CTRL_C" and self.mode != Mode.NORMAL:
                    if self.mode == Mode.VISUAL_BLOCK:
                        self._remember_visual_selection()
                    self._restore_search_view()
                    self._cancel_pending()
                    self._startup_completion = False
                    self._clear_completion()
                    self.mode = Mode.NORMAL
                    self.cmd = ""
                    self.cmd_cx = 0
                    continue
                if self.mode == Mode.NORMAL and self._pending_mkdir_write:
                    if key == "CTRL_C":
                        self._cancel_pending()
                        self.msg = "Write cancelled"
                    else:
                        self._answer_mkdir_prompt(key)
                    continue

                # Clear message on any key (unless entering command/search mode)
                if self.mode not in (Mode.COMMAND, Mode.SEARCH):
                    self.msg = ""

                if self.mode == Mode.NORMAL:
                    self.handle_normal(key)
                elif self.mode == Mode.INSERT:
                    self.handle_insert(key)
                elif self.mode == Mode.COMMAND:
                    self.handle_command(key)
                elif self.mode in (Mode.VISUAL, Mode.VISUAL_LINE, Mode.VISUAL_BLOCK):
                    self.handle_visual(key)
                elif self.mode == Mode.SEARCH:
                    self.handle_search(key)
        finally:
            sys.stdout.write("\x1b[0 q")  # reset cursor shape to default
            sys.stdout.flush()
            self.term.restore()

# ── Entry point ────────────────────────────────────────────────────────────

def main():
    paths = sys.argv[1:] if len(sys.argv) > 1 else None
    try:
        ed = Editor(paths)
    except OSError as e:
        sys.stderr.write(f"vig: Cannot open file: {e}\n")
        raise SystemExit(1)
    try:
        ed.run()
    except Exception as e:
        report_path = ed._write_crash_report(e)
        if report_path:
            sys.stderr.write(f"vig crashed: {e}\n")
            sys.stderr.write(f"crash report written to {report_path}\n")
        else:
            sys.stderr.write(f"vig crashed: {e}\n")
            sys.stderr.write("failed to write crash report\n")
        sys.stderr.flush()
        raise

if __name__ == "__main__":
    main()
