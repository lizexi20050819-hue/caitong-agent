#!/usr/bin/python3 -I
"""Root-owned receiver for the one fixed SSH release command. Python 3.6+."""
import base64
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

ROOT = Path('/opt/caitong')
RELEASES = ROOT / 'releases'
LIMIT = 8 * 1024 * 1024
REQUIRED = {'backend/app/main.py', 'backend/app/services/agent.py', 'backend/app/worker.py',
            'frontend-vue/dist/index.html', 'data/prompts/system.md', 'data/prompts/plan.md',
            'data/prompts/verify.md'}
PATH = re.compile(r'(?:backend/(?:app|migrations)/[\w./-]+|frontend-vue/(?:dist/|src/|public/)?[\w./-]+|data/prompts/(?:plan|system|verify)\.md)', re.ASCII)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def unpack(data, folder):
    # Only regular files in a new, private staging directory. Never unpack archive metadata.
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(4 * LIMIT + 1)
    require(len(raw) <= 4 * LIMIT, 'Too large')
    files = json.loads(raw)
    require(isinstance(files, dict) and REQUIRED <= files.keys() and len(files) <= 1500, 'Invalid manifest')
    for name, payload in files.items():
        require(PATH.fullmatch(name) and len(name) < 240 and isinstance(payload, str), 'Invalid path')
        require(name in ('frontend-vue/.dockerignore', 'frontend-vue/.gitignore') or
                all(part and not part.startswith('.') for part in name.split('/')), 'Hidden or relative path')
        require(not name.endswith(('.key', '.pem', '.db', '.sqlite', '.env')), 'Private file')
        path = folder / name
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with path.open('xb') as f:
            f.write(base64.b64decode(payload, validate=True))
        path.chmod(0o644)
    for path in folder.rglob('*'):
        if path.is_dir():
            path.chmod(0o755)


def health():
    return subprocess.check_output(['docker', 'compose', 'ps', '--format', '{{.Service}} {{.Image}} {{.Health}}'],
                                   cwd=str(ROOT), timeout=10).decode().strip()


def main():
    import fcntl

    src = sys.stdin.buffer
    header = src.readline(160)
    if header in (b'check\n', b'check\r\n'):
        print(health())
        return
    m = re.fullmatch(rb'(publish|validate) ([0-9a-f]{12}) ([0-9a-f]{64})\n', header)
    require(m, 'Unsupported request')
    action, rev, digest = (s.decode() for s in m.groups())
    data = src.read(LIMIT + 1)
    require(len(data) <= LIMIT and hashlib.sha256(data).hexdigest() == digest, 'Checksum error')
    with (RELEASES / '.upload.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage = Path(tempfile.mkdtemp(dir=str(RELEASES)))
        try:
            unpack(data, stage)
            if action == 'validate':
                print('Package verified ' + rev)
                return
            target = RELEASES / rev
            if target.exists():
                if (target / 'released').is_file():
                    require(('caitong-app:' + rev + ' healthy') in health() and
                            ('caitong-web:' + rev + ' healthy') in health(), 'Version already used')
                    print('Already running ' + rev)
                    return
                require(not (target / 'previous').exists(), 'Review failed release before retry')
                require(subprocess.run(['systemctl', 'is-active', '--quiet', 'caitong-release-' + rev]).returncode != 0,
                        'Still deploying')
                target.rename(RELEASES / (rev + '-attempt-' + uuid.uuid4().hex))
            stage.rename(target)
        finally:
            if stage.exists():
                shutil.rmtree(str(stage))
        # systemd finishes the switch and rollback even if the client drops the connection.
        unit = 'caitong-release-' + rev
        subprocess.run(['systemd-run', '--quiet', '--wait', '--collect', '--unit=' + unit,
                        '/usr/local/libexec/caitong/activate.sh', rev], check=True)
        (target / 'released').touch()
        print('Released ' + rev)
        print(health())


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, EOFError) as exc:
        sys.exit('Release failed: {}. Check release logs on server.'.format(type(exc).__name__))
