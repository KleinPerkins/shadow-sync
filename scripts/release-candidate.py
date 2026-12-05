#!/usr/bin/env python3
"""Owner-local first MVP candidate automation; never installs or activates updates.

Public tags/drafts reserve version/build before Apple effects, with no assets.
Private retained attempt state and existing delivery own qualification publication.
Ambiguous effects never trigger automatic retries or allocation reuse.
"""
import argparse
import fcntl
import io
import tarfile
import base64
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from functools import wraps
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import stat
import subprocess
import sys
from types import SimpleNamespace
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPO = 'KleinPerkins/shadow-sync'
REPO_ID = 1442961455
API = 'https://api.github.com/repos/' + REPO
SIGNING_CONFIG = ('SIGNING_KEYCHAIN', 'NOTARY_PROFILE', 'APPLE_TEAM_ID', 'APPLE_SIGNING_IDENTITY',
                  'SPARKLE_PRIVATE_ED_KEY', 'SPARKLE_PUBLIC_ED_KEY')
STAGE_SECONDS = {'prepare': 5400, 'sign': 5400, 'publish': 1800, 'cleanup': 600}


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


app_credentials = load('app-credential-readiness')
execution = load('release-credential-readiness')
assembly = load('assemble-release-bundle')
notary = load('notarize-release-bundle')
delivery = load('delivery')
load('github_automation')
controls = load('reviewer_app')
require, Refusal, sha = execution.require, execution.Refusal, assembly.sha
SIGNING_INPUTS = frozenset((*SIGNING_CONFIG, *execution.CONFIG))


def context(env):
    # This is an explicitly invoked owner command. Hosted or self-hosted Actions
    # cannot impersonate the original owner configuration/authentication context.
    require(not env.get('GITHUB_ACTIONS') and sys.platform == 'darwin' and os.getuid() != 0,
            'owner-local-context')
    revision = env.get('RELEASE_SOURCE_REVISION', '')
    require(re.fullmatch('[0-9a-f]{40}', revision) and revision != '0' * 40
            and re.fullmatch('[1-9][0-9]{0,19}', env.get('RELEASE_ATTEMPT_ID', '')), 'release-identity')
    return revision


def work_directory(env):
    context(env)
    path = delivery.outside_git(env['RELEASE_WORK_DIRECTORY'])
    root = Path('/private/tmp').resolve(strict=True)
    resolved = path.resolve()
    require(path == resolved and resolved != root and resolved.is_relative_to(root), 'private-build-root')
    delivery.private_directory(resolved.parent)
    return resolved


def qualified_target(env):
    build = env.get('RELEASE_TARGET_SYSTEM_BUILD', '')
    require(re.fullmatch(r'[A-Za-z0-9]{4,32}', build), 'target-system-build')
    path = ROOT / 'Resources/command-graphs.json'
    catalog = assembly.json_file(path)
    contract = assembly.json_file(ROOT / 'Resources/release-contract.json')
    require(sha(path) == contract['command_graphs_sha256'] and
            catalog['schema'] == 'shadow-sync-command-graphs/v1', 'target-command-graph-binding')
    git_paths = ['/usr/bin/git', '/Library/Developer/CommandLineTools/usr/bin/git']
    adapters = {'launchctl-read/v1': ['/bin/launchctl'], 'signature-check/v1': ['/usr/bin/codesign'],
                'discovery-git/v1': git_paths, 'system-git-config/v1': git_paths,
                'policy-classify/v1': ['Contents/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python']}
    entries = [row for row in catalog['graphs'] if row['system_build'] == build and row['architecture'] == 'arm64']
    require(sorted(row['adapter'] for row in entries) == sorted(adapters),
            'target-command-graphs-unqualified')
    receipts = delivery.private_directory(Path(env.get('RELEASE_TARGET_QUALIFICATION_DIRECTORY', '')))
    for row in entries:
        adapter, digest, tools = row['adapter'], row['qualification_sha256'], row['tools']
        require(re.fullmatch(r'[a-f0-9]{64}', digest) and digest != '0' * 64
                and isinstance(tools, list) and all(isinstance(tool, dict) and set(tool) == {'path', 'cdhash'}
                    and isinstance(tool['cdhash'], str) and re.fullmatch(r'[a-f0-9]{40}', tool['cdhash'])
                    and tool['cdhash'] != '0' * 40 for tool in tools)
                and [tool['path'] for tool in tools] == adapters[adapter], 'target-command-graphs-unqualified')
        with attempt_directory(receipts) as (directory, _):
            receipt_hash, raw = bound_attempt_file(directory, digest + '.json', maximum=65_536, read_record=True)
        expected = dict(schema='shadow-sync-command-graph-qualification/v1', result='passed',
                        adapter=adapter, architecture='arm64', system_build=build, tools=tools)
        require(receipt_hash == digest and app_credentials.decode(raw) == expected, 'target-qualification-receipt-mismatch')
    return build


def metadata():
    info = plistlib.loads((ROOT / 'Resources/Info.plist').read_bytes())
    version, build = info['CFBundleShortVersionString'], info['CFBundleVersion']
    require((version, build) == ('0.10.0', '15'), 'mvp-allocation-scope')
    return dict(version=version, build=build, tag='candidate-v' + version + '-build' + build)


def read(path):
    notary.regular(path, 8_388_608)
    return assembly.json_file(path)


def write(path, value):
    # Exclusive file creation and its directory entry must both be durable before
    # allocation, signing or publication can start. Keep the intent on any error.
    execution.write_json(path, value)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def closed_environment(env):
    original = dict(os.environ)
    allowed = execution.child_environment(env)
    if 'SHADOW_SYNC_DELIVERY_NODE' in env:
        allowed['SHADOW_SYNC_DELIVERY_NODE'] = env['SHADOW_SYNC_DELIVERY_NODE']
    try:
        os.environ.clear()
        os.environ.update(allowed)
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)


def isolated_stage(function):
    @wraps(function)
    def invoke(api, env, **kwargs):
        with closed_environment(env):
            return function(api, env, **kwargs)
    return invoke


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refusal('unexpected-api-redirect')

def require_public_reservation(authorization, tag, revision):
    require(isinstance(tag, str) and re.fullmatch(r'candidate-v[0-9]+\.[0-9]+\.[0-9]+-build[1-9][0-9]*', tag)
            and isinstance(revision, str) and re.fullmatch('[0-9a-f]{40}', revision)
            and revision != '0' * 40 and authorization == tag + '@' + revision,
            'explicit-public-reservation')


def require_attempt_approval(approval, operation, prepared, receipt_sha256):
    expected = f"{operation}@{prepared['tag']}@{prepared['revision']}@{prepared['run_id']}@{receipt_sha256}"
    require(approval == expected, 'explicit-' + operation + '-approval')


def require_signing_approvals(work, prepared, signing_approval, notarization_approval):
    prepared_sha256 = sha(work / 'prepared.json')
    require_attempt_approval(signing_approval, 'sign', prepared, prepared_sha256)
    require_attempt_approval(notarization_approval, 'notarize', prepared, prepared_sha256)


@contextmanager
def attempt_directory(work):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(work, flags)
    try:
        opened = os.fstat(descriptor)
        require(opened.st_uid == os.getuid() and stat.S_IMODE(opened.st_mode) == 0o700, 'private-attempt')

        def recheck():
            current = work.lstat()
            require(os.path.samestat(opened, current) and current.st_mode == opened.st_mode
                    and current.st_uid == opened.st_uid, 'attempt-directory-changed')

        recheck()
        yield descriptor, recheck
        recheck()
    finally:
        os.close(descriptor)


def bound_attempt_file(directory, name, *, maximum, read_record=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1
                and not before.st_mode & 0o022 and 0 < before.st_size <= maximum, 'private-attempt-input')
        raw = stream.read(maximum + 1) if read_record else None
        digest = hashlib.sha256()
        if raw is None:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
                require(stream.tell() <= before.st_size, 'attempt-input-grew')
        else:
            digest.update(raw)
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        after = os.fstat(stream.fileno())
        require(stream.tell() == before.st_size and os.path.samestat(before, current)
                and after.st_mode == current.st_mode == before.st_mode
                and after.st_ctime_ns == current.st_ctime_ns == before.st_ctime_ns,
                'attempt-input-changed')
        return digest.hexdigest(), raw


class GitHub:
    def __init__(self, token, *, read_only=False, public_reservation=None):
        require(isinstance(token, str) and token and '\n' not in token, 'github-token')
        self.token = token
        self.read_only = read_only
        self.public_reservation = public_reservation

    def request(self, path, *, method='GET', data=None, missing=False):
        require(path == '' or path.startswith('/') and not path.startswith('//'), 'api-path')
        require(not self.read_only or method == 'GET', 'owner-read-capability')
        require(method == 'GET' or (method == 'POST' and path in ('/git/refs', '/releases')), 'allocation-only-write')
        if method == 'POST':
            require(type(data) is dict, 'allocation-payload')
            if path == '/git/refs':
                ref = data.get('ref')
                require(set(data) == {'ref', 'sha'} and isinstance(ref, str)
                        and ref.startswith('refs/tags/'), 'allocation-tag-payload')
                require_public_reservation(self.public_reservation, ref.removeprefix('refs/tags/'), data['sha'])
            else:
                require(data.get('draft') is True and data.get('prerelease') is True
                        and data.get('make_latest') == 'false', 'allocation-draft-only')
                require_public_reservation(self.public_reservation, data.get('tag_name'), data.get('target_commitish'))
        url = API + path
        body, content_type = None, 'application/json'
        if path == '/owner-principal':
            require(method == 'GET', 'principal-read-only')
            url = 'https://api.github.com/user'
        if data is not None:
            body = json.dumps(data, sort_keys=True).encode()
        request = urllib.request.Request(url, data=body, method=method, headers={
            'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2026-03-10', 'Content-Type': content_type})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=180) as response:
                raw = response.read(8_388_609)
                require(len(raw) <= 8_388_608, 'api-response-size')
                require(response.geturl() == request.full_url, 'unexpected-api-redirect')
                return app_credentials.decode(raw)
        except urllib.error.HTTPError as error:
            if error.code == 404 and missing:
                return None
            raise Refusal('github-request-failed') from None
        except (urllib.error.URLError, TimeoutError):
            # No write retries: a timeout can mean that the effect succeeded.
            raise Refusal('github-request-ambiguous') from None

    def pages(self, path, key=None):
        rows = []
        for page in range(1, 101):
            value = self.request(path + ('&' if '?' in path else '?') + 'per_page=100&page=' + str(page))
            require(key is None or isinstance(value, dict) and key in value, 'api-pagination-envelope')
            chunk = value[key] if key else value
            require(type(chunk) is list and len(chunk) <= 100, 'api-pagination')
            rows.extend(chunk)
            if len(chunk) < 100:
                return rows
        raise Refusal('api-pagination-limit')


def source(revision):
    def require_only_tracked_inputs():
        environment = {'PATH': os.defpath, 'LANG': 'C', 'LC_ALL': 'C',
                       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                       'GIT_CONFIG_SYSTEM': '/dev/null', 'GIT_NO_REPLACE_OBJECTS': '1'}
        inventory = ['/usr/bin/git', '--no-replace-objects', '-c', 'core.fsmonitor=false',
                     '-C', str(ROOT), 'ls-files', '--others', '-z']
        # Reject both the unfiltered inventory and Git's explicit ignored-file
        # inventory. The unfiltered pass is independent of changing ignore rules.
        for options in ((), ('--ignored', '--exclude-standard')):
            extras = subprocess.run([*inventory, *options], env=environment, check=True,
                                    capture_output=True, timeout=30).stdout
            require(not extras, 'untracked-release-source-inputs')

    require_only_tracked_inputs()
    # This compares HEAD and index membership to the admitted commit, then hashes
    # the physical tracked bytes and modes against that Git tree.
    checkout = load('ci-shards')
    try:
        digest = checkout.git_source_digest(ROOT, revision)
    except (checkout.InvalidEvidence, OSError, ValueError, subprocess.SubprocessError):
        raise Refusal('release-source-binding') from None
    require_only_tracked_inputs()
    return digest


def immutable_enabled(env):
    # Observe administrative settings through a GET-only client. The owner's
    # main-branch exception is not a non-bypass claim about this credential.
    client = GitHub(env.get('OWNER_GITHUB_READ_TOKEN', ''), read_only=True)
    principal = client.request('/owner-principal')
    repo = client.request('')
    require(principal.get('login') == 'KleinPerkins' and principal.get('id') == 49759187
            and principal.get('type') == 'User' and repo.get('id') == REPO_ID
            and repo.get('full_name') == REPO and repo.get('permissions', {}).get('admin') is True,
            'owner-read-principal')
    require(client.request('/immutable-releases').get('enabled') is True, 'immutable-releases-required')
    # A closed tag-protection profile: creation remains possible, while update
    # and deletion have no bypass. Unknown conditions do not count as protection.
    rules = client.pages('/rules/branches/main')
    rulesets = []
    protected_ids = []
    for item in client.pages('/rulesets?includes_parents=true'):
        row = client.request('/rulesets/' + str(item['id']))
        require(type(item.get('id')) is int and row.get('id') == item['id'], 'ruleset-identity')
        rulesets.append(row)
        if (row.get('target') == 'tag' and row.get('enforcement') == 'active'
                and row.get('bypass_actors') == []
                and row.get('current_user_can_bypass') == 'never'
                and set(row.get('conditions', {})) == {'ref_name'}
                and row['conditions']['ref_name'].get('exclude') == []
                and any(name in ('~ALL', 'refs/tags/candidate-v*')
                        for name in row['conditions']['ref_name'].get('include', []))
                and {'update', 'deletion'} <= {rule['type'] for rule in row.get('rules', [])}):
            protected_ids.append(row['id'])
    require(protected_ids, 'protected-candidate-tags-required')
    branch_sources = {rule['ruleset_id'] for rule in rules}
    require(all('bypass_actors' in row for row in rulesets if row['id'] in branch_sources),
            'owner-main-bypass-observation-required')
    controls.validate_controls(repo, rules, rulesets, require_successor_only=True)
    return dict(schema='shadow-sync-owner-release-controls/v1', repository_id=REPO_ID,
                owner_user_id=principal['id'], main_controls_verified=True, immutable_releases=True,
                protected_tag_ruleset_ids=sorted(protected_ids))


def admission(api, env, expected=None):
    revision = context(env)
    digest = source(revision)
    require(expected is None or expected == digest, 'source-changed')
    try:
        return remote_admission(api, env, revision, digest)
    except (KeyError, TypeError, AttributeError, IndexError):
        raise Refusal('malformed-github-admission-evidence') from None


def remote_admission(api, env, revision, digest):
    principal = api.request('/owner-principal')
    require(principal.get('login') == 'KleinPerkins' and principal.get('id') == 49759187
            and principal.get('type') == 'User', 'owner-allocation-principal')
    repo = api.request('')
    require(repo['id'] == REPO_ID and repo['full_name'] == REPO and repo['private'] is False
            and repo['default_branch'] == 'main' and repo.get('archived') is False, 'repository-identity')
    head = api.request('/git/ref/heads/main')['object']
    require(head['type'] == 'commit' and head['sha'] == revision, 'main-changed')
    owner_controls = immutable_enabled(env)
    # GitHub supplies caller-specific proof for the same allocation credential
    # that would write the tag. An absent status is not evidence of non-bypass.
    protected_ids = owner_controls['protected_tag_ruleset_ids']
    require(protected_ids, 'allocation-tag-protection-missing')
    for ruleset_id in protected_ids:
        rule = api.request('/rulesets/' + str(ruleset_id))
        require(rule.get('id') == ruleset_id and rule.get('target') == 'tag'
                and rule.get('enforcement') == 'active' and rule.get('current_user_can_bypass') == 'never',
                'allocation-token-tag-bypass-unproven')
    prs = api.pages('/commits/' + revision + '/pulls')
    require(any(row.get('merged_at') and row.get('merge_commit_sha') == revision
                and row.get('base', {}).get('ref') == 'main'
                and row.get('base', {}).get('repo', {}).get('id') == REPO_ID for row in prs), 'merged-main-source')
    runs = api.pages('/actions/workflows/ci.yml/runs?head_sha=' + revision + '&branch=main&event=push', 'workflow_runs')
    require(runs, 'ci-run-missing')
    run = max(runs, key=lambda row: (row['run_number'], row['run_attempt']))
    require(run['head_sha'] == revision and run['head_branch'] == 'main' and run['event'] == 'push'
            and run['path'] == '.github/workflows/ci.yml' and run['status'] == 'completed'
            and run['conclusion'] == 'success' and run['repository']['id'] == REPO_ID
            and run['head_repository']['id'] == REPO_ID, 'complete-ci-required')
    checks = api.pages('/commits/' + revision + '/check-runs?filter=all', 'check_runs')
    # Bind the successful aggregate to this run's latest attempt, not an older rerun.
    jobs = api.pages('/actions/runs/' + str(run['id']) + '/attempts/' + str(run['run_attempt']) + '/jobs', 'jobs')
    aggregate = [row for row in jobs if row['name'] == 'ci-required']
    require(len(aggregate) == 1 and aggregate[0]['status'] == 'completed'
            and aggregate[0]['conclusion'] == 'success', 'ci-attempt-binding')
    checks = [row for row in checks if row['name'] == 'ci-required'
              and row.get('check_suite', {}).get('id') == run['check_suite_id']
              and aggregate[0]['check_run_url'] == API + '/check-runs/' + str(row['id'])]
    require(len(checks) == 1 and checks[0]['app']['id'] == 15368
            and checks[0]['head_sha'] == revision and checks[0]['status'] == 'completed'
            and checks[0]['conclusion'] == 'success', 'ci-required-integration')
    # Reuse the Reviewer App's protected-main verifier. It reconstructs the plan
    # from the Git objects, validates the aggregate and checks every planned job
    # and its GitHub Actions check in this exact attempt.
    ci_api = controls.API(env.get('OWNER_GITHUB_READ_TOKEN'))
    controls.validate_ci_jobs(ci_api, '/repos/' + REPO, None, revision, run)
    require(api.request('/git/ref/heads/main')['object']['sha'] == revision, 'main-changed-during-ci-check')
    return dict(revision=revision, source_sha256=digest, ci_run_id=run['id'], ci_run_attempt=run['run_attempt'],
                ci_check_id=checks[0]['id'], owner_controls=owner_controls)


def unallocated(api, release):
    tags = [row['name'] for row in api.pages('/tags')]
    tags += [row['tag_name'] for row in api.pages('/releases')]
    require(all(isinstance(tag, str) for tag in tags), 'invalid-allocation-tag')
    for tag in {name for name in tags if name.startswith('candidate-v')}:
        parsed = re.fullmatch(r'candidate-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-build([1-9][0-9]*)', tag)
        require(parsed is not None, 'unrecognized-release-allocation')
        require('.'.join(parsed.groups()[:3]) != release['version'], 'candidate-version-already-allocated')
        # The private channel advances by numeric build across all versions.
        require(int(parsed[4]) < int(release['build']), 'candidate-build-not-globally-increasing')
    require(api.request('/git/ref/tags/' + release['tag'], missing=True) is None
            and api.request('/releases/tags/' + release['tag'], missing=True) is None, 'candidate-already-allocated')


def reservation_body(prepared):
    return ('Private MVP candidate allocation; this draft has no distribution assets.\n'
            'No installation, migration, update, or operator acceptance is implied.\n'
            'Source: ' + prepared['revision'] + '\n'
            'Source input SHA-256: ' + prepared['source_sha256'] + '\n'
            'Owner attempt: ' + str(prepared['run_id']) + '\n')


def reserved(api, prepared):
    tag = api.request('/git/ref/tags/' + prepared['tag'])
    require(tag['ref'] == 'refs/tags/' + prepared['tag'] and tag['object']['type'] == 'commit'
            and tag['object']['sha'] == prepared['revision'], 'reserved-tag-changed')
    release = api.request('/releases/' + str(prepared['release_id']))
    require(release['id'] == prepared['release_id'] and release['tag_name'] == prepared['tag']
            and release['target_commitish'] == prepared['revision']
            and release['body'] == reservation_body(prepared) and release['prerelease'] is True
            and release['draft'] is True, 'reserved-release-changed')
    return release


@isolated_stage
def prepare(api, env, *, public_reservation=None):
    require(not any(env.get(key) for key in SIGNING_INPUTS), 'credentials-before-preparation')
    revision = context(env)
    release = metadata()
    require_public_reservation(public_reservation, release['tag'], revision)
    target_build = qualified_target(env)
    private_configuration(env)
    admitted = admission(api, env)
    unallocated(api, release)
    work = work_directory(env)
    require(not os.path.lexists(work), 'existing-release-attempt')
    with attempt_directory(work.parent) as (parent, _):
        os.mkdir(work.name, mode=0o700, dir_fd=parent)
    with closed_environment(env):
        require(source(revision) == admitted['source_sha256'], 'build-source-changed')
        assembly.build.prepare(work / 'build', admitted, 'package-contract')
        require(source(revision) == admitted['source_sha256'], 'build-source-changed')
        pin = assembly.runtime.load_pin()
        require(pin['package_url'].startswith('https://www.python.org/ftp/python/'), 'dependency-origin')
        with urllib.request.urlopen(pin['package_url'], timeout=60) as response, (work / 'python.pkg').open('xb') as target:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                require(total <= pin['package_bytes'], 'dependency-size')
                target.write(chunk)
        require(total == pin['package_bytes'] and sha(work / 'python.pkg') == pin['package_sha256'], 'dependency-integrity')
    with closed_environment(env):
        prepare_signer(work)
    # Preparation is complete before allocation and before any Apple credential.
    require(admission(api, env, admitted['source_sha256']) == admitted, 'admission-changed')
    unallocated(api, release)
    prepared = dict(admitted, **release, run_id=int(env['RELEASE_ATTEMPT_ID']), target_system_build=target_build,
                    package_sha256=sha(work / 'python.pkg'), build_sha256=sha(work / 'build/build.json'),
                    orchestrator_sha256=sha(Path(__file__)), signer_sha256=sha(work / 'sign_update'),
                    delivery_config_sha256=sha(Path(env['RELEASE_DELIVERY_CONFIG'])),
                    public_reservation=public_reservation)
    require_public_reservation(public_reservation, prepared['tag'], prepared['revision'])
    write(work / 'allocation-intent.json', prepared)
    api.request('/git/refs', method='POST', data={'ref': 'refs/tags/' + release['tag'], 'sha': admitted['revision']})
    draft = api.request('/releases', method='POST', data={'tag_name': release['tag'],
        'target_commitish': admitted['revision'], 'name': release['tag'], 'body': reservation_body(prepared),
        'draft': True, 'prerelease': True, 'make_latest': 'false'})
    prepared['release_id'] = draft['id']
    require(type(prepared['release_id']) is int and prepared['release_id'] > 0, 'release-id')
    require(reserved(api, prepared)['assets'] == [], 'existing-release-assets')
    write(work / 'prepared.json', prepared)


def prepared_attempt(env):
    work = work_directory(env)
    with attempt_directory(work) as (directory, _):
        prepared_sha256, raw = bound_attempt_file(directory, 'prepared.json', maximum=8_388_608, read_record=True)
        prepared = app_credentials.decode(raw)
        python_sha256, _ = bound_attempt_file(directory, 'python.pkg', maximum=536_870_912)
        signer_sha256, _ = bound_attempt_file(directory, 'sign_update', maximum=10_000_000)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        build = os.open('build', flags, dir_fd=directory)
        try:
            info = os.fstat(build)
            require(info.st_uid == os.getuid() and not info.st_mode & 0o022, 'private-attempt-build')
            build_sha256, _ = bound_attempt_file(build, 'build.json', maximum=8_388_608)
            require(os.path.samestat(info, os.stat('build', dir_fd=directory, follow_symlinks=False)),
                    'attempt-build-changed')
        finally:
            os.close(build)
    require_public_reservation(prepared.get('public_reservation'), prepared['tag'], prepared['revision'])
    require(prepared['revision'] == context(env) and prepared['run_id'] == int(env['RELEASE_ATTEMPT_ID'])
            and prepared['target_system_build'] == qualified_target(env)
            and {k: prepared[k] for k in metadata()} == metadata()
            and prepared['orchestrator_sha256'] == sha(Path(__file__))
            and prepared['package_sha256'] == python_sha256
            and prepared['build_sha256'] == build_sha256
            and prepared['signer_sha256'] == signer_sha256 == execution.SIGNER_SHA256
            and prepared['delivery_config_sha256'] == sha(Path(env['RELEASE_DELIVERY_CONFIG'])), 'prepared-inputs-changed')
    require(sha(work / 'prepared.json') == prepared_sha256, 'attempt-record-changed')
    return work, prepared


def signing_configuration(env):
    require(all(isinstance(env.get(key), str) and 0 < len(env[key]) <= 4096
                for key in SIGNING_CONFIG), 'signing-configuration')
    team = assembly.json_file(ROOT / 'Resources/release-contract.json')['publisher_team_identifier']
    require(env['APPLE_TEAM_ID'] == team and re.fullmatch(r'Developer ID Application: [^\r\n]+ \('
            + re.escape(team) + r'\)', env['APPLE_SIGNING_IDENTITY']), 'apple-publisher')
    profile = env['NOTARY_PROFILE']
    require(re.fullmatch(r'[A-Za-z0-9._-]{1,80}', profile), 'notary-profile')
    keychain = delivery.outside_git(env['SIGNING_KEYCHAIN'])
    delivery.private_directory(keychain.parent)
    info = keychain.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600, 'owner-signing-keychain')
    # The runtime builder resolves the pinned certificate through the user search list.
    # The app and disk-image signers and notarytool receive the exact same keychain.
    require(str(keychain) in execution.search_list(), 'signing-keychain-not-selected')
    private = base64.b64decode(env['SPARKLE_PRIVATE_ED_KEY'], validate=True)
    public = base64.b64decode(env['SPARKLE_PUBLIC_ED_KEY'], validate=True)
    require(len(private) == len(public) == 32
            and hashlib.sha256(public).hexdigest() == execution.PUBLIC_KEY_SHA256, 'shadow-sync-update-key')
    return keychain, profile


def require_no_temporary_credentials(work):
    require(not any(os.path.lexists(work / name) for name in
                    ('readiness.keychain-db', 'certificate.p12', 'keychain-cleanup.json')), 'unfinished-keychain-cleanup')


@isolated_stage
def sign(api, env, *, signing_approval=None, notarization_approval=None):
    work, prepared = prepared_attempt(env)
    require_signing_approvals(work, prepared, signing_approval, notarization_approval)
    require_no_temporary_credentials(work)
    private_configuration(env)
    observed_admission = admission(api, env, prepared['source_sha256'])
    require(observed_admission == {k: prepared[k] for k in
            ('revision', 'source_sha256', 'ci_run_id', 'ci_run_attempt', 'ci_check_id', 'owner_controls')}, 'signing-admission-changed')
    require(reserved(api, prepared)['assets'] == [], 'premature-release-assets')
    keychain, profile = signing_configuration(env)
    require(prepared_attempt(env) == (work, prepared), 'signing-inputs-changed')
    require_signing_approvals(work, prepared, signing_approval, notarization_approval)
    # The owner provisions the identity and notary profile separately. This
    # attempt opens neither an Apple password nor a certificate export.
    write(work / 'signing-intent.json', dict(revision=prepared['revision'], run_id=prepared['run_id'],
                                           signing_approval=signing_approval, notarization_approval=notarization_approval))
    identities = execution.command('certificate-trust', '/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning', keychain).stdout
    matches = re.findall(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"\r\n]+)"\s*$', identities, re.MULTILINE)
    fingerprints = [fingerprint for fingerprint, name in matches if name == env['APPLE_SIGNING_IDENTITY']]
    require(len(fingerprints) == 1, 'unique-signing-identity')
    fingerprint = fingerprints[0]
    require(prepared_attempt(env) == (work, prepared), 'runtime-signing-inputs-changed')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assembly.runtime.build(SimpleNamespace(package=str(work / 'python.pkg'), output=str(work / 'runtime'),
            signing_identity=fingerprint, publisher_team=env['APPLE_TEAM_ID'], allow_ad_hoc_fixture=False))
    args = SimpleNamespace(app=str(work / 'build/production/package/ShadowSync.app'),
        build_record=str(work / 'build/build.json'), runtime_output=str(work / 'runtime'),
        output=str(work / 'assembly'), signing_identity=fingerprint, keychain=str(keychain),
        publisher_team=env['APPLE_TEAM_ID'], source_revision=prepared['revision'], source_sha256=prepared['source_sha256'],
        expected_build_sha256=prepared['build_sha256'])
    require(prepared_attempt(env) == (work, prepared), 'bundle-signing-inputs-changed')
    args.expected_assembly_record = assembly.assemble(args)
    args.assembly, args.output = str(work / 'assembly'), str(work / 'notary')
    args.notary_profile, args.resume = profile, False
    notary.package(args)
    require_no_temporary_credentials(work)
    detached_assets(work, prepared, env, observed_admission)
    write(work / 'credentials-removed.json', {'revision': prepared['revision'], 'temporary_credentials_removed': True})


def package_assets(work, prepared):
    package = read(work / 'notary/release-package.json')
    expected = dict(schema='shadow-sync-release-package/v1', revision=prepared['revision'],
        source_sha256=prepared['source_sha256'], assembly_sha256=sha(work / 'assembly/release-assembly.json'),
        packager_sha256=sha(ROOT / 'scripts/notarize-release-bundle.py'),
        publisher_team=assembly.json_file(ROOT / 'Resources/release-contract.json')['publisher_team_identifier'])
    require(all(package[k] == value for k, value in expected.items()) and package['version'] == prepared['version']
            and package['build'] == prepared['build'] and package['architecture'] == 'arm64'
            and all(package[k] is True for k in ('notarized', 'stapled', 'gatekeeper'))
            and all(package[k] is False for k in ('published', 'installed', 'product_accepted')), 'package-binding')
    name = 'ShadowSync-' + prepared['version'] + '-build' + prepared['build'] + '-macos-arm64.dmg'
    artifact = work / 'notary' / name
    notary.regular(artifact)
    require(package['artifact'] == {'name': name, 'bytes': artifact.stat().st_size, 'sha256': sha(artifact)}, 'distribution-bytes')
    return artifact, package


def verify_packaged_release(work, artifact, package):
    directory = work / 'notary'
    for label, name, id_key in (('app', 'submission.zip', 'app_notary_id'),
                                ('dmg', 'submission.dmg', 'dmg_notary_id')):
        with attempt_directory(directory) as (descriptor, _):
            digest, _ = bound_attempt_file(descriptor, name, maximum=delivery.MAX_ARCHIVE)
        accepted = notary.accepted_record(directory, label, {'filename': name, 'sha256': digest})
        require(accepted['id'] == package[id_key], 'notarization-id-binding')
    submitted = directory / 'submission.dmg'
    team = package['publisher_team']
    require(notary.image_code(artifact, team) == notary.image_code(submitted, team), 'notarized-image-code-binding')
    require(read(directory / 'image-stapled.json') == {'artifact': package['artifact'], 'notary_id': package['dmg_notary_id']},
            'stapled-image-record-binding')
    execution.command('release-image-ticket', '/usr/bin/xcrun', 'stapler', 'validate', artifact)
    execution.command('release-image-gatekeeper', '/usr/sbin/spctl', '--assess', '--type', 'open',
                      '--context', 'context:primary-signature', '--verbose=2', artifact)
    execution.command('release-image-integrity', '/usr/bin/hdiutil', 'verify', artifact)
    require(notary.artifact_identity(artifact) == package['artifact'], 'qualified-image-changed')


def private_configuration(env):
    config = delivery.load_config(env['RELEASE_DELIVERY_CONFIG'])
    delivery.require_free(config)
    delivery.retained_deployment_path(config)
    return config


def prepare_signer(work):
    # Use the already qualified standalone signing utility; no updater is added.
    with urllib.request.urlopen(execution.ARCHIVE_URL, timeout=60) as response:
        raw = response.read(64 * 1024 * 1024 + 1)
    require(len(raw) <= 64 * 1024 * 1024 and hashlib.sha256(raw).hexdigest() == execution.ARCHIVE_SHA256,
            'detached-tool-archive')
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        member = archive.getmember('./bin/sign_update')
        require(member.isfile() and 0 < member.size < 10_000_000, 'detached-tool-layout')
        data = archive.extractfile(member).read()
    require(hashlib.sha256(data).hexdigest() == execution.SIGNER_SHA256, 'detached-tool-integrity')
    path = work / 'sign_update'
    with path.open('xb') as stream:
        stream.write(data)
    path.chmod(0o700)
    execution.command('detached-tool-signature', '/usr/bin/codesign', '--verify', '--strict', path)


def verify_detached(path, public, signature):
    raw = base64.b64decode(public, validate=True)
    sig = base64.b64decode(signature, validate=True)
    require(len(raw) == 32 and hashlib.sha256(raw).hexdigest() == execution.PUBLIC_KEY_SHA256
            and len(sig) == 64 and base64.b64encode(sig).decode() == signature, 'detached-key-and-signature')
    # Independent pinned Node crypto verification, including a tamper control.
    js = """const fs=require('node:fs'),c=require('node:crypto');
const [p,k,s]=process.argv.slice(1),b=fs.readFileSync(p),sig=Buffer.from(s,'base64');
const key=c.createPublicKey({key:Buffer.concat([Buffer.from('302a300506032b6570032100','hex'),Buffer.from(k,'base64')]),format:'der',type:'spki'});
if(!c.verify(null,b,key,sig))process.exit(1);b[0]^=1;if(c.verify(null,b,key,sig))process.exit(1);"""
    execution.command('detached-verify', delivery.pinned_node(), '-e', js, path, public, signature)


def private_release_id(prepared):
    # The Git tag and private HTTP route have different identifier grammars.
    value = prepared['tag'].replace('.', '-')
    require(re.fullmatch(r'candidate-v[0-9]+-[0-9]+-[0-9]+-build[0-9]+', value), 'private-release-identity')
    return value


def detached_assets(work, prepared, env, observed_admission):
    ci_fields = ('ci_run_id', 'ci_run_attempt', 'ci_check_id')
    checks = {
        'ci_required': all(type(observed_admission.get(key)) is int and observed_admission[key] > 0
                           and observed_admission[key] == prepared[key] for key in ci_fields),
        'merged_source': all(observed_admission.get(key) == prepared[key] for key in ('revision', 'source_sha256')),
        'developer_id': False,
        'notarization': False,
        'stapled_ticket': False,
        'gatekeeper': False,
        'archive_signature': False,
        'coordinator_packaged': False,
    }
    require(set(checks) == set(delivery.CHECKS), 'qualification-checks-unproven')
    require(checks['ci_required'] and checks['merged_source'], 'qualification-admission-unproven')
    artifact, package = package_assets(work, prepared)
    verify_packaged_release(work, artifact, package)
    app = work / 'notary/payload/ShadowSync.app'
    record = read(work / 'notary/app-stapled.json')
    require(notary.app_tree(app) == record['entries'] and record['notary_id'] == package['app_notary_id'],
            'final-stapled-app-bytes')
    team = assembly.json_file(ROOT / 'Resources/release-contract.json')['publisher_team_identifier']
    assembly.verify_code(app, team, assembly.APP_ID)
    assembly.verify_code(app / 'Contents/Helpers/ShadowSyncLifecycleCoordinator', team, assembly.HELPER_ID)
    checks.update(developer_id=True, coordinator_packaged=True)
    execution.command('final-app-ticket', '/usr/bin/xcrun', 'stapler', 'validate', app)
    checks.update(notarization=package['notarized'], stapled_ticket=package['stapled'], gatekeeper=package['gatekeeper'])
    archive = work / 'ShadowSync.zip'
    require(not os.path.lexists(archive), 'existing-final-archive')
    execution.command('final-stapled-archive', '/usr/bin/ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, archive)
    require(notary.app_tree(app) == record['entries'], 'archived-app-changed')
    descriptors = []
    release_id = private_release_id(prepared)
    for kind, path in (('archive', archive), ('package', artifact)):
        notary.regular(path, delivery.MAX_ARCHIVE)
        require(0 < path.stat().st_size <= delivery.MAX_ARCHIVE, 'empty-or-large-artifact')
        before = sha(path)
        with attempt_directory(work) as (directory, _):
            signer_digest, _ = bound_attempt_file(directory, 'sign_update', maximum=10_000_000)
            require(signer_digest == prepared['signer_sha256'], 'detached-signer-changed')
        signature = execution.command('detached-sign', work / 'sign_update', '--ed-key-file', '-', '-p', path,
                                      input=env['SPARKLE_PRIVATE_ED_KEY'] + '\n').stdout.strip()
        verify_detached(path, env['SPARKLE_PUBLIC_ED_KEY'], signature)
        require(sha(path) == before, 'signed-artifact-changed')
        descriptors.append(dict(path=f"/v1/apps/{delivery.APP}/releases/{release_id}/{kind}",
            size=path.stat().st_size, sha256=before, ed25519_signature=signature))
    checks['archive_signature'] = True
    require(all(value is True for value in checks.values()), 'qualification-checks-unproven')
    value = dict(schema='shadow-sync/release/v1', app_id=delivery.APP, bundle_id=delivery.APP,
        team_id=team, channel='qualification', qualified=False, version=prepared['version'], build=int(prepared['build']),
        minimum_macos='26.0', architecture='arm64', data_schema_version=1, source_revision=prepared['revision'],
        qualification_id=release_id, archive=descriptors[0], first_install=descriptors[1])
    delivery.validate_manifest(value)
    receipt = dict(schema='shadow-sync/qualification/v1', app_id=delivery.APP,
        qualification_id=value['qualification_id'], source_revision=prepared['revision'], build=value['build'],
        archive_sha256=value['archive']['sha256'], archive_size=value['archive']['size'],
        first_install_sha256=value['first_install']['sha256'], first_install_size=value['first_install']['size'],
        checks=checks)
    delivery.validate_receipt(value, receipt)
    write(work / 'manifest.json', value)
    write(work / 'qualification.json', receipt)
    write(work / 'detached.json', dict(public_key=env['SPARKLE_PUBLIC_ED_KEY'],
        manifest_sha256=sha(work / 'manifest.json'), receipt_sha256=sha(work / 'qualification.json')))


def publication_inputs(work, prepared):
    release_id = private_release_id(prepared)
    artifact, package = package_assets(work, prepared)
    verify_packaged_release(work, artifact, package)
    value, receipt, detached = (read(work / name) for name in ('manifest.json', 'qualification.json', 'detached.json'))
    require(detached['manifest_sha256'] == sha(work / 'manifest.json')
            and detached['receipt_sha256'] == sha(work / 'qualification.json'), 'private-record-binding')
    delivery.validate_manifest(value)
    delivery.validate_receipt(value, receipt)
    require(value['channel'] == 'qualification' and value['qualified'] is False
            and value['source_revision'] == prepared['revision'] and value['version'] == prepared['version']
            and value['build'] == int(prepared['build']) and value['qualification_id'] == release_id, 'qualification-only')
    for kind, path, descriptor in (('archive', work / 'ShadowSync.zip', value['archive']),
                                    ('package', artifact, value['first_install'])):
        notary.regular(path, delivery.MAX_ARCHIVE)
        require(descriptor['path'] == f"/v1/apps/{delivery.APP}/releases/{release_id}/{kind}"
                and (sha(path), path.stat().st_size) == (descriptor['sha256'], descriptor['size']), 'publication-input-changed')
        verify_detached(path, detached['public_key'], descriptor['ed25519_signature'])
    return value, receipt, work / 'ShadowSync.zip', artifact


@isolated_stage
def publish(api, env, *, upload_approval=None):
    require(not any(env.get(key) for key in SIGNING_INPUTS), 'credentials-during-publication')
    work, prepared = prepared_attempt(env)
    manifest_sha256 = sha(work / 'manifest.json')
    require_attempt_approval(upload_approval, 'private-upload', prepared, manifest_sha256)
    config = private_configuration(env)
    require(read(work / 'credentials-removed.json') == {'revision': prepared['revision'],
            'temporary_credentials_removed': True}, 'cleanup-unproven')
    require_no_temporary_credentials(work)
    require(admission(api, env, prepared['source_sha256']) == {k: prepared[k] for k in
            ('revision', 'source_sha256', 'ci_run_id', 'ci_run_attempt', 'ci_check_id', 'owner_controls')}, 'publication-admission-changed')
    require(reserved(api, prepared)['assets'] == [], 'public-release-assets-forbidden')
    value, receipt, archive, package = publication_inputs(work, prepared)
    require(sha(work / 'manifest.json') == manifest_sha256, 'approved-manifest-changed')
    release_id = private_release_id(prepared)
    intent = dict(revision=prepared['revision'], manifest_sha256=manifest_sha256,
                  receipt_sha256=sha(work / 'qualification.json'), config_sha256=sha(Path(env['RELEASE_DELIVERY_CONFIG'])),
                  upload_approval=upload_approval)
    # Exclusive durable intent precedes every provider effect. On ambiguity,
    # retain it and use the existing delivery reconciliation interface explicitly.
    notary.record(work / 'publication-inputs.json', intent)
    write(work / 'publication-intent.json', intent)
    def recheck_admission():
        require(prepared_attempt(env) == (work, prepared), 'publication-inputs-changed')
        require(sha(work / 'manifest.json') == manifest_sha256, 'approved-manifest-changed')
        require(sha(Path(env['RELEASE_DELIVERY_CONFIG'])) == intent['config_sha256'], 'delivery-config-changed')
        private_configuration(env)
        require(admission(api, env, prepared['source_sha256']) == {k: prepared[k] for k in
                ('revision', 'source_sha256', 'ci_run_id', 'ci_run_attempt', 'ci_check_id', 'owner_controls')}, 'promotion-admission-changed')
        require(reserved(api, prepared)['assets'] == [], 'public-release-assets-forbidden')
    with closed_environment(env):
        # Original HOME preserves owner OAuth. An explicit API token belongs only
        # to Wrangler's child environment, never Git, Node validation or signing.
        authentication = {key: env[key] for key in ('CLOUDFLARE_API_TOKEN',) if key in env}
        provider = delivery.Cloudflare(config, wrangler_auth=authentication)
        recheck_admission()
        provider.require_free()
        prepared_parts = []
        for kind, path, descriptor in (('archive', archive, value['archive']),
                                       ('package', package, value['first_install'])):
            identity = (delivery.APP, release_id, kind, descriptor['sha256'])
            previous = provider.query(
                'SELECT t.descriptor_schema,t.part_size FROM artifact_parts p '
                'LEFT JOIN artifact_protocols t USING(app_id,release_id,kind,artifact_sha256) '
                'WHERE p.app_id=? AND p.release_id=? AND p.kind=? AND p.artifact_sha256=?', identity)
            protocol = {'descriptor_schema': 'shadow-sync/artifact-parts/v2', 'part_size': delivery.PIECE_SIZE}
            require(not previous or previous == [protocol], 'artifact-protocol-conflict')
            with attempt_directory(path.parent) as (directory, _):
                current_digest, _ = bound_attempt_file(directory, path.name, maximum=descriptor['size'])
                require(current_digest == descriptor['sha256'], 'artifact-drift-before-staging')
            # The staging helper hashes and sizes the bytes it consumes against
            # this descriptor. A refused stage never reaches provider deploy.
            parts = delivery.stage_artifact(provider.config, path, release_id, kind, descriptor)
            prepared_parts.append((identity, protocol, json.dumps(parts, sort_keys=True, separators=(',', ':'))))
        provider.deploy()
        for identity, protocol, parts in prepared_parts:
            provider.query('INSERT OR IGNORE INTO artifact_protocols VALUES(?,?,?,?,?,?)',
                           (*identity, protocol['descriptor_schema'], protocol['part_size']))
            keys = ' WHERE app_id=? AND release_id=? AND kind=? AND artifact_sha256=?'
            require(provider.query('SELECT descriptor_schema,part_size FROM artifact_protocols' + keys, identity)
                    == [protocol], 'artifact-protocol-conflict')
            provider.query('INSERT OR IGNORE INTO artifact_parts VALUES(?,?,?,?,?)', (*identity, parts))
            require(provider.query('SELECT parts_json FROM artifact_parts' + keys, identity)
                    == [{'parts_json': parts}], 'artifact-parts-conflict')
        manifest = json.dumps(value, sort_keys=True, separators=(',', ':'))
        archive_id = value['archive']
        provider.query(
            'INSERT OR IGNORE INTO releases(app_id,release_id,channel,manifest_json,archive_sha256,archive_size,'
            'object_key,qualification_id,evidence_json) VALUES(?,?,?,?,?,?,?,?,?)',
            (delivery.APP, release_id, 'qualification', manifest, archive_id['sha256'], archive_id['size'],
             delivery.APP + '/' + archive_id['sha256'] + '.zip', value['qualification_id'], json.dumps(receipt, sort_keys=True)))
        require(provider.query('SELECT manifest_json FROM releases WHERE app_id=? AND release_id=? AND channel=?',
                               (delivery.APP, release_id, 'qualification')) == [{'manifest_json': manifest}],
                'private-manifest-conflict')
        deployment = provider.privacy()
        require(isinstance(deployment, dict), 'deployment-readback-unavailable')
        provider.readback(release_id, archive_id, 'archive')
        provider.readback(release_id, value['first_install'], 'package')
        provider.require_free()
        recheck_admission()
        require(provider.privacy() == deployment, 'deployment-changed-during-readback')
        provider.query("""
            INSERT INTO channels(app_id,channel,release_id) VALUES(?,'qualification',?)
            ON CONFLICT(app_id,channel) DO UPDATE SET release_id=excluded.release_id
            WHERE CAST(json_extract((SELECT manifest_json FROM releases
                WHERE app_id=excluded.app_id AND channel=excluded.channel AND release_id=excluded.release_id),'$.build') AS INTEGER)
            > CAST(json_extract((SELECT manifest_json FROM releases
                WHERE app_id=channels.app_id AND channel=channels.channel AND release_id=channels.release_id),'$.build') AS INTEGER)
            """, (delivery.APP, release_id))
        require(provider.query('SELECT release_id FROM channels WHERE app_id=? AND channel=?',
                               (delivery.APP, 'qualification')) == [{'release_id': release_id}],
                'qualification-channel-not-advanced')
    recheck_admission()
    write(work / 'published.json', dict(schema='shadow-sync-private-candidate-publication/v1',
        revision=prepared['revision'], tag=prepared['tag'], release_id=release_id, channel='qualification',
        target_system_build=prepared['target_system_build'],
        manifest_sha256=intent['manifest_sha256'], downloaded_bytes_verified=True,
        installed=False, product_accepted=False))


def interrupted(_signal, _frame):
    raise SystemExit(128 + signal.SIGTERM)


def deadline_expired(_signal, _frame):
    raise Refusal('release-stage-deadline')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('prepare', 'sign', 'publish', 'cleanup'))
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--attempt-id', required=True)
    parser.add_argument('--authorize-public-reservation', metavar='TAG@FULL_SOURCE_SHA',
                        help='Explicit owner approval for creating this public Git tag and asset-free draft')
    approval_format = 'OPERATION@TAG@FULL_SOURCE_SHA@ATTEMPT_ID@SHA256'
    parser.add_argument('--authorize-signing', metavar=approval_format,
                        help='Explicit owner approval for signing the prepared attempt')
    parser.add_argument('--authorize-notarization', metavar=approval_format,
                        help='Explicit owner approval for submitting the prepared attempt’s signed artifacts to Apple')
    parser.add_argument('--authorize-private-upload', metavar=approval_format,
                        help='Explicit owner approval for uploading artifacts bound to the private manifest')
    parser.add_argument('--target-system-build', help='Exact qualified destination macOS build')
    parser.add_argument('--target-qualification-directory', type=Path, help='Private directory of catalog-pinned target receipts')
    parser.add_argument('--work-directory', required=True, type=Path)
    parser.add_argument('--delivery-config', type=Path, help='Required for preparation, signing, and upload')
    parser.add_argument('--credentials', type=Path, help='Private mode-0600 signing JSON; sign only')
    args = parser.parse_args()
    old_mask = os.umask(0o077)
    old_term = signal.getsignal(signal.SIGTERM)
    old_alarm = signal.getsignal(signal.SIGALRM)
    deadline_started = False
    try:
        require(signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0), 'existing-stage-timer')
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGALRM, deadline_expired)
        deadline_started = True
        signal.setitimer(signal.ITIMER_REAL, STAGE_SECONDS[args.stage])
        env = dict(os.environ, RELEASE_SOURCE_REVISION=args.source_revision, RELEASE_ATTEMPT_ID=args.attempt_id,
                   RELEASE_WORK_DIRECTORY=str(args.work_directory), RELEASE_DELIVERY_CONFIG=str(args.delivery_config or ''),
                   RELEASE_TARGET_SYSTEM_BUILD=args.target_system_build or '',
                   RELEASE_TARGET_QUALIFICATION_DIRECTORY=str(args.target_qualification_directory or ''))
        with closed_environment(env):
            revision = context(env)
            require(args.stage == 'cleanup' or args.delivery_config is not None, 'explicit-delivery-configuration')
            if args.stage == 'prepare':
                require_public_reservation(args.authorize_public_reservation, metadata()['tag'], revision)
            else:
                require(args.authorize_public_reservation is None, 'no-reservation-in-this-stage')
            require(not any(env.get(key) for key in SIGNING_INPUTS), 'ambient-signing-credentials')
            signing = args.stage == 'sign'
            require(signing == (args.credentials is not None), 'explicit-signing-configuration')
            require(signing == (args.authorize_signing is not None)
                    and signing == (args.authorize_notarization is not None), 'signing-stage-approvals')
            require((args.stage == 'publish') == (args.authorize_private_upload is not None), 'private-upload-stage-approval')
            work = work_directory(env)
            # Parent must already be owner-private; serialize the whole attempt,
            # including prepare before its output exists. Never remove the lock.
            lock = work.with_name(work.name + '.lock')
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                info = os.fstat(descriptor)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                        and info.st_size == 0 and stat.S_IMODE(info.st_mode) == 0o600, 'attempt-lock')
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.stage == 'cleanup':
                    if work.exists(): execution.cleanup(work)
                else:
                    api = GitHub(env.get('GH_TOKEN'), public_reservation=args.authorize_public_reservation)
                    try:
                        if args.stage == 'prepare':
                            prepare(api, env, public_reservation=args.authorize_public_reservation)
                        elif signing:
                            work, prepared = prepared_attempt(env)
                            require_signing_approvals(work, prepared, args.authorize_signing, args.authorize_notarization)
                            credentials = delivery.private_json(args.credentials)
                            require(set(credentials) == set(SIGNING_CONFIG), 'closed-signing-config')
                            env.update(credentials)
                            credentials.clear()
                            sign(api, env, signing_approval=args.authorize_signing,
                                 notarization_approval=args.authorize_notarization)
                        else:
                            publish(api, env, upload_approval=args.authorize_private_upload)
                    finally:
                        for name in SIGNING_CONFIG:
                            env.pop(name, None)

            finally:
                os.close(descriptor)
        print('Private candidate stage completed; installation and acceptance remain separate.')
        return 0
    except (Refusal, app_credentials.Refusal, controls.Rejected, delivery.DeliveryError,
            assembly.Refusal, assembly.runtime.BuildRefused, notary.Refusal, notary.assembly.runtime.BuildRefused,
            OSError, ValueError, subprocess.SubprocessError):
        print('Private candidate stage refused. Retain the attempt and allocation; reconcile privately before retry.', file=sys.stderr)
        return 1
    finally:
        if deadline_started:
            signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_alarm)
        signal.signal(signal.SIGTERM, old_term)
        os.umask(old_mask)


if __name__ == '__main__':
    raise SystemExit(main())
