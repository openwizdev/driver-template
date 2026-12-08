#!/usr/bin/env python3
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
TOOL = ROOT / 'tools' / 'check-fixtures.py'
WORKFLOW = ROOT / '.github' / 'workflows' / 'ci.yml'
KIT_REMOTE = 'https://github.com/openwizdev/OpenWiz.git'
CHECKS = ('version', 'start', 'wake', 'stop', 'token')


def run_tool(*args, env=None, timeout=120, direct=False):
    cmd = [str(TOOL), *args] if direct else [sys.executable, '-I', str(TOOL), *args]
    return subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout)


def copy_template(dest):
    dest.mkdir(parents=True, exist_ok=True)
    for name in ('driver', 'schema.json', 'README.md', 'test_driver.py', 'kit-commit'):
        src = ROOT / name
        shutil.copy2(src, dest / name)
    if (ROOT / 'fixtures').is_dir():
        shutil.copytree(ROOT / 'fixtures', dest / 'fixtures', symlinks=False)
    return dest


def init_kit_source(target, commit):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    for cmd in (
        ['git', 'init', '-q', str(target)],
        ['git', '-C', str(target), 'sparse-checkout', 'init', '--no-cone'],
        ['git', '-C', str(target), 'sparse-checkout', 'set', '/kernel/', '/adapters/template/', '/wizskills.lock'],
        ['git', '-C', str(target), 'fetch', '-q', '--depth', '1', '--filter=blob:none', '--no-tags', '--', KIT_REMOTE, commit],
        ['git', '-C', str(target), 'checkout', '-q', '--detach', 'FETCH_HEAD'],
    ):
        subprocess.run(cmd, env=env, check=True, capture_output=True, text=True, timeout=90)
    head = subprocess.check_output(['git', '-C', str(target), 'rev-parse', '--verify', 'HEAD^{commit}'], text=True).strip()
    if head != commit:
        raise RuntimeError(f'fetched kit HEAD {head} != {commit}')
    return target


class FixtureCITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = (ROOT / 'kit-commit').read_bytes().decode('ascii')
        if not re.fullmatch(r'[0-9a-f]{40}\n', raw):
            raise AssertionError(f'kit-commit is malformed: {raw!r}')
        cls.kit_commit = raw.rstrip('\n')
        cls._class_tmp = tempfile.TemporaryDirectory(prefix='openwiz-fixture-ci-test-')
        cls.class_dir = Path(cls._class_tmp.name)
        env_cache = os.environ.get('OPENWIZ_KIT_CACHE')
        if env_cache and (Path(env_cache) / cls.kit_commit).is_dir():
            cls.kit_cache = Path(env_cache)
            cls.kit_dir = cls.kit_cache / cls.kit_commit
        else:
            cls.kit_cache = cls.class_dir / 'cache'
            cls.kit_cache.mkdir()
            cls.kit_dir = init_kit_source(cls.kit_cache / cls.kit_commit, cls.kit_commit)

    @classmethod
    def tearDownClass(cls):
        cls._class_tmp.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='openwiz-fixture-case-')
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_clean_template_passes_all_checks_end_to_end(self):
        before = sorted(p.relative_to(ROOT).as_posix() for p in ROOT.rglob('*') if '.git' not in p.parts)
        p = run_tool('--repo-dir', str(ROOT), '--kit-cache', str(self.kit_cache), '--timeout', '120')
        self.assertEqual(p.returncode, 0, f'stdout:\n{p.stdout}\nstderr:\n{p.stderr}')
        lines = p.stdout.splitlines()
        pass_lines = [line for line in lines if line.startswith('pass ')]
        self.assertEqual(len(pass_lines), 5, p.stdout)
        for check, line in zip(CHECKS, pass_lines):
            self.assertTrue(line.startswith(f'pass {check}: '), line)
        self.assertTrue(any(line.startswith('ok: template ') for line in lines), p.stdout)
        self.assertFalse(any(line.startswith('fail ') for line in lines), p.stdout)
        after = sorted(p.relative_to(ROOT).as_posix() for p in ROOT.rglob('*') if '.git' not in p.parts)
        self.assertEqual(after, before, 'check-fixtures must leave the repository tree untouched')

    def test_planted_protocol_version_mismatch_fails_kit_version_check(self):
        repo = copy_template(self.tmp / 'repo')
        driver = repo / 'driver'
        text = driver.read_text(encoding='utf-8')
        broken = text.replace("'openwiz:records v1'", "'openwiz:records v2'", 1)
        self.assertNotEqual(broken, text)
        driver.write_text(broken, encoding='utf-8')
        p = run_tool('--repo-dir', str(repo), '--kit-cache', str(self.kit_cache), '--skip-driver-tests', '--timeout', '60')
        self.assertEqual(p.returncode, 1, f'stdout:\n{p.stdout}\nstderr:\n{p.stderr}')
        self.assertIn('fail version: it names no openwiz:records v1', p.stdout + p.stderr)
        self.assertNotIn('ok:', p.stdout)

    def test_planted_schema_byte_mismatch_fails_closed(self):
        repo = copy_template(self.tmp / 'repo')
        schema = repo / 'schema.json'
        schema.write_bytes(schema.read_bytes() + b'\n')
        p = run_tool('--repo-dir', str(repo), '--kit-cache', str(self.kit_cache), '--skip-driver-tests', '--timeout', '60')
        self.assertEqual(p.returncode, 1, f'stdout:\n{p.stdout}\nstderr:\n{p.stderr}')
        self.assertIn('fail schema:', p.stdout + p.stderr)
        self.assertNotIn('ok:', p.stdout)

    def test_planted_readme_mismatches_and_duplicates_refused(self):
        base_readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        cases = [
            ('wrong-driver', base_readme.replace('Driver: template', 'Driver: other-host', 1), 'fail readme:'),
            ('wrong-abilities', base_readme.replace('Abilities: start, wake, stop, effort', 'Abilities: start, stop', 1), 'fail readme:'),
            ('duplicate-driver', base_readme + '\nDriver: template\n', 'fail readme:'),
            ('duplicate-abilities', base_readme + '\nAbilities: start, wake, stop, effort\n', 'fail readme:'),
            ('missing-effort', '\n'.join(l for l in base_readme.splitlines() if not l.startswith('Effort:')) + '\n', 'fail readme:'),
            ('broken-effort-kit', base_readme.replace(
                '| `fake-harness` | `--effort <level>`, for low, medium, high, xhigh and max |',
                "| `fake-harness` | can't (planted break) |", 1), 'fail start: effort:'),
        ]
        for label, content, expected in cases:
            with self.subTest(case=label):
                repo = copy_template(self.tmp / label)
                (repo / 'README.md').write_text(content, encoding='utf-8')
                p = run_tool('--repo-dir', str(repo), '--kit-cache', str(self.kit_cache), '--skip-driver-tests', '--timeout', '60')
                self.assertEqual(p.returncode, 1, f'{label}\nstdout:\n{p.stdout}\nstderr:\n{p.stderr}')
                self.assertIn(expected, p.stdout + p.stderr)
                self.assertNotIn('ok:', p.stdout)

    def test_invalid_kit_commit_refused(self):
        cases = [
            ('no-lf', self.kit_commit.encode('ascii')),
            ('crlf', (self.kit_commit + '\r\n').encode('ascii')),
            ('uppercase', (self.kit_commit.upper() + '\n').encode('ascii')),
            ('short', (self.kit_commit[:12] + '\n').encode('ascii')),
            ('extra-line', (self.kit_commit + '\nextra\n').encode('ascii')),
        ]
        for label, raw in cases:
            with self.subTest(case=label):
                repo = copy_template(self.tmp / label)
                (repo / 'kit-commit').write_bytes(raw)
                p = run_tool('--repo-dir', str(repo), '--kit-cache', str(self.kit_cache), '--skip-driver-tests', '--timeout', '30')
                self.assertEqual(p.returncode, 2, f'{label}\nstdout:\n{p.stdout}\nstderr:\n{p.stderr}')
                self.assertNotIn('ok:', p.stdout)
        repo_sym = copy_template(self.tmp / 'symlink')
        (repo_sym / 'kit-commit').unlink()
        (repo_sym / 'kit-commit').symlink_to(ROOT / 'kit-commit')
        p = run_tool('--repo-dir', str(repo_sym), '--kit-cache', str(self.kit_cache), '--skip-driver-tests', '--timeout', '30')
        self.assertEqual(p.returncode, 2, f'symlink\nstdout:\n{p.stdout}\nstderr:\n{p.stderr}')

    def test_failed_read_partial_write_and_safe_retry_keep_existing_data(self):
        repo = copy_template(self.tmp / 'repo')
        local_remote = self.tmp / 'local-kit-remote'
        local_remote.mkdir()
        shutil.copytree(self.kit_dir / 'kernel', local_remote / 'kernel', symlinks=True)
        if (self.kit_dir / 'adapters' / 'template').is_dir():
            shutil.copytree(self.kit_dir / 'adapters' / 'template', local_remote / 'adapters' / 'template', symlinks=True)
        git_env = dict(os.environ, GIT_AUTHOR_NAME='synthetic', GIT_AUTHOR_EMAIL='synthetic@example.invalid',
                       GIT_COMMITTER_NAME='synthetic', GIT_COMMITTER_EMAIL='synthetic@example.invalid')
        for cmd in (
            ['git', 'init', '-q', str(local_remote)],
            ['git', '-C', str(local_remote), 'add', '.'],
            ['git', '-C', str(local_remote), '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'synthetic kit snapshot'],
        ):
            subprocess.run(cmd, env=git_env, check=True, capture_output=True, text=True, timeout=30)
        local_sha = subprocess.check_output(['git', '-C', str(local_remote), 'rev-parse', 'HEAD'], text=True).strip()
        (repo / 'kit-commit').write_text(local_sha + '\n', encoding='utf-8')
        cache = self.tmp / 'cache'
        cache.mkdir()
        keep = cache / 'unrelated.txt'
        keep.write_text('keep-me\n', encoding='utf-8')
        bad_remote = self.tmp / 'not-a-git-repo'
        bad_remote.mkdir()

        # Failed read against bad remote: exits 2, leaves no partial entry, preserves unrelated files.
        bad = run_tool('--repo-dir', str(repo), '--kit-cache', str(cache), '--kit-remote', str(bad_remote),
                       '--skip-driver-tests', '--timeout', '30')
        self.assertEqual(bad.returncode, 2, f'stdout:\n{bad.stdout}\nstderr:\n{bad.stderr}')
        self.assertNotIn('ok:', bad.stdout)
        self.assertEqual(keep.read_text(encoding='utf-8'), 'keep-me\n')
        self.assertEqual([p.name for p in cache.iterdir()], ['unrelated.txt'])

        # Safe retry against valid local git remote succeeds and populates cache atomically.
        good = run_tool('--repo-dir', str(repo), '--kit-cache', str(cache), '--kit-remote', str(local_remote),
                        '--skip-driver-tests', '--timeout', '60')
        self.assertEqual(good.returncode, 0, f'stdout:\n{good.stdout}\nstderr:\n{good.stderr}')
        self.assertEqual(keep.read_text(encoding='utf-8'), 'keep-me\n')
        self.assertTrue((cache / local_sha).is_dir())
        self.assertEqual(sorted(p.name for p in cache.iterdir()), sorted(['unrelated.txt', local_sha]))

        # Reuse existing verified cache entry even when remote is unavailable, preserving all data.
        reused = run_tool('--repo-dir', str(repo), '--kit-cache', str(cache), '--kit-remote', str(bad_remote),
                          '--skip-driver-tests', '--timeout', '60')
        self.assertEqual(reused.returncode, 0, f'stdout:\n{reused.stdout}\nstderr:\n{reused.stderr}')
        self.assertEqual(keep.read_text(encoding='utf-8'), 'keep-me\n')

    def test_boundaries_shebang_args_timeout_and_sigterm(self):
        # Shebang direct execution.
        help_run = run_tool('--help', direct=True, timeout=15)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)

        # Bad flags and leading-dash remote refused.
        for bad_args in (['--timeout', '0'], ['--wait', '0'], ['--kit-remote=-o'], ['--unknown-flag']):
            p = run_tool(*bad_args, timeout=15)
            self.assertEqual(p.returncode, 2, f'{bad_args}: {p.returncode} {p.stderr}')
            self.assertNotIn('ok:', p.stdout)

        # Total timeout budget enforced on hanging driver.
        slow_repo = copy_template(self.tmp / 'slow')
        marker = self.tmp / 'slow.pid'
        (slow_repo / 'driver').write_text(
            f'#!/usr/bin/env python3\nimport os, time\nopen({str(marker)!r}, "w").write(str(os.getpid()))\ntime.sleep(30)\n',
            encoding='utf-8',
        )
        os.chmod(slow_repo / 'driver', 0o755)
        t0 = time.monotonic()
        timed = run_tool('--repo-dir', str(slow_repo), '--kit-cache', str(self.kit_cache),
                         '--skip-driver-tests', '--timeout', '2', timeout=20)
        self.assertEqual(timed.returncode, 2, f'stdout:\n{timed.stdout}\nstderr:\n{timed.stderr}')
        self.assertLess(time.monotonic() - t0, 10)
        self.assertNotIn('ok:', timed.stdout)

        # SIGTERM cleans up active child and leaves repo intact.
        marker2 = self.tmp / 'term.pid'
        (slow_repo / 'driver').write_text(
            f'#!/usr/bin/env python3\nimport os, time\nopen({str(marker2)!r}, "w").write(str(os.getpid()))\ntime.sleep(30)\n',
            encoding='utf-8',
        )
        os.chmod(slow_repo / 'driver', 0o755)
        proc = subprocess.Popen(
            [sys.executable, '-I', str(TOOL), '--repo-dir', str(slow_repo), '--kit-cache', str(self.kit_cache),
             '--skip-driver-tests', '--timeout', '30'],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        deadline = time.monotonic() + 10
        while not marker2.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker2.exists(), 'slow driver did not start')
        child_pid = int(marker2.read_text(encoding='utf-8').strip())
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, f'stdout:\n{out}\nstderr:\n{err}')
        self.assertNotIn('ok:', out)
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_ci_workflow_is_read_only_pinned_and_runs_both_checks(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith('#')]
        self.assertIn('contents: read', lines)
        self.assertFalse(any(re.search(r':\s*write\b', line) for line in lines), 'CI workflow must be read-only')
        self.assertNotIn('secrets.', text)
        self.assertIn('runs-on: ubuntu-24.04', lines)
        self.assertRegex(text, r'uses:\s*actions/checkout@[0-9a-f]{40}\b')
        self.assertIn('persist-credentials: false', lines)
        self.assertTrue(any(line.startswith('timeout-minutes:') for line in lines))
        self.assertIn('tools/check-fixtures.py', text)
        self.assertIn('test_fixture_ci.py', text)
        for line in lines:
            if line.startswith('run:'):
                self.assertNotIn('${{', line, 'never interpolate GitHub expressions directly in shell run lines')


if __name__ == '__main__':
    unittest.main()
