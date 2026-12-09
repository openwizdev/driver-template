#!/usr/bin/env python3
import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / 'tools' / 'receipt' / 'receipt.py'
README = ROOT / 'README.md'
HEADER_KEYS = ('listing', 'host', 'driver', 'kit', 'harness', 'model', 'date', 'run by')
TOKEN_LINE = 'pass token: no login or token passed through the driver'
PASS_PATTERNS = (
    re.compile(r'^pass version: openwiz:records v[1-9][0-9]{0,8}, and the schema is driver v1\Z'),
    re.compile(r'^pass start: the run posted builder status note <note>\Z'),
    re.compile(r'^pass wake: the run edited builder status note <note>\Z'),
    re.compile(r'^pass stop: the run ended, and a wake after it is refused\Z'),
    re.compile(r'^' + re.escape(TOKEN_LINE) + r'\Z'),
    re.compile(r'^Result: 5 of 5 pass\Z'),
)
PRIVATE_PATTERNS = (
    re.compile(r'\b(?:gh[pousr]_|github_pat_|sk-)[A-Za-z0-9_-]{16,}'),
    re.compile(r'\bthr_[A-Za-z0-9]|\b(?:proj|prj|mch|usr|acct|auto|sess?|sbx)_[A-Za-z0-9]'),
    re.compile(r'(?<![\w.~%/-])/(?:home|Users|root|tmp|var/folders|private/var)/|(?<![A-Za-z0-9])[A-Za-z]:\\'),
)
FAKE_KIT = textwrap.dedent('''\
    #!/usr/bin/env python3
    import argparse, json, os, subprocess, sys, time
    ap = argparse.ArgumentParser()
    for f in ('--driver', '--repo', '--harness', '--model'): ap.add_argument(f, required=True)
    ap.add_argument('--ticket', type=int, required=True); ap.add_argument('--skill', default='build-ticket')
    ap.add_argument('--effort', default='medium'); ap.add_argument('--tracker'); ap.add_argument('--wait', type=int, default=60)
    a = ap.parse_args(); mode = os.environ.get('FIXTURE_KIT_MODE', 'effort')
    if mode == 'hang':
        if os.environ.get('FIXTURE_PID_FILE'): open(os.environ['FIXTURE_PID_FILE'], 'w').write(str(os.getpid()))
        time.sleep(30)
    if mode == 'unusable': print('kit.py: synthetic unusable kit', file=sys.stderr); sys.exit(2)
    p = subprocess.run([a.driver, 'version'], capture_output=True, text=True, timeout=15)
    if p.returncode != 0: print('fail version: driver version failed'); sys.exit(1)
    print(f"pass version: {json.loads(p.stdout)['records'][0]}, and the schema is driver v1")
    if mode == 'fail-start': print('fail start: planted start failure'); sys.exit(1)
    if mode == 'mismatch-note':
        print('pass start: the run posted builder status note 101\\npass wake: the run edited builder status note 202')
    elif mode == 'effort':
        print(f'pass start: the run posted builder status note 7042; effort: {a.effort} reached a process the run started\\npass wake: the run edited builder status note 7042')
    else:
        print('pass start: the run posted builder status note 7042\\npass wake: the run edited builder status note 7042')
    print('pass stop: the run ended, and a wake after it is refused')
    if mode == 'key-host':
        print('pass token: no login or token passed through the driver, and on start, wake and stop the example-host key reached its host only from the key helper, in its header')
    elif mode == 'bad-token': print('pass token: unexpected extra token text')
    else: print('pass token: no login or token passed through the driver')
''')
FAKE_GH = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    state = json.loads(open(os.environ['FAKE_GH_STATE'], encoding='utf-8').read()); argv = sys.argv[1:]
    stdin_text = sys.stdin.read() if '--input' in argv else ''
    with open(os.environ['FAKE_GH_LOG'], 'a', encoding='utf-8') as lf:
        lf.write(json.dumps({'argv': argv, 'stdin': stdin_text}) + '\\n')
    if argv[:2] == ['api', 'user']:
        if state.get('fail_user'): print('gh: not logged in', file=sys.stderr); sys.exit(1)
        print(json.dumps({'login': state.get('login', 'example-author')})); sys.exit(0)
    if argv[:2] == ['release', 'view']:
        if state.get('fail_release'): print('release not found', file=sys.stderr); sys.exit(1)
        print(state['release_raw'] if 'release_raw' in state else json.dumps(state['release'])); sys.exit(0)
    if argv[:2] == ['release', 'upload']:
        if state.get('fail_upload'): print('upload failed', file=sys.stderr); sys.exit(1)
        if os.environ.get('FAKE_GH_UPLOADED'): open(os.environ['FAKE_GH_UPLOADED'], 'wb').write(open(argv[3], 'rb').read())
        print(f'uploaded {os.path.basename(argv[3])}'); sys.exit(0)
    if argv[:2] == ['release', 'download']:
        if 'release_receipt' not in state: print('asset not found', file=sys.stderr); sys.exit(1)
        open(argv[argv.index('--output') + 1], 'wb').write(state['release_receipt'].encode('utf-8')); sys.exit(0)
    if argv[:2] == ['pr', 'create']:
        if state.get('pr_exists'): print('a pull request for branch already exists', file=sys.stderr); sys.exit(1)
        if state.get('fail_pr'): print('pr create failed', file=sys.stderr); sys.exit(1)
        print(state.get('pr_url', 'https://github.com/openwizdev/WizMarket/pull/999')); sys.exit(0)
    if argv[:2] == ['repo', 'fork']: print('forked'); sys.exit(0)
    if argv and argv[0] == 'api':
        method, endpoint, i = 'GET', None, 1
        while i < len(argv):
            if argv[i] in ('-X', '--method'): method, i = argv[i + 1], i + 2
            elif argv[i] in ('--input', '-f', '-F', '-H'): i += 2
            elif argv[i].startswith('-'): i += 1
            else: endpoint, i = argv[i], i + 1
        key = f'{method} {endpoint}'
        if key in state.get('api', {}):
            r = state['api'][key]
            if r.get('stderr'): print(r['stderr'], file=sys.stderr)
            if 'raw' in r: print(r['raw'])
            elif 'body' in r: print(json.dumps(r['body']))
            sys.exit(r.get('rc', 0))
        if method == 'POST' and '/git/blobs' in (endpoint or ''):
            idx = state.setdefault('blob_n', 0) + 1
            open(os.environ['FAKE_GH_STATE'], 'w', encoding='utf-8').write(json.dumps(state))
            print(json.dumps({'sha': f'{idx:040x}'})); sys.exit(0)
        if method == 'POST' and '/git/trees' in (endpoint or ''): print(json.dumps({'sha': 'c' * 40})); sys.exit(0)
        if method == 'POST' and '/git/commits' in (endpoint or ''): print(json.dumps({'sha': 'd' * 40})); sys.exit(0)
        if method == 'POST' and '/git/refs' in (endpoint or ''):
            print(json.dumps({'ref': json.loads(stdin_text)['ref'], 'object': {'sha': 'd' * 40}})); sys.exit(0)
        if method == 'POST' and '/merge-upstream' in (endpoint or ''): print(json.dumps({'message': 'merged'})); sys.exit(0)
    print(f'gh: unexpected {argv}', file=sys.stderr); sys.exit(1)
''')


def git_run(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME='synthetic', GIT_AUTHOR_EMAIL='synthetic@example.invalid',
               GIT_COMMITTER_NAME='synthetic', GIT_COMMITTER_EMAIL='synthetic@example.invalid', GIT_TERMINAL_PROMPT='0')
    p = subprocess.run(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null', *args], env=env, capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise RuntimeError(f'git {args}: {p.stderr}')
    return p.stdout.strip()


def assert_v1_receipt(tc, data, listing, repo, commit, kit_commit, date_s, run_by):
    text = data.decode('utf-8')
    tc.assertNotIn('\r', text)
    tc.assertTrue(text.endswith('\n'))
    lines = text.split('\n')[:-1]
    tc.assertEqual(len(lines), 14, text)
    hdr = {}
    for idx, key in enumerate(HEADER_KEYS):
        pref = f'# {key}: '
        tc.assertTrue(lines[idx].startswith(pref), lines[idx])
        val = lines[idx][len(pref):]
        tc.assertTrue(val and not val.startswith(' '), lines[idx])
        hdr[key] = val
    tc.assertEqual((hdr['listing'], hdr['driver'], hdr['kit'], hdr['date'], hdr['run by']),
                   (listing, f'{repo}@{commit}', f'openwizdev/OpenWiz@{kit_commit}', date_s, run_by))
    for line, pat in zip(lines[8:], PASS_PATTERNS):
        tc.assertRegex(line, pat)
    for idx, line in enumerate(lines, 1):
        if idx == 13 and line == TOKEN_LINE:
            continue
        for pat in PRIVATE_PATTERNS:
            tc.assertIsNone(pat.search(line), f'line {idx}: {line}')


class ReceiptToolTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='openwiz-receipt-test-')
        self.tmp = Path(self._tmp.name)
        self.kit_dir = self.tmp / 'kit-repo'
        dk = self.kit_dir / 'kernel' / 'driver-kit'
        dk.mkdir(parents=True)
        shutil.copy2(ROOT / 'schema.json', dk / 'schema.json')
        (self.kit_dir / 'kernel' / 'records.v1.md').write_text('# records v1\n', encoding='utf-8')
        (dk / 'kit.py').write_text(FAKE_KIT, encoding='utf-8')
        os.chmod(dk / 'kit.py', 0o755)
        git_run(self.kit_dir, 'init', '-q'); git_run(self.kit_dir, 'add', '.')
        git_run(self.kit_dir, 'commit', '-q', '-m', 'synthetic kit')
        self.kit_commit = git_run(self.kit_dir, 'rev-parse', 'HEAD')
        self.driver_repo = 'example-owner/openwiz-driver-sample'
        self.repo_dir = self.tmp / 'driver-repo'; self.repo_dir.mkdir()
        for name in ('driver', 'schema.json', 'README.md'):
            shutil.copy2(ROOT / name, self.repo_dir / name)
        (self.repo_dir / 'kit-commit').write_text(self.kit_commit + '\n', encoding='utf-8')
        git_run(self.repo_dir, 'init', '-q')
        git_run(self.repo_dir, 'remote', 'add', 'origin', f'https://github.com/{self.driver_repo}.git')
        git_run(self.repo_dir, 'add', '.'); git_run(self.repo_dir, 'commit', '-q', '-m', 'initial release')
        git_run(self.repo_dir, 'tag', '-a', 'v1.0.0', '-m', 'release v1.0.0')
        self.release_commit = git_run(self.repo_dir, 'rev-parse', 'HEAD')
        self.bin_dir = self.tmp / 'fake-bin'; self.bin_dir.mkdir()
        gh_bin = self.bin_dir / 'gh'; gh_bin.write_text(FAKE_GH, encoding='utf-8'); os.chmod(gh_bin, 0o755)
        self.gh_state, self.gh_log = self.tmp / 'gh-state.json', self.tmp / 'gh-log.jsonl'
        self.out_dir = self.tmp / 'out'; self.out_dir.mkdir()
        self.base_sha = 'a' * 40
        self.listing = {
            'name': 'Sample driver', 'summary': 'Synthetic packaged driver.', 'tags': ['driver', 'local'],
            'url': f'https://github.com/{self.driver_repo}', 'plugs_into': 'OpenWiz driver v1',
            'publisher': 'example-author', 'stage': 'available', 'login': 'stays on your machine',
            'links': [{'label': 'Docs', 'url': 'https://example.com/sample'}], 'status': 'listed',
            'package': {
                'driver': 'template', 'version': '1.0.0', 'repository': self.driver_repo,
                'commit': self.release_commit,
                'asset_url': f'https://github.com/{self.driver_repo}/releases/download/v1.0.0/driver.tar.gz',
                'sha256': '1' * 64, 'kit_commit': self.kit_commit,
            },
            'key_host': {'origin': 'https://api.example.com', 'variable': 'EXAMPLE_HOST_KEY', 'keychain': 'example-host.key'},
        }
        self.write_gh_state()

    def tearDown(self):
        self._tmp.cleanup()

    def write_gh_state(self, **overrides):
        rel = f'receipts/sample-driver/2030-01-02-{self.release_commit[:12]}.txt'
        tag_obj = 'b' * 40
        enc = base64.b64encode((json.dumps(self.listing, indent=2) + '\n').encode('utf-8')).decode('ascii')
        state = {
            'login': 'example-author',
            'release': {'tagName': 'v1.0.0', 'targetCommitish': 'main', 'isDraft': False, 'assets': [{'name': 'driver.tar.gz'}]},
            'api': {
                f'GET repos/{self.driver_repo}/git/ref/tags/v1.0.0': {'body': [
                    {'ref': 'refs/tags/v1.0.0-rc1', 'object': {'type': 'commit', 'sha': '9' * 40}},
                    {'ref': 'refs/tags/v1.0.0', 'object': {'type': 'tag', 'sha': tag_obj}},
                ]},
                f'GET repos/{self.driver_repo}/git/tags/{tag_obj}': {'body': {'object': {'type': 'commit', 'sha': self.release_commit}}},
                'GET repos/openwizdev/WizMarket': {'body': {'permissions': {'push': False}}},
                'GET repos/example-author/WizMarket': {'body': {'full_name': 'example-author/WizMarket'}},
                'GET repos/openwizdev/WizMarket/git/ref/heads/main': {'body': {'ref': 'refs/heads/main', 'object': {'sha': self.base_sha}}},
                f'GET repos/openwizdev/WizMarket/contents/listings/sample-driver.json?ref={self.base_sha}': {'body': {'content': enc, 'encoding': 'base64'}},
                f'GET repos/openwizdev/WizMarket/contents/{rel}?ref={self.base_sha}': {'rc': 1, 'stderr': 'gh: Not Found (HTTP 404)'},
                f'GET repos/example-author/WizMarket/git/commits/{self.base_sha}': {'body': {'sha': self.base_sha, 'tree': {'sha': 'e' * 40}}},
            },
        }
        for k, v in overrides.items():
            (state['api'].update(v) if k == 'api' else state.__setitem__(k, v))
        self.gh_state.write_text(json.dumps(state), encoding='utf-8')

    def gh_calls(self):
        return [json.loads(l) for l in self.gh_log.read_text(encoding='utf-8').splitlines() if l] if self.gh_log.exists() else []

    def gh_writes(self):
        return [c for c in self.gh_calls() if any(t in c['argv'] for t in ('upload', 'create', 'fork', 'POST', 'PUT'))]

    def run_tool(self, *extra, stdin_text='', env_extra=None, direct=False, timeout=40):
        env = dict(os.environ, PATH=f'{self.bin_dir}{os.pathsep}{os.environ.get("PATH", os.defpath)}',
                   FAKE_GH_STATE=str(self.gh_state), FAKE_GH_LOG=str(self.gh_log), GIT_ALLOW_PROTOCOL='file')
        if env_extra:
            env.update(env_extra)
        cmd = [str(TOOL), *extra] if direct else [sys.executable, '-I', str(TOOL), *extra]
        return subprocess.run(cmd, cwd=str(self.repo_dir), env=env, input=stdin_text, capture_output=True, text=True, timeout=timeout)

    def base_args(self, out=None):
        return ['--repo-dir', str(self.repo_dir), '--kit-dir', str(self.kit_dir), '--listing', 'sample-driver',
                '--host', 'local', '--tag', 'v1.0.0', '--ticket-repo', 'example-owner/throwaway-ticket-repo',
                '--ticket', '42', '--harness', 'fake-harness', '--model', 'synthetic-1', '--effort', 'medium',
                '--date', '2030-01-02', '--out', str(out or self.out_dir), '--timeout', '30']

    def test_fixture_kit_run_writes_valid_wizmarket_v1_receipt_and_preserves_unrelated_files(self):
        keep = self.out_dir / 'unrelated.txt'; keep.write_text('keep-me\n', encoding='utf-8')
        p = self.run_tool(*self.base_args(), '--receipt-only')
        self.assertEqual(p.returncode, 0, f'stdout={p.stdout}\nstderr={p.stderr}')
        rp = self.out_dir / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt'
        self.assertTrue(rp.is_file(), f'missing {rp}')
        data = rp.read_bytes()
        assert_v1_receipt(self, data, 'sample-driver', self.driver_repo, self.release_commit, self.kit_commit, '2030-01-02', 'example-author')
        self.assertNotIn('throwaway-ticket-repo', data.decode('utf-8'))
        self.assertEqual(keep.read_text(encoding='utf-8'), 'keep-me\n')
        self.assertEqual([c['argv'] for c in self.gh_calls()], [['api', 'user']])

    def test_without_explicit_yes_nothing_attached_and_no_pr_opened(self):
        for idx, ans in enumerate(('', 'no\n', 'y\n', 'YES\n', 'yes please\n')):
            with self.subTest(answer=ans):
                out = self.tmp / f'decline-{idx}'; out.mkdir(); self.gh_log.unlink(missing_ok=True)
                p = self.run_tool(*self.base_args(out), stdin_text=ans)
                self.assertEqual(p.returncode, 1, f'stdout={p.stdout}\nstderr={p.stderr}')
                self.assertNotIn('ok:', p.stdout)
                self.assertTrue((out / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt').is_file())
                self.assertEqual(self.gh_writes(), [])

    def test_explicit_yes_attaches_receipt_and_opens_wizmarket_pr_preserving_listing(self):
        uploaded = self.tmp / 'uploaded.txt'
        p = self.run_tool(*self.base_args(), stdin_text='yes\n', env_extra={'FAKE_GH_UPLOADED': str(uploaded)})
        self.assertEqual(p.returncode, 0, f'stdout={p.stdout}\nstderr={p.stderr}')
        self.assertIn('https://github.com/openwizdev/WizMarket/pull/999', p.stdout)
        rp = self.out_dir / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt'
        self.assertEqual(uploaded.read_bytes(), rp.read_bytes())
        calls = self.gh_calls()
        uploads = [c for c in calls if c['argv'][:2] == ['release', 'upload']]
        self.assertEqual(len(uploads), 1)
        self.assertNotIn('--clobber', uploads[0]['argv'])
        self.assertEqual(Path(uploads[0]['argv'][3]).name, 'receipt.txt')
        blobs = [c for c in calls if c['argv'][:1] == ['api'] and 'POST' in c['argv'] and '/git/blobs' in ' '.join(c['argv'])]
        self.assertEqual(len(blobs), 2)
        updated = json.loads(base64.b64decode(json.loads(blobs[1]['stdin'])['content']).decode('utf-8'))
        self.assertEqual(updated, dict(self.listing, status='verified',
                                       proof={'receipt': f'receipts/sample-driver/2030-01-02-{self.release_commit[:12]}.txt'}))
        commits = [c for c in calls if c['argv'][:1] == ['api'] and 'POST' in c['argv'] and '/git/commits' in ' '.join(c['argv'])]
        self.assertEqual(json.loads(commits[0]['stdin'])['parents'], [self.base_sha])
        prs = [c for c in calls if c['argv'][:2] == ['pr', 'create']]
        self.assertEqual(len(prs), 1)
        self.assertNotIn('throwaway-ticket-repo', ' '.join(prs[0]['argv']))

    def test_key_host_normalization_and_rejected_kit_outputs(self):
        out_kh = self.tmp / 'out-kh'; out_kh.mkdir()
        p = self.run_tool(*self.base_args(out_kh), '--receipt-only', env_extra={'FIXTURE_KIT_MODE': 'key-host'})
        self.assertEqual(p.returncode, 0, p.stderr)
        rp = out_kh / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt'
        self.assertTrue(rp.is_file(), f'missing {rp}')
        assert_v1_receipt(self, rp.read_bytes(), 'sample-driver', self.driver_repo, self.release_commit, self.kit_commit, '2030-01-02', 'example-author')
        for mode, rc in (('fail-start', 1), ('mismatch-note', 1), ('bad-token', 1), ('unusable', 2)):
            with self.subTest(mode=mode):
                ob = self.tmp / f'out-{mode}'; ob.mkdir()
                r = self.run_tool(*self.base_args(ob), '--receipt-only', env_extra={'FIXTURE_KIT_MODE': mode})
                self.assertEqual(r.returncode, rc, f'{mode}: {r.stdout} {r.stderr}')
                self.assertEqual(list(ob.rglob('*')), [])

    def test_ambiguous_tag_incomplete_read_draft_mismatch_and_existing_receipt_refused(self):
        rel = f'receipts/sample-driver/2030-01-02-{self.release_commit[:12]}.txt'
        bad_pkg = dict(self.listing, package=dict(self.listing['package'], commit='0' * 40))
        bad_enc = base64.b64encode((json.dumps(bad_pkg) + '\n').encode('utf-8')).decode('ascii')
        cases = (
            ('non-404-check', {'api': {f'GET repos/openwizdev/WizMarket/contents/{rel}?ref={self.base_sha}': {'rc': 1, 'stderr': 'HTTP 500'}}}),
            ('already-in-wizmarket', {'api': {f'GET repos/openwizdev/WizMarket/contents/{rel}?ref={self.base_sha}': {'body': {'sha': '1' * 40}}}}),
            ('already-on-release', {'release': {'tagName': 'v1.0.0', 'targetCommitish': 'main', 'isDraft': False, 'assets': [{'name': 'receipt.txt'}]}}),
            ('draft-release', {'release': {'tagName': 'v1.0.0', 'targetCommitish': 'main', 'isDraft': True, 'assets': []}}),
            ('pkg-commit-mismatch', {'api': {f'GET repos/openwizdev/WizMarket/contents/listings/sample-driver.json?ref={self.base_sha}': {'body': {'content': bad_enc, 'encoding': 'base64'}}}}),
            ('ambiguous-tag', {'api': {f'GET repos/{self.driver_repo}/git/ref/tags/v1.0.0': {'body': [
                {'ref': 'refs/tags/v1.0.0', 'object': {'type': 'commit', 'sha': self.release_commit}},
                {'ref': 'refs/tags/v1.0.0', 'object': {'type': 'commit', 'sha': '8' * 40}}]}}}),
            ('duplicate-json-key', {'release_raw': '{"tagName":"v1.0.0","tagName":"v1.0.0","targetCommitish":"main","isDraft":false,"assets":[]}'}),
        )
        for label, ov in cases:
            with self.subTest(case=label):
                out = self.tmp / f'ref-{label}'; out.mkdir(); self.gh_log.unlink(missing_ok=True)
                self.write_gh_state(**ov)
                p = self.run_tool(*self.base_args(out), stdin_text='yes\n')
                self.assertNotEqual(p.returncode, 0, f'{label}: {p.stdout} {p.stderr}')
                self.assertEqual(self.gh_writes(), [], f'{label}: {self.gh_writes()}')
                self.assertEqual(list(out.rglob('*')), [])

    def test_failed_read_dirty_tree_and_safe_retry_preserves_existing_data(self):
        keep = self.out_dir / 'keep.txt'; keep.write_text('preserved\n', encoding='utf-8')
        self.write_gh_state(fail_user=True)
        self.assertEqual(self.run_tool(*self.base_args(), '--receipt-only').returncode, 2)
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), ['keep.txt'])
        self.write_gh_state()
        orig = (self.repo_dir / 'README.md').read_bytes()
        (self.repo_dir / 'README.md').write_bytes(orig + b'\ndirty\n')
        dirty = self.run_tool(*self.base_args(), '--receipt-only')
        (self.repo_dir / 'README.md').write_bytes(orig)
        self.assertEqual(dirty.returncode, 1)
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), ['keep.txt'])
        cache = self.tmp / 'kit-cache'
        cached_args = [a for a in self.base_args() if a not in ('--kit-dir', str(self.kit_dir))] + ['--kit-cache', str(cache), '--kit-remote', str(self.kit_dir)]
        self.assertEqual(self.run_tool(*cached_args, '--receipt-only').returncode, 0)
        rp = self.out_dir / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt'
        first = rp.read_bytes()
        self.assertEqual(self.run_tool(*self.base_args(), '--receipt-only').returncode, 1)
        self.assertEqual(rp.read_bytes(), first)
        self.assertEqual(keep.read_text(encoding='utf-8'), 'preserved\n')

    def test_boundaries_shebang_args_quoting_privacy_timeout_and_sigterm(self):
        self.assertEqual(self.run_tool('--help', direct=True, timeout=15).returncode, 0)
        for bad in (['--timeout', '0'], ['--wait', '0'], ['--listing', '-bad'], ['--tag', '1.0.0'], ['--date', '2030-02-30'], ['--unknown']):
            p = self.run_tool(*bad, timeout=15)
            self.assertEqual(p.returncode, 2, f'{bad}: rc={p.returncode}')
            self.assertNotIn('ok:', p.stdout)
        out_priv = self.tmp / 'out-priv'; out_priv.mkdir()
        pargs = self.base_args(out_priv); pargs[pargs.index('local')] = '/home/synthetic/box'
        self.assertEqual(self.run_tool(*pargs, '--receipt-only').returncode, 1)
        out_q = self.tmp / 'out with space'; out_q.mkdir()
        qargs = self.base_args(out_q); qargs[qargs.index('local')] = "host 'quoted' $(echo bad)"
        self.assertEqual(self.run_tool(*qargs, '--receipt-only').returncode, 0)
        rp = out_q / 'receipts' / 'sample-driver' / f'2030-01-02-{self.release_commit[:12]}.txt'
        self.assertIn("# host: host 'quoted' $(echo bad)\n", rp.read_text(encoding='utf-8'))
        t0 = time.monotonic()
        targs = [a if a != '30' else '2' for a in self.base_args()]
        self.assertEqual(self.run_tool(*targs, '--receipt-only', env_extra={'FIXTURE_KIT_MODE': 'hang'}).returncode, 2)
        self.assertLess(time.monotonic() - t0, 12)
        pid_file = self.tmp / 'hang.pid'
        env = dict(os.environ, PATH=f'{self.bin_dir}{os.pathsep}{os.environ.get("PATH", os.defpath)}',
                   FAKE_GH_STATE=str(self.gh_state), FAKE_GH_LOG=str(self.gh_log),
                   FIXTURE_KIT_MODE='hang', FIXTURE_PID_FILE=str(pid_file))
        proc = subprocess.Popen([sys.executable, '-I', str(TOOL), *self.base_args(), '--receipt-only'],
                                cwd=str(self.repo_dir), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists())
        child_pid = int(pid_file.read_text(encoding='utf-8').strip())
        proc.send_signal(signal.SIGTERM); proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_publish_retry_resumes_identical_state_and_refuses_different_state(self):
        rel = f'receipts/sample-driver/2030-01-02-{self.release_commit[:12]}.txt'
        branch = f'receipt-sample-driver-2030-01-02-{self.release_commit[:12]}'
        b_sha = 'd' * 40
        updated_listing = json.dumps(dict(self.listing, status='verified', proof={'receipt': rel}), indent=2) + '\n'
        enc_listing = base64.b64encode(updated_listing.encode('utf-8')).decode('ascii')

        def branch_api(receipt_text):
            enc_r = base64.b64encode(receipt_text.encode('utf-8')).decode('ascii')
            return {
                'POST repos/example-author/WizMarket/git/refs': {'rc': 1, 'stderr': 'gh: Reference already exists (HTTP 422)'},
                f'GET repos/example-author/WizMarket/git/ref/heads/{branch}': {'body': {'ref': f'refs/heads/{branch}', 'object': {'sha': b_sha}}},
                f'GET repos/example-author/WizMarket/contents/{rel}?ref={b_sha}': {'body': {'content': enc_r, 'encoding': 'base64'}},
                f'GET repos/example-author/WizMarket/contents/listings/sample-driver.json?ref={b_sha}': {'body': {'content': enc_listing, 'encoding': 'base64'}},
            }

        out_pr = self.tmp / 'retry-pr'; out_pr.mkdir()
        self.write_gh_state(fail_pr=True)
        r1 = self.run_tool(*self.base_args(out_pr), stdin_text='yes\n')
        self.assertEqual(r1.returncode, 2, r1.stderr)
        self.assertEqual([c for c in self.gh_calls() if c['argv'][:2] == ['release', 'upload']], [])
        expected_text = (out_pr / rel).read_text(encoding='utf-8')
        self.gh_log.unlink(missing_ok=True)
        self.write_gh_state(api=branch_api(expected_text))
        r2 = self.run_tool(*self.base_args(out_pr), stdin_text='yes\n')
        self.assertEqual(r2.returncode, 0, f'stdout={r2.stdout}\nstderr={r2.stderr}')
        self.assertIn('https://github.com/openwizdev/WizMarket/pull/999', r2.stdout)
        self.assertEqual(len([c for c in self.gh_calls() if c['argv'][:2] == ['release', 'upload']]), 1)

        out_next = self.tmp / 'retry-next-day'; out_next.mkdir(); self.gh_log.unlink(missing_ok=True)
        rel_next = f'receipts/sample-driver/2030-01-03-{self.release_commit[:12]}.txt'
        self.write_gh_state(api={f'GET repos/openwizdev/WizMarket/contents/{rel_next}?ref={self.base_sha}': {'rc': 1, 'stderr': 'gh: Not Found (HTTP 404)'}})
        nargs = [a if a != '2030-01-02' else '2030-01-03' for a in self.base_args(out_next)]
        r_next = self.run_tool(*nargs, stdin_text='yes\n')
        self.assertEqual(r_next.returncode, 0, f'stdout={r_next.stdout}\nstderr={r_next.stderr}')

        out_rel = self.tmp / 'retry-rel'; out_rel.mkdir(); self.gh_log.unlink(missing_ok=True)
        rel_with_txt = {'tagName': 'v1.0.0', 'targetCommitish': 'main', 'isDraft': False, 'assets': [{'name': 'driver.tar.gz'}, {'name': 'receipt.txt'}]}
        self.write_gh_state(release=rel_with_txt, release_receipt=expected_text)
        r_same = self.run_tool(*self.base_args(out_rel), stdin_text='yes\n')
        self.assertEqual(r_same.returncode, 0, f'stdout={r_same.stdout}\nstderr={r_same.stderr}')
        self.assertEqual([c for c in self.gh_calls() if c['argv'][:2] == ['release', 'upload']], [])
        out_rel_diff = self.tmp / 'retry-rel-diff'; out_rel_diff.mkdir(); self.gh_log.unlink(missing_ok=True)
        self.write_gh_state(release=rel_with_txt, release_receipt=expected_text.replace('2030-01-02', '2029-12-31'))
        r_diff = self.run_tool(*self.base_args(out_rel_diff), stdin_text='yes\n')
        self.assertEqual(r_diff.returncode, 1, r_diff.stderr)
        self.assertEqual(self.gh_writes(), [])
        self.assertEqual(list(out_rel_diff.rglob('*')), [])

        out_up = self.tmp / 'retry-upload'; out_up.mkdir(); self.gh_log.unlink(missing_ok=True)
        self.write_gh_state(fail_upload=True)
        u1 = self.run_tool(*self.base_args(out_up), stdin_text='yes\n')
        self.assertEqual(u1.returncode, 2, u1.stderr)
        self.gh_log.unlink(missing_ok=True)
        pr_api = dict(branch_api(expected_text))
        pr_api[f'GET repos/openwizdev/WizMarket/pulls?state=open&head=example-author:{branch}&base=main'] = {
            'body': [{'html_url': 'https://github.com/openwizdev/WizMarket/pull/999', 'head': {'sha': b_sha}}]}
        self.write_gh_state(pr_exists=True, api=pr_api)
        u2 = self.run_tool(*self.base_args(out_up), stdin_text='yes\n')
        self.assertEqual(u2.returncode, 0, f'stdout={u2.stdout}\nstderr={u2.stderr}')
        self.assertEqual(len([c for c in self.gh_calls() if c['argv'][:2] == ['release', 'upload']]), 1)

        out_y = self.tmp / 'retry-decline'; out_y.mkdir(); self.gh_log.unlink(missing_ok=True)
        self.write_gh_state()
        self.assertEqual(self.run_tool(*self.base_args(out_y), stdin_text='y\n').returncode, 1)
        self.assertEqual(self.gh_writes(), [])
        self.assertEqual(self.run_tool(*self.base_args(out_y), stdin_text='yes\n').returncode, 0)

        out_to = self.tmp / 'retry-timeout'; out_to.mkdir(); self.gh_log.unlink(missing_ok=True)
        env = dict(os.environ, PATH=f'{self.bin_dir}{os.pathsep}{os.environ.get("PATH", os.defpath)}',
                   FAKE_GH_STATE=str(self.gh_state), FAKE_GH_LOG=str(self.gh_log), GIT_ALLOW_PROTOCOL='file')
        targs = [a if a != '30' else '2' for a in self.base_args(out_to)]
        proc = subprocess.Popen([sys.executable, '-I', str(TOOL), *targs], cwd=str(self.repo_dir), env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2.4)
        _, err_to = proc.communicate('yes\n', timeout=10)
        self.assertEqual(proc.returncode, 2, err_to)
        self.assertIn('total timeout exceeded', err_to)
        self.assertEqual(self.gh_writes(), [])
        self.assertEqual(self.run_tool(*self.base_args(out_to), stdin_text='yes\n').returncode, 0)

        out_ld = self.tmp / 'retry-local-diff'; out_ld.mkdir(); self.gh_log.unlink(missing_ok=True)
        lp = out_ld / rel; lp.parent.mkdir(parents=True); lp.write_text('DIFFERENT\n', encoding='utf-8')
        self.assertEqual(self.run_tool(*self.base_args(out_ld), stdin_text='yes\n').returncode, 1)
        self.assertEqual(lp.read_text(encoding='utf-8'), 'DIFFERENT\n')
        self.assertEqual(self.gh_writes(), [])

        out_bd = self.tmp / 'retry-branch-diff'; out_bd.mkdir(); self.gh_log.unlink(missing_ok=True)
        self.write_gh_state(api=branch_api('DIFFERENT\n'))
        self.assertEqual(self.run_tool(*self.base_args(out_bd), stdin_text='yes\n').returncode, 1)
        self.assertEqual([c for c in self.gh_calls() if c['argv'][:2] in (['pr', 'create'], ['release', 'upload'])], [])

    def test_readme_receipt_section_documents_tool_and_keeps_headers_unique(self):
        text = README.read_text(encoding='utf-8')
        self.assertIn('## Receipt', text); self.assertIn('tools/receipt/receipt.py', text)
        for pref in ('Driver:', 'Login: ', 'Abilities: ', 'Effort:'):
            self.assertEqual(sum(1 for l in text.splitlines() if l.startswith(pref)), 1)


if __name__ == '__main__':
    unittest.main()
