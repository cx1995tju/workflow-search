"""Search operations on immutable file/line sets. No persistent index."""
import base64
import fnmatch
import json
import os
import re
import shlex
import stat
import subprocess as sp
import tempfile
import threading
import time
from typing import NamedTuple

FILE_LIMIT = 10 * 1024**2
LINE_LIMIT = 4096
TEXT_LIMIT = 32 * 1024**2
MATCH_LIMIT = 10000
FUZZY_LIMIT = 100000
FIELDS = {'ext', 'type', 'path', 'name', 'mtime', 'atime', 'size'}
MODES = ('Fuzzy', 'Literal', 'Regex')


class Row(NamedTuple):
    path: str
    line: int = 0
    text: str = ''

    def label(self):
        return f'{self.path}:{self.line}: {self.text}' if self.line else self.path


class Cancelled(Exception):
    pass


class Job:
    """One cancellable evaluation. Never interpolate queries into shell commands."""
    def __init__(self):
        self.cancelled = threading.Event()
        self.proc = None
        self.commands = []
        self.partial = set()
        self.filters = []

    def cancel(self):
        self.cancelled.set()
        p = self.proc
        if p is not None and p.poll() is None:
            p.kill()

    def check(self):
        if self.cancelled.is_set():
            raise Cancelled()

    def start(self, argv, **kwargs):
        self.check()
        env = dict(os.environ, FZF_DEFAULT_OPTS='', FZF_DEFAULT_OPTS_FILE='',
                   RIPGREP_CONFIG_PATH='')
        self.proc = sp.Popen(argv, env=env, stdout=sp.PIPE, **kwargs)
        if self.cancelled.is_set():
            self.proc.kill()
        return self.proc

    def run(self, argv, data=None, ok=(0,)):
        with self.start(argv, stdin=sp.PIPE, stderr=sp.PIPE) as p:
            out, err = p.communicate(data)
        self.check()
        if p.returncode not in ok:
            raise ValueError(err.decode(errors='replace').strip() or f'{argv[0]} failed')
        return out


def nul(items):
    return b''.join(os.fsencode(s) + b'\0' for s in items)


def paths(data):
    return [os.fsdecode(p) for p in data.split(b'\0') if p]


def ignored(job, files, follow):
    # Use git's own precedence and negation rules, including in non-repository trees.
    with tempfile.TemporaryDirectory(prefix='search-ignore-') as tmp:
        cmd = ['git']
        if sp.run(['git', 'rev-parse', '--is-inside-work-tree'], stdout=sp.DEVNULL,
                  stderr=sp.DEVNULL).returncode:
            if not any(f == '.gitignore' or f.endswith('/.gitignore') for f in files):
                return set()
            job.run(['git', 'init', '--bare', '-q', '--template=', tmp])
            cmd += ['--git-dir', tmp, '--work-tree', os.getcwd()]
        # Git refuses descendants of symlinks. Check in-tree targets by
        # their real names, while still honoring the link's own ignore rule.
        check, aliases = files, {}
        if follow:
            check = []
            for f in files:
                job.check()
                real = os.path.relpath(os.path.realpath(f))
                if real == f or os.path.islink(f):
                    check.append(f)
                else:
                    aliases[f] = real
                    if not real.startswith('../'):
                        check.append(real)
        job.commands.append('git check-ignore --no-index -z --stdin')
        skipped = set(paths(job.run(cmd + ['check-ignore', '--no-index', '-z', '--stdin'],
                                    nul(check), (0, 1))))
        for alias, real in aliases.items():
            if real in skipped or os.path.dirname(alias) in skipped:
                skipped.add(alias)
        return skipped


def enumerate_files(job, opt, piped=None):
    if piped is not None:
        job.commands.append('stdin')
        return tuple(Row(p) for p in dict.fromkeys(piped) if p)
    if opt.source != 'find':
        cmd = ['git', 'ls-files', '-z'] if opt.source == 'git' else ['git', 'lfs', 'ls-files', '-n']
        job.commands.append(shlex.join(cmd))
        data = job.run(cmd)
        items = paths(data) if opt.source == 'git' else os.fsdecode(data).splitlines()
        return tuple(Row(p) for p in dict.fromkeys(items)
                     if (opt.hidden or not any(s.startswith('.') for s in p.split('/')))
                     and (opt.max_depth is None or len(p.split('/')) <= opt.max_depth))
    cmd = ['find'] + (['-L'] if opt.follow else []) + ['.', '-mindepth', '1']
    if opt.max_depth is not None:
        cmd.extend(['-maxdepth', str(opt.max_depth)])
    if not opt.hidden:
        cmd.extend(['-name', '.*', '!', '-name', '.gitignore', '-prune', '-o'])
    elif not opt.no_ignore:
        cmd.extend(['-name', '.git', '-prune', '-o'])
    cmd.extend(['(', '-type', 'f', '-o', '-type', 'd', '-o', '-type', 'l', ')', '-print0'])
    job.commands.append(shlex.join(cmd))
    with job.start(cmd, stderr=sp.PIPE) as proc:
        output, err = proc.communicate()
    job.check()
    if proc.returncode:
        if not output:
            raise ValueError(err.decode(errors='replace').strip() or 'find failed')
        job.partial.add('find skipped paths')
    items = [p[2:] for p in paths(output)]
    skip = set() if opt.no_ignore else ignored(job, items, opt.follow)
    return tuple(Row(p) for p in items if p not in skip and
                 (opt.hidden or not os.path.basename(p).startswith('.')))


def collect(rows):
    return tuple(Row(p) for p in dict.fromkeys(r.path for r in rows))


def parse(query, target, mode):
    """Return OR groups of (negated, field, value) terms."""
    if mode == 'Regex':
        return [[(False, '', query)]] if query else [[]]
    groups = [[]]
    for word in shlex.split(query):
        if word == '|':
            if groups[-1]:
                groups.append([])
            continue
        neg = word.startswith('!') and len(word) > 1
        word = word[1:] if neg else word
        key, sep, val = word.partition(':')
        if target == 'File' and sep and key in FIELDS:
            if not val:
                raise ValueError('Incomplete filter: ' + word)
            groups[-1].append((neg, key, val))
        elif word:
            groups[-1].append((neg, '', word))
    return [g for g in groups if g] or [[]]


def sensitive(case, term):
    return case == 'sensitive' or (case == 'smart' and term != term.lower())


def comparison(field, value):
    units = ({'': 1, 'b': 1, 'k': 1024, 'm': 1024**2, 'g': 1024**3}
             if field == 'size' else {'': 86400, 's': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800})
    m = re.fullmatch(r'([<>]=?|=)?(\d+(?:\.\d+)?)([a-z]?)', value.lower())
    if not m or m[3] not in units:
        raise ValueError('Invalid filter: ' + field + ':' + value)
    limit = float(m[2]) * units[m[3]]
    op = m[1] or '='
    return lambda n: {'<': n < limit, '>': n > limit, '<=': n <= limit,
                      '>=': n >= limit, '=': n == limit}[op]


def attribute(key, val, opt):
    if key == 'type':
        if val not in ('f', 'l', 'd'):
            raise ValueError('type: f / d / l')
        test = {'f': stat.S_ISREG, 'd': stat.S_ISDIR, 'l': stat.S_ISLNK}[val]
        return lambda p: test(os.stat(p, follow_symlinks=opt.follow and val != 'l').st_mode)
    if key in ('mtime', 'atime', 'size'):
        check = comparison(key, val)
        now = time.time()
        def match(p):
            info = os.stat(p, follow_symlinks=opt.follow)
            return check(info.st_size if key == 'size' else now - getattr(info, 'st_' + key))
        return match
    fold = not sensitive(opt.case, val)
    needle = val.casefold() if fold else val
    def match(p):
        s = p if key == 'path' else os.path.basename(p)
        if fold:
            s = s.casefold()
        if key == 'ext':
            return s.endswith('.' + needle.lstrip('.'))
        return fnmatch.fnmatchcase(s, needle) if any(c in needle for c in '*?[') else needle in s
    return match


def file_subset(job, rows, group, opt):
    specs = [(n, k, v) for n, k, v in group if k]
    if not specs:
        return rows
    checks = [(neg, attribute(k, v, opt)) for neg, k, v in specs]
    out = []
    for r in rows:
        job.check()
        try:
            if all(check(r.path) != neg for neg, check in checks):
                out.append(r)
        except OSError:
            job.partial.add('inaccessible')
    return out


def case_flag(case):
    return {'smart': '-S', 'sensitive': '-s', 'ignore': '-i'}[case]


def literal_test(word, neg, case):
    if sensitive(case, word):
        return lambda text: (word in text) != neg
    folded = word.casefold()
    return lambda text: (folded in text.casefold()) != neg


def match_rows(job, rows, terms, mode, opt):
    if not terms or not rows:
        return rows
    if mode == 'Literal':
        for neg, _, word in terms:
            predicate = literal_test(word, neg, opt.case)
            rows = [r for r in rows if predicate(r.text if r.line else r.path)]
        return rows
    if mode == 'Regex':
        cmd = ['rg', '--no-config', '--null-data', '--line-number', '--no-heading',
               '--color=never', case_flag(opt.case), '-e', terms[0][2]]
        job.commands.append(shlex.join(cmd))
        data = nul((r.text if r.line else r.path) for r in rows)
        out = job.run(cmd, data, (0, 1))
        return [rows[int(s.split(b':', 1)[0]) - 1] for s in out.split(b'\0') if s]
    # Match only the visible path/body. Index keys preserve duplicate lines and order.
    for neg, _, word in terms:
        if not rows:
            break
        cmd = ['fzf', '--read0', '--print0', '-d', '\t', '-n', '2..', '+x',
               {'smart': '--smart-case', 'sensitive': '+i', 'ignore': '-i'}[opt.case],
               '--filter=' + word]
        job.commands.append(shlex.join(cmd))
        data = nul(f'{i}\t{r.text if r.line else r.path}' for i, r in enumerate(rows))
        out = job.run(cmd, data, (0, 1))
        ids = [int(s.partition(b'\t')[0]) for s in out.split(b'\0') if s]
        if neg:
            omit = set(ids)
            rows = [r for i, r in enumerate(rows) if i not in omit]
        else:
            rows = [rows[i] for i in ids]
    return rows


def batches(rows, job):
    batch, size = [], 0
    for r in rows:
        job.check()
        try:
            info = os.stat(r.path)
        except OSError:
            job.partial.add('inaccessible')
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_size > FILE_LIMIT:
            job.partial.add('file >10 MiB')
            continue
        batch.append(r.path)
        size += len(os.fsencode(r.path)) + 1
        if size > 65536 or len(batch) >= 1000:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


def scan(job, rows, groups, mode, opt):
    """Push a required literal per OR group into rg. Check remaining terms locally."""
    fuzzy = mode == 'Fuzzy'
    pats = [''] if fuzzy else [next((w for neg, _, w in g if not neg), '') for g in groups]
    cmd = ['rg', '--no-config', '--json', '--max-filesize', '10M', case_flag(opt.case)]
    if '' in pats:
        pats = ['^']
    elif mode != 'Regex':
        cmd.append('-F')
        if opt.case == 'smart' and len(pats) > 1:
            cmd[-2] = '-i'
    for pat in dict.fromkeys(pats):
        cmd.extend(['-e', pat])
    job.commands.append(shlex.join(cmd) + ' -- <File Set>')
    checks = [[literal_test(w, n, opt.case) for n, _, w in g] for g in groups]
    found, size = [], 0
    for batch in batches(rows, job):
        with tempfile.TemporaryFile() as err, job.start(cmd + ['--'] + batch, stderr=err) as p:
            try:
                for line in p.stdout:
                    job.check()
                    event = json.loads(line)
                    if event['type'] != 'match':
                        continue
                    data = event['data']
                    raw = data['lines'].get('text')
                    if raw is None:
                        continue
                    text = raw.removesuffix('\n').removesuffix('\r')
                    length = len(text.encode())
                    if length > LINE_LIMIT:
                        job.partial.add('line >4 KiB')
                        continue
                    if mode == 'Literal' and not any(
                        all(check(text) for check in group) for group in checks):
                        continue
                    path = data['path']
                    name = path.get('text') or os.fsdecode(base64.b64decode(path['bytes']))
                    size += length
                    if size > TEXT_LIMIT or len(found) >= (FUZZY_LIMIT if fuzzy else MATCH_LIMIT):
                        job.partial.add('limit')
                        return tuple(found)
                    found.append(Row(name, data['line_number'], text))
                p.wait()
            finally:
                if p.poll() is None:
                    p.kill()
            job.check()
            if p.wait() not in (0, 1):
                err.seek(0)
                message = err.read(2048).decode(errors='replace')
                if 'regex' in message or not message:
                    raise ValueError(message or 'rg failed')
                job.partial.add(message.splitlines()[0])
    return tuple(found)


def search(job, opt, rows, target, mode, query):
    groups = parse(query, target, mode)
    job.filters = [('!' if neg else '') + k + ':' + v for g in groups for neg, k, v in g if k]
    if target == 'Content' and rows and not rows[0].line:
        rows = scan(job, rows, groups, mode, opt)
        if mode != 'Fuzzy':
            return rows
    output = []
    for group in groups:
        subset = file_subset(job, rows, group, opt) if target == 'File' else rows
        output.extend(match_rows(job, subset, [t for t in group if not t[1]], mode, opt))
    return tuple(dict.fromkeys(output)) if len(groups) > 1 else tuple(output)
