"""Command prompt, ex commands, completion, quickfix, and processes."""

import os
import re
import shlex
import shutil

from .highlight import ANSI_ESCAPE
from .state import BufferState, Mode


_RANGE_ENDPOINT = r"(?:[.$]|\d+|[+-]\d+)"
_RANGE = rf"(?:%|{_RANGE_ENDPOINT}(?:,{_RANGE_ENDPOINT})?)"

# name: (kind, Editor attribute, default, validation, change hook)
OPTIONS = {
    "wrap": ("bool", "opt_wrap", False, None, "_ensure_scroll"),
    "wrapcol": ("int", "opt_wrapcol", 0, (0, None), "_ensure_scroll"),
    "list": ("bool", "opt_list", False, None, None),
    "wordwrap": ("bool", "opt_wordwrap", False, None, "_ensure_scroll"),
    "wrapmove": ("bool", "opt_wrapmove", False, None, None),
    "textwidth": ("int", "opt_textwidth", 0, (0, None), None),
    "number": ("bool", "opt_number", False, None, None),
    "relativenumber": ("bool", "opt_relnum", False, None, None),
    "autoindent": ("bool", "opt_autoindent", True, None, None),
    "comment": ("str", "opt_comment", "#", None, None),
    "scrolloff": ("int", "opt_scrolloff", 0, (0, None), None),
    "clipboard": ("enum", "opt_clipboard", "auto", ("osc52", "auto", "off"), None),
    "mouse": ("enum", "opt_mouse", "off", ("off", "scroll", "cursor", "visual"), "_set_mouse"),
    "yankflash": ("int", "opt_yankflash", 300, (0, None), None),
    "delcopy": ("bool", "opt_delcopy", True, None, None),
    "rghidden": ("bool", "opt_rghidden", False, None, None),
    "hlsearch": ("bool", "opt_hlsearch", False, None, None),
    "incscroll": ("bool", "opt_incscroll", False, None, None),
    "markdownfences": ("bool", "opt_markdownfences", False, None, None),
    "autodetect": ("bool", "opt_autodetect", True, None, None),
    "saveversions": ("int", "opt_saveversions", 0, (0, 100), None),
    "protectdir": ("path", "opt_protectdir", "auto", None, None),
    "autosave": ("bool", "opt_autosave", False, None, "_reschedule_autosaves"),
    "autosavedelay": ("int", "opt_autosavedelay", 1000, (0, None), "_reschedule_autosaves"),
    "recovery": ("bool", "opt_recovery", False, None, "_reschedule_recovery"),
    "recoverydelay": ("int", "opt_recoverydelay", 1000, (0, None), "_reschedule_recovery"),
    "makeprg": ("str", "opt_makeprg", "make", None, None),
    "shelltimeout": ("int", "opt_shelltimeout", 10, (1, None), None),
}


class CommandMixin:
    """Command subsystem mixed into the application orchestrator."""

    _FILETYPES = frozenset(("auto", "text", "bash", "c", "cpp", "python", "markdown", "make"))

    # ── Command mode ───────────────────────────────────────────────────

    def _reset_history_nav(self):
        self._hist_idx = None
        self._hist_draft = ""
        self._hist_matches = []

    def _history_nav(self, hist, older, prefix=False):
        if not hist:
            return
        if self._hist_idx is None:
            self._hist_draft = self.cmd
            self._hist_matches = ([item for item in hist if item.startswith(self.cmd)]
                                  if prefix else hist)
            if not self._hist_matches:
                return
            self._hist_idx = len(self._hist_matches)
        self._hist_idx += -1 if older else 1
        if self._hist_idx < 0:
            self._hist_idx = 0
        if self._hist_idx >= len(self._hist_matches):
            self._hist_idx = None
            self.cmd = self._hist_draft
        else:
            self.cmd = self._hist_matches[self._hist_idx]
        self.cmd_cx = len(self.cmd)

    def _add_history(self, hist, text):
        if text and (not hist or hist[-1] != text):
            hist.append(text)

    def _edit_prompt(self, key, completion=False):
        """Edit self.cmd. Return False only for an unhandled key or empty Backspace."""
        changed = False
        if key == "LEFT":
            self.cmd_cx = max(0, self.cmd_cx - 1)
        elif key == "RIGHT":
            self.cmd_cx = min(len(self.cmd), self.cmd_cx + 1)
        elif key == "BACKSPACE":
            if not self.cmd_cx:
                return bool(self.cmd)
            self.cmd = self.cmd[:self.cmd_cx - 1] + self.cmd[self.cmd_cx:]
            self.cmd_cx -= 1
            changed = True
        elif key == "DEL":
            if self.cmd_cx < len(self.cmd):
                self.cmd = self.cmd[:self.cmd_cx] + self.cmd[self.cmd_cx + 1:]
                changed = True
        elif len(key) == 1:
            self.cmd = self.cmd[:self.cmd_cx] + key + self.cmd[self.cmd_cx:]
            self.cmd_cx += 1
            changed = True
        else:
            return False
        if changed:
            self._reset_history_nav()
            if completion:
                self._refresh_completion()
        return True

    def _clear_completion(self):
        self.comp_glob = None
        self.comp_active = False
        self.comp_filter = ""
        self.comp_matches = []
        self.comp_index = 0

    def _completion_context(self):
        s = self.cmd
        if s.startswith("!"):
            body = s[1:].lstrip()
            if " " in body:
                before, token = body.rsplit(None, 1)
                head = "!" + before + " "
            else:
                head, token = "!", body
            return head, token, os.getcwd(), True
        parts = s.split(None, 1)
        if not parts or parts[0] not in ("e", "edit", "w", "write", "r", "read", "rgf", "cd"):
            return None
        token = parts[1] if len(parts) > 1 else ""
        if parts[0] in ("e", "edit") and token.startswith("--literal "):
            return parts[0] + " --literal", token[len("--literal "):], os.getcwd(), False
        return parts[0], token, os.getcwd(), False

    def _completion_names(self, token, base_dir):
        expanded = os.path.expanduser(token)
        dpart, prefix = os.path.split(expanded)
        search_dir = dpart if os.path.isabs(dpart) else os.path.join(base_dir, dpart)
        try:
            names = sorted(n for n in os.listdir(search_dir or ".") if n.startswith(prefix)
                           and (self.comp_hidden or prefix.startswith(".") or not n.startswith(".")))
        except OSError:
            return [], search_dir
        shown = [n + ("/" if os.path.isdir(os.path.join(search_dir, n)) else "") for n in names]
        parent = not prefix and os.path.dirname(os.path.realpath(search_dir)) != os.path.realpath(search_dir)
        return (["../"] if parent else []) + shown, search_dir

    def _edit_glob(self, pattern, picker=False):
        """Expand edit patterns without a shell; reuse the completion picker."""
        import glob
        if not glob.has_magic(pattern):
            return False
        self._clear_completion()
        if "**" in pattern:
            self.msg = "Recursive ** patterns are not supported"
            if not picker:
                self.mode = Mode.NORMAL
            return True
        expanded = self._resolve_cmd_path(pattern)
        try:
            paths = sorted(p for p in glob.glob(expanded) if os.path.isfile(p)
                           and not any(c in p for c in "\n\r\t"))
        except (OSError, ValueError) as e:
            self.msg = f"edit: {e}"
            if not picker:
                self.mode = Mode.NORMAL
            return True
        if not paths:
            self.msg = "No files match"
            if not picker:
                self.mode = Mode.NORMAL
        elif len(paths) == 1 and not picker:
            self.mode = Mode.NORMAL
            self._goto_file_location(paths[0])
        else:
            self.comp_glob = paths
            self.comp_matches = paths[:]
            self.comp_active = True
            self.comp_token = pattern
            self.cmd = "edit " + pattern
            self.cmd_cx = len(self.cmd)
            self.mode = Mode.COMMAND
            if len(paths) == 1:
                self._accept_completion()
        return True

    def _completion_parent(self):
        token = os.path.expanduser(self.comp_token)
        if self.mode == Mode.INSERT:
            token = os.path.expandvars(token)
        return os.path.dirname(os.path.realpath(token or ".")).rstrip(os.sep) + os.sep

    def _set_completed_token(self, name):
        new_token = os.path.join(os.path.dirname(self.comp_token), name) if os.path.dirname(self.comp_token) else name
        if name == "../":
            new_token = self._completion_parent()
        sep = "" if self.comp_shell else " "
        self.cmd = (self.comp_head + sep + new_token).strip() if self.comp_head else new_token
        self.cmd_cx = len(self.cmd)

    def _start_completion(self, auto_accept=True):
        ctx = self._completion_context()
        if not ctx:
            return
        self.comp_head, self.comp_token, self.comp_base_dir, self.comp_shell = ctx
        if self.comp_head in ("e", "edit") and not self.comp_token.startswith("--literal "):
            if self._edit_glob(self.comp_token, picker=True):
                return
        self.comp_glob = None
        self.comp_matches, _ = self._completion_names(self.comp_token, self.comp_base_dir)
        self.comp_index = 0
        self.comp_filter = ""
        self.comp_active = bool(self.comp_matches) or not auto_accept
        if auto_accept and len(self.comp_matches) == 1 and self.comp_matches[0] != "../":
            self._set_completed_token(self.comp_matches[0])
            self._clear_completion()

    def _insert_completed_name(self, name):
        prefix = os.path.basename(os.path.expandvars(os.path.expanduser(self.comp_token)))
        suffix = name[len(prefix):]
        replace = not name.startswith(prefix)
        self._clear_completion()
        if replace and name != "../":
            raw_prefix = os.path.basename(self.comp_token)
            for _ in raw_prefix:
                self.handle_insert("BACKSPACE")
            self.comp_token = self.comp_token[:-len(raw_prefix)] if raw_prefix else self.comp_token
            suffix = name
        if name == "../":
            suffix = self._completion_parent()
            for _ in self.comp_token:
                self.handle_insert("BACKSPACE")
            self.comp_token = ""
        for char in suffix:
            self.handle_insert(char)
        self.comp_token += suffix

    def _filter_completion(self):
        selected = self.comp_matches[self.comp_index] if self.comp_matches else None
        token = self.comp_token
        if self.mode == Mode.INSERT:
            token = os.path.expandvars(os.path.expanduser(token))
        directory = os.path.dirname(token)
        names = self.comp_glob
        if names is None:
            names, _ = self._completion_names(directory.rstrip(os.sep) + os.sep if directory else "", os.getcwd())
        query = self.comp_filter.casefold()
        if self.comp_glob is None and (query.startswith(".") or os.path.basename(token).startswith(".")) and not self.comp_hidden:
            extra, _ = self._completion_names(os.path.join(directory, "."), os.getcwd())
            names = list(dict.fromkeys(names + extra))
        ranked = []
        for name in names:
            if any(c in name for c in "\n\r\t"):
                continue
            text = name.casefold()
            pos, positions = 0, []
            for char in query:
                index = text.find(char, pos)
                if index < 0:
                    break
                positions.append(index)
                pos = index + 1
            else:
                rank = 0 if text.startswith(query) else 1 if query in text else 2
                span = positions[-1] - positions[0] if positions else 0
                ranked.append(((rank, span, name), name))
        self.comp_matches = [name for _, name in sorted(ranked)]
        if not query and "../" in self.comp_matches:
            self.comp_matches.remove("../")
            self.comp_matches.insert(0, "../")
        self.comp_index = self.comp_matches.index(selected) if selected in self.comp_matches else 0

    def _toggle_completion_hidden(self):
        if self.comp_glob is not None:
            self.msg = "Wildcard matches: use a dot-prefixed pattern for hidden files"
            return
        self.comp_hidden = not self.comp_hidden
        self._filter_completion()

    def _completion_filter_key(self, key):
        if not self.comp_active:
            return False
        if key == "ESC" and self.comp_filter:
            self.comp_filter = ""
        elif key == "BACKSPACE":
            self.comp_filter = self.comp_filter[:-1]
        elif len(key) == 1 and key.isprintable():
            self.comp_filter += key
        else:
            if not self.comp_matches and key in ("ENTER", "TAB", "SHIFT_TAB", "UP", "DOWN"):
                return True
            return False
        self._filter_completion()
        self.comp_index = 0
        return True

    def _handle_insert_completion(self, key):
        if self.comp_active and key == "CTRL_A":
            return True
        if self._completion_filter_key(key):
            return True
        if self.comp_active:
            if key == "CTRL_O":
                self._toggle_completion_hidden()
                return True
            if key == "ESC":
                self._clear_completion()
                return True
            if key == "ENTER":
                name = self.comp_matches[self.comp_index]
                self._insert_completed_name(name)
                if name.endswith("/"):
                    token = os.path.expandvars(os.path.expanduser(self.comp_token))
                    matches, _ = self._completion_names(token, os.getcwd())
                    self.comp_matches = [n for n in matches if not any(c in n for c in "\n\r\t")]
                    self.comp_active = True
                return True
            if key in ("TAB", "SHIFT_TAB", "UP", "DOWN"):
                step = -1 if key in ("SHIFT_TAB", "UP") else 1
                index = self.comp_index + step
                self.comp_index = (index % len(self.comp_matches) if key in ("TAB", "SHIFT_TAB")
                                   else max(0, min(index, len(self.comp_matches) - 1)))
                return True
            self._clear_completion()
        if key != "CTRL_P":
            return False
        before = self.buf.lines[self.cy][:self.cx]
        match = re.search(r'''(?:^|\s)(?:"([^"]*)|'([^']*)|([^\s"']*))$''', before)
        if not match:
            self.msg = "No path prefix before cursor"
            return True
        self.comp_token = next(group for group in match.groups() if group is not None)
        expanded = os.path.expandvars(os.path.expanduser(self.comp_token))
        matches, _ = self._completion_names(expanded, os.getcwd())
        matches = [name for name in matches if not any(c in name for c in "\n\r\t")]
        if not matches:
            self.msg = "No path matches"
            return True
        self._insert_completed_name("" if matches[0] == "../" else os.path.commonprefix(matches))
        if len(matches) > 1 or matches[0] == "../":
            self.comp_matches = matches
            self.comp_active = True
        return True

    def _refresh_completion(self):
        if not self.comp_matches:
            return
        ctx = self._completion_context()
        if not ctx:
            self._clear_completion()
            return
        self.comp_head, self.comp_token, self.comp_base_dir, self.comp_shell = ctx
        self.comp_matches, _ = self._completion_names(self.comp_token, self.comp_base_dir)
        self.comp_index = min(self.comp_index, max(0, len(self.comp_matches) - 1))

    def _accept_completion(self):
        if self.comp_glob is not None and self.comp_matches:
            path = self.comp_matches[self.comp_index]
            self.cmd = "edit --literal " + path
            self.cmd_cx = len(self.cmd)
            self._clear_completion()
            return
        if self.comp_matches:
            directory = self.comp_matches[self.comp_index].endswith("/")
            self._set_completed_token(self.comp_matches[self.comp_index])
            self._clear_completion()
            if directory:
                self._start_completion(auto_accept=False)

    def _completion_edit_files(self):
        if self.mode != Mode.COMMAND or not self.comp_active:
            return None
        if self.comp_glob is not None:
            return self.comp_matches[:]
        if self.comp_head not in ("e", "edit", "e --literal", "edit --literal"):
            return None
        base = os.path.dirname(self.comp_token)
        return [os.path.abspath(os.path.expanduser(os.path.join(base, name)))
                for name in self.comp_matches if not name.endswith("/")]

    def _open_completion_files(self):
        paths = self._completion_edit_files()
        if paths is None:
            return
        if not paths:
            self.msg = "No matching files to open"
            return
        self._clear_completion()
        self._startup_completion = False
        self.cmd, self.cmd_cx = "", 0
        self._reset_history_nav()
        self.mode = Mode.NORMAL
        first, failed, opened = None, 0, 0
        for path in paths:
            if not os.path.isfile(path) or not self._goto_file_location(path):
                failed += 1
                continue
            opened += 1
            if first is None:
                first = self.buffers[self.buf_idx]
        if first is not None:
            self._switch_buffer(self.buffers.index(first))
        self.msg = f"Opened {opened} file(s)" + (f"; {failed} failed" if failed else "")

    def handle_command(self, key):
        if self._completion_filter_key(key):
            return
        if self._startup_completion and key in ("ESC", "CTRL_C"):
            self._startup_completion = False
            self.mode = Mode.NORMAL
            self.cmd = ""
            self.cmd_cx = 0
            self._reset_history_nav()
            self._clear_completion()
            return
        if self.comp_active:
            if key == "CTRL_A":
                self._open_completion_files()
                return
            if key == "CTRL_O":
                self._toggle_completion_hidden()
                return
            if key == "ESC":
                self._clear_completion()
                return
            if key == "ENTER":
                self._accept_completion()
                return
            if key == "UP":
                self.comp_index = max(0, self.comp_index - 1)
                return
            if key == "DOWN":
                self.comp_index = min(len(self.comp_matches) - 1, self.comp_index + 1)
                return
            if key == "TAB":
                self.comp_index = (self.comp_index + 1) % len(self.comp_matches)
                return
            if key == "SHIFT_TAB":
                self.comp_index = (self.comp_index - 1) % len(self.comp_matches)
                return
        if key in ("ESC", "CTRL_C"):
            self.mode = Mode.NORMAL
            self.cmd = ""
            self.cmd_cx = 0
            self._reset_history_nav()
            self._clear_completion()
            return
        if key == "UP":
            self._history_nav(self.cmd_history, older=True, prefix=True)
            return
        if key == "DOWN":
            self._history_nav(self.cmd_history, older=False, prefix=True)
            return
        if key == "TAB":
            self._start_completion()
            return
        if key == "ENTER":
            cmd = self.cmd
            self._startup_completion = False
            self._add_history(self.cmd_history, cmd.strip())
            self._reset_history_nav()
            self._clear_completion()
            self._exec_command(cmd)
            if not self.comp_active:
                self.cmd = ""
                self.cmd_cx = 0
            return
        self._edit_prompt(key, completion=True)

    def _exec_command(self, raw):
        stripped = raw.strip()

        # ── Substitute command: [range]s/pat/repl/[g] ──
        sub_match = re.match(
            rf'^(?P<range>{_RANGE})?s(?P<delimiter>[^a-zA-Z0-9\s])'
            rf'(?P<pattern>.*?)(?P=delimiter)(?P<replacement>.*?)'
            rf'(?:(?P=delimiter)(?P<flags>g*))?$', stripped,
        )
        if sub_match:
            self._exec_substitute(sub_match)
            return

        filter_match = re.match(rf'^({_RANGE})?(!!?)(.*)$', stripped)
        if filter_match and (filter_match.group(1) or filter_match.group(2) == "!!"):
            self._exec_filter(filter_match.group(1), filter_match.group(3).strip(), new_buffer=filter_match.group(2) == "!!")
            self.mode = Mode.NORMAL
            return

        if stripped.startswith("!") and stripped != "!":
            self._exec_bang(stripped[1:].strip())
            self.mode = Mode.NORMAL
            return

        parts = stripped.split(None, 1)
        if not parts:
            self.mode = Mode.NORMAL
            return
        cmd = parts[0]
        arg = parts[1] if len(parts) > 1 else None

        if cmd in ("q", "quit"):
            if self.buf.dirty:
                self.msg = "No write since last change (add ! to override)"
                self.mode = Mode.NORMAL
                return
            if len(self.buffers) > 1:
                self._close_buffer()
            else:
                self.running = False
        elif cmd in ("q!", "quit!"):
            if len(self.buffers) > 1:
                self._close_buffer()
            else:
                self.running = False
        elif cmd in ("qa", "qa!", "qall", "qall!", "quitall", "quitall!"):
            self._quit_all(force=cmd.endswith("!"))
        elif cmd in ("w", "write"):
            path = self._resolve_cmd_path(arg) if arg else self.buf.path
            if not path:
                self.msg = "No file name"
                self.mode = Mode.NORMAL
                return
            self._write_buffer_to_path(path)
        elif cmd == "wq":
            path = self._resolve_cmd_path(arg) if arg else self.buf.path
            if not path:
                self.msg = "No file name"
                self.mode = Mode.NORMAL
                return
            self._write_buffer_to_path(path, close_after=True)
        elif cmd in ("e!", "edit!"):
            self._reload_current_buffer()
        elif cmd in ("md", "markdown", "nomd"):
            enabled = False if cmd == "nomd" else not self.md_view
            self._set_markdown_view(enabled)
            self.msg = "markdown view on" if enabled else "markdown view off"
            self.mode = Mode.NORMAL
        elif cmd in ("filetype", "ft"):
            if arg is None:
                source = ("forced" if self.filetype_override else
                          "auto" if self.buffer_autodetect else "disabled")
                self.msg = f"filetype={self._effective_filetype()} ({source})"
            else:
                value = arg.strip().lower()
                if value not in self._FILETYPES:
                    self.msg = f"Unknown file type: {value}"
                else:
                    self.filetype_override = None if value == "auto" else value
                    if value == "auto":
                        self.buffer_autodetect = True
                    effective = self._effective_filetype()
                    self._set_markdown_view(effective == "markdown")
                    source = "auto" if value == "auto" else "forced"
                    self.msg = f"filetype={effective} ({source})"
            self.mode = Mode.NORMAL
        elif cmd == "help":
            path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vighelp")
            if not os.path.isfile(path):
                self.msg = "Help file not found"
            else:
                self._add_buffer(BufferState(path))
                self.msg = '"vighelp"'
            self.mode = Mode.NORMAL
        elif cmd == "mru":
            self._show_mru()
        elif cmd == "vigfiles":
            path = self._vigfiles_path()
            if not os.path.isfile(path):
                self.msg = f'vigfiles not found: "{path}"'
            else:
                self._add_buffer(BufferState(path))
                self.msg = '"vigfiles"; Enter or <space>o opens a listed file'
            self.mode = Mode.NORMAL
        elif cmd in ("e", "edit"):
            if arg:
                literal = arg.startswith("--literal ")
                if literal:
                    arg = arg[len("--literal "):]
                elif self._edit_glob(arg):
                    return
                # Open or reuse the requested file without discarding existing edits.
                path = self._resolve_cmd_path(arg)
                if os.path.isdir(path):
                    self.msg = f'Cannot edit directory: "{path}"'
                else:
                    if self._goto_file_location(path):
                        self.msg = f'"{path}"'
            else:
                self.msg = "No file name"
            self.mode = Mode.NORMAL
        elif cmd == "new":
            self._add_buffer(BufferState())
            self.msg = "[New]"
            self.mode = Mode.NORMAL
        elif cmd == "pwd":
            self.msg = os.getcwd()
            self.mode = Mode.NORMAL
        elif cmd in ("cd", "cdb"):
            if cmd == "cdb":
                arg = None if self.buffers[self.buf_idx] is self.quickfix_state else self.buf.path
                target = os.path.dirname(arg) if arg else None
            else:
                target = self._resolve_cmd_path(arg) if arg else None
            if not target:
                self.msg = "No directory"
            else:
                try:
                    os.chdir(target)
                    self.msg = os.getcwd()
                except OSError as e:
                    self.msg = f'Cannot change directory: {e.strerror or str(e)}'
            self.mode = Mode.NORMAL
        elif cmd in ("n", "next", "bn"):
            if len(self.buffers) > 1:
                idx = (self.buf_idx + 1) % len(self.buffers)
                self._switch_buffer(idx)
            self.mode = Mode.NORMAL
        elif cmd in ("p", "prev", "bp"):
            if len(self.buffers) > 1:
                idx = (self.buf_idx - 1) % len(self.buffers)
                self._switch_buffer(idx)
            self.mode = Mode.NORMAL
        elif cmd == "ls":
            parts_list = []
            for i, bs in enumerate(self.buffers):
                marker = "%" if i == self.buf_idx else " "
                dirty = "+" if bs.buf.dirty else " "
                name = bs.buf.path or "[No Name]"
                parts_list.append(f"{i+1}{marker}{dirty} {name}")
            self.msg = "  ".join(parts_list)
            self.mode = Mode.NORMAL
        elif cmd in ("k", "bdelete", "k!", "bdelete!"):
            self._delete_buffer(force=cmd.endswith("!"))
        elif cmd == "set":
            if not arg or arg == "all":
                self._show_settings(arg == "all")
            else:
                self._exec_set(arg)
            self.mode = Mode.NORMAL
        elif cmd in ("source", "so"):
            if self._source_config_lines(self.buf.lines, self.buf.path or "[No Name]"):
                self.msg = "source complete"
            self.mode = Mode.NORMAL
        elif cmd == "qf":
            if not arg or not arg.startswith("!"):
                self.msg = "Usage: qf !<command>"
            else:
                self._exec_qf_command(arg[1:].strip(), "qf")
            self.mode = Mode.NORMAL
        elif cmd == "make":
            command = self.opt_makeprg + ((" " + arg) if arg else "")
            self._exec_qf_command(command, "make")
            self.mode = Mode.NORMAL
        elif cmd == "rg":
            self._exec_rg(arg)
            self.mode = Mode.NORMAL
        elif cmd == "rgf":
            self._exec_rgf(arg)
            self.mode = Mode.NORMAL
        elif cmd == "read" or cmd == "r":
            self._exec_read(arg)
            self.mode = Mode.NORMAL
        elif cmd == "!":
            self._exec_bang(arg)
            self.mode = Mode.NORMAL
        else:
            self.msg = f"Not a command: {cmd}"
            self.mode = Mode.NORMAL

    def _range_line(self, token):
        if token == ".":
            return self.cy
        if token == "$":
            return len(self.buf.lines) - 1
        target = self.cy + int(token) if re.fullmatch(r"[+-]\d+", token) else int(token) - 1
        return target if 0 <= target < len(self.buf.lines) else None

    def _parse_filter_range(self, spec, default_all=False):
        if not spec:
            return (0, len(self.buf.lines) - 1) if default_all else None
        if spec == "%":
            return 0, len(self.buf.lines) - 1
        parts = spec.split(",", 1)
        start = self._range_line(parts[0])
        end = self._range_line(parts[1]) if len(parts) == 2 else start
        if start is None or end is None:
            self.msg = f"Invalid range: {spec}"
            return None
        if start > end:
            start, end = end, start
        return start, end

    def _exec_filter(self, range_spec, cmd, new_buffer=False):
        """Pipe a line range through a shell command, replacing it or opening output."""
        if not new_buffer and self._readonly_blocked():
            return
        if not cmd:
            self.msg = "Shell command required"
            return
        rng = self._parse_filter_range(range_spec, default_all=new_buffer)
        if rng is None:
            return
        sy, ey = rng
        text = "\n".join(self.buf.lines[sy:ey + 1]) + "\n"
        try:
            result = self._run_shell(cmd, input=text, timeout=self.opt_shelltimeout, cancel_fd=self.term.fd)
        except Exception as e:
            self.msg = f"filter: {e}"
            return
        if result.returncode != 0:
            err = (result.stderr or result.stdout or f"exit {result.returncode}").replace("\n", " ").strip()
            self.msg = err[:self.cols]
            return
        new_lines = result.stdout.splitlines() or [""]
        if new_buffer:
            bs = BufferState()
            bs.buf.lines = new_lines
            bs.buf.dirty = True
            self._add_buffer(bs)
            self.msg = "[Filter output]"
            return
        if self.buf.lines[sy:ey + 1] == new_lines:
            self.msg = "(no change)"
            return
        self._snapshot()
        self.buf.lines[sy:ey + 1] = new_lines
        if not self.buf.lines:
            self.buf.lines = [""]
        self.cy, self.cx = sy, 0
        self.buf.dirty = True
        self._clamp_cursor()
        self._ensure_scroll()

    @staticmethod
    def _normalize_diagnostic(line):
        """Add column 1 to path:line:message diagnostics."""
        if re.match(r"^.+?:\d+:\d+:", line):
            return line
        m = re.match(r"^(.+?):(\d+):(.*)$", line)
        return f"{m.group(1)}:{m.group(2)}:1:{m.group(3)}" if m else line

    def _exec_qf_command(self, cmd, source):
        """Run a diagnostic producer and load its merged output into quickfix."""
        if not cmd:
            self.msg = f"{source}: command required"
            return
        import subprocess
        try:
            result = subprocess.run(cmd, shell=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, start_new_session=True)
        except Exception as e:
            self.msg = f"{source}: {e}"
            return
        lines = [self._normalize_diagnostic(ANSI_ESCAPE.sub("", line))
                 for line in result.stdout.splitlines()]
        if not lines:
            self.msg = f"{source}: " + ("success" if result.returncode == 0 else f"exit {result.returncode}")
            return
        self._show_quickfix(lines, source)
        self.msg = f"{source}: exit {result.returncode}, {len(lines)} line(s)"

    def _exec_rg(self, arg):
        """Run ripgrep and capture results in the quickfix buffer."""
        if not arg:
            self.msg = "Usage: rg <pattern> [path]"
            return
        try:
            parts = shlex.split(arg)
        except ValueError as e:
            self.msg = f"rg: {e}"
            return
        context = []
        while parts and parts[0] in ("-A", "-B", "-C"):
            if len(parts) < 2 or not parts[1].isascii() or not parts[1].isdigit():
                self.msg = "rg: context requires a nonnegative integer"
                return
            context.extend(parts[:2])
            del parts[:2]
        if parts and parts[0] == "--":
            parts.pop(0)
        if not parts or len(parts) > 2:
            self.msg = "Usage: rg [-C N | -B N -A N] [--] <pattern> [path]"
            return
        pattern = parts[0]
        path = self._resolve_cmd_path(parts[1]) if len(parts) == 2 else None
        cmd = ["rg", "--no-config", "--no-heading", "--color=never", "--with-filename", "-n", "--column"] + context
        if self.opt_rghidden:
            cmd.append("-H")
        cmd.extend(["--", pattern])
        if path:
            cmd.append(path)
        import subprocess
        try:
            result = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=10, cwd=os.getcwd()
            )
        except FileNotFoundError:
            self.msg = "rg: command not found"
            return
        except Exception as e:
            self.msg = f"rg: {e}"
            return
        output = result.stdout if result.returncode in (0, 1) else result.stdout + result.stderr
        lines = output.splitlines()
        if not lines:
            self.msg = "rg: no matches"
            return
        self._show_quickfix(lines, "rg")

    def _show_quickfix(self, lines, source):
        """Replace the quickfix buffer with lines and make it current."""
        self.quickfix_cwd = os.getcwd()
        if self.quickfix_state in self.buffers:
            bs = self.quickfix_state
            bs.buf.lines = lines
            bs.buf.dirty = False
            bs.cx = bs.cy = bs.scroll = bs.wrap_skip = 0
            self._switch_buffer(self.buffers.index(bs))
            self.cx = self.cy = self.scroll = self._wrap_skip = 0
        else:
            bs = BufferState()
            bs.buf.path = "[quickfix]"
            bs.buf.lines = lines
            bs.buf.dirty = False
            self.quickfix_state = bs
            self._add_buffer(bs)
        self.msg = f"{source}: {len(lines)} line(s)"
        self._clamp_cursor()
        self._ensure_scroll()

    def _exec_rgf(self, arg):
        """Launch an fzf-backed live ripgrep picker into quickfix."""
        try:
            parts = shlex.split(arg or "")
        except ValueError as e:
            self.msg = f"rgf: {e}"
            return
        if len(parts) > 1:
            self.msg = "Usage: rgf [path]"
            return
        if not shutil.which("fzf"):
            self.msg = "fzf: command not found"
            return
        if not shutil.which("rg"):
            self.msg = "rg: command not found"
            return
        path = self._resolve_cmd_path(parts[0]) if parts else os.getcwd()
        rg_cmd = "rg --line-number --column --no-heading --color=always"
        if self.opt_rghidden:
            rg_cmd += " -H"
        reload_cmd = f"{rg_cmd} -- {{q}} {shlex.quote(path)} || true"
        cmd = ["fzf", "--ansi", "--phony", "--disabled", "--multi",
               "--bind", f"change:reload:{reload_cmd}",
               "--bind", f"start:reload:{reload_cmd}",
               "--bind", "enter:select-all+accept"]
        import subprocess
        self.term.suspend_restore()
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except Exception as e:
            self.msg = f"rgf: {e}"
            return
        finally:
            self.term.enter_raw()
        if result.returncode not in (0, 1, 130):
            self.msg = f"fzf: exited {result.returncode}"
            return
        lines = [ANSI_ESCAPE.sub("", line) for line in result.stdout.splitlines() if line]
        if not lines:
            self.msg = "rgf cancelled"
            return
        self._show_quickfix(lines, "rgf")

    @staticmethod
    def _quickfix_location(line):
        m = re.match(r"^(.+?):(\d+):(\d+):", line)
        return (m.group(1), int(m.group(2)), int(m.group(3))) if m and m.group(1) else None

    def _edit_path_under_cursor(self):
        """Open a bare or quoted path, without invoking a shell."""
        line = self.buf.lines[self.cy]
        for match in re.finditer(r'''"[^"]*"|'[^']*'|[^\s"']+''', line):
            if match.start() <= self.cx < match.end():
                raw = match.group()
                if raw[0] in "\"'":
                    raw = raw[1:-1]
                break
        else:
            self.msg = "No path under cursor"
            return
        variable = r'\$(?:([A-Za-z_][A-Za-z_0-9]*)|\{([A-Za-z_][A-Za-z_0-9]*)\})'
        if "$" in re.sub(variable, "", raw) or "`" in raw:
            self.msg = "Unsupported path expansion"
            return
        names = [a or b for a, b in re.findall(variable, raw)]
        missing = next((name for name in names if name not in os.environ), None)
        if missing is not None:
            self.msg = f"Undefined environment variable: {missing}"
            return
        path = re.sub(variable, lambda m: os.environ[m[1] or m[2]], os.path.expanduser(raw))
        if os.path.isdir(path):
            directory = os.path.abspath(path).rstrip(os.sep) + os.sep
            self.mode = Mode.COMMAND
            self.cmd = "edit " + directory
            self.cmd_cx = len(self.cmd)
            self._start_completion()
            return
        if not path or not os.path.isfile(path):
            self.msg = f'Not an existing file: "{path}"'
            return
        self._goto_file_location(path)

    @staticmethod
    def _mru_path():
        root = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        return os.path.join(root, "vigor", "mru")

    def _mru_entries(self):
        try:
            with open(self._mru_path()) as f:
                entries = dict.fromkeys(f.read().splitlines())
        except (OSError, UnicodeError):
            return []
        return [p for p in entries if os.path.isabs(p) and os.path.isfile(p)][:100]

    def _remember_file(self, path):
        if not path or not os.path.isfile(path):
            return
        path = os.path.abspath(path)
        help_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vighelp")
        if path in (help_path, self._vigfiles_path(), os.path.abspath(self._mru_path())) or "\n" in path or "\r" in path:
            return
        entries = [path] + [p for p in self._mru_entries() if p != path]
        target = self._mru_path()
        temporary = target + f".{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write("\n".join(entries[:100]) + "\n")
            os.replace(temporary, target)
        except OSError as e:
            self.msg = f"Cannot save MRU: {e}"
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass

    def _show_mru(self):
        entries = self._mru_entries()
        if self.mru_state in self.buffers:
            self._switch_buffer(self.buffers.index(self.mru_state))
        else:
            self.mru_state = BufferState()
            self._add_buffer(self.mru_state)
        self.buf.lines = entries or [""]
        self.buf.dirty = False
        self.mru_state.readonly = True
        self.cy = self.cx = self.scroll = self._wrap_skip = 0
        self.mode = Mode.NORMAL
        self.msg = "MRU: Enter or <space>o opens a file" if entries else "No recent files"

    def _open_mru_line(self):
        path = self.buf.lines[self.cy]
        if not os.path.isfile(path):
            self.msg = "MRU file no longer exists" if path else "No recent files"
            return
        self._goto_file_location(path)

    def _in_vigfiles_buffer(self):
        return bool(self.buf.path and os.path.abspath(self.buf.path) == self._vigfiles_path())

    def _open_vigfiles_line(self):
        raw = self.buf.lines[self.cy].strip()
        if not raw or raw.startswith("#"):
            self.msg = "No vigfiles entry"
            return
        path = os.path.expandvars(os.path.expanduser(raw))
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(self._vigfiles_path()), path)
        existed = os.path.exists(path)
        if self._goto_file_location(path):
            if not existed:
                self.msg = f'New file from vigfiles: "{os.path.abspath(path)}"'

    def _open_quickfix_location(self):
        if self.buffers[self.buf_idx] is self.mru_state:
            self._open_mru_line()
            return
        """Open the file:line:column location under the cursor, if present."""
        location = self._quickfix_location(self.buf.lines[self.cy])
        if not location:
            if self._in_vigfiles_buffer():
                self._open_vigfiles_line()
            else:
                self.msg = "No quickfix location"
            return
        text = self.buf.lines[self.cy]
        path, line, col = location
        base = self.quickfix_cwd if self.buffers[self.buf_idx] is self.quickfix_state else os.getcwd()
        if self._goto_file_location(path if os.path.isabs(path) else os.path.join(base, path), line, col):
            self.msg = text

    def _quickfix_step(self, delta):
        """Open the next or previous valid location in the remembered quickfix."""
        if self.quickfix_state not in self.buffers:
            self.msg = "No quickfix buffer"
            return
        qf = self.quickfix_state
        current = self.cy if self.buffers[self.buf_idx] is qf else qf.cy
        target = current + delta
        while 0 <= target < len(qf.buf.lines):
            if self._quickfix_location(qf.buf.lines[target]):
                self._switch_buffer(self.buffers.index(qf))
                self.cy, self.cx = target, 0
                self._ensure_scroll()
                self._open_quickfix_location()
                return
            target += delta
        self.msg = "No next quickfix item" if delta > 0 else "No previous quickfix item"

    @staticmethod
    def _run_shell(cmd, input="", timeout=10, cancel_fd=None):
        """Capture noninteractive commands without exposing the editor's tty."""
        import signal
        import subprocess
        import select
        import time
        deadline = time.monotonic() + timeout
        with subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as proc:
            try:
                while True:
                    if cancel_fd is not None and select.select([cancel_fd], [], [], 0)[0]:
                        if b"\x03" in os.read(cancel_fd, 4096):
                            raise InterruptedError("Shell command cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    try:
                        stdout, stderr = proc.communicate(input, timeout=min(0.05, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        input = None  # communicate retains pending input across retries
            except BaseException:
                # Killing only the shell can leave descendants alive, holding
                # pipes open or competing with the editor for terminal input.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                raise
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

    def _exec_bang(self, arg):
        """Run a shell command and show compact output in the message bar."""
        if arg:
            try:
                result = self._run_shell(arg, timeout=self.opt_shelltimeout, cancel_fd=self.term.fd)
                output = result.stdout + result.stderr
                if output.strip():
                    lines = output.replace("\r\n", "\n").replace("\r", "\n").splitlines()
                    self.msg = " | ".join(line for line in lines if line)[:200]
                else:
                    self.msg = "(no output)"
            except Exception as e:
                self.msg = str(e)
        else:
            self.msg = "No command given"

    def _exec_read(self, arg):
        """Handle :read [file] and :read ![command]."""
        if self._readonly_blocked():
            return
        if not arg:
            self.msg = "Argument required"
            return
        arg = arg.strip()
        if arg.startswith("!"):
            # :read !command — insert command output below cursor
            shell_cmd = arg[1:].strip()
            if not shell_cmd:
                self.msg = "No command given"
                return
            try:
                result = self._run_shell(shell_cmd, timeout=self.opt_shelltimeout, cancel_fd=self.term.fd)
                output = result.stdout
                if output:
                    self._snapshot()
                    lines = output.splitlines()
                    for i, line in enumerate(lines):
                        self.buf.lines.insert(self.cy + 1 + i, line)
                    self.cy += 1
                    self.cx = 0
                    self.buf.dirty = True
                    self.msg = f"{len(lines)} line(s) inserted"
                else:
                    self.msg = "(no output)"
            except Exception as e:
                self.msg = str(e)
        else:
            # :read file — insert file contents below cursor
            try:
                with open(self._resolve_cmd_path(arg), "r") as f:
                    content = f.read()
                self._snapshot()
                lines = content.splitlines()
                if not lines:
                    lines = [""]
                for i, line in enumerate(lines):
                    self.buf.lines.insert(self.cy + 1 + i, line)
                self.cy += 1
                self.cx = 0
                self.buf.dirty = True
                self.msg = f"{len(lines)} line(s) inserted"
            except FileNotFoundError:
                self.msg = f"Can't open \"{arg}\""
            except Exception as e:
                self.msg = str(e)

    def _set_mouse(self):
        term = getattr(self, "term", None)
        if term:
            term.set_mouse(self.opt_mouse)

    def _edit_config_file(self):
        path = self._loaded_config_path
        if not path or not os.path.exists(path):
            self.msg = "No loaded config file"
            return
        try:
            self._add_buffer(BufferState(path))
        except OSError as e:
            self.msg = f'Cannot edit "{path}": {e.strerror or str(e)}'
        else:
            self.msg = f'"{path}"'

    @staticmethod
    def _format_setting(name, kind, value):
        return (name if value else "no" + name) if kind == "bool" else f"{name}={value}"

    def _show_settings(self, all_options):
        """Open a read-only snapshot, capturing values before changing buffers."""
        lines = ["# All current settings" if all_options else "# Settings differing from built-in defaults"]
        for name, (kind, attr, default, _, _) in OPTIONS.items():
            value = getattr(self, attr)
            if all_options or value != default:
                lines.append("set " + self._format_setting(name, kind, value))
        readonly = self.buffers[self.buf_idx].readonly
        if all_options or readonly:
            lines.append("set " + self._format_setting("readonly", "bool", readonly))
        if len(lines) == 1:
            lines.append("# All settings match built-in defaults")
        bs = BufferState()
        bs.buf.lines = lines
        self._add_buffer(bs)
        bs.readonly = True
        self.msg = "Settings snapshot; :q closes"

    def _set_query_value(self, name, kind, attr):
        if name == "readonly":
            self.msg = "readonly" if self.buffers[self.buf_idx].readonly else "noreadonly"
            return
        value = getattr(self, attr)
        self.msg = self._format_setting(name, kind, value)

    def _exec_set(self, arg):
        """Handle :set <option> commands from the declarative option table."""
        if not arg:
            self.msg = "Argument required"
            return False
        opt = arg.strip()
        if opt.endswith("?"):
            qname = opt[:-1]
            if qname == "readonly":
                self._set_query_value(qname, "bool", "")
                return True
            spec = OPTIONS.get(qname)
            if not spec:
                self.msg = f"Unknown option: {qname}"
                return False
            self._set_query_value(qname, spec[0], spec[1])
            return True
        if opt in ("readonly", "noreadonly"):
            self.buffers[self.buf_idx].readonly = opt == "readonly"
            self.buffers[self.buf_idx].readonly_warned = False
            self.msg = "readonly on" if opt == "readonly" else "readonly off"
            return True
        if opt in ("wrapcol", "textwidth"):
            opt = f"{opt}={self._cursor_display_col() + 1}"
        name, sep, raw = opt.partition("=")
        enabled = True
        spec = OPTIONS.get(name)
        if not spec and not sep and name.startswith("no"):
            name, enabled = name[2:], False
            spec = OPTIONS.get(name)
        if not spec or (spec[0] == "bool") != (not sep):
            self.msg = f"Unknown option: {opt}"
            return False
        kind, attr, _, valid, hook = spec
        if kind == "bool":
            value = enabled
        elif kind == "str":
            value = raw
        elif kind == "path":
            if not raw:
                self.msg = f"{name} requires auto, file, or a path"
                return False
            value = raw if raw in ("auto", "file") else os.path.abspath(os.path.expanduser(raw))
        elif kind == "enum":
            if raw not in valid:
                self.msg = f"{name} must be {', '.join(valid[:-1])}, or {valid[-1]}"
                return False
            value = raw
        else:
            try:
                value = int(raw)
                low, high = valid
                if value < low or high is not None and value > high:
                    raise ValueError
            except ValueError:
                limit = f">= {valid[0]}" if valid[1] is None else f"{valid[0]}..{valid[1]}"
                self.msg = f"{name} must be {limit}"
                return False
        setattr(self, attr, value)
        if hook:
            getattr(self, hook)()
        self.msg = f"{name} {'on' if value else 'off'}" if kind == "bool" else f"{name}={value}"
        return True

    def _exec_substitute(self, m):
        """Execute :[range]s/pat/repl/[g] substitute command."""
        range_spec = m.group("range")
        pattern = m.group("pattern")
        replacement = m.group("replacement")
        flags_str = m.group("flags") or ""

        if range_spec:
            rng = self._parse_filter_range(range_spec)
            if rng is None:
                self.mode = Mode.NORMAL
                return
            start_line, end_line = rng
        else:
            start_line = end_line = self.cy

        try:
            pat = re.compile(pattern)
        except re.error as e:
            self.msg = f"Invalid regex: {e}"
            self.mode = Mode.NORMAL
            return

        global_flag = "g" in flags_str
        changes, total_subs = [], 0
        try:
            for line_idx in range(start_line, end_line + 1):
                line = self.buf.lines[line_idx]
                new_line, count = pat.subn(replacement, line, count=0 if global_flag else 1)
                if "\r" in new_line or "\n" in new_line:
                    self.msg = "CR/LF not allowed in substitute; use :[range]! for multiline changes"
                    self.mode = Mode.NORMAL
                    return
                if count:
                    changes.append((line_idx, new_line))
                    total_subs += count
        except re.error as e:
            self.msg = f"Invalid replacement: {e}"
            self.mode = Mode.NORMAL
            return

        if total_subs:
            if self._readonly_blocked():
                self.mode = Mode.NORMAL
                return
            self._snapshot()
            for line_idx, new_line in changes:
                self.buf.lines[line_idx] = new_line
            self.buf.dirty = True
            self.msg = f"{total_subs} substitution(s)"
        else:
            self.msg = "Pattern not found"
        self.mode = Mode.NORMAL

