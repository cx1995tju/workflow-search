"""Terminal UI. Only session history and the current search live in this process."""
from concurrent.futures import ThreadPoolExecutor
import curses as c
from dataclasses import dataclass, field
import os
import subprocess
import time
import unicodedata

import actions
import engine as e


@dataclass
class State:
    scope: tuple
    target: str
    mode: str
    query: str = ''
    results: tuple = ()
    selected: set = field(default_factory=set)
    pos: int = 0
    top: int = 0
    partial: tuple = ()
    command: str = ''
    filters: str = ''
    seed_partial: tuple = ()
    error: str = ''
    # At most one bounded line pool in a content search, reused while typing.
    fuzzy_pool: object = None

    def inputs(self):
        if self.selected:
            return tuple(self.results[i] for i in sorted(self.selected))
        return self.results

    def next(self, convert):
        rows, target, mode = self.inputs(), self.target, self.mode
        if convert:
            if target == 'File':
                target, mode = 'Content', 'Literal'
            else:
                rows, target, mode = e.collect(rows), 'File', 'Fuzzy'
        return State(rows, target, mode, seed_partial=self.partial)


def evaluate(job, opt, state):
    query, mode, rows = state.query, state.mode, state.scope
    pool = state.fuzzy_pool
    if state.target == 'Content' and mode == 'Fuzzy' and rows and not rows[0].line:
        if pool is None:
            lines = e.scan(job, rows, [[]], mode, opt)
            pool = (lines, tuple(job.partial))
        else:
            job.partial.update(pool[1])
            job.commands.append('Line Set')
        rows = pool[0]
    result = e.search(job, opt, rows, state.target, mode, query)
    return result, pool


def printable(text):
    return ''.join(ch if ch.isprintable() else ' ' for ch in text.expandtabs(4))


def clip(text, width):
    if width <= 0:
        return '', 0
    used = 0
    for i, char in enumerate(text):
        cells = 0 if unicodedata.combining(char) else (2 if unicodedata.east_asian_width(char) in 'WF' else 1)
        if used + cells > width:
            return text[:i], used
        used += cells
    return text, used


def preview(row, offset, height):
    if os.path.isdir(row.path):
        return ['[directory]']
    if not os.path.isfile(row.path):
        return ['[not a regular file]']
    start = max(1, max(1, row.line - height // 2) + offset)
    out = []
    with open(row.path, 'rb') as f:
        if b'\0' in f.read(4096):
            return ['[binary]']
        if os.fstat(f.fileno()).st_size > e.FILE_LIMIT:
            return ['[preview skipped: >10 MiB]']
        f.seek(0)
        for n, line in enumerate(f, 1):
            if n >= start:
                out.append(f'{n:5} ' + line[:4096].decode(errors='replace').rstrip())
                if len(out) == height:
                    break
    return out


def count(rows):
    return f'{len(rows)} ' + ('lines' if rows and rows[0].line else 'files')


class UI:
    def __init__(self, screen, opt, piped, executor):
        self.win, self.opt, self.piped, self.executor = screen, opt, piped, executor
        self.history = [State((), opt.target, opt.mode, opt.query)]
        self.index = 0
        self.insert, self.help, self.show_preview = True, False, not opt.no_preview
        self.caret, self.offset = len(opt.query), 0
        self.message = self.enum_cmd = self.options = ''
        self.cached_preview = None
        self.accent, self.highlight = c.A_BOLD, c.A_REVERSE
        if c.has_colors() and c.COLORS >= 8:
            c.use_default_colors()
            c.init_pair(1, c.COLOR_CYAN, -1)
            c.init_pair(2, c.COLOR_BLACK, c.COLOR_CYAN)
            self.accent |= c.color_pair(1)
            self.highlight = c.color_pair(2) | c.A_BOLD
        self.go = False
        self.queued = None
        self.pending = self.deadline = None
        self.exit_action = None
        self.options = ', '.join(name for flag, name in [
            (opt.hidden, 'hidden'), (opt.no_ignore, 'no-ignore'), (opt.follow, 'follow'),
            (opt.max_depth is not None, 'depth=' + str(opt.max_depth)), (opt.case != 'smart', opt.case)] if flag)
        self.refresh()

    @property
    def state(self):
        return self.history[self.index]

    def cancel(self):
        if self.pending:
            job, future, _ = self.pending
            job.cancel()
            future.cancel()
        self.pending = self.deadline = None

    def refresh(self):
        self.cancel()
        job = e.Job()
        future = self.executor.submit(e.enumerate_files, job, self.opt, self.piped)
        self.pending = job, future, True

    def changed(self, delay=.06):
        s = self.state
        self.queued = None
        self.message = ''
        s.selected.clear()
        s.pos = s.top = self.offset = 0
        s.results, s.error, s.filters, s.command = (), '', '', ''
        if self.pending and self.pending[2]:
            return
        self.cancel()
        self.deadline = time.monotonic() + delay

    def poll(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.deadline = None
            job = e.Job()
            self.pending = job, self.executor.submit(evaluate, job, self.opt, self.state), False
        if not self.pending or not self.pending[1].done():
            return False
        job, future, enumerating = self.pending
        self.pending = None
        s = self.state
        try:
            if enumerating:
                rows = future.result()
                self.enum_cmd = ' | '.join(job.commands)
                self.history = [State(rows, s.target, s.mode, s.query, seed_partial=tuple(job.partial))]
                self.index = 0
                self.changed(0)
            else:
                s.results, s.fuzzy_pool = future.result()
                s.partial = tuple(sorted(set(s.seed_partial) | job.partial))
                s.command = ' | '.join(job.commands)
                s.filters = ' '.join(job.filters)
        except (ValueError, OSError) as exc:
            s.error = str(exc)
        return True

    def move(self, pos):
        self.state.pos = max(0, min(pos, len(self.state.results) - 1))
        self.offset = 0

    def navigate(self, delta):
        index = self.index + delta
        if 0 <= index < len(self.history):
            self.index, self.offset = index, 0
            self.caret = len(self.state.query)
            self.cached_preview = None

    def child(self, convert):
        if not self.state.results:
            return
        new = self.state.next(convert)
        self.index += 1
        self.history[self.index:] = [new]
        self.caret = 0
        self.insert = True
        self.changed(0)

    def read(self):
        s = self.state
        rows = s.inputs()
        ids = sorted(s.selected) if s.selected else range(len(rows))
        pos = ids.index(s.pos) if s.pos in ids else 0
        c.def_prog_mode()
        c.endwin()
        try:
            self.move(ids[actions.read(rows, pos)])
        finally:
            c.reset_prog_mode()
            self.win.clear()
            self.cached_preview = None

    def handle(self, k):
        s = self.state
        self.message = ''
        if k == '\x03':
            return False
        if k == c.KEY_RESIZE:
            return True
        if self.help:
            self.help = False
            return True
        if not self.insert and k in ('q', '\x1b'):
            return False
        if k == '\x1b':
            self.queued = None
            self.insert = self.go = False
        elif not self.insert and (k == '?' or (self.go and k == 'h')):
            self.help = 'quick' if k == 'h' else 'full'
        elif not self.insert and k == 'i':
            self.queued = None
            self.insert = True
            self.caret = len(s.query)
        elif not self.insert and k == 'p':
            self.show_preview = not self.show_preview
        elif not self.insert and k == 'R':
            self.refresh()
        elif k == '\x12':
            s.mode = e.MODES[(e.MODES.index(s.mode) + 1) % len(e.MODES)]
            self.changed()
        elif k in ('\x0e', '\x10'):
            if s.results:
                row = s.results[s.pos]
                minimum = 1 - max(1, row.line - (self.win.getmaxyx()[0]-6) // 2)
                self.offset = max(minimum, self.offset + (3 if k == '\x0e' else -3))
        elif k in (c.KEY_DOWN, '\n') or (not self.insert and k == 'j'):
            self.move(s.pos + 1)
        elif k in (c.KEY_UP, '\x0b') or (not self.insert and k == 'k'):
            self.move(s.pos - 1)
        elif k in (c.KEY_NPAGE, c.KEY_PPAGE):
            self.move(s.pos + (1 if k == c.KEY_NPAGE else -1) * max(1, self.win.getmaxyx()[0]-7))
        elif self.insert and k not in ('\r', c.KEY_ENTER):
            self.input(k)
        elif self.pending or self.deadline is not None:
            if k in ('\r', c.KEY_ENTER, 's', 'S', '/', 'c', 'H', 'L'):
                self.queued = k
        elif k in ('H', 'L'):
            self.navigate(-1 if k == 'H' else 1)
        elif k in ('/', 'c'):
            self.child(k == 'c')
        elif k == 'G' or (self.go and k == 'g'):
            self.move(len(s.results) - 1 if k == 'G' else 0)
        elif s.results:
            if k == 's':
                s.selected.symmetric_difference_update([s.pos])
                self.move(s.pos + 1)
            elif k == 'S':
                if len(s.selected) == len(s.results):
                    s.selected.clear()
                else:
                    s.selected = set(range(len(s.results)))
            elif k in ('\r', c.KEY_ENTER):
                self.read()
            elif k == 'y':
                actions.copy(s.inputs())
                self.message = 'Copied'
            elif k in ('!', 'a'):
                self.exit_action = k
                return False
        self.go = not self.insert and not self.go and k == 'g'
        return True

    def input(self, k):
        s, i = self.state, self.caret
        text = s.query
        if k in (c.KEY_BACKSPACE, '\x7f', '\b') and i:
            text, i = text[:i-1] + text[i:], i-1
        elif k == c.KEY_DC:
            text = text[:i] + text[i+1:]
        elif k == '\x15':
            text, i = '', 0
        elif k in (c.KEY_LEFT, '\x02'):
            i = max(0, i-1)
        elif k in (c.KEY_RIGHT, '\x06'):
            i = min(len(text), i+1)
        elif k in (c.KEY_HOME, '\x01'):
            i = 0
        elif k in (c.KEY_END, '\x05'):
            i = len(text)
        elif isinstance(k, str) and k.isprintable():
            text, i = text[:i] + k + text[i:], i+1
        self.caret = i
        if text != s.query:
            s.query = text
            self.changed(.10 if s.target == 'Content' else .04)

    def draw(self):
        w = self.win
        h, width = w.getmaxyx()
        s = self.state
        w.erase()
        def put(y, x, text, attr=0, limit=None):
            if y < h and x < width-1:
                text = clip(printable(text), min(width-x-1, limit or width))[0]
                try:
                    w.addstr(y, x, text, attr)
                except c.error:
                    pass
        if self.help == 'quick':
            target = 'lines' if s.target == 'File' else 'files'
            lines = [
                f'SEARCH   /   {s.target} · {s.mode}   /   {len(s.selected)} selected',
                'Mode     i edit   Esc / q quit',
                'Move     j/k next / previous   gg/G first / last',
                'Select   s toggle + advance    S all / none',
                'Preview  p toggle   Ctrl-N/P scroll',
                'Read     Enter open   ]q/[q navigate   q resume',
                f'Scope    / refine   c convert to {target}   H/L history',
                'Actions  y copy   ! shell   a agent',
                'Any key closes help. Use ? for details.',
            ]
        elif self.help:
            lines = [
                'SEARCH   /   Key bindings and query syntax', '',
                'i      Edit query          Esc       Normal / quit',
                'j/k    Next / previous     gg/G      First / last',
                's      Toggle and advance  S         Select all / clear all',
                'gh     Quick reference     Ctrl-R    Change match mode',
                '/      Refine results      c         Files ↔ lines',
                'H/L    Back / forward      R         Refresh from root',
                'p      Toggle preview      Ctrl-N/P  Scroll preview',
                'Enter  Read in Neovim      ]q [q q   Next / previous / resume',
                'y      Copy                ! / a     Shell / agent',
                'q      Quit                Ctrl-U    Clear input', '',
                'space  AND    |  OR    !  NOT    "..."  Phrase',
                'name:  path:  ext:  type:f/d/l  size:>10M  mtime:<7d  atime:<2h',
                'Regex mode uses the entire query. Any key closes help.',
            ]
        if self.help:
            for y, line in enumerate(lines):
                put(y, 1, line, c.A_BOLD if not y else 0)
            w.refresh()
            return
        if h < 9 or width < 35:
            put(0, 0, 'Enlarge terminal or Ctrl-C to quit')
            w.refresh()
            return
        crumbs = [os.getcwd() if self.piped is None else 'stdin']
        for n, node in enumerate(self.history):
            label = node.query or '*'
            label = label if len(label) < 18 else label[:16] + '…'
            crumbs.append(('[' + label + ']') if n == self.index else label)
        trail = ' › '.join(crumbs)
        if len(trail) > width - 11:
            trail = '…' + trail[-(width-12):]
        put(0, 0, 'History   ' + trail, self.accent)
        put(1, 0, 'Scope     ' + count(s.scope) + '   →   ' + s.target + ' · ' + s.mode +
            ('    ' + self.options if self.options else ''))
        cmd = s.command or ('in-memory' if self.index else self.enum_cmd)
        if s.command and self.index == 0:
            cmd = self.enum_cmd.split(' ')[0] + ' → ' + cmd
        put(2, 0, 'Command   ' + cmd.replace('\t', r'\t'), c.A_DIM)
        put(3, 0, 'Filter    ' + (s.filters or '—'))
        prefix = 'INSERT > ' if self.insert else 'NORMAL > '
        head = s.query[:self.caret]
        while head and len(clip(head, width-len(prefix)-3)[0]) < len(head):
            head = head[1:]
        put(4, 0, prefix + head + s.query[self.caret:], self.accent)
        height = h - 6
        split = width // 2 if self.show_preview and width >= 72 else width
        s.top = max(0, min(s.top, s.pos))
        if s.pos >= s.top + height:
            s.top = s.pos - height + 1
        for y, r in enumerate(s.results[s.top:s.top+height], 5):
            i = y-5+s.top
            label = ('* ' if i in s.selected else '  ') + r.label()
            if i == s.pos:
                label = label.ljust(split-2)
            put(y, 0, label, self.highlight if i == s.pos else (self.accent if i in s.selected else 0), split-1)
        if s.results and split < width:
            row = s.results[s.pos]
            key = (row, self.offset, height)
            if not self.cached_preview or key != self.cached_preview[0]:
                try:
                    lines = preview(*key)
                except OSError as exc:
                    lines = [str(exc)]
                self.cached_preview = (key, lines)
            for i in range(height):
                line = self.cached_preview[1][i] if i < len(self.cached_preview[1]) else ''
                put(5+i, split, '│ ' + line, c.A_BOLD if row.line and line.startswith(f'{row.line:5} ') else 0)
        status = f'{len(s.results)} {"lines" if s.target == "Content" else "files"}'
        if s.results and s.target == 'Content':
            total = len({r.path for r in s.results})
            status += f' in {total} ' + ('file' if total == 1 else 'files')
        if not s.results and not self.pending and self.deadline is None:
            put(6, 2, 'No matches', c.A_DIM)
        if s.partial:
            status = 'Partial (' + ', '.join(s.partial) + ')   ' + status
        status += f'   {len(s.selected)} selected   History {self.index+1}/{len(self.history)}   gh quick   ? help'
        if self.pending or self.deadline is not None:
            status = 'Searching…'
        put(h-1, 0, s.error or self.message or status, c.A_REVERSE)
        try:
            c.curs_set(int(self.insert))
        except c.error:
            pass
        w.move(4, len(prefix) + clip(head, width)[1])
        w.refresh()

    def loop(self):
        c.nonl()
        c.set_escdelay(30)
        self.win.timeout(40)
        dirty = True
        try:
            while True:
                if self.poll() or dirty:
                    self.draw()
                    dirty = False
                if self.queued and not self.pending and self.deadline is None:
                    key, self.queued = self.queued, None
                else:
                    try:
                        key = self.win.get_wch()
                    except c.error:
                        continue
                try:
                    if not self.handle(key):
                        break
                except (ValueError, OSError, subprocess.CalledProcessError) as exc:
                    self.message = str(exc)
                dirty = True
        finally:
            self.cancel()
        return self.exit_action, self.state.inputs() if self.exit_action else ()


def run(opt, piped):
    with ThreadPoolExecutor(max_workers=1) as worker:
        action, rows = c.wrapper(lambda w: UI(w, opt, piped, worker).loop())
    if action == '!':
        actions.shell(rows)
    elif action == 'a':
        actions.agent(rows)
    return 0
