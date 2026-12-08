#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata

sys.dont_write_bytecode = True

COMMIT_RE = re.compile(r'^[0-9a-f]{40}\n\Z')
DRIVER_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*\Z')
HARNESS_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,59}\Z')
DEFAULT_REMOTE = 'https://github.com/openwizdev/OpenWiz.git'
TOOLS = ('sh', 'ps', 'lsof', 'awk', 'sleep', 'dirname', 'true')
CHECKS = ('version', 'start', 'wake', 'stop', 'token')
REQUIRED_KIT = ('kernel/driver-kit/kit.py', 'kernel/driver-kit/schema.json', 'kernel/records.v1.md')
TRACKER_BODY = (
    '<!-- openwiz:status v1 -->\nagent: builder\nstate: stopped\nharness: Fake\nmodel: m\n'
    'skills: build-ticket@0.1.2\nstep: an earlier run\ntime: 2030-01-02T03:04:05Z\n'
)
ACTIVE = [None]


class CheckFail(Exception):
    pass


class InfraError(Exception):
    pass


def kill_active():
    proc = ACTIVE[0]
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


def on_signal(signum, _frame):
    kill_active()
    raise InfraError(f'interrupted by signal {signum}')


def left(deadline):
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise InfraError('total timeout exceeded')
    return rem


def run_cmd(argv, deadline, cwd=None, env=None):
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    ACTIVE[0] = proc
    try:
        out, err = proc.communicate(timeout=left(deadline))
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        kill_active()
        proc.communicate()
        raise InfraError('total timeout exceeded')
    finally:
        ACTIVE[0] = None


def read_regular(path, limit, label, err_cls=CheckFail):
    if path.is_symlink() or not path.is_file():
        raise err_cls(f'{label}: missing or not a regular file')
    data = path.read_bytes()
    if len(data) > limit:
        raise err_cls(f'{label}: file exceeds {limit} bytes')
    return data


def unique_pairs(pairs):
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def copy_no_symlinks(src, dst):
    if src.is_symlink():
        raise CheckFail(f'fail layout: symlink refused: {src.name}')
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            copy_no_symlinks(item, dst / item.name)
    elif src.is_file():
        shutil.copy2(src, dst, follow_symlinks=False)
    else:
        raise CheckFail(f'fail layout: missing or unsupported entry: {src.name}')


def parse_readme(path):
    try:
        lines = read_regular(path, 65536, 'fail readme').decode('utf-8').replace('\r\n', '\n').split('\n')
    except UnicodeError:
        raise CheckFail('fail readme: README.md is not valid UTF-8')
    d_raw = [l for l in lines if l.startswith('Driver:')]
    logins = [l[7:] for l in lines if l.startswith('Login: ')]
    abilities = [l[11:] for l in lines if l.startswith('Abilities: ')]
    efforts = [l for l in lines if l.startswith('Effort:')]
    if (len(lines) > 500 or len(d_raw) != 1 or not d_raw[0].startswith('Driver: ')
            or len(logins) != 1 or len(abilities) != 1 or len(efforts) != 1):
        raise CheckFail('fail readme: README.md needs exactly one Driver:, Login:, Abilities:, and Effort: line')
    name, login, ab = d_raw[0][8:], logins[0], abilities[0]
    bad_ch = any(unicodedata.category(c)[0] == 'C' or unicodedata.category(c) in ('Zl', 'Zp')
                 for s in (login, ab) for c in s)
    can = [part.strip() for part in ab.split(',')]
    if (not DRIVER_RE.fullmatch(name) or len(name) > 40 or not login.strip() or len(login) > 200
            or len(ab) > 200 or bad_ch or not can or len(can) > 20 or any(not x for x in can)
            or len(set(can)) != len(can)):
        raise CheckFail('fail readme: invalid Driver:, Login:, or Abilities: declaration')
    return name, can


def verify_kit(kit_dir, commit, deadline):
    rc, out, _ = run_cmd(['git', '-C', str(kit_dir), 'rev-parse', '--verify', 'HEAD^{commit}'], deadline)
    return rc == 0 and out.strip() == commit and all((kit_dir / rel).is_file() for rel in REQUIRED_KIT)


def fetch_kit(dest, remote, commit, deadline):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    filt = ['--filter=blob:none'] if remote.startswith(('https://', 'http://')) else []
    cmds = (
        ['git', 'init', '-q', str(dest)],
        ['git', '-C', str(dest), 'remote', 'add', 'origin', '--', remote],
        ['git', '-C', str(dest), 'sparse-checkout', 'init', '--no-cone'],
        ['git', '-C', str(dest), 'sparse-checkout', 'set', '/kernel/', '/adapters/template/', '/wizskills.lock'],
        ['git', '-C', str(dest), 'fetch', '-q', '--depth', '1', *filt, '--no-tags', 'origin', commit],
        ['git', '-C', str(dest), 'checkout', '-q', '--detach', 'FETCH_HEAD'],
    )
    for argv in cmds:
        rc, _, err = run_cmd(argv, deadline, env=env)
        if rc != 0:
            raise InfraError(f'failed to fetch pinned kit {commit}: {err.strip()[:180]}')
    if not verify_kit(dest, commit, deadline):
        raise InfraError(f'fetched kit does not match {commit}')


def acquire_kit(cache_arg, remote, commit, tmp, deadline):
    if not cache_arg:
        src = tmp / 'kit-src'
        fetch_kit(src, remote, commit, deadline)
        return src
    cache = Path(cache_arg)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / commit
    if target.is_dir() and verify_kit(target, commit, deadline):
        return target
    stage = cache / f'.staging-{os.getpid()}-{secrets.token_hex(4)}'
    try:
        fetch_kit(stage, remote, commit, deadline)
        try:
            os.rename(stage, target)
        except OSError:
            if not (target.is_dir() and verify_kit(target, commit, deadline)):
                raise InfraError(f'failed to publish cached kit {commit}')
        return target
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def run_checks(args, deadline):
    repo = Path(args.repo_dir).resolve()
    raw_commit = read_regular(repo / 'kit-commit', 64, 'kit-commit', InfraError).decode('ascii', 'replace')
    if not COMMIT_RE.fullmatch(raw_commit):
        raise InfraError('kit-commit must be 40 lowercase hex characters followed by one LF')
    commit, (driver_name, readme_can) = raw_commit[:-1], parse_readme(repo / 'README.md')
    if (repo / 'driver').is_symlink() or not (repo / 'driver').is_file() or not os.access(repo / 'driver', os.X_OK):
        raise CheckFail('fail driver: executable regular file driver is missing')
    schema_bytes = read_regular(repo / 'schema.json', 1 << 20, 'fail schema')
    with tempfile.TemporaryDirectory(prefix='openwiz-fixture-ci-') as raw_tmp:
        tmp = Path(raw_tmp)
        kit_src, kit = acquire_kit(args.kit_cache, args.kit_remote, commit, tmp, deadline), tmp / 'kit'
        shutil.copytree(kit_src / 'kernel', kit / 'kernel', symlinks=True)
        if (kit_src / 'adapters' / 'template').is_dir():
            shutil.copytree(kit_src / 'adapters' / 'template', kit / 'adapters' / 'template', symlinks=True)
        if schema_bytes != (kit / 'kernel' / 'driver-kit' / 'schema.json').read_bytes():
            raise CheckFail('fail schema: schema.json differs from pinned kernel/driver-kit/schema.json')
        staged = kit / 'drivers' / driver_name
        staged.mkdir(parents=True)
        files = ('driver', 'schema.json', 'README.md') + (() if args.skip_driver_tests else ('test_driver.py',))
        for name in files:
            copy_no_symlinks(repo / name, staged / name)
        if (repo / 'fixtures').exists():
            copy_no_symlinks(repo / 'fixtures', staged / 'fixtures')
        tools_dir, home_dir, state_dir = tmp / 'tools', tmp / 'home', tmp / 'state'
        for d, mode in ((tools_dir, 0o755), (home_dir, 0o755), (state_dir, 0o700)):
            d.mkdir(mode=mode)
        for tool in TOOLS:
            if found := shutil.which(tool):
                (tools_dir / tool).symlink_to(found)
        (tools_dir / 'python3').symlink_to(sys.executable)
        rc, out, err = run_cmd([str(staged / 'driver'), 'version'], deadline, cwd=str(kit),
                               env={'PATH': str(tools_dir), 'HOME': str(home_dir)})
        if rc != 0:
            raise CheckFail(f'fail readme: driver version exited {rc}: {err.strip()[:160]}')
        try:
            ver = json.loads(out, object_pairs_hook=unique_pairs)
        except ValueError:
            raise CheckFail('fail readme: driver version answer is not valid JSON')
        if (not isinstance(ver, dict) or set(ver) != {'driver', 'records', 'can'} or ver['driver'] != driver_name
                or ver['can'] != readme_can or not isinstance(ver['records'], list) or not ver['records']):
            raise CheckFail('fail readme: README.md Driver:/Abilities: disagrees with driver version')
        if not args.skip_driver_tests:
            rc, out, err = run_cmd([sys.executable, '-I', str(staged / 'test_driver.py')], deadline, cwd=str(kit),
                                   env={'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(home_dir)})
            if rc != 0:
                sys.stderr.write((out + err)[-2000:])
                raise CheckFail('fail driver-tests: test_driver.py failed')
        tracker = tmp / 'tracker.json'
        tracker.write_text(json.dumps({'record_authors': ['Example-Bot[bot]'], 'comments': [{
            'id': 1, 'author': 'example-bot[bot]', 'updated_at': '2030-01-02T03:04:05Z', 'body': TRACKER_BODY,
        }]}), encoding='utf-8')
        kit_env = {'PATH': f'{kit / "kernel" / "driver-kit" / "fixtures"}{os.pathsep}{tools_dir}',
                   'HOME': str(home_dir), 'KIT_TRACKER': str(tracker),
                   'OPENWIZ_TEMPLATE_STATE': str(state_dir), 'OPENWIZ_TEMPLATE_LIVE': '1'}
        wait_s = min(args.wait, max(1, int(left(deadline))))
        rc, out, err = run_cmd([sys.executable, '-I', str(kit / 'kernel' / 'driver-kit' / 'kit.py'),
                                '--driver', str(staged / 'driver'), '--repo', 'example/site', '--ticket', '7',
                                '--harness', args.harness, '--model', 'Synthetic 1', '--tracker', str(tracker),
                                '--wait', str(wait_s)], deadline, cwd=str(kit), env=kit_env)
        if out:
            sys.stdout.write(out if out.endswith('\n') else out + '\n')
        if err:
            sys.stderr.write(err if err.endswith('\n') else err + '\n')
        lines = out.splitlines()
        if rc == 2:
            raise InfraError('kit.py could not run')
        if rc != 0 or len(lines) != 5 or not all(l.startswith(f'pass {c}: ') for l, c in zip(lines, CHECKS)):
            raise CheckFail('fail kit: kit checks did not all pass')
        print(f'ok: {driver_name} passed schema, README, and 5 of 5 kit checks at {commit}')


def main(argv=None):
    ap = argparse.ArgumentParser(description='Run driver tests and pinned OpenWiz kit checks on fixtures.')
    ap.add_argument('--repo-dir', default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument('--kit-cache')
    ap.add_argument('--kit-remote', default=DEFAULT_REMOTE)
    ap.add_argument('--harness', default='fake-harness')
    ap.add_argument('--wait', type=int, default=15)
    ap.add_argument('--timeout', type=int, default=180)
    ap.add_argument('--skip-driver-tests', action='store_true')
    args = ap.parse_args(argv)
    if (args.wait <= 0 or args.timeout <= 0 or not args.kit_remote
            or args.kit_remote.startswith('-') or not HARNESS_RE.fullmatch(args.harness)):
        print('check-fixtures.py: invalid arguments', file=sys.stderr)
        return 2
    deadline = time.monotonic() + args.timeout
    prev_term, prev_int = signal.signal(signal.SIGTERM, on_signal), signal.signal(signal.SIGINT, on_signal)
    try:
        run_checks(args, deadline)
        return 0
    except CheckFail as e:
        print(str(e), file=sys.stderr)
        return 1
    except InfraError as e:
        print(f'check-fixtures.py: {e}', file=sys.stderr)
        return 2
    finally:
        kill_active()
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


if __name__ == '__main__':
    sys.exit(main())
