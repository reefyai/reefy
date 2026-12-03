"""One certificate-validating TLS policy for every device MQTT connection."""
import ssl


def client_context(ca_certs, certfile, keyfile):
    """Require TLS 1.3 and mutual authentication without weakening trust."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cafile=ca_certs)
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return context


def configure_client(client, ca_certs, certfile, keyfile):
    """Apply transport policy and a migrated device's connection proof."""
    from reefy.identity_migration import configure
    configure(client, ca_certs, certfile, keyfile)
