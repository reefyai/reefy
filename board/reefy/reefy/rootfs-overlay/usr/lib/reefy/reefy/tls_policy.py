"""Strict TLS policy through firmware-owned OpenSSL bindings."""
import ssl

HYBRID_GROUP = 'X25519MLKEM768'
CIPHERSUITES = 'TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256'


def require_hybrid(context, *, mldsa=False):
    """Refuse unsupported firmware rather than silently keep classical defaults."""
    required = ('_set_groups', '_set_ciphersuites')
    if mldsa:
        required += ('_set_signature_algorithms',)
    if any(not callable(getattr(context, name, None)) for name in required):
        raise RuntimeError('Firmware lacks mandatory post-quantum TLS policy bindings')
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.maximum_version = ssl.TLSVersion.TLSv1_3
    context._set_groups(HYBRID_GROUP)
    context._set_ciphersuites(CIPHERSUITES)
    if mldsa:
        context._set_signature_algorithms('mldsa65')
    return context
