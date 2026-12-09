#!/usr/bin/env python3
"""Import one driver folder's history from OpenWiz into a repository made from this template.

    python3 -I tools/import/import-driver.py --source https://github.com/openwizdev/OpenWiz.git \
        --ref refs/heads/main --folder adapters/<name> [--into .] [--onto HEAD] [--branch import/<name>]

It fetches the one ref, rewrites every commit that touched the folder so the folder becomes the
repository root (author, committer, dates and message kept; signatures dropped), and joins that
history onto --onto with one merge commit on a new branch. Nothing outside the folder is carried.
The branch must not exist; nothing else in the repository changes. Exit 0 done, 1 refused, 2 usage.
"""
import argparse
import os
import re
import signal
import subprocess
import sys
import time
import uuid

EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'
IDENT = re.compile(rb'^(author|committer) (.*) <(.*)> (\d+ [+-]\d{4})$')


class Refused(Exception):
    pass


class Git:
    def __init__(self, repo, deadline):
        self.repo, self.deadline = repo, deadline

    def run(self, *args, stdin=b'', env=None, ok=(0,)):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Refused('the import ran out of time (--timeout); nothing was written')
        try:
            r = subprocess.run(['git', '-C', self.repo, *args], input=stdin, capture_output=True,
                               env=env, timeout=left)
        except subprocess.TimeoutExpired:
            raise Refused(f'git {args[0]} ran out of time (--timeout); nothing was written')
        if r.returncode not in ok:
            raise Refused(f'git {args[0]} failed with exit {r.returncode}; nothing was written')
        return r

    def out(self, *args, **kw):
        return self.run(*args, **kw).stdout.decode('utf-8', 'surrogateescape').strip()


def valid_ref(name):
    return subprocess.run(['git', 'check-ref-format', name], capture_output=True).returncode == 0


def parse_args(argv):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    p.add_argument('--source', required=True, help='OpenWiz repository URL or local path')
    p.add_argument('--ref', required=True, help='refs/heads/main, or refs/pull/<N>/head for an open pull request')
    p.add_argument('--folder', required=True, help='the driver folder in the source, e.g. adapters/openclaw')
    p.add_argument('--into', default='.', help='the repository made from the template (default: .)')
    p.add_argument('--onto', default='HEAD', help='the commit to join the history onto (default: HEAD)')
    p.add_argument('--branch', help='the new branch to write (default: import/<folder name>)')
    p.add_argument('--timeout', type=float, default=900, help='total seconds for the whole import (default: 900)')
    a = p.parse_args(argv)
    parts = a.folder.split('/')
    if not a.folder or a.folder.startswith(('/', '-')) or any(x in ('', '.', '..') for x in parts):
        p.error('--folder must be a relative path inside the source, like adapters/<name>')
    for name in ('source', 'ref', 'onto'):
        if not getattr(a, name) or getattr(a, name).startswith('-'):
            p.error(f'--{name} must not be empty or start with -')
    if not a.ref.startswith('refs/') or not valid_ref(a.ref):
        p.error('--ref must be a full ref name, like refs/heads/main or refs/pull/<N>/head')
    a.branch = a.branch or f'import/{parts[-1]}'
    if a.branch.startswith('-') or not valid_ref(f'refs/heads/{a.branch}'):
        p.error(f'--branch is not a valid branch name: {a.branch!r}')
    if a.timeout <= 0:
        p.error('--timeout must be positive')
    return a


def folder_tree(git, commit, folder):
    r = git.run('rev-parse', '--verify', '-q', f'{commit}:{folder}', ok=(0, 1))
    oid = r.stdout.decode().strip()
    if r.returncode != 0 or git.out('cat-file', '-t', oid) != 'tree':
        return ''
    return oid


def rewrite(git, commit, folder, parents):
    raw = git.run('cat-file', 'commit', commit).stdout
    head, _, message = raw.partition(b'\n\n')
    env = dict(os.environ)
    encoding = None
    for line in head.split(b'\n'):
        m = IDENT.match(line)
        if m:
            role = m.group(1).decode().upper()
            env[f'GIT_{role}_NAME'] = m.group(2).decode('utf-8', 'surrogateescape')
            env[f'GIT_{role}_EMAIL'] = m.group(3).decode('utf-8', 'surrogateescape')
            env[f'GIT_{role}_DATE'] = m.group(4).decode()
        elif line.startswith(b'encoding '):
            encoding = line[9:].decode('ascii', 'replace')
    args = ['-c', f'i18n.commitEncoding={encoding}'] if encoding else []
    args += ['commit-tree', folder_tree(git, commit, folder) or EMPTY_TREE]
    for p in parents:
        args += ['-p', p]
    return git.out(*args, stdin=message, env=env)


def join_tree(git, onto, tip):
    entries = {}
    for rev in (onto, tip):
        for line in git.out('ls-tree', '-z', rev).split('\0'):
            if line:
                entries[line.split('\t', 1)[1]] = line
    return git.out('mktree', '-z', stdin=('\0'.join(entries.values()) + '\0').encode('utf-8', 'surrogateescape'))


def run(a):
    git = Git(a.into, time.monotonic() + a.timeout)
    git.out('rev-parse', '--git-dir')
    branch = f'refs/heads/{a.branch}'
    if git.run('rev-parse', '--verify', '-q', branch, ok=(0, 1)).returncode == 0:
        raise Refused(f'branch {a.branch} already exists; choose another --branch (nothing was changed)')
    onto = git.out('rev-parse', '--verify', f'{a.onto}^{{commit}}')
    temp = f'refs/openwiz-import/{uuid.uuid4().hex}'
    try:
        git.run('fetch', '-q', '--no-tags', '--no-write-fetch-head', '--', a.source, f'+{a.ref}:{temp}')
        source = git.out('rev-parse', '--verify', f'{temp}^{{commit}}')
        want = folder_tree(git, source, a.folder)
        if not want:
            raise Refused(f'{a.folder} is not a folder at {a.ref} ({source}); nothing was written')
        lines = git.out('rev-list', '--reverse', '--topo-order', '--parents', source, '--', a.folder).split('\n')
        mapped, children = {}, set()
        for line in filter(None, lines):
            commit, *parents = line.split()
            new_parents = list(dict.fromkeys(mapped[p] for p in parents))
            children.update(parents)
            mapped[commit] = rewrite(git, commit, a.folder, new_parents)
        tips = [c for c in mapped if c not in children]
        if len(tips) != 1:
            raise Refused(f'{a.folder} at {source} has {len(tips)} history tips, expected 1; nothing was written')
        tip = mapped[tips[0]]
        if git.out('rev-parse', f'{tip}^{{tree}}') != want:
            raise Refused(f'the rewritten history does not end at {a.folder} as it is at {source}; nothing was written')
        if git.run('merge-base', '--is-ancestor', tip, onto, ok=(0, 1)).returncode == 0:
            raise Refused(f'{onto} already holds {a.folder} at {source}; nothing to import')
        if git.run('merge-base', onto, tip, ok=(0, 1)).returncode == 0:
            r = git.run('merge-tree', '--write-tree', '--no-messages', onto, tip, ok=(0, 1))
            if r.returncode != 0:
                raise Refused(f'{a.folder} at {source} conflicts with {a.onto}; nothing was written')
            tree = r.stdout.decode().split('\n')[0].strip()
        else:
            tree = join_tree(git, onto, tip)
        merge = git.out('commit-tree', tree, '-p', onto, '-p', tip,
                        stdin=f'Import {a.folder} at {source}\n\nFrom {a.ref}: {len(mapped)} commits touched the folder.\n'.encode())
        git.run('update-ref', '-m', f'import {a.folder}', branch, merge, '')
    finally:
        git.deadline = max(git.deadline, time.monotonic() + 30)
        git.run('update-ref', '-d', temp, ok=(0, 1, 128))
    print(f'{a.branch}: {merge}\nimported {a.folder} at {a.ref} ({source}): {len(mapped)} commits, joined onto {onto}')


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    signal.signal(signal.SIGTERM, interrupt)
    a = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        run(a)
    except Refused as e:
        print(f'import-driver: {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('import-driver: interrupted; no branch was written', file=sys.stderr)
        return 130
    return 0


if __name__ == '__main__':
    sys.exit(main())
