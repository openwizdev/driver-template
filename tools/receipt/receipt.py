#!/usr/bin/env python3
import argparse
import base64
import datetime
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

COMMIT_RE = re.compile(r'^[0-9a-f]{40}\n\Z', re.ASCII)
HEX40_RE = re.compile(r'^[0-9a-f]{40}\Z', re.ASCII)
DRIVER_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*\Z', re.ASCII)
LISTING_RE = re.compile(r'^[a-z0-9-]{2,40}\Z', re.ASCII)
TAG_RE = re.compile(r'^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z', re.ASCII)
REPO_RE = re.compile(r'^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z', re.ASCII)
LOGIN_RE = re.compile(r'^[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}\Z', re.ASCII)
EFFORT_RE = re.compile(r'^[a-z][a-z0-9-]{0,19}\Z', re.ASCII)
SKILL_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,59}\Z', re.ASCII)
DATE_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z', re.ASCII)
VERSION_PASS_RE = re.compile(r'^pass version: openwiz:records v[1-9][0-9]{0,8}, and the schema is driver v1\Z', re.ASCII)
NOTE_ID_RE = re.compile(r'^[0-9]+\Z', re.ASCII)
START_EFFORT_RE = re.compile(
    r'^; effort: (?:'
    r"[a-z][a-z0-9-]{0,19} reached (?:a process the run started|the kit's fake [a-z0-9]+(?:-[a-z0-9]+)* host)"
    r'|refused for [a-z0-9][a-z0-9._-]{0,59} with the refusal text, as the README says'
    r'|refused [a-z][a-z0-9-]{0,19} with the refusal text, a word its README does not list for [a-z0-9][a-z0-9._-]{0,59}'
    r"|a start with it was refused, as the README's Effort: line says"
    r')\Z', re.ASCII)
TOKEN_PASS_RE = re.compile(
    r'^pass token: no login or token passed through the driver'
    r'(?:, and on start, wake and stop the [a-z0-9]+(?:-[a-z0-9]+)* key reached its host only from the key helper, in its header)*\Z',
    re.ASCII)
TOKEN_LINE = 'pass token: no login or token passed through the driver'
STOP_LINE = 'pass stop: the run ended, and a wake after it is refused'
START_PREFIX = 'pass start: the run posted builder status note '
WAKE_PREFIX = 'pass wake: the run edited builder status note '
PRIVATE_PATTERNS = (
    re.compile(r'\b(?:gh[pousr]_|github_pat_|glpat-|xox[abposr]-|sk-|AIza|npm_|(?:AKIA|ASIA)[0-9A-Z]{16})[A-Za-z0-9_-]*'),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----|[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@'),
    re.compile(r'(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret'
               r'|auth[_-]?token|access[_-]?token)\b\s*[:=]\s*\S|\bbearer\s+[A-Za-z0-9._~+/-]{16,}'),
    re.compile(r'\bthr_[A-Za-z0-9]|\b(?:proj|prj|mch|usr|acct|auto|sess?|sbx)_[A-Za-z0-9]'
               r'|\bcr_[0-9a-fA-F]{8}-[0-9a-fA-F]{4}'
               r'|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b'),
    re.compile(r'(?<![\w.~%/-])/(?:home|Users|root|tmp|var/folders|private/var)/|(?<![A-Za-z0-9])[A-Za-z]:\\'),
)
DEFAULT_KIT_REMOTE = 'https://github.com/openwizdev/OpenWiz.git'
DEFAULT_WIZMARKET = 'openwizdev/WizMarket'
REQUIRED_KIT = ('kernel/driver-kit/kit.py', 'kernel/driver-kit/schema.json', 'kernel/records.v1.md')
ACTIVE = [None]


class Refused(Exception):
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


def run_cmd(argv, deadline, cwd=None, env=None, stdin_text=None):
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
    except OSError as exc:
        raise InfraError(f'failed to start {argv[0]}: {exc}')
    ACTIVE[0] = proc
    try:
        out, err = proc.communicate(input=stdin_text, timeout=left(deadline))
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        kill_active()
        proc.communicate()
        raise InfraError('total timeout exceeded')
    finally:
        ACTIVE[0] = None


def unique_pairs(pairs):
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def parse_json_strict(text, label, err_cls=InfraError):
    try:
        return json.loads(text, object_pairs_hook=unique_pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except ValueError:
        raise err_cls(f'{label}: invalid or duplicate-key JSON')


def is_one_line(value, limit=120):
    if not isinstance(value, str) or not value or len(value) > limit or value.startswith(' '):
        return False
    return not any(unicodedata.category(c)[0] == 'C' or unicodedata.category(c) in ('Zl', 'Zp') for c in value)


def has_private(text):
    return any(p.search(text) for p in PRIVATE_PATTERNS)


def read_regular(path, limit, label, err_cls=Refused):
    if path.is_symlink() or not path.is_file():
        raise err_cls(f'{label}: missing or not a regular file')
    data = path.read_bytes()
    if len(data) > limit:
        raise err_cls(f'{label}: file exceeds {limit} bytes')
    return data


def copy_no_symlinks(src, dst):
    if src.is_symlink():
        raise Refused(f'symlink refused: {src.name}')
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            copy_no_symlinks(item, dst / item.name)
    elif src.is_file():
        shutil.copy2(src, dst, follow_symlinks=False)
    else:
        raise Refused(f'missing or unsupported entry: {src.name}')


def parse_readme(path):
    try:
        lines = read_regular(path, 65536, 'README.md').decode('utf-8').replace('\r\n', '\n').split('\n')
    except UnicodeError:
        raise Refused('README.md is not valid UTF-8')
    d_raw = [l for l in lines if l.startswith('Driver:')]
    logins = [l[7:] for l in lines if l.startswith('Login: ')]
    abilities = [l[11:] for l in lines if l.startswith('Abilities: ')]
    efforts = [l for l in lines if l.startswith('Effort:')]
    if (len(lines) > 500 or len(d_raw) != 1 or not d_raw[0].startswith('Driver: ')
            or len(logins) != 1 or len(abilities) != 1 or len(efforts) != 1):
        raise Refused('README.md needs exactly one Driver:, Login:, Abilities:, and Effort: line')
    name, login, ab = d_raw[0][8:], logins[0], abilities[0]
    can = [part.strip() for part in ab.split(',')]
    if (not DRIVER_RE.fullmatch(name) or len(name) > 40 or not is_one_line(login, 200)
            or not is_one_line(ab, 200) or not can or len(can) > 20 or any(not x for x in can)
            or len(set(can)) != len(can)):
        raise Refused('README.md has invalid Driver:, Login:, or Abilities: declaration')
    return name, can


def parse_remote_repo(url):
    m = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([^/\s]+/[^/\s]+?)(?:\.git)?', url.strip())
    if not m or not REPO_RE.fullmatch(m.group(1)):
        raise Refused('could not determine GitHub owner/repo from origin remote; pass --driver-repo')
    return m.group(1)


def git_env():
    return dict(os.environ, GIT_TERMINAL_PROMPT='0')


def verify_kit(kit_dir, commit, deadline):
    rc, out, _ = run_cmd(['git', '-C', str(kit_dir), 'rev-parse', '--verify', 'HEAD^{commit}'], deadline, env=git_env())
    return rc == 0 and out.strip() == commit and all((kit_dir / rel).is_file() for rel in REQUIRED_KIT)


def fetch_kit(dest, remote, commit, deadline):
    env = git_env()
    filt = ['--filter=blob:none'] if remote.startswith(('https://', 'http://')) else []
    for argv in (
        ['git', 'init', '-q', str(dest)],
        ['git', '-C', str(dest), 'remote', 'add', 'origin', '--', remote],
        ['git', '-C', str(dest), 'sparse-checkout', 'init', '--no-cone'],
        ['git', '-C', str(dest), 'sparse-checkout', 'set', '/kernel/', '/adapters/template/', '/wizskills.lock'],
        ['git', '-C', str(dest), 'fetch', '-q', '--depth', '1', *filt, '--no-tags', 'origin', commit],
        ['git', '-C', str(dest), 'checkout', '-q', '--detach', 'FETCH_HEAD'],
    ):
        rc, _, err = run_cmd(argv, deadline, env=env)
        if rc != 0:
            raise InfraError(f'failed to fetch pinned kit {commit}: {err.strip()[:160]}')
    if not verify_kit(dest, commit, deadline):
        raise InfraError(f'fetched kit does not match {commit}')


def acquire_kit(args, commit, tmp, deadline):
    if args.kit_dir:
        src = Path(args.kit_dir).resolve()
        if not verify_kit(src, commit, deadline):
            raise InfraError(f'--kit-dir does not match pinned kit {commit}')
        return src
    if not args.kit_cache:
        src = tmp / 'kit-src'
        fetch_kit(src, args.kit_remote, commit, deadline)
        return src
    cache = Path(args.kit_cache)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / commit
    if target.is_dir() and verify_kit(target, commit, deadline):
        return target
    stage = cache / f'.staging-{os.getpid()}-{secrets.token_hex(4)}'
    try:
        fetch_kit(stage, args.kit_remote, commit, deadline)
        try:
            os.rename(stage, target)
        except OSError:
            if not (target.is_dir() and verify_kit(target, commit, deadline)):
                raise InfraError(f'failed to publish cached kit {commit}')
        return target
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def normalize_kit_output(stdout):
    if '\r' in stdout or not stdout.endswith('\n'):
        raise Refused('kit.py stdout must be LF-terminated')
    lines = stdout.split('\n')[:-1]
    if len(lines) != 5:
        raise Refused('kit.py stdout must contain exactly 5 check lines')
    if not VERSION_PASS_RE.fullmatch(lines[0]):
        raise Refused('unexpected pass version line from kit.py')
    start_rest = lines[1][len(START_PREFIX):] if lines[1].startswith(START_PREFIX) else ''
    start_note, sep, suffix = start_rest.partition('; ')
    if not (lines[1].startswith(START_PREFIX) and NOTE_ID_RE.fullmatch(start_note)
            and (not sep or START_EFFORT_RE.fullmatch('; ' + suffix))):
        raise Refused('unexpected pass start line from kit.py')
    wake_note = lines[2][len(WAKE_PREFIX):] if lines[2].startswith(WAKE_PREFIX) else ''
    if not (lines[2].startswith(WAKE_PREFIX) and NOTE_ID_RE.fullmatch(wake_note)):
        raise Refused('unexpected pass wake line from kit.py')
    if start_note != wake_note:
        raise Refused('start and wake named different builder status notes')
    if lines[3] != STOP_LINE:
        raise Refused('unexpected pass stop line from kit.py')
    if not TOKEN_PASS_RE.fullmatch(lines[4]):
        raise Refused('unexpected pass token line from kit.py')
    return [lines[0], f'{START_PREFIX}<note>', f'{WAKE_PREFIX}<note>', STOP_LINE, TOKEN_LINE]


def build_receipt(listing, host, driver_repo, release_commit, kit_commit, harness, model, date_str, run_by, pass_lines, ticket_repo):
    lines = [
        f'# listing: {listing}', f'# host: {host}', f'# driver: {driver_repo}@{release_commit}',
        f'# kit: openwizdev/OpenWiz@{kit_commit}', f'# harness: {harness}', f'# model: {model}',
        f'# date: {date_str}', f'# run by: {run_by}', *pass_lines, 'Result: 5 of 5 pass',
    ]
    for idx, line in enumerate(lines, 1):
        if ticket_repo in line:
            raise Refused(f'line {idx} leaks throwaway ticket repository')
        if idx == 13 and line == TOKEN_LINE:
            continue
        if has_private(line):
            raise Refused(f'line {idx} holds private-looking data')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def write_receipt_exclusive(out_dir, rel_path, data, allow_identical=False):
    target = Path(out_dir) / rel_path
    if os.path.lexists(target):
        if allow_identical and read_regular(target, 65536, f'existing receipt {target}') == data:
            return target
        raise Refused(f'receipt already exists at {target}; refusing to overwrite')
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.receipt-', suffix='.tmp', dir=str(target.parent))
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        try:
            os.link(tmp, target)
        except FileExistsError:
            if allow_identical and read_regular(target, 65536, f'existing receipt {target}') == data:
                return target
            raise Refused(f'receipt already exists at {target}; refusing to overwrite')
    except OSError as exc:
        raise InfraError(f'could not write receipt: {exc}')
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return target


def gh_json(argv, deadline, label, stdin_obj=None, err_cls=InfraError):
    payload = json.dumps(stdin_obj) if stdin_obj is not None else None
    rc, out, err = run_cmd(['gh', *argv], deadline, stdin_text=payload)
    if rc != 0:
        raise err_cls(f'{label} failed: {err.strip()[:160]}')
    return parse_json_strict(out, label, err_cls=err_cls)


def require_sha(obj, label):
    sha = obj.get('sha') if isinstance(obj, dict) else None
    if not isinstance(sha, str) or not HEX40_RE.fullmatch(sha):
        raise InfraError(f'{label}: missing valid 40-hex sha')
    return sha


def read_repo_file_bytes(repo, path, ref, deadline, label):
    resp = gh_json(['api', f'repos/{repo}/contents/{path}?ref={ref}'], deadline, label, err_cls=Refused)
    if (not isinstance(resp, dict) or resp.get('encoding') != 'base64'
            or not isinstance(resp.get('content'), str) or len(resp['content']) > (1 << 20)):
        raise Refused(f'incomplete {label} content response')
    try:
        return base64.b64decode(re.sub(r'\s+', '', resp['content']), validate=True)
    except ValueError:
        raise Refused(f'could not decode {label} content')


def extract_exact_ref_object(ref_data, want_ref):
    if isinstance(ref_data, list):
        matches = [r for r in ref_data if isinstance(r, dict) and r.get('ref') == want_ref]
        if len(matches) != 1:
            raise Refused(f'ambiguous or missing ref {want_ref} on GitHub')
        ref_obj = matches[0].get('object')
    elif isinstance(ref_data, dict) and ref_data.get('ref') == want_ref:
        ref_obj = ref_data.get('object')
    else:
        raise Refused(f'unexpected ref response for {want_ref}')
    if not isinstance(ref_obj, dict) or not HEX40_RE.fullmatch(str(ref_obj.get('sha', ''))):
        raise Refused(f'invalid ref object for {want_ref} on GitHub')
    return ref_obj


def verify_remote_branch_matches(head_repo, sha, rel_receipt, listing, receipt_bytes, listing_bytes, deadline):
    remote_receipt = read_repo_file_bytes(head_repo, rel_receipt, sha, deadline, 'existing branch receipt')
    remote_listing = read_repo_file_bytes(head_repo, f'listings/{listing}.json', sha, deadline, 'existing branch listing')
    if remote_receipt != receipt_bytes or remote_listing != listing_bytes:
        raise Refused(f'existing branch on {head_repo} at {sha[:12]} does not match this receipt and listing')


def verify_release_and_listing(args, driver_repo, driver_name, release_commit, kit_commit, rel_receipt, tmp, deadline):
    rel = gh_json(['release', 'view', args.tag, '--repo', driver_repo, '--json', 'tagName,targetCommitish,assets,isDraft'],
                  deadline, 'gh release view', err_cls=Refused)
    if (not isinstance(rel, dict) or rel.get('tagName') != args.tag
            or not isinstance(rel.get('assets'), list) or rel.get('isDraft') is not False):
        raise Refused('incomplete, draft, or mismatched release metadata from gh')
    existing_release_receipt = None
    if any(isinstance(a, dict) and a.get('name') == 'receipt.txt' for a in rel['assets']):
        existing_rel_path = tmp / 'existing-release-receipt.txt'
        rc, _, _ = run_cmd(['gh', 'release', 'download', args.tag, '--repo', driver_repo,
                            '--pattern', 'receipt.txt', '--output', str(existing_rel_path)], deadline)
        if rc != 0:
            raise Refused(f'release {args.tag} already has a receipt.txt asset')
        existing_release_receipt = read_regular(existing_rel_path, 65536, 'existing release receipt.txt')
    ref_data = gh_json(['api', f'repos/{driver_repo}/git/ref/tags/{args.tag}'], deadline, 'tag ref read', err_cls=Refused)
    ref_obj = extract_exact_ref_object(ref_data, f'refs/tags/{args.tag}')
    gh_commit = ref_obj['sha']
    if ref_obj.get('type') == 'tag':
        tag_obj = gh_json(['api', f'repos/{driver_repo}/git/tags/{gh_commit}'], deadline, 'annotated tag read', err_cls=Refused)
        inner = tag_obj.get('object') if isinstance(tag_obj, dict) else None
        if not isinstance(inner, dict) or inner.get('type') != 'commit' or not HEX40_RE.fullmatch(str(inner.get('sha', ''))):
            raise Refused('annotated tag did not peel to a commit')
        gh_commit = inner['sha']
    elif ref_obj.get('type') != 'commit':
        raise Refused('tag ref did not point to a commit or annotated tag')
    if gh_commit != release_commit:
        raise Refused(f'GitHub tag {args.tag} points to {gh_commit}, not local release commit {release_commit}')

    main_ref = gh_json(['api', f'repos/{args.wizmarket_repo}/git/ref/heads/main'], deadline, 'WizMarket main ref', err_cls=Refused)
    base_sha = main_ref.get('object', {}).get('sha') if isinstance(main_ref, dict) else None
    if not isinstance(base_sha, str) or not HEX40_RE.fullmatch(base_sha):
        raise Refused('could not read WizMarket main commit SHA')
    try:
        listing_text = read_repo_file_bytes(
            args.wizmarket_repo, f'listings/{args.listing}.json', base_sha, deadline, 'WizMarket listing read'
        ).decode('utf-8')
    except UnicodeError:
        raise Refused('could not decode WizMarket listing JSON')
    listing = parse_json_strict(listing_text, 'WizMarket listing', err_cls=Refused)
    if not isinstance(listing, dict):
        raise Refused('WizMarket listing is not a JSON object')
    tags = listing.get('tags')
    if not isinstance(tags, list) or not (set(tags) & {'driver', 'harness'}):
        raise Refused('WizMarket listing must be tagged driver or harness')
    pkg = listing.get('package')
    expected_url = f'https://github.com/{driver_repo}/releases/download/{args.tag}/driver.tar.gz'
    if (not isinstance(pkg, dict) or pkg.get('driver') != driver_name or pkg.get('version') != args.tag[1:]
            or pkg.get('repository') != driver_repo or pkg.get('commit') != release_commit
            or pkg.get('kit_commit') != kit_commit or pkg.get('asset_url') != expected_url):
        raise Refused('WizMarket listing package block does not match this release commit and kit commit')
    if 'proof' in listing and not isinstance(listing['proof'], dict):
        raise Refused('WizMarket listing has invalid proof field')
    rc, _, err = run_cmd(['gh', 'api', f'repos/{args.wizmarket_repo}/contents/{rel_receipt}?ref={base_sha}'], deadline)
    if rc == 0:
        raise Refused(f'receipt already exists in {args.wizmarket_repo} at {rel_receipt}')
    if '404' not in err and 'Not Found' not in err:
        raise Refused(f'incomplete read checking {rel_receipt} in {args.wizmarket_repo}')
    updated = dict(listing)
    updated['status'] = 'verified'
    proof = dict(updated['proof']) if 'proof' in updated else {}
    proof['receipt'] = rel_receipt
    updated['proof'] = proof
    updated_text = json.dumps(updated, indent=2, ensure_ascii=False) + '\n'
    if args.ticket_repo in updated_text or has_private(updated_text):
        raise Refused('updated listing holds private-looking data')
    return base_sha, updated_text.encode('utf-8'), existing_release_receipt


def publish_receipt(args, driver_repo, release_commit, kit_commit, rel_receipt, receipt_bytes, base_sha, listing_bytes, run_by, tmp, deadline, existing_release_receipt=None):
    wm_name = args.wizmarket_repo.split('/', 1)[1]
    if args.wizmarket_fork:
        head_repo = args.wizmarket_fork
    else:
        wm_meta = gh_json(['api', f'repos/{args.wizmarket_repo}'], deadline, 'WizMarket repo permissions')
        can_push = isinstance(wm_meta, dict) and isinstance(wm_meta.get('permissions'), dict) and wm_meta['permissions'].get('push') is True
        head_repo = args.wizmarket_repo if can_push else f'{run_by}/{wm_name}'
    if head_repo != args.wizmarket_repo:
        rc, _, err = run_cmd(['gh', 'api', f'repos/{head_repo}'], deadline)
        if rc != 0:
            if args.wizmarket_fork or ('404' not in err and 'Not Found' not in err):
                raise InfraError(f'failed to check fork {head_repo}')
            rc2, _, err2 = run_cmd(['gh', 'repo', 'fork', args.wizmarket_repo, '--clone=false'], deadline)
            if rc2 != 0:
                raise InfraError(f'gh repo fork failed: {err2.strip()[:160]}')
        rc, _, err = run_cmd(['gh', 'api', '-X', 'POST', f'repos/{head_repo}/merge-upstream', '-f', 'branch=main'], deadline)
        if rc != 0:
            raise InfraError(f'fork sync failed: {err.strip()[:160]}')
    commit_info = gh_json(['api', f'repos/{head_repo}/git/commits/{base_sha}'], deadline, 'base commit read')
    base_tree = commit_info.get('tree', {}).get('sha') if isinstance(commit_info, dict) else None
    if not isinstance(base_tree, str) or not HEX40_RE.fullmatch(base_tree):
        raise InfraError('could not read WizMarket base tree SHA')
    r_sha = require_sha(gh_json(['api', '-X', 'POST', f'repos/{head_repo}/git/blobs', '--input', '-'], deadline, 'receipt blob',
                        stdin_obj={'content': base64.b64encode(receipt_bytes).decode('ascii'), 'encoding': 'base64'}), 'receipt blob')
    l_sha = require_sha(gh_json(['api', '-X', 'POST', f'repos/{head_repo}/git/blobs', '--input', '-'], deadline, 'listing blob',
                        stdin_obj={'content': base64.b64encode(listing_bytes).decode('ascii'), 'encoding': 'base64'}), 'listing blob')
    tree_sha = require_sha(gh_json(['api', '-X', 'POST', f'repos/{head_repo}/git/trees', '--input', '-'], deadline, 'git tree',
                           stdin_obj={'base_tree': base_tree, 'tree': [
                               {'path': rel_receipt, 'mode': '100644', 'type': 'blob', 'sha': r_sha},
                               {'path': f'listings/{args.listing}.json', 'mode': '100644', 'type': 'blob', 'sha': l_sha},
                           ]}), 'git tree')
    commit_sha = require_sha(gh_json(['api', '-X', 'POST', f'repos/{head_repo}/git/commits', '--input', '-'], deadline, 'git commit',
                             stdin_obj={'message': f'Verify {args.listing} at {driver_repo}@{release_commit[:12]}',
                                        'tree': tree_sha, 'parents': [base_sha]}), 'git commit')
    branch = f'receipt-{args.listing}-{args.date}-{release_commit[:12]}'
    rc, ref_out, ref_err = run_cmd(['gh', 'api', '-X', 'POST', f'repos/{head_repo}/git/refs', '--input', '-'], deadline,
                                   stdin_text=json.dumps({'ref': f'refs/heads/{branch}', 'sha': commit_sha}))
    if rc != 0:
        if 'Reference already exists' in ref_err or '422' in ref_err:
            ref_info = gh_json(['api', f'repos/{head_repo}/git/ref/heads/{branch}'], deadline, 'existing branch read', err_cls=Refused)
            existing_sha = extract_exact_ref_object(ref_info, f'refs/heads/{branch}')['sha']
            verify_remote_branch_matches(head_repo, existing_sha, rel_receipt, args.listing, receipt_bytes, listing_bytes, deadline)
        else:
            raise InfraError(f'git ref failed: {ref_err.strip()[:160]}')
    else:
        parse_json_strict(ref_out, 'git ref')
    head_owner = head_repo.split('/', 1)[0]
    head_ref = branch if head_repo == args.wizmarket_repo else f'{head_owner}:{branch}'
    pr_title = f'Verify {args.listing} ({driver_repo} {args.tag})'
    pr_body = (f'Adds the 14-line kit receipt `{rel_receipt}` and marks `listings/{args.listing}.json` as `verified`.\n\n'
               f'- Driver: `{driver_repo}@{release_commit}` (`{args.tag}`)\n'
               f'- Kit: `openwizdev/OpenWiz@{kit_commit}`\n- Result: `5 of 5 pass`\n')
    rc, out, err = run_cmd(['gh', 'pr', 'create', '--repo', args.wizmarket_repo, '--base', 'main', '--head', head_ref,
                            '--title', pr_title, '--body', pr_body], deadline)
    if rc == 0 and out.strip():
        pr_url = out.strip()
    elif 'already exists' in err.lower():
        prs = gh_json(['api', f'repos/{args.wizmarket_repo}/pulls?state=open&head={head_owner}:{branch}&base=main'],
                      deadline, 'existing pull request read', err_cls=Refused)
        if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], dict):
            raise Refused(f'pull request already exists for {head_ref}, but could not verify a single open pull request')
        pr_url = prs[0].get('html_url')
        pr_sha = prs[0].get('head', {}).get('sha') if isinstance(prs[0].get('head'), dict) else None
        if (not isinstance(pr_url, str) or not pr_url.startswith(f'https://github.com/{args.wizmarket_repo}/pull/')
                or not isinstance(pr_sha, str) or not HEX40_RE.fullmatch(pr_sha)):
            raise Refused(f'incomplete existing pull request metadata for {head_ref}')
        verify_remote_branch_matches(head_repo, pr_sha, rel_receipt, args.listing, receipt_bytes, listing_bytes, deadline)
    else:
        raise InfraError(f'gh pr create failed: {err.strip()[:160]}')
    if existing_release_receipt is None:
        upload_path = tmp / 'receipt.txt'
        upload_path.write_bytes(receipt_bytes)
        rc, _, err = run_cmd(['gh', 'release', 'upload', args.tag, str(upload_path), '--repo', driver_repo], deadline)
        if rc != 0:
            raise InfraError(f'gh release upload failed: {err.strip()[:160]}')
    return pr_url


def run_tool(args, deadline):
    repo = Path(args.repo_dir).resolve()
    raw_commit = read_regular(repo / 'kit-commit', 64, 'kit-commit', InfraError).decode('ascii', 'replace')
    if not COMMIT_RE.fullmatch(raw_commit):
        raise InfraError('kit-commit must be 40 lowercase hex characters followed by one LF')
    kit_commit = raw_commit[:-1]
    driver_name, readme_can = parse_readme(repo / 'README.md')
    if (repo / 'driver').is_symlink() or not (repo / 'driver').is_file() or not os.access(repo / 'driver', os.X_OK):
        raise Refused('executable regular file driver is missing')
    schema_bytes = read_regular(repo / 'schema.json', 1 << 20, 'schema.json')
    driver_repo = args.driver_repo
    if not driver_repo:
        rc, out, _ = run_cmd(['git', '-C', str(repo), 'remote', 'get-url', 'origin'], deadline, env=git_env())
        if rc != 0:
            raise Refused('could not read origin remote; pass --driver-repo')
        driver_repo = parse_remote_repo(out)
    rc, tag_out, _ = run_cmd(['git', '-C', str(repo), 'rev-parse', '--verify', f'refs/tags/{args.tag}^{{commit}}'], deadline, env=git_env())
    release_commit = tag_out.strip()
    if rc != 0 or not HEX40_RE.fullmatch(release_commit):
        raise Refused(f'local tag {args.tag} does not resolve to a commit')
    rc, head_out, _ = run_cmd(['git', '-C', str(repo), 'rev-parse', '--verify', 'HEAD^{commit}'], deadline, env=git_env())
    if rc != 0 or head_out.strip() != release_commit:
        raise Refused(f'HEAD must match tag {args.tag} ({release_commit}) before running the receipt tool')
    rc, status_out, _ = run_cmd(['git', '-C', str(repo), 'status', '--porcelain', '--', 'driver', 'schema.json', 'README.md', 'kit-commit'], deadline, env=git_env())
    if rc != 0 or status_out.strip():
        raise Refused('driver repository has uncommitted changes in released files')
    user = gh_json(['api', 'user'], deadline, 'gh api user')
    run_by = user.get('login') if isinstance(user, dict) else None
    if not isinstance(run_by, str) or not LOGIN_RE.fullmatch(run_by):
        raise InfraError('gh api user did not return a valid GitHub login')
    for field_name, val in (('--host', args.host), ('--harness', args.harness), ('--model', args.model)):
        if has_private(val) or args.ticket_repo in val:
            raise Refused(f'{field_name} holds private-looking data')
    rel_receipt = f'receipts/{args.listing}/{args.date}-{release_commit[:12]}.txt'
    local_receipt = Path(args.out) / rel_receipt
    if os.path.lexists(local_receipt):
        if args.receipt_only or local_receipt.is_symlink() or not local_receipt.is_file():
            raise Refused(f'receipt already exists at {local_receipt}; refusing to overwrite')
    base_sha = listing_bytes = existing_release_receipt = None
    with tempfile.TemporaryDirectory(prefix='openwiz-receipt-') as raw_tmp:
        tmp = Path(raw_tmp)
        if not args.receipt_only:
            base_sha, listing_bytes, existing_release_receipt = verify_release_and_listing(
                args, driver_repo, driver_name, release_commit, kit_commit, rel_receipt, tmp, deadline)
        kit_src = acquire_kit(args, kit_commit, tmp, deadline)
        kit = tmp / 'kit'
        shutil.copytree(kit_src / 'kernel', kit / 'kernel', symlinks=True)
        if (kit_src / 'adapters' / 'template').is_dir():
            shutil.copytree(kit_src / 'adapters' / 'template', kit / 'adapters' / 'template', symlinks=True)
        if schema_bytes != (kit / 'kernel' / 'driver-kit' / 'schema.json').read_bytes():
            raise Refused('schema.json differs from pinned kernel/driver-kit/schema.json')
        staged = kit / 'drivers' / driver_name
        staged.mkdir(parents=True)
        for name in ('driver', 'schema.json', 'README.md'):
            copy_no_symlinks(repo / name, staged / name)
        if args.tracker and (repo / 'fixtures').exists():
            copy_no_symlinks(repo / 'fixtures', staged / 'fixtures')
        home_dir = tmp / 'home'
        home_dir.mkdir(mode=0o755)
        rc, ver_out, ver_err = run_cmd([str(staged / 'driver'), 'version'], deadline, cwd=str(kit),
                                       env={'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(home_dir)})
        if rc != 0:
            raise Refused(f'driver version exited {rc}: {ver_err.strip()[:120]}')
        ver = parse_json_strict(ver_out, 'driver version', err_cls=Refused)
        if (not isinstance(ver, dict) or set(ver) != {'driver', 'records', 'can'} or ver['driver'] != driver_name
                or ver['can'] != readme_can or not isinstance(ver['records'], list) or not ver['records']):
            raise Refused('README.md Driver:/Abilities: disagrees with driver version')
        wait_s = min(args.wait, max(1, int(left(deadline))))
        kit_cmd = [sys.executable, '-I', str(kit / 'kernel' / 'driver-kit' / 'kit.py'),
                   '--driver', str(staged / 'driver'), '--repo', args.ticket_repo, '--ticket', str(args.ticket),
                   '--harness', args.harness, '--model', args.model, '--skill', args.skill, '--wait', str(wait_s)]
        if args.effort:
            kit_cmd += ['--effort', args.effort]
        kit_env = None
        if args.tracker:
            kit_cmd += ['--tracker', str(Path(args.tracker).resolve())]
            kit_env = dict(os.environ)
            extra = [str(d) for d in (kit / 'kernel' / 'driver-kit' / 'fixtures', staged / 'fixtures') if d.is_dir()]
            if extra:
                kit_env['PATH'] = os.pathsep.join([*extra, kit_env.get('PATH', os.defpath)])
        rc, out, err = run_cmd(kit_cmd, deadline, cwd=str(kit), env=kit_env)
        if rc == 2:
            raise InfraError(f'kit.py could not run: {err.strip()[:160]}')
        if rc != 0:
            raise Refused('kit checks did not all pass')
        pass_lines = normalize_kit_output(out)
        receipt_bytes = build_receipt(args.listing, args.host, driver_repo, release_commit, kit_commit,
                                      args.harness, args.model, args.date, run_by, pass_lines, args.ticket_repo)
        if existing_release_receipt is not None and existing_release_receipt != receipt_bytes:
            raise Refused(f'release {args.tag} already has a different receipt.txt asset; refusing to overwrite')
        written = write_receipt_exclusive(args.out, rel_receipt, receipt_bytes, allow_identical=not args.receipt_only)
        if args.receipt_only:
            print(f'ok: receipt written to {written}')
            return 0
        sys.stdout.write(receipt_bytes.decode('utf-8'))
        if existing_release_receipt is None:
            sys.stdout.write(f'Plan: open a pull request on {args.wizmarket_repo} and attach receipt.txt to {driver_repo} {args.tag}.\n')
        else:
            sys.stdout.write(f'Plan: open a pull request on {args.wizmarket_repo} (identical receipt.txt already attached to {driver_repo} {args.tag}).\n')
        sys.stdout.write("Type 'yes' to continue: ")
        sys.stdout.flush()
        answer = sys.stdin.readline().rstrip('\r\n')
        if answer != 'yes':
            raise Refused("aborted: explicit 'yes' required; nothing attached and no pull request opened")
        pr_url = publish_receipt(args, driver_repo, release_commit, kit_commit, rel_receipt, receipt_bytes,
                                 base_sha, listing_bytes, run_by, tmp, deadline,
                                 existing_release_receipt=existing_release_receipt)
        if existing_release_receipt is None:
            print(f'ok: attached receipt.txt to {driver_repo} {args.tag} and opened {pr_url}')
        else:
            print(f'ok: verified existing receipt.txt on {driver_repo} {args.tag} and opened {pr_url}')
        return 0


def valid_date(value):
    if not DATE_RE.fullmatch(value):
        return False
    try:
        datetime.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description='Run the pinned OpenWiz driver kit, write a WizMarket v1 receipt, and publish only after explicit yes.')
    ap.add_argument('--listing', required=True)
    ap.add_argument('--host', required=True)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--ticket-repo', required=True)
    ap.add_argument('--ticket', type=int, required=True)
    ap.add_argument('--harness', required=True)
    ap.add_argument('--model', required=True)
    ap.add_argument('--effort')
    ap.add_argument('--skill', default='build-ticket')
    ap.add_argument('--driver-repo')
    ap.add_argument('--wizmarket-repo', default=DEFAULT_WIZMARKET)
    ap.add_argument('--wizmarket-fork')
    ap.add_argument('--repo-dir', default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument('--out', default=str(Path.home() / '.local' / 'state' / 'openwiz-receipts'))
    ap.add_argument('--kit-dir')
    ap.add_argument('--kit-cache')
    ap.add_argument('--kit-remote', default=DEFAULT_KIT_REMOTE)
    ap.add_argument('--tracker')
    ap.add_argument('--date', default=datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d'))
    ap.add_argument('--wait', type=int, default=900)
    ap.add_argument('--timeout', type=int, default=1800)
    ap.add_argument('--receipt-only', action='store_true')
    args = ap.parse_args(argv)
    bad = (
        not LISTING_RE.fullmatch(args.listing) or not TAG_RE.fullmatch(args.tag)
        or not REPO_RE.fullmatch(args.ticket_repo) or args.ticket <= 0
        or not is_one_line(args.host) or not is_one_line(args.harness) or not is_one_line(args.model)
        or (args.effort is not None and not EFFORT_RE.fullmatch(args.effort))
        or not SKILL_RE.fullmatch(args.skill)
        or (args.driver_repo is not None and not REPO_RE.fullmatch(args.driver_repo))
        or not REPO_RE.fullmatch(args.wizmarket_repo)
        or (args.wizmarket_fork is not None and not REPO_RE.fullmatch(args.wizmarket_fork))
        or not valid_date(args.date) or args.wait <= 0 or args.timeout <= 0
        or not args.kit_remote or args.kit_remote.startswith('-')
    )
    if bad:
        print('receipt.py: invalid arguments', file=sys.stderr)
        return 2
    deadline = time.monotonic() + args.timeout
    prev_term, prev_int = signal.signal(signal.SIGTERM, on_signal), signal.signal(signal.SIGINT, on_signal)
    try:
        return run_tool(args, deadline)
    except Refused as exc:
        print(f'receipt.py: {exc}', file=sys.stderr)
        return 1
    except InfraError as exc:
        print(f'receipt.py: {exc}', file=sys.stderr)
        return 2
    finally:
        kill_active()
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


if __name__ == '__main__':
    sys.exit(main())
