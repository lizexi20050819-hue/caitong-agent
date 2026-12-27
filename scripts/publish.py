"""Publish the committed application to the configured Caitong host using its release-only key."""
import argparse
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'frontend-vue'
SSH = Path.home() / '.ssh'
# Baseline for the fixed server images. Changes to these need an administrator release.
BASE = 'b9e563d'
INFRA = ['requirements', 'requirements.txt', 'Dockerfile', 'alembic.ini', 'backend/migrations',
         'docker-compose.yml', 'docker-compose.postgres.yml', 'scripts/migrate_sessions.py',
         'frontend-vue/Dockerfile', 'frontend-vue/nginx.conf']


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT).decode('utf-8').strip()


def ensure_clean():
    if git('status', '--porcelain'):
        sys.exit('Commit your changes first. No files uploaded.')
    if git('diff', '--name-only', BASE, 'HEAD', '--', *INFRA):
        sys.exit('Infrastructure, migrations or Python dependencies changed. Use a maintenance release.')


def send(config, body):
    args = ['ssh', '-T', '-oBatchMode=yes', '-oIdentitiesOnly=yes', '-oStrictHostKeyChecking=yes',
            '-oConnectTimeout=8', '-oServerAliveInterval=10', '-oServerAliveCountMax=6',
            '-oUserKnownHostsFile=' + (SSH / config['known_hosts']).as_posix(),
            '-i', str(SSH / config['key'])]
    if config.get('proxy_command'):
        args.extend(['-o', 'ProxyCommand=' + config['proxy_command']])
    args.extend(['caitong-release@' + config['host'], 'caitong-release'])
    result = subprocess.run(args, input=body, stdout=subprocess.PIPE, timeout=360)
    response = result.stdout.decode('utf-8', errors='replace')
    print(response.strip(), flush=True)
    if result.returncode:
        sys.exit('Release channel failed. Check status with --check before retrying.')
    return response


def build(rev):
    python = ROOT / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    python = str(python) if python.exists() else sys.executable
    os.environ['PYTHONUTF8'] = '1'
    for cmd in ([python, '-m', 'pytest', '-q'], [python, 'scripts/run_eval.py', '--mode', 'contract'],
                ['node', '--test', *sorted(map(str, (WEB / 'src/utils').glob('*.test.js')))],
                [shutil.which('npm.cmd' if os.name == 'nt' else 'npm') or 'npm',
                 '--prefix', 'frontend-vue', 'run', 'build']):
        subprocess.run(cmd, check=True, cwd=ROOT)
    ensure_clean()
    if git('rev-parse', 'HEAD') != rev:
        sys.exit('HEAD changed during build.')
    files = {}
    tracked = git('ls-tree', '-r', '--name-only', '-z', rev, '--', 'backend', 'frontend-vue',
                  'data/prompts').rstrip('\0').split('\0')
    for name in tracked:
        if name not in ('frontend-vue/.dockerignore', 'frontend-vue/.gitignore') and any(
                p.startswith('.') for p in Path(name).parts):
            continue
        files[name] = base64.b64encode(subprocess.check_output(
            ['git', 'show', rev + ':' + name], cwd=ROOT)).decode()
    for file in (WEB / 'dist').rglob('*'):
        if file.is_symlink():
            sys.exit('Unexpected symlink in dist')
        if file.is_file():
            files[file.relative_to(ROOT).as_posix()] = base64.b64encode(file.read_bytes()).decode()
    payload = gzip.compress(json.dumps(files, separators=(',', ':')).encode(), mtime=0)
    if len(payload) > 8 * 1024 * 1024:
        sys.exit('Package exceeds the 8 MiB release limit')
    return payload


def verify(host):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url, file in [('/caitong-agent/', WEB / 'dist/index.html')] + [
            ('/assets/' + f.name, f) for f in (WEB / 'dist/assets').iterdir() if f.is_file()]:
        with client.open('https://' + host + url, timeout=15) as response:
            if response.read() != file.read_bytes():
                sys.exit('Public asset mismatch: ' + url)
    print('HTTPS assets verified.')


def main():
    options = argparse.ArgumentParser(description=__doc__)
    mode = options.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Show server status without deploying')
    mode.add_argument('--validate', action='store_true', help='Test and validate package without activating')
    args = options.parse_args()
    config = json.loads((SSH / 'caitong_release.json').read_text(encoding='utf-8-sig'))
    status = send(config, b'check\n')
    if args.check:
        return
    ensure_clean()
    rev = git('rev-parse', 'HEAD')
    short = rev[:12]
    if not args.validate and all('caitong-' + image + ':' + short + ' healthy' in status
                                 for image in ('app', 'web')):
        print('Already running ' + short)
        return
    payload = build(rev)
    action = 'validate' if args.validate else 'publish'
    line = f'{action} {short} {hashlib.sha256(payload).hexdigest()}\n'
    result = send(config, line.encode() + payload)
    if not args.validate:
        if not all('caitong-' + tag + ':' + short + ' healthy' in result for tag in ('app', 'web')):
            sys.exit('Check deployment status before retrying.')
        verify(config['host'])


if __name__ == '__main__':
    main()
