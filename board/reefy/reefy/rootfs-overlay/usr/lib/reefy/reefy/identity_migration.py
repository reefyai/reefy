"""Crash-safe, device-owned RSA/ML-DSA-65 credential migration.

Only the control process enrolls keys. Other MQTT clients read an atomic
active-generation pointer and prove possession at every connection attempt.
"""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import uuid

PROFILE = 'rsa-mldsa65-v1'
DOMAIN = b'reefy-device-identity-v1\n'
GENERATION = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')


def canonical(value):
    return DOMAIN + json.dumps(value,sort_keys=True,separators=(',', ':'),ensure_ascii=True,
                               allow_nan=False).encode('ascii')


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def command(arguments, *, data=None):
    # Pure ML-DSA is a one-shot operation. OpenSSL needs a seekable input
    # with a known length rather than a pipe for pkeyutl -rawin.
    if arguments[0] == 'pkeyutl' and data is not None:
        with tempfile.NamedTemporaryFile(prefix='reefy-identity-proof-') as stream:
            stream.write(data)
            stream.flush()
            return subprocess.run(['openssl',*arguments,'-in',stream.name],capture_output=True,
                                  check=True,timeout=30).stdout
    return subprocess.run(['openssl',*arguments],input=data,capture_output=True,
                          check=True,timeout=30).stdout


def atomic(path, data, mode=0o600):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,temporary=tempfile.mkstemp(prefix='.pending-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream:
            os.fchmod(stream.fileno(),mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)
        fsync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def fsync_directory(path):
    directory=os.open(path,os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def active_bundle(certfile, keyfile):
    """Custom/bootstrap credentials retain their explicitly configured paths."""
    certfile,keyfile=Path(certfile),Path(keyfile)
    if certfile.name!='device.crt' or keyfile!=certfile.with_name('device.key'):
        return certfile,keyfile,None
    root=certfile.parent/'identity'
    pointer=root/'mtls-activation-intent'
    recovering = pointer.exists()
    if not recovering:
        pointer=root/'active'
    if not pointer.exists():
        # A service activation may commit while its acknowledgment is lost.
        # Persisted intent selects the already trial-authenticated PQ candidate
        # on restart so legacy retirement cannot strand this device.
        pointer=root/'activation-intent'
        if not pointer.exists():
            return certfile,keyfile,None
        recovering = True
    generation=pointer.read_text().strip()
    if not GENERATION.fullmatch(generation):
        raise ValueError('Invalid active credential generation')
    bundle=root/generation
    metadata=json.loads((bundle/'metadata.json').read_text())
    if metadata.get('generation')!=generation or metadata.get('profile') not in (PROFILE, 'mldsa65-mtls-v1'):
        raise ValueError('Incomplete active credential generation')
    return bundle/'device.crt',bundle/'device.key',dict(metadata,bundle=str(bundle),needs_activation=recovering)


def proof(bundle, *, device_uuid, public_id, generation, clientid, audience='mqtt.connect'):
    now=int(time.time())
    claims={'profile':PROFILE,'generation':generation,'public_id':public_id,
            'device_uuid':device_uuid,'clientid':clientid,'aud':audience,
            'iat':now,'exp':now+120,'jti':secrets.token_hex(16)}
    raw=canonical(claims)
    signature=command(['pkeyutl','-sign','-rawin','-inkey',str(Path(bundle)/'pq.key')],data=raw)
    return 'rid1.'+b64(raw[len(DOMAIN):])+'.'+b64(signature)


def configure(client, ca_certs, certfile, keyfile):
    """Use the shared TLS policy and add fresh PQ proof only for migrated keys."""
    from reefy.mqtt_tls import client_context
    from reefy.bootstrap_identity import configure as configure_bootstrap
    if configure_bootstrap(client,certfile,keyfile):
        return
    selected_cert,selected_key,metadata=active_bundle(certfile,keyfile)
    direct = bool(metadata and metadata['profile']=='mldsa65-mtls-v1')
    client._reefy_mqtt_endpoint = None
    if direct:
        from reefy.identity_mtls import validate_metadata
        target = validate_metadata(metadata)
        ca_certs = Path(metadata['bundle'])/'server-trust.crt'
        client._reefy_mqtt_endpoint = dict(target)
    client.tls_set_context(client_context(str(ca_certs),str(selected_cert),str(selected_key), require_pq=direct))
    if metadata:
        if not client._client_id:
            # One-shot publishers previously let the broker assign an ID.
            # Bind the PQ proof to the actual CONNECT ID instead.
            client._client_id=('reefy-pub-'+metadata['device_uuid']+'-'+secrets.token_hex(8)).encode()
        def before_connect(connection, userdata):
            clientid=connection._client_id.decode('utf-8')
            if direct:
                connection.username_pw_set(metadata['public_id'])
            else:
                connection.username_pw_set(metadata['public_id'],proof(metadata['bundle'],
                    device_uuid=metadata['device_uuid'],public_id=metadata['public_id'],
                    generation=metadata['generation'],clientid=clientid))
        client.on_pre_connect=before_connect


@contextmanager
def migration_lock(state):
    root=Path(state)/'identity'
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    root.chmod(0o700)
    with (root/'migration.lock').open('a') as lock:
        os.chmod(lock.name,0o600)
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield root


def prepare_bundle(root, device_uuid, public_id, old_key):
    pending=root/'candidate'
    if pending.exists():
        generation=pending.read_text().strip()
        if not GENERATION.fullmatch(generation):
            raise ValueError('Invalid candidate generation')
        bundle=root/generation
        return bundle,json.loads((bundle/'request.json').read_text())
    generation=str(uuid.uuid4())
    bundle=root/generation
    bundle.mkdir(mode=0o700)
    # Every private write remains private even under a permissive process umask.
    atomic(bundle/'device.key',command(['genpkey','-algorithm','RSA','-pkeyopt','rsa_keygen_bits:4096']))
    atomic(bundle/'pq.key',command(['genpkey','-algorithm','ML-DSA-65']))
    csr=command(['req','-new','-key',str(bundle/'device.key'),'-subj','/O=Reefy/CN=device']).decode()
    public=command(['pkey','-in',str(bundle/'pq.key'),'-pubout']).decode()
    now=int(time.time())
    payload={'profile':PROFILE,'generation':generation,'csr':csr,'pq_public_pem':public,
             'iat':now,'exp':now+120,'jti':secrets.token_hex(16)}
    claims=dict(payload,device_uuid=device_uuid,public_id=public_id)
    message=canonical(claims)
    for field,key in [('old_signature',old_key),('rsa_signature',bundle/'device.key')]:
        payload[field]=b64(command(['dgst','-sha256','-sign',str(key)],data=message))
    payload['pq_signature']=b64(command(['pkeyutl','-sign','-rawin','-inkey',str(bundle/'pq.key')],data=message))
    atomic(bundle/'request.json',json.dumps(payload,sort_keys=True).encode())
    metadata={'profile':PROFILE,'generation':generation,'device_uuid':device_uuid,'public_id':public_id}
    atomic(bundle/'metadata.json',json.dumps(metadata,sort_keys=True).encode())
    atomic(pending,generation.encode())
    return bundle,payload


def install_certificate(bundle, certificate, ca_certs):
    """Refuse an issuer, identity-key mismatch or incomplete bundle before trial."""
    temporary=bundle/'trial.crt'
    atomic(temporary,certificate.encode())
    command(['verify','-purpose','sslclient','-CAfile',str(ca_certs),str(temporary)])
    cert_public=command(['x509','-in',str(temporary),'-pubkey','-noout'])
    key_public=command(['pkey','-in',str(bundle/'device.key'),'-pubout'])
    if cert_public!=key_public:
        raise ValueError('Candidate certificate does not match the device-owned key')
    atomic(bundle/'device.crt',certificate.encode())


def trial_connection(control, bundle, generation):
    """Only a real TLS and MQTT acceptance can validate a candidate identity."""
    import threading
    import paho.mqtt.client as mqtt
    from reefy.mqtt_tls import client_context
    ready=threading.Event()
    result=[]
    clientid='reefy-identity-trial-'+control.device_uuid
    client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id=clientid,
                       transport=control.transport,reconnect_on_failure=False)
    client.tls_set_context(client_context(control.ca_cert,str(bundle/'device.crt'),str(bundle/'device.key')))
    public_id=control.config['MQTT_USER_ID']
    client.username_pw_set(public_id,proof(bundle,device_uuid=control.device_uuid,
        public_id=public_id,generation=generation,clientid=clientid))
    if control.transport=='websockets':
        client.ws_set_options(path=control.ws_path)
    def connected(c,u,f,reason,properties):
        result.append(reason.value)
        ready.set()
    client.on_connect=connected
    try:
        client.connect(control.broker,control.port,keepalive=30)
        client.loop_start()
        if not ready.wait(15) or result!=[0]:
            raise RuntimeError('Candidate broker authentication failed')
    finally:
        client.disconnect()
        client.loop_stop()


def migrate(control):
    """Run outside Paho's network thread, retaining the original valid bundle."""
    state=Path(control.client_key).parent
    if Path(control.client_cert).name!='device.crt' or Path(control.client_key).name!='device.key':
        return False
    with migration_lock(state) as root:
        if (root/'active').exists():
            return False
        device_uuid=control.device_uuid
        public_id=control.config['MQTT_USER_ID']
        bundle,payload=prepare_bundle(root,device_uuid,public_id,control.client_key)
        generation=payload['generation']
        def request(kind,body):
            return control._rpc.request({'type':kind,'type_version':1,
                'instance_uuid':device_uuid,'request_id':'identity-'+kind.split('.')[1]+'-'+generation,
                'payload':body})
        response=request('identity.prepare',payload)
        if 'result' not in response:
            # If the service was not ready when this request was generated,
            # refresh a stale proposal only after trying its exact idempotent
            # form. An already-issued candidate is returned by that first try.
            if (payload['exp']<=int(time.time()) and response.get('error',{}).get('code')
                    in ('unsupported_type','insufficient_scope')):
                (root/'candidate').unlink()
            return False
        issued=response['result']
        if issued.get('generation')!=generation:
            raise ValueError('Candidate identity generation mismatch')
        install_certificate(bundle,issued['certificate_pem'],control.ca_cert)
        trial_connection(control,bundle,generation)
        atomic(root/'activation-intent',generation.encode())
        response=request('identity.activate',{'generation':generation,
            'proof':proof(bundle,device_uuid=device_uuid,public_id=public_id,generation=generation,
                          clientid=device_uuid,audience='identity.activate')})
        if response.get('result')!={'generation':generation,'activated':True}:
            return False
        atomic(root/'active',generation.encode())
        return True
