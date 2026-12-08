"""Real local HTTP protocol coverage without a host Docker daemon."""
import base64
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import _bootstrap
from reefy import docker_errors


class DockerErrorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.config = self.path / 'config.json'
        self.config.write_text('{}')
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {'DOCKER_CONFIG': str(self.path), 'DOCKER_HOST': '', 'DOCKER_CONTEXT': '', 'DOCKER_API_VERSION': ''}).start()
        self.compose = self.path / 'compose.json'
        self.compose.write_text(json.dumps({'services': {'app': {'image': 'registry.example.invalid/app:missing'}}}))
        self.requests = []
        self.cached = False
        self.remote_status = 404
        self.api_version = '1.57'
        self.image_status = 404
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.path, self.headers.get('X-Registry-Auth')))
                if self.path == '/version':
                    status, body = 200, {'ApiVersion': owner.api_version}
                elif '/images/' in self.path:
                    status, body = (200 if owner.cached else owner.image_status), {'message': 'arbitrary local image wording'}
                else:
                    status, body = owner.remote_status, {'message': 'arbitrary wording'}
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = socketserver.UnixStreamServer(str(self.path / 'docker.sock'), Handler)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        mock.patch.object(docker_errors, 'DOCKER_SOCKET', str(self.path / 'docker.sock')).start()

    def diagnose(self):
        return docker_errors.missing_image_status(self.compose, ['app'], time.monotonic() + 30)

    def test_http_status_not_message_drives_missing_image(self):
        self.assertEqual(self.diagnose(), 404)
        self.assertEqual(len(self.requests), 3)

    def test_cached_image_is_not_reported_missing_upstream(self):
        self.cached = True
        self.assertIsNone(self.diagnose())
        self.assertEqual(len(self.requests), 2)

    def test_network_server_and_rate_limit_errors_are_inconclusive(self):
        for status in (200, 408, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.remote_status = status
                self.assertIsNone(self.diagnose())

    def test_authentication_failures_use_matching_credentials(self):
        self.config.write_text(json.dumps({'auths': {'registry.example.invalid': {'auth': base64.b64encode(b'synthetic:synthetic-secret').decode()}}}))
        for status in (401, 403):
            self.remote_status = status
            self.assertEqual(self.diagnose(), status)
            auth = json.loads(base64.urlsafe_b64decode(self.requests[-1][1]))
            self.assertEqual(auth['username'], 'synthetic')
            self.assertEqual(auth['password'], 'synthetic-secret')

    def test_credential_helper_and_identity_token_are_preserved(self):
        self.config.write_text(json.dumps({'credHelpers': {'registry.example.invalid': 'synthetic-helper'}}))
        helper = self.path / 'docker-credential-synthetic-helper'
        helper.write_text('#!'+sys.executable+'\nimport json\nprint(json.dumps({"Username":"<token>","Secret":"synthetic-token"}))\n')
        helper.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': str(self.path)+os.pathsep+os.environ['PATH']}):
            self.assertEqual(self.diagnose(), 404)
        auth = json.loads(base64.urlsafe_b64decode(self.requests[-1][1]))
        self.assertEqual(auth['IdentityToken'], 'synthetic-token')

    def test_bad_credentials_never_become_missing_image(self):
        for value in ('[]', '{"auths":[]}', '{"auths":{"registry.example.invalid":null}}', '{"auths":{"registry.example.invalid":{"auth":"not-base64"}}}'):
            with self.subTest(value=value):
                self.config.write_text(value)
                self.assertIsNone(self.diagnose())

    def test_unknown_context_and_expired_deadline_do_not_probe(self):
        with mock.patch.dict(os.environ, {'DOCKER_HOST': 'tcp://synthetic.invalid:2376'}):
            self.assertIsNone(self.diagnose())
        self.assertIsNone(docker_errors.missing_image_status(self.compose, ['app'], time.monotonic() - 1))
        self.assertEqual(self.requests, [])

    def test_interpolation_and_absent_service_are_inconclusive(self):
        self.compose.write_text('{"services":{"app":{"image":"${SYNTHETIC_IMAGE}"}}}')
        self.assertIsNone(self.diagnose())
        self.assertIsNone(docker_errors.missing_image_status(self.compose, ['missing'], time.monotonic()+30))
        self.assertEqual(self.requests, [])

    def test_registry_aliases_and_password_colons(self):
        self.config.write_text(json.dumps({'auths': {'https://index.docker.io/v1/': {'auth': base64.b64encode(b'synthetic:a:b').decode()}}}))
        self.compose.write_text(json.dumps({'services': {'app': {'image': 'alpine:missing'}}}))
        self.assertEqual(self.diagnose(), 404)
        auth = json.loads(base64.urlsafe_b64decode(self.requests[-1][1]))
        self.assertEqual(auth['password'], 'a:b')
        self.assertEqual(auth['serveraddress'], 'https://index.docker.io/v1/')

    def test_api_override_and_unsupported_versions(self):
        for api in ('1.29', '1.58', 'invalid'):
            with mock.patch.dict(os.environ, {'DOCKER_API_VERSION': api}):
                self.assertIsNone(self.diagnose())
        self.requests.clear()
        with mock.patch.dict(os.environ, {'DOCKER_API_VERSION': '1.40'}):
            self.assertEqual(self.diagnose(), 404)
        self.assertTrue(self.requests[-1][0].startswith('/v1.40/'))
        self.api_version = 'invalid'
        self.assertIsNone(self.diagnose())

    def test_local_cache_api_error_does_not_prove_remote_absence(self):
        for status in (401, 403, 500, 503):
            self.image_status = status
            self.assertIsNone(self.diagnose())
        self.assertFalse(any('/distribution/' in path for path, _ in self.requests))

    def test_credential_helper_failure_is_inconclusive(self):
        self.config.write_text(json.dumps({'credsStore': 'synthetic-helper'}))
        self.assertIsNone(self.diagnose())
        self.assertFalse(any('/distribution/' in path for path, _ in self.requests))

    @unittest.skipUnless(sys.platform == 'linux', 'requires /proc process evidence')
    def test_total_deadline_kills_sdk_and_hanging_credential_descendant(self):
        helper = self.path / 'docker-credential-hanging-helper'
        child_pid = self.path / 'helper-child.pid'
        helper.write_text('#!'+sys.executable+'\nimport subprocess,time\n'
            'from pathlib import Path\n'
            'p=subprocess.Popen(["'+sys.executable+'", "-c", "import time; time.sleep(60)"])\n'
            'Path('+repr(str(child_pid))+').write_text(str(p.pid))\n'
            'time.sleep(60)\n')
        helper.chmod(0o755)
        self.config.write_text(json.dumps({'credsStore': 'hanging-helper'}))
        start = time.monotonic()
        with mock.patch.dict(os.environ, {'PATH': str(self.path)+os.pathsep+os.environ['PATH']}):
            self.assertIsNone(docker_errors.missing_image_status(self.compose, ['app'], start+3))
        self.assertLess(time.monotonic()-start, 3.2)
        self.assertTrue(child_pid.exists(), 'real SDK must have started the credential helper')
        process = Path('/proc') / child_pid.read_text() / 'stat'
        if process.exists():
            self.assertEqual(process.read_text().split(') ', 1)[1].split()[0], 'Z')
        self.assertFalse(any('/distribution/' in path for path, _ in self.requests))

    def test_all_selected_images_and_cached_image_are_distinct(self):
        self.compose.write_text(json.dumps({'services': {
            'first': {'image': 'registry.example.invalid/a:missing'},
            'second': {'image': 'registry.example.invalid/a:missing'}}}))
        self.assertEqual(docker_errors.missing_image_status(
            self.compose, None, time.monotonic()+30), 404)
        self.assertEqual(len(self.requests), 3)
