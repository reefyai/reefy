"""One certificate-validating TLS policy for every device MQTT connection."""
import ssl


def client_context(ca_certs, certfile, keyfile, *, require_pq=False):
    """Require TLS 1.3 and mutual authentication without weakening trust."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cafile=ca_certs)
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    if require_pq:
        from reefy.tls_policy import require_hybrid
        require_hybrid(context, mldsa=True)
    return context


def configure_client(client, ca_certs, certfile, keyfile):
    """Apply transport policy and a migrated device's connection proof."""
    from reefy.identity_migration import configure
    configure(client, ca_certs, certfile, keyfile)


def connect_client(client, host, port, keepalive=60, *, asynchronous=False):
    """Route selected direct credentials before Paho opens its connection."""
    target = vars(client).get("_reefy_mqtt_endpoint")
    if target is not None:
        from reefy.identity_mtls import validate_metadata
        validate_metadata({"broker": target})
        host, port = target["host"], target["port"]
        client.transport = target["transport"]
        client.ws_set_options(path=target["path"])
    connect = client.connect_async if asynchronous else client.connect
    return connect(host, port, keepalive=keepalive)
