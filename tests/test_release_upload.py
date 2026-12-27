import base64
import gzip
import json

import pytest

from scripts.deploy.receive import REQUIRED, unpack


def package(**extra):
    files = {path: "test" for path in REQUIRED}
    files.update(extra)
    return gzip.compress(json.dumps({
        key: base64.b64encode(value.encode()).decode() for key, value in files.items()
    }).encode())


def test_release_manifest(tmp_path):
    unpack(package(**{"frontend-vue/.dockerignore": "node_modules", "frontend-vue/dist/assets/index.js": "ok"}), tmp_path)
    assert (tmp_path / "frontend-vue/dist/assets/index.js").read_text() == "ok"
    assert (tmp_path / "frontend-vue/.dockerignore").is_file()


@pytest.mark.parametrize("name", [
    "/tmp/example", "backend/app/../../example", "frontend-vue/.env", "data/sessions.db",
    "frontend-vue/dist/server.pem", "backend/app/.ssh/authorized_keys", "compose.prod.yaml",
    "scripts/deploy/activate.sh", "frontend-vue/dist/example\\other",
])
def test_reject_non_application_files(tmp_path, name):
    with pytest.raises(SystemExit):
        unpack(package(**{name: "test"}), tmp_path)


def test_reject_incomplete_package(tmp_path):
    with pytest.raises(SystemExit):
        unpack(gzip.compress(b"{}"), tmp_path)
