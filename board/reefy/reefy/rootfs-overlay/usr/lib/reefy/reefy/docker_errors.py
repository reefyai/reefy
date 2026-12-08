"""Bounded Docker SDK metadata checks after a failed Compose pull.

Compose still owns pulls. SDK registry/auth handling runs in an owned process
so credential helpers and HTTP calls share the caller's total deadline.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

DOCKER_SOCKET = '/var/run/docker.sock'


def _config_allowed():
    """Validate scope/shape; leave credential decoding and lookup to the SDK."""
    if os.environ.get('DOCKER_HOST') not in (None, '', 'unix:///var/run/docker.sock') or os.environ.get('DOCKER_CONTEXT') not in (None, '', 'default'):
        return False
    config = Path(os.environ.get('DOCKER_CONFIG') or Path.home() / '.docker') / 'config.json'
    if not config.exists():
        return True
    if config.stat().st_size > 1024 * 1024:
        return False
    data = json.loads(config.read_text())
    if not isinstance(data, dict) or data.get('currentContext') not in (None, '', 'default'):
        return False
    helpers = data.get('credHelpers', {})
    entries = data.get('auths', {})
    if not isinstance(helpers, dict) or not isinstance(entries, dict):
        return False
    if any(not isinstance(v, dict) or any(not isinstance(x, str) for x in v.values()) for v in entries.values()):
        return False
    return all(isinstance(v, str) and (not v or re.fullmatch(r'[A-Za-z0-9_.-]+', v))
               for v in [*helpers.values(), data.get('credsStore', '')])


def _diagnose(images, api, socket_path, deadline):
    # Import lazily: importing the data plane must remain dependency-free.
    import docker
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError()
        return value
    with docker.APIClient(base_url='unix://' + socket_path, version=api, timeout=remaining()) as client:
        version = client.version(api_version=False)
        minimum, maximum = version.get('MinAPIVersion', '1.24'), version.get('ApiVersion', '')
        if (any(not re.fullmatch(r'1\.[0-9]+', v) for v in (minimum, maximum))
                or not int(minimum.split('.')[1]) <= int(api.split('.')[1]) <= int(maximum.split('.')[1])):
            return None
        for image in images:
            client.timeout = remaining()
            try:
                client.inspect_image(image)
                continue
            except docker.errors.APIError as error:
                if error.response.status_code != 404:
                    continue
            client.timeout = remaining()
            try:
                client.inspect_distribution(image)
            except docker.errors.APIError as error:
                if error.response.status_code in (401, 403, 404):
                    return error.response.status_code
    return None


def _worker():
    """Private subprocess entry point; never print credentials or SDK errors."""
    try:
        payload = json.load(sys.stdin)
        status = _diagnose(**payload)
    except Exception:
        status = None
    print(json.dumps(status), flush=True)


def missing_image_status(compose_path, services, deadline):
    """Return terminal daemon HTTP status or None within a five-second budget."""
    end = min(deadline, time.monotonic() + 5)
    try:
        if not _config_allowed():
            return None
        compose = json.loads(Path(compose_path).read_text())
        definitions = compose['services']
        names = definitions.keys() if services is None else services
        images = list(dict.fromkeys(definitions[name]['image'] for name in names))
        api = os.environ.get('DOCKER_API_VERSION') or '1.40'
        if (not images or any(not isinstance(i, str) or not i or '$' in i for i in images)
                or not re.fullmatch(r'1\.[0-9]+', api) or int(api.split('.')[1]) < 30):
            return None
        # Reserve part of the existing budget for killing/reaping the entire
        # owned process group, including a stuck Docker credential helper.
        worker_deadline = end - .05
        if worker_deadline <= time.monotonic():
            return None
        command = 'import sys; sys.path.insert(0, sys.argv[1]); from reefy.docker_errors import _worker; _worker()'
        process = subprocess.Popen([sys.executable, '-c', command, str(Path(__file__).resolve().parents[1])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True)
        try:
            out, _ = process.communicate(json.dumps(dict(images=images, api=api,
                socket_path=DOCKER_SOCKET, deadline=worker_deadline)),
                timeout=max(.001, worker_deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=max(.001, end-time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
            return None
        status = json.loads(out) if len(out) <= 16 and process.returncode == 0 else None
        return status if type(status) is int and status in (401, 403, 404) else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
