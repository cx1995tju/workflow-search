"""Exit actions and the short-lived Neovim reader."""
import json
import os
from pathlib import Path
import shlex
import subprocess as sp
import tempfile


def copy(rows):
    data = '\n'.join(r.text if r.line else r.path for r in rows)
    sp.run(['pbcopy'], input=os.fsencode(data), check=True)


def shell(rows):
    parts = []
    for row in rows:
        name = row.text if row.line else os.path.abspath(row.path)
        quoted = shlex.quote(name)
        # '~', '=' expansion and history expansion are special in interactive zsh.
        if quoted == name and name.startswith('='):
            quoted = "'" + name + "'"
        parts.append(quoted)
    text = ' '.join(parts)
    out = os.environ.get('SEARCH_ZLE_OUT')
    if out:
        Path(out).write_bytes(os.fsencode(text))
    else:
        print(text)


def agent(rows):
    # The agent gets a context file, never a shell command made from result text.
    with tempfile.TemporaryDirectory(prefix='search-agent-') as d:
        context = Path(d) / 'results.txt'
        context.write_bytes(os.fsencode('\n'.join(r.label() for r in rows) + '\n'))
        argv = shlex.split(os.getenv('SEARCH_AGENT', 'codex'))
        if not argv:
            raise ValueError('SEARCH_AGENT is empty')
        argv = [word.replace('{file}', str(context)) for word in argv]
        print('Search context: $SEARCH_CONTEXT = ' + str(context), flush=True)
        sp.run(argv, env=dict(os.environ, SEARCH_CONTEXT=str(context)), check=True)


def read(rows, index):
    editor = Path.home() / 'usr/nvim/bin/nvim'
    cmd = shlex.split(os.getenv('SEARCH_NVIM', '')) or [str(editor) if editor.is_file() else 'nvim']
    with tempfile.TemporaryDirectory(prefix='search-reader-') as d:
        files, pos = Path(d) / 'items.json', Path(d) / 'index'
        files.write_text(json.dumps([(os.path.abspath(r.path), r.line) for r in rows]))
        env = dict(os.environ, SEARCH_READ_LIST=str(files), SEARCH_READ_INDEX=str(index + 1),
                   SEARCH_READ_POSITION=str(pos), SEARCH_READER=str(Path(__file__).with_name('read.lua')))
        sp.run(cmd + ['-c', 'lua dofile(vim.env.SEARCH_READER)'], env=env, check=True)
        return int(pos.read_text()) - 1 if pos.exists() else index
