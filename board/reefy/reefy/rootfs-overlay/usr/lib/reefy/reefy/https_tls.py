"""Hybrid-only TLS for Reefy-managed HTTPS, independent of MQTT credentials."""
import http.client
from pathlib import Path
import ssl
import urllib.error
import urllib.parse
import urllib.request

from reefy import tls_policy
from reefy.tls_policy import require_hybrid

CONFIG_PATHS = ('/mnt/reefy-data/state/mqtt.conf', '/mnt/reefy/mqtt/mqtt.conf')


class HTTPSPolicyError(ValueError):
    pass


def deployment_domain(broker=None):
    if broker is None:
        for name in CONFIG_PATHS:
            try:
                fields = dict(line.strip().split('=', 1) for line in Path(name).read_text().splitlines()
                              if '=' in line and not line.lstrip().startswith('#'))
                broker = fields.get('MQTT_BROKER', '').strip().strip('"').strip("'")
                if broker:
                    break
            except OSError:
                continue
    for prefix in ('mqtt-pq.', 'mqtt.'):
        if isinstance(broker, str) and broker.lower().startswith(prefix):
            return broker.lower()[len(prefix):].rstrip('.')
    return None


def managed_url(url, *, domain=None):
    if any(c in url for c in ('\r', '\n', '\\', '\x00')):
        raise HTTPSPolicyError('Invalid HTTPS URL')
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        return False
    host = urllib.parse.unquote(host).encode('idna').decode('ascii').lower().rstrip('.')
    domains = {d for d in (domain or deployment_domain(), 'reefy.ai', 'reefy.dev') if d}
    return any(host == d or host.endswith('.' + d) for d in domains)


def curl_policy(url, *, domain=None):
    if not managed_url(url, domain=domain):
        return []
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.username is not None:
        raise HTTPSPolicyError('Reefy downloads require an authenticated HTTPS origin')
    return ['--proto', '=https', '--proto-redir', '=https',
            '--tlsv1.3', '--tls-max', '1.3', '--curves', tls_policy.HYBRID_GROUP,
            '--tls13-ciphers', tls_policy.CIPHERSUITES]


def open_url(request, *, timeout=60, domain=None, allow_redirects=True):
    """Preserve strict policy through redirects, including external download hosts."""
    domain = domain or deployment_domain()
    initial = request.full_url if isinstance(request, urllib.request.Request) else request
    strict = [managed_url(initial, domain=domain)]
    parsed = urllib.parse.urlsplit(initial)
    if strict[0] and (parsed.scheme != 'https' or parsed.username is not None):
        raise HTTPSPolicyError('Reefy requests require an authenticated HTTPS origin')

    class ScopedHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            strict[0] = strict[0] or managed_url(req.full_url, domain=domain)
            context = ssl.create_default_context()
            if strict[0]:
                require_hybrid(context)
            return self.do_open(http.client.HTTPSConnection, req, context=context)

    class RedirectGuard(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allow_redirects:
                raise HTTPSPolicyError('HTTPS redirects are not permitted for this request')
            strict[0] = strict[0] or managed_url(req.full_url, domain=domain) or managed_url(newurl, domain=domain)
            parsed = urllib.parse.urlsplit(newurl)
            if strict[0] and (parsed.scheme != 'https' or parsed.username is not None):
                raise HTTPSPolicyError('Reefy HTTPS redirects cannot downgrade transport')
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(ScopedHTTPS(), RedirectGuard()).open(request, timeout=timeout)



def download_file(url, destination, *, timeout=600):
    """Apply policy at every redirect and publish only a complete download."""
    import os
    import tempfile
    import time
    destination = Path(destination)
    deadline = time.monotonic()+timeout
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.reefy-download-', delete=False) as output:
            temporary = Path(output.name)
            with open_url(url, timeout=min(60, timeout)) as response:
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Download exceeded its time budget')
                    block = response.read(1024*1024)
                    if not block:
                        break
                    output.write(block)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(0o644)
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
