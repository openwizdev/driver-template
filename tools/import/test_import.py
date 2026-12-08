#!/usr/bin/env python3
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
TOOL = HERE / 'import-driver.py'
FOLDER = 'adapters/demo'

PEOPLE = {
    'alice': ('Alice Example', 'alice@example.com'),
    'bob': ('Bob Example', 'bob@example.com'),
    'carol': ('Carol Example', 'carol@example.com'),
    'dana': ('Dana Example', 'dana@example.com'),
    'erin': ('Erin Example', 'erin@example.com'),
    'merger': ('Merge Bot', 'merger@example.com'),
    'template': ('Template Example', 'template@example.com'),
}


def base_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    return env


class ImportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='openwiz-import-test-')
        self.tmp = Path(self._tmp.name)
        self.env = base_env(self.tmp)
        self.clock = 1700000000
        self.source = self.tmp / 'source'
        self.target = self.tmp / 'target'
        self.make_source()
        self.make_target()

    def tearDown(self):
        self._tmp.cleanup()

    # fixture helpers

    def git(self, repo, *args, stdin=None):
        out = subprocess.run(['git', '-C', str(repo), *args], env=self.env, input=stdin,
                             capture_output=True, check=True, timeout=60)
        return out.stdout.decode('utf-8', 'surrogateescape').strip()

    def commit(self, repo, who, message, files=(), remove=(), committer='merger'):
        for path, text in files:
            p = repo / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            self.git(repo, 'add', '--', path)
        for path in remove:
            self.git(repo, 'rm', '-q', '--', path)
        self.clock += 3600
        a, c = PEOPLE[who], PEOPLE[committer]
        env = dict(self.env, GIT_AUTHOR_NAME=a[0], GIT_AUTHOR_EMAIL=a[1], GIT_AUTHOR_DATE=f'{self.clock} +0200',
                   GIT_COMMITTER_NAME=c[0], GIT_COMMITTER_EMAIL=c[1], GIT_COMMITTER_DATE=f'{self.clock + 60} -0500')
        subprocess.run(['git', '-C', str(repo), 'commit', '-q', '--allow-empty', '-m', message],
                       env=env, check=True, capture_output=True, timeout=60)
        return self.git(repo, 'rev-parse', 'HEAD')

    def make_source(self):
        s = self.source
        self.git(self.tmp, 'init', '-q', '-b', 'main', str(s))
        self.commit(s, 'alice', 'Kernel start', [('README.md', 'kernel\n'), ('crates/x.rs', 'fn x() {}\n'),
                                                  ('secret.txt', 'OUTSIDE-ONLY\n')])
        self.bob = self.commit(s, 'bob', 'Add the demo driver\n\nWith its CI row.\n',
                               [(f'{FOLDER}/driver', 'v1\n'), (f'{FOLDER}/README.md', 'Driver: demo\n'),
                                ('ci/list.txt', 'demo\n')])
        self.commit(s, 'carol', 'Kernel only change', [('crates/x.rs', 'fn x() { 1 }\n')])
        self.dana = self.commit(s, 'dana', 'Demo: add a fixture', [(f'{FOLDER}/driver', 'v2\n'),
                                                                     (f'{FOLDER}/fixtures/fake', 'fake\n')])
        self.main = self.git(s, 'rev-parse', 'HEAD')
        self.git(s, 'switch', '-q', '-c', 'room/7-demo-effort')
        self.erin1 = self.commit(s, 'erin', 'Demo: effort', [(f'{FOLDER}/driver', 'v3\n'), ('ci/list.txt', 'demo effort\n')])
        self.erin2 = self.commit(s, 'erin', 'Demo: evidence', [(f'{FOLDER}/evidence/green.txt', 'ok\n')],
                                 remove=[f'{FOLDER}/fixtures/fake'])
        self.pr = self.git(s, 'rev-parse', 'HEAD')
        self.git(s, 'update-ref', 'refs/pull/7/head', self.pr)
        self.git(s, 'switch', '-q', 'main')
        self.outside_blobs = {self.git(s, 'rev-parse', f'{self.pr}:{p}')
                              for p in ('README.md', 'crates/x.rs', 'secret.txt', 'ci/list.txt')}
        self.outside_blobs |= {self.git(s, 'rev-parse', f'{self.main}:ci/list.txt'),
                               self.git(s, 'rev-parse', f'{self.main}:crates/x.rs')}

    def make_target(self):
        t = self.target
        self.git(self.tmp, 'init', '-q', '-b', 'main', str(t))
        self.git(t, 'config', 'user.name', 'Importer Example')
        self.git(t, 'config', 'user.email', 'importer@example.com')
        self.template = self.commit(t, 'template', 'Initial commit', [
            ('driver', 'template driver\n'), ('README.md', 'Driver: template\n'),
            ('.github/workflows/ci.yml', 'name: Driver CI\n'), ('tools/check-fixtures.py', '# check\n'),
            ('fixtures/fake-harness', 'harness\n'), ('kit-commit', 'a' * 40 + '\n')], committer='template')

    def run_tool(self, *args, cwd=None):
        return subprocess.run([sys.executable, '-I', str(TOOL), *args], cwd=str(cwd or self.target), env=self.env,
                              capture_output=True, text=True, timeout=120)

    def do_import(self, ref, branch='import/demo', onto=None, ok=True):
        args = ['--source', str(self.source), '--ref', ref, '--folder', FOLDER, '--into', str(self.target),
                '--branch', branch]
        if onto:
            args += ['--onto', onto]
        r = self.run_tool(*args)
        if ok:
            self.assertEqual(r.returncode, 0, f'import failed\nstdout: {r.stdout}\nstderr: {r.stderr}')
        return r

    def refs(self):
        return self.git(self.target, 'for-each-ref', '--format=%(refname) %(objectname)')

    def meta(self, repo, rev):
        return self.git(repo, 'log', '-1', '--format=%an|%ae|%ad|%cn|%ce|%cd|%B', '--date=raw', rev)

    def imported(self, branch, since=None):
        tip = f'{branch}^2'
        rng = [tip, '--not', since] if since else [tip]
        return self.git(self.target, 'rev-list', '--reverse', '--topo-order', *rng).split()

    def files(self, rev):
        return self.git(self.target, 'ls-tree', '-r', '--name-only', rev).split('\n')

    # proofs

    def test_main_folder_history_comes_across_with_authors(self):
        r = self.do_import('refs/heads/main')
        commits = self.imported('import/demo')
        self.assertEqual([self.meta(self.target, c) for c in commits],
                         [self.meta(self.source, self.bob), self.meta(self.source, self.dana)])
        self.assertEqual(self.git(self.target, 'rev-parse', 'import/demo^1'), self.template)
        self.assertEqual(self.git(self.target, 'rev-parse', 'import/demo^2^{tree}'),
                         self.git(self.source, 'rev-parse', f'{self.main}:{FOLDER}'))
        self.assertIn(self.main, r.stdout)
        self.assertIn('2 commits', r.stdout)

    def test_files_outside_the_folder_are_never_carried(self):
        self.do_import('refs/heads/main')
        for c in self.imported('import/demo'):
            for path in self.files(c):
                self.assertIn(path.split('/')[0], ('driver', 'README.md', 'fixtures'), (c, path))
        objects = {line.split(' ')[0] for line in
                   self.git(self.target, 'rev-list', '--objects', 'import/demo', '--not', self.template).split('\n')}
        self.assertFalse(objects & self.outside_blobs)
        self.assertNotIn('ci/list.txt', self.files('import/demo'))
        self.assertNotIn('crates/x.rs', self.files('import/demo'))

    def test_joined_tree_keeps_template_files_and_driver_wins_its_own_names(self):
        self.do_import('refs/heads/main')
        t = self.target
        self.assertEqual(self.git(t, 'show', 'import/demo:driver'), 'v2')
        self.assertEqual(self.git(t, 'show', 'import/demo:README.md'), 'Driver: demo')
        self.assertEqual(sorted(self.files('import/demo')),
                         sorted(['.github/workflows/ci.yml', 'tools/check-fixtures.py', 'kit-commit',
                                 'driver', 'README.md', 'fixtures/fake']))
        self.assertEqual(self.git(t, 'rev-parse', 'main'), self.template)

    def test_pull_request_branch_comes_across_after_main(self):
        self.do_import('refs/heads/main')
        before = self.git(self.target, 'rev-parse', 'import/demo')
        self.do_import('refs/pull/7/head', branch='import/demo-pr7', onto='import/demo')
        self.assertEqual(self.git(self.target, 'rev-parse', 'import/demo-pr7^1'), before)
        self.assertEqual(self.git(self.target, 'rev-parse', 'import/demo'), before)
        new = self.imported('import/demo-pr7', since='import/demo')
        self.assertEqual([self.meta(self.target, c) for c in new],
                         [self.meta(self.source, self.erin1), self.meta(self.source, self.erin2)])
        files = self.files('import/demo-pr7')
        self.assertIn('evidence/green.txt', files)
        self.assertNotIn('fixtures/fake', files)
        self.assertNotIn('ci/list.txt', files)
        self.assertEqual(self.git(self.target, 'show', 'import/demo-pr7:driver'), 'v3')
        self.assertIn('.github/workflows/ci.yml', files)

    def test_pull_request_branch_alone_carries_its_whole_folder_history(self):
        self.do_import('refs/pull/7/head')
        commits = self.imported('import/demo')
        self.assertEqual([self.meta(self.target, c) for c in commits],
                         [self.meta(self.source, c) for c in (self.bob, self.dana, self.erin1, self.erin2)])

    def test_existing_branch_is_refused_and_kept(self):
        self.git(self.target, 'branch', 'import/demo', self.template)
        before = self.refs()
        r = self.do_import('refs/heads/main', ok=False)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('already exists', r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertEqual(self.refs(), before)

    def test_failed_read_writes_nothing_and_a_retry_keeps_existing_data(self):
        self.git(self.target, 'branch', 'keep/me', self.template)
        before = self.refs()
        r = self.do_import('refs/pull/99/head', ok=False)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertEqual(r.stdout, '')
        self.assertEqual(self.refs(), before)
        self.do_import('refs/heads/main')
        after = self.refs().split('\n')
        self.assertEqual(sorted(set(after) - set(before.split('\n'))),
                         [f'refs/heads/import/demo {self.git(self.target, "rev-parse", "import/demo")}'])

    def test_bad_inputs_are_refused_before_any_write(self):
        before = self.refs()
        for folder in ('../demo', '/adapters/demo', '-adapters', 'adapters/none', ''):
            r = self.run_tool('--source', str(self.source), '--ref', 'refs/heads/main', '--folder', folder,
                              '--into', str(self.target), '--branch', 'import/demo')
            self.assertEqual(r.returncode, 1 if folder == 'adapters/none' else 2, (folder, r.stderr))
            self.assertNotIn('Traceback', r.stderr)
        for ref in ('-main', '--upload-pack=touch x', 'main', 'refs/heads/main:refs/heads/x', 'refs/heads/*'):
            r = self.run_tool('--source', str(self.source), '--ref', ref, '--folder', FOLDER,
                              '--into', str(self.target), '--branch', 'import/demo')
            self.assertEqual(r.returncode, 2, (ref, r.stderr))
        r = self.run_tool('--source', str(self.source), '--ref', 'refs/heads/main', '--folder', FOLDER,
                          '--into', str(self.target), '--branch', 'bad..name')
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.refs(), before)
        self.assertFalse((self.target / 'x').exists())

    def test_network_sources_are_refused_in_tests(self):
        before = self.refs()
        r = self.run_tool('--source', 'https://example.invalid/OpenWiz.git', '--ref', 'refs/heads/main', '--folder', FOLDER,
                          '--into', str(self.target), '--branch', 'import/demo')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertEqual(self.refs(), before)

    def test_out_of_time_writes_nothing_and_leaves_no_fetched_ref(self):
        before = self.refs()
        r = self.run_tool('--source', str(self.source), '--ref', 'refs/pull/7/head', '--folder', FOLDER,
                          '--into', str(self.target), '--timeout', '0.000001')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('ran out of time', r.stderr)
        self.assertEqual(self.refs(), before)

    def test_a_same_named_tag_never_replaces_the_branch_asked_for(self):
        self.git(self.source, 'tag', 'main', self.pr)
        self.do_import('refs/heads/main')
        self.assertEqual(self.git(self.target, 'rev-parse', 'import/demo^2^{tree}'),
                         self.git(self.source, 'rev-parse', f'{self.main}:{FOLDER}'))
        self.assertEqual(len(self.imported('import/demo')), 2)

    def test_import_is_repeatable_to_the_same_commits(self):
        self.do_import('refs/heads/main')
        self.do_import('refs/heads/main', branch='import/again')
        self.assertEqual(self.imported('import/demo'), self.imported('import/again'))


if __name__ == '__main__':
    unittest.main()
