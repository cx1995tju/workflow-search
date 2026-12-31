import os
import pty
import select
import shutil
import signal
import struct
import subprocess as sp
import tempfile
import termios
import time
import unittest
import fcntl
from pathlib import Path
from types import SimpleNamespace

import engine as e
import ui

ROOT = Path(__file__).resolve().parent
SEARCH = str(ROOT / 'search')


class Terminal:
    def __init__(self, args, cwd, env):
        self.pid, self.fd = pty.fork()
        if not self.pid:
            os.chdir(cwd)
            os.environ.update(env, TERM='xterm-256color', NVIM_LOG_FILE='/dev/null')
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', 28, 128, 0, 0))
            os.execvp(args[0], args)
        self.output = b''

    def read(self, duration=.3, wait_for=None):
        start = len(self.output)
        end = time.monotonic() + duration
        while time.monotonic() < end:
            if not select.select([self.fd], [], [], max(0, end-time.monotonic()))[0]:
                break
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self.output += chunk
            if wait_for and wait_for in self.output[start:]:
                break
        return self.output[start:]

    def press(self, data, delay=.27):
        os.write(self.fd, data)
        return self.read(delay)

    def close(self):
        if not os.waitpid(self.pid, os.WNOHANG)[0]:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)


class SearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = d = Path(tmp.name)
        (d/'Network').mkdir()
        (d/'Network'/'rdma notes.org').write_text('Receive CNP\nECN\nSend CNP\n')
        (d/'Network'/'other.org').write_text('timeout\nReceive TCP\n')
        (d/'中文.md').write_text('网络 说明\n')
        (d/'ignored.org').write_text('timeout\n')
        (d/'.gitignore').write_text('ignored.org\n')
        (d/'.hide').write_text('hidden\n')
        (d/'a:1.txt').write_text('one\ntwo\nthree\n')
        (d/'link').symlink_to('Network')

    def cli(self, *args, data=None, status=0):
        r = sp.run([SEARCH, '--print', *args], cwd=self.base, stdout=sp.PIPE,
                   stderr=sp.PIPE, stdin=sp.DEVNULL if data is None else None, input=data)
        self.assertEqual(r.returncode, status, (r.stdout[:100], r.stderr))
        return r.stdout.decode().splitlines()

    def test_filters(self):
        self.assertEqual(self.cli('rdm ext:org size:>10 mtime:<1d'), ['Network/rdma notes.org'])
        self.assertEqual(self.cli('name:*notes* !path:archive'), ['Network/rdma notes.org'])
        self.assertEqual(self.cli('name:Network type:d'), ['Network'])
        self.assertEqual(self.cli('type:l'), ['link'])
        self.assertEqual(self.cli('ext:org !other'), ['Network/rdma notes.org'])
        self.assertEqual(self.cli('type:f name:other | ext:md'), ['Network/other.org', '中文.md'])
        self.cli('size:>>2', status=2)
        self.cli('-r', '[', status=2)

    def test_ignore(self):
        self.assertNotIn('ignored.org', self.cli())
        self.assertIn('ignored.org', self.cli('--no-ignore'))
        self.assertNotIn('.hide', self.cli())
        self.assertIn('.hide', self.cli('--hidden'))
        self.assertNotIn('Network/other.org', self.cli('--max-depth', '1'))
        self.assertIn('link/other.org', self.cli('-L'))
        sp.run(['git', 'init', '-q', '--template='], cwd=self.base, check=True)
        sp.run(['git', 'add', 'Network'], cwd=self.base, check=True)
        self.assertNotIn('ignored.org', self.cli())
        self.assertEqual(len(self.cli('--git')), 2)

    def test_pipe_and_filename(self):
        self.assertEqual(self.cli('-0', data=b'a:1.txt\0Network/rdma notes.org\0'),
                         ['a:1.txt', 'Network/rdma notes.org'])
        self.assertEqual(self.cli('-c', 'two', data=b'a:1.txt\n'), ['a:1.txt:2: two'])
        self.assertEqual(self.cli('-c', 'ECN', data=b'Network/rdma notes.org\n'),
                         ['Network/rdma notes.org:2: ECN'])
        self.assertEqual(self.cli(data=b'', status=1), [])
        self.cli('$(touch BAD)', status=1)
        self.assertFalse((self.base/'BAD').exists())

    def test_content(self):
        self.assertEqual(self.cli('-c', '"receive cnp"'), ['Network/rdma notes.org:1: Receive CNP'])
        self.assertEqual(self.cli('-c', 'CNP !send'), ['Network/rdma notes.org:1: Receive CNP'])
        self.assertEqual(len(self.cli('-c', 'TCP | ECN')), 2)
        self.assertEqual(self.cli('-c', '-F', 'rcvcnp'), ['Network/rdma notes.org:1: Receive CNP'])
        self.assertEqual(self.cli('-c', '-r', '^Send.*CNP'), ['Network/rdma notes.org:3: Send CNP'])
        self.assertEqual(self.cli('-c', '网络'), ['中文.md:1: 网络 说明'])
        self.cli('-c', 'RECEIVE', status=1)
        self.assertEqual(len(self.cli('-c', '-i', 'RECEIVE')), 2)
        self.cli('-c', '-r', '[', status=2)

    def test_limits(self):
        (self.base/'many').write_text('HIT\n' * 10005)
        r = sp.run([SEARCH, '--print', '-c', 'HIT'], cwd=self.base, capture_output=True,
                   stdin=sp.DEVNULL, check=True)
        self.assertEqual(len(r.stdout.splitlines()), 10000)
        self.assertIn(b'Partial', r.stderr)

    def test_conversion(self):
        rows = (e.Row('a',1,'x'), e.Row('a',2,'y'), e.Row('b',1,'x'))
        state = ui.State(rows, 'Content', 'Literal', results=rows, selected={0,1})
        self.assertEqual(state.next(True).scope, (e.Row('a'),))
        child = state.next(False)
        self.assertEqual(child.scope, rows[:2])
        self.assertEqual(e.search(e.Job(), SimpleNamespace(case='smart'), child.scope,
                                  'Content', 'Regex', 'y$'), (rows[1],))
        self.assertEqual(state.next(True).next(True).target, 'Content')

    def terminal(self, *args, **env):
        t = Terminal(list(args), self.base, env)
        self.addCleanup(t.close)
        out = t.read(3, b'? help')
        self.assertIn(b'? help', out, out[-400:])
        return t

    def test_preview_and_rapid_input(self):
        t = self.terminal(SEARCH, '--no-preview', 'ext:org')
        self.assertIn(b'key closes help', t.press(b'\x1b?'))
        t.press(b'qp')
        t.press(b'i\x15')
        t.press(b'xyz')
        out = t.press(b'\x15name:notes')
        self.assertIn(b'Receive CNP', out)
        t.press(b'\x1bq')
        self.assertNotIn(b'Traceback', t.output)

    def test_selection_modes(self):
        t = self.terminal(SEARCH, '--no-preview', 'name:note')
        t.press(b's.org')
        self.assertIn(b'NORMAL', t.press(b'\x1b'))
        self.assertIn(b'INSERT', t.press(b'i'))
        t.press(b'\x1b!')
        self.assertIn(b'rdma notes.org', t.output.split(b'\x1b[?1049l')[-1])

    def test_selection_toggle_and_escape(self):
        t = self.terminal(SEARCH, '--no-preview', 'ext:org')
        t.press(b'\x1b')
        t.press(b'sks')
        self.assertIn(b'lines in 2 files', t.press(b'c'))
        self.assertIn(b'NORMAL', t.press(b'\x1b'))
        self.assertIn(b'\x1b[?1049l', t.press(b'\x1b'))

    def test_select_all_and_quick_help(self):
        t = self.terminal(SEARCH, '--no-preview', 'ext:org')
        t.press(b'\x1bsS')
        out = t.press(b'gh')
        self.assertIn(b'2 selected', out)
        self.assertIn(b'convert to lines', out)
        self.assertIn(b'NORMAL', t.press(b'q'))
        t.press(b'S')
        self.assertIn(b'0 selected', t.press(b'gh'))
        t.press(b'\x1b')
        t.press(b's')
        self.assertIn(b'lines in 1 file', t.press(b'c'))
        self.assertIn(b'convert to files', t.press(b'\x1bgh'))
        t.press(b'qq')
        self.assertNotIn(b'Traceback', t.output)

    def test_interaction(self):
        t = self.terminal(SEARCH, '--no-preview', 'ext:org')
        self.assertIn(b'2 files', t.output)
        self.assertIn(b'NORMAL', t.press(b'\x1b'))
        t.press(b's')
        self.assertIn(b'Content', t.press(b'c'))
        self.assertIn(b'lines in 1 file', t.output)
        t.press(b'\x1b')
        t.press(b'H')
        t.press(b'L')
        t.press(b'H')
        t.press(b'/')
        t.press(b'\x1b')
        t.press(b'!')
        self.assertNotIn(b'Traceback', t.output)
        self.assertIn(b'Network/', t.output.split(b'\x1b[?1049l')[-1])

    def test_zsh_return(self):
        script = (f'source "{ROOT}/search.zsh"; '
                  'printf "Network/rdma notes.org\\n" | search; '
                  'read -rz saved; echo "<$saved>"')
        t = self.terminal('/bin/zsh', '-f', '-c', script)
        self.assertIn(b"Network/rdma notes.org'>", t.press(b'\x1b!'))

    def test_agent_context(self):
        t = self.terminal(SEARCH, '-c', 'CNP', SEARCH_AGENT='cat {file}')
        out = t.press(b'\x1ba')
        self.assertIn(b'Search context:', out)
        self.assertIn(b'rdma notes.org:3: Send CNP', out)

    def test_reader(self):
        nvim = shutil.which('nvim')
        if not nvim:
            self.skipTest('requires neovim')
        t = self.terminal(SEARCH, '-c', 'CNP', SEARCH_NVIM=nvim + ' -u NONE -i NONE -n')
        out = t.press(b'\r', .7)
        self.assertIn(b'Search 1/2', out, out[-450:])
        self.assertIn(b'2/2', t.press(b']q'))
        self.assertIn(b'1/2', t.press(b'[q'))
        t.press(b']q')
        os.write(t.fd, b'q')
        resumed = t.read(3, b'? help')
        self.assertIn(b'INSERT', resumed)
        self.assertIn(b'rdma notes.org:3: Send CNP', resumed)
        t.press(b'\x1b')
        t.press(b'q')
        self.assertNotIn(b'Traceback', t.output)


if __name__ == '__main__':
    unittest.main()
