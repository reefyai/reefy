"""Per-boot PQ bootstrap credentials, independent of shared image authorization."""
from datetime import datetime, timezone
import fcntl
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import re
import tempfile
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
import uuid

from reefy import https_tls, identity_mtls, identity_recovery
from reefy.identity_migration import atomic, b64, command, fsync_directory

UUID_PATTERN = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
PROFILE = 'mldsa65-bootstrap-v1'
PROOF_PROFILE = 'mldsa65-bootstrap-recovery-v1'
TERMINAL_PROFILE = 'mldsa65-bootstrap-terminal-v1'
PROOF_DOMAIN = b'reefy-bootstrap-identity-proof-v1\n'
RESPONSE_DOMAIN = b'reefy-bootstrap-identity-response-v1\n'
ROOT = Path('/run/reefy/bootstrap-identity')
TRUST = Path('/mnt/reefy-data/state/bootstrap-trust')
BOOT_UUID = Path('/tmp/bootstrap-uuid')
canonical = identity_recovery.canonical


def _domain(config):
    domain=https_tls.deployment_domain(config.get('MQTT_BROKER'))
    if not domain:
        raise ValueError('Bootstrap deployment is unavailable')
    return domain


def _post(config,operation,request,trust=None):
    domain=_domain(config)
    message=urllib.request.Request('https://'+domain+'/api/v1/bootstrap-identity/'+operation,
        data=canonical(request),method='POST',headers={'Content-Type':'application/json',
        'Accept':'application/json','User-Agent':'reefy-bootstrap-identity/1'})
    try:
        with https_tls.open_url(message,timeout=30,domain=domain,allow_redirects=False) as response:
            if response.status!=200:
                raise identity_recovery.RecoveryError(response.status)
            body=response.read(128*1024+1)
    except urllib.error.HTTPError as error:
        raise identity_recovery.RecoveryError(error.code) from None
    if len(body)>128*1024:
        raise ValueError('Oversized bootstrap response')
    envelope=json.loads(body)
    if trust is not None:
        identity_recovery.verify_response(operation,request,envelope,trust,domain,
            response_domain=RESPONSE_DOMAIN,audience='bootstrap.identity.')
    return envelope


def _fresh(result):
    timestamp=int(time.time())
    if (type(result.get('iat')) is not int or type(result.get('exp')) is not int
            or result['exp']-result['iat']!=300 or result['iat']>timestamp+30 or result['exp']<=timestamp):
        raise ValueError('Stale bootstrap response')


def _trust(config,certificate,key,ca):
    image=Path(certificate).parent
    descriptor=image/'bootstrap-pq.json'
    if descriptor.exists():
        metadata=json.loads(descriptor.read_text())
        if (set(metadata)!={'profile','grant_id','grant_expires_at','api_origin'}
                or metadata['profile']!=PROFILE or not re.fullmatch(UUID_PATTERN,metadata['grant_id'])
                or type(metadata['grant_expires_at']) is not int
                or metadata['api_origin']!='https://'+_domain(config)):
            raise ValueError('Invalid PQ image authorization')
        pinned=image/'pq-root.crt'
        identity_mtls._require_mldsa_certificate(pinned)
        return pinned,dict(kind='image-grant',grant_id=metadata['grant_id'])
    digest=identity_mtls._key_digest(key)
    directory=TRUST/digest
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    pinned=directory/'root.crt'
    authority=dict(kind='legacy-image',certificate_pem=Path(certificate).read_text())
    if pinned.exists():
        identity_mtls._require_mldsa_certificate(pinned)
        return pinned,authority
    request=dict(certificate_pem=authority['certificate_pem'],nonce=secrets.token_hex(16))
    envelope=_post(config,'trust',request)
    if (not isinstance(envelope,dict) or set(envelope)!={'result','server_certificate_pem','signature'}
            or not identity_mtls._one_certificate(envelope['server_certificate_pem'])):
        raise ValueError('Invalid legacy trust handoff')
    result=envelope['result']
    if (set(result)!={'deployment','public_id','nonce','pq_root_certificate_pem','iat','exp'}
            or result['deployment']!=_domain(config) or result['public_id']!=config['MQTT_USER_ID']
            or result['nonce']!=request['nonce'] or not identity_mtls._one_certificate(result['pq_root_certificate_pem'])):
        raise ValueError('Legacy trust binding mismatch')
    _fresh(result)
    message=RESPONSE_DOMAIN+canonical(dict(aud='bootstrap.identity.trust',
        request_sha256=hashlib.sha256(canonical(request)).hexdigest(),result=result))
    with tempfile.TemporaryDirectory(prefix='reefy-bootstrap-trust-') as temporary:
        root=Path(temporary)
        (root/'server.crt').write_text(envelope['server_certificate_pem'])
        command(['verify','-purpose','sslserver','-verify_hostname',_domain(config),
                 '-CAfile',str(ca),str(root/'server.crt')])
        description=command(['x509','-in',str(root/'server.crt'),'-noout','-text']).decode()
        if 'CA:TRUE' in description or 'TLS Web Server Authentication' not in description:
            raise ValueError('Invalid trust handoff signer')
        public=command(['x509','-in',str(root/'server.crt'),'-pubkey','-noout'])
        command(['rsa','-pubin','-noout'],data=public)
        (root/'server.pub').write_bytes(public)
        (root/'signature').write_bytes(identity_recovery._decode(envelope['signature']))
        command(['dgst','-sha256','-verify',str(root/'server.pub'),'-signature',str(root/'signature')],data=message)
        (root/'pq-root.crt').write_text(result['pq_root_certificate_pem'])
        identity_mtls._require_mldsa_certificate(root/'pq-root.crt')
        command(['verify','-check_ss_sig','-CAfile',str(root/'pq-root.crt'),str(root/'pq-root.crt')])
    atomic(pinned,result['pq_root_certificate_pem'].encode())
    return pinned,authority


def _challenge(config,metadata,operation,trust):
    authority=(dict(kind='bootstrap-generation',generation=metadata['generation'])
               if operation=='activate' else dict(kind='adoption-generation',generation=metadata['generation'])
               if operation=='adopt-activate' else metadata['authority'])
    request=dict(profile=PROOF_PROFILE,operation=operation,bootstrap_uuid=metadata['device_uuid'],
        generation=metadata['generation'],authority=authority,
        csr_sha256=metadata['csr_sha256'] if operation=='prepare' else None)
    envelope=_post(config,'challenge',request,trust)
    result=envelope['result']
    if (set(result)!=set(request)|{'deployment','public_id','iat','exp','jti'}
            or any(result.get(k)!=v for k,v in request.items()) or result['deployment']!=_domain(config)
            or result['public_id']!=config['MQTT_USER_ID']):
        raise ValueError('Bootstrap challenge mismatch')
    _fresh(result)
    return envelope


def _sign(key,envelope,*,legacy=False):
    message=PROOF_DOMAIN+canonical(envelope['result'])
    return b64(identity_mtls._sign(key,message,not legacy))


def _activate(config,bundle,metadata,trust,*,adoption=False):
    envelope=_challenge(config,metadata,'adopt-activate' if adoption else 'activate',trust)
    result=_post(config,'activate',dict(challenge=envelope,
        candidate_signature=_sign(bundle/'device.key',envelope)),trust)['result']
    if result!={'generation':metadata['generation'],'activated':True}:
        raise ValueError('Bootstrap activation mismatch')


def selected(certificate,key):
    """Read-only selection for control, terminal and the stock diagnostic."""
    if Path(certificate).name!='bootstrap.crt' or Path(key).name!='bootstrap.key':
        return None
    if not BOOT_UUID.exists():
        raise ValueError('PQ bootstrap enrollment is pending')
    boot=BOOT_UUID.read_text().strip()
    if not re.fullmatch(UUID_PATTERN,boot):
        raise ValueError('Invalid bootstrap UUID')
    root=ROOT/boot
    if not (root/'active').exists():
        raise ValueError('PQ bootstrap enrollment is pending')
    generation=(root/'active').read_text().strip()
    if not re.fullmatch(UUID_PATTERN,generation):
        raise ValueError('Invalid bootstrap generation')
    bundle=root/generation
    metadata=json.loads((bundle/'metadata.json').read_text())
    if (metadata['profile']!=PROFILE or metadata['device_uuid']!=boot or metadata['generation']!=generation
            or metadata['image_key_digest']!=identity_mtls._key_digest(key)):
        raise ValueError('Bootstrap identity binding mismatch')
    identity_mtls.validate_metadata(metadata)
    return bundle/'device.crt',bundle/'device.key',dict(metadata,bundle=str(bundle))


def configure(client,certificate,key):
    chosen=selected(certificate,key)
    if chosen is None:
        return False
    cert,private,metadata=chosen
    from reefy.mqtt_tls import client_context
    client.tls_set_context(client_context(str(Path(metadata['bundle'])/'server-trust.crt'),
                                        str(cert),str(private),require_pq=True))
    client._reefy_mqtt_endpoint=dict(metadata['broker'])
    client.username_pw_set(metadata['public_id'])
    return True


def ensure(control):
    """Persist keys/intent before requests; a retry never manufactures another key."""
    boot=control.current_uuid
    if not re.fullmatch(UUID_PATTERN,boot):
        raise ValueError('Invalid bootstrap identity')
    root=ROOT/boot
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (root/'lock').open('a') as lock:
        Path(lock.name).chmod(0o600)
        fcntl.flock(lock,fcntl.LOCK_EX)
        certificate,key=Path(control.client_cert),Path(control.client_key)
        trust,authority=_trust(control.config,certificate,key,control.ca_cert)
        proxy=SimpleNamespace(config=control.config,device_uuid=boot)
        if (root/'activation-intent').exists():
            generation=(root/'activation-intent').read_text().strip()
            if not re.fullmatch(UUID_PATTERN,generation):
                raise ValueError('Invalid bootstrap intent')
            bundle=root/generation
            metadata=json.loads((bundle/'metadata.json').read_text())
            try:
                _activate(control.config,bundle,metadata,trust)
            except identity_recovery.RecoveryError as error:
                if error.status!=403 or command_checkend(bundle/'device.crt',0):
                    raise
            else:
                _finish(root,generation)
                if _healthy(bundle/'device.crt',metadata):
                    return True
        current=None
        if (root/'active').exists():
            chosen=selected(certificate,key)
            if chosen is None:
                raise ValueError('Missing active bootstrap identity')
            cert,previous,current=chosen
            if not (root/'pending').exists() and _healthy(cert,current):
                return False
            authority=dict(kind='bootstrap-generation',generation=current['generation'])
            key=previous
        if (root/'pending').exists():
            generation=(root/'pending').read_text().strip()
            if not re.fullmatch(UUID_PATTERN,generation):
                raise ValueError('Invalid bootstrap candidate')
            bundle=root/generation
            metadata=json.loads((bundle/'metadata.json').read_text())
        else:
            generation=str(uuid.uuid4())
            bundle=root/generation
            bundle.mkdir(mode=0o700)
            atomic(bundle/'device.key',command(['genpkey','-algorithm','ML-DSA-65']))
            csr=command(['req','-new','-key',str(bundle/'device.key'),'-subj','/O=Reefy/CN=bootstrap'])
            atomic(bundle/'request.csr',csr)
            metadata=dict(profile=PROFILE,generation=generation,device_uuid=boot,public_id=control.config['MQTT_USER_ID'],
                image_key_digest=identity_mtls._key_digest(control.client_key),authority=authority,
                predecessor_key=str(key),csr_sha256=hashlib.sha256(csr).hexdigest())
            atomic(bundle/'metadata.json',canonical(metadata))
            atomic(root/'pending',generation.encode())
        envelope=_challenge(control.config,metadata,'prepare',trust)
        result=_post(control.config,'prepare',dict(challenge=envelope,csr=(bundle/'request.csr').read_text(),
            authority_signature=_sign(metadata['predecessor_key'],envelope,legacy=metadata['authority']['kind']=='legacy-image'),
            candidate_signature=_sign(bundle/'device.key',envelope)),trust)['result']
        if (set(result)!={'profile','generation','bootstrap_uuid','grant_expires_at','certificate_pem',
                          'issuer_chain_pem','server_trust_pem','broker'}
                or result['profile']!=PROFILE or result['bootstrap_uuid']!=boot
                or type(result['grant_expires_at']) is not int):
            raise ValueError('Bootstrap certificate result mismatch')
        _same_trust(result['server_trust_pem'],trust)
        issued={k:v for k,v in result.items() if k not in ('profile','bootstrap_uuid','grant_expires_at')}
        metadata=identity_mtls.install(bundle,issued,proxy)
        metadata['grant_expires_at']=result['grant_expires_at']
        atomic(bundle/'metadata.json',canonical(metadata))
        identity_mtls.trial(proxy,bundle,metadata)
        atomic(root/'activation-intent',generation.encode())
        _activate(control.config,bundle,metadata,trust)
        _finish(root,generation)
        return True


def _healthy(certificate,metadata):
    # A leaf cannot outlive its image grant. Once it covers that remaining
    # authorization, reconnects must not cause an endless renewal loop.
    remaining=metadata.get('grant_expires_at')
    window=30*86400
    if type(remaining) is int:
        window=min(window,max(0,remaining-int(time.time())-60))
    return command_checkend(certificate,window)


def command_checkend(certificate,seconds):
    import subprocess
    return subprocess.run(['openssl','x509','-checkend',str(seconds),'-noout','-in',str(certificate)],
                          capture_output=True,timeout=15).returncode==0


def _same_trust(incoming,pinned):
    if (not identity_mtls._one_certificate(incoming)
            or command(['x509','-outform','DER'],data=incoming.encode())
               !=command(['x509','-in',str(pinned),'-outform','DER'])):
        raise ValueError('Bootstrap root replacement refused')


def _finish(root,generation):
    atomic(root/'active',generation.encode())
    (root/'pending').unlink(missing_ok=True)
    fsync_directory(root)
    (root/'activation-intent').unlink(missing_ok=True)
    fsync_directory(root)


def adopt(control,issued,state_dir):
    """Install direct PQ credentials only after trial and authenticated activation."""
    from reefy.identity_migration import migration_lock
    with migration_lock(state_dir) as root:
        generation=issued.get('generation')
        if not isinstance(generation,str) or not re.fullmatch(UUID_PATTERN,generation):
            raise ValueError('Invalid adoption generation')
        bundle=root/generation
        bundle.mkdir(mode=0o700,exist_ok=True)
        source=Path(state_dir)/'device.key'
        if not (bundle/'device.key').exists():
            atomic(bundle/'device.key',source.read_bytes())
        metadata=dict(profile=identity_mtls.PROFILE,generation=generation,device_uuid=control.current_uuid,
            public_id=control.config['MQTT_USER_ID'],predecessor_generation=None,predecessor_key=str(source),predecessor_pq=True)
        atomic(bundle/'metadata.json',canonical(metadata))
        chosen=selected(control.client_cert,control.client_key)
        if chosen is None:
            raise ValueError('PQ adoption requires an activated PQ bootstrap identity')
        trust=Path(chosen[2]['bundle'])/'server-trust.crt'
        _same_trust(issued['server_trust_pem'],trust)
        proxy=SimpleNamespace(config=control.config,device_uuid=control.current_uuid)
        metadata=identity_mtls.install(bundle,issued,proxy)
        atomic(bundle/'adoption-result.json',canonical(issued))
        atomic(root/'bootstrap-adoption-intent',generation.encode())
        identity_mtls.trial(proxy,bundle,metadata)
        _activate(control.config,bundle,metadata,trust,adoption=True)
        atomic(root/'active',generation.encode())
        atomic(Path(state_dir)/'device.crt',(issued['certificate_pem']+issued['issuer_chain_pem']).encode())
        atomic(Path(state_dir)/'device-uuid',control.current_uuid.encode())
        (root/'bootstrap-adoption-intent').unlink(missing_ok=True)
        fsync_directory(root)


def resume_adoption(config,state_dir):
    """Resume owner-authorized adoption after a process restart or power loss."""
    from reefy.identity_migration import migration_lock
    state=Path(state_dir)
    if not (state/'identity/bootstrap-adoption-intent').exists():
        return False
    with migration_lock(state) as root:
        intent=root/'bootstrap-adoption-intent'
        generation=intent.read_text().strip()
        if not re.fullmatch(UUID_PATTERN,generation):
            raise ValueError('Invalid pending adoption generation')
        bundle=root/generation
        metadata=json.loads((bundle/'metadata.json').read_text())
        if (metadata['generation']!=generation or metadata['profile']!=identity_mtls.PROFILE
                or metadata['public_id']!=config['MQTT_USER_ID']
                or metadata['broker']['host']!='mqtt-pq.'+_domain(config)):
            raise ValueError('Pending adoption binding mismatch')
        proxy=SimpleNamespace(config=config,device_uuid=metadata['device_uuid'])
        trust=bundle/'server-trust.crt'
        try:
            _activate(config,bundle,metadata,trust,adoption=True)
        except identity_recovery.RecoveryError as error:
            if error.status!=403:
                raise
            identity_mtls.trial(proxy,bundle,metadata)
            _activate(config,bundle,metadata,trust,adoption=True)
        atomic(root/'active',generation.encode())
        atomic(state/'device.crt',(bundle/'device.crt').read_bytes())
        atomic(state/'device-uuid',metadata['device_uuid'].encode())
        intent.unlink()
        fsync_directory(root)
        return True


def _adoption_key(path):
    """An unadopted legacy key may be replaced before this boot pins its CSR."""
    path=Path(path)
    if path.exists():
        public=command(['pkey','-in',str(path),'-pubout'])
        description=command(['pkey','-pubin','-text','-noout'],data=public).decode()
        if description.splitlines()[0].strip()=='ML-DSA-65 Public-Key:':
            return
        if (path.parent/'identity/bootstrap-adoption-intent').exists():
            raise ValueError('Pending adoption key cannot be replaced')
    atomic(path,command(['genpkey','-algorithm','ML-DSA-65']))


def ensure_image_compatible(path):
    image=Path('/mnt/reefy/mqtt')
    enforced=(image/'bootstrap-pq.json').exists()
    if not enforced and (image/'bootstrap.key').exists():
        enforced=(TRUST/identity_mtls._key_digest(image/'bootstrap.key')/'root.crt').exists()
    if enforced and not identity_mtls._image_policy(path,marker='etc/reefy-bootstrap-policy',profile=PROFILE):
        raise ValueError('Firmware cannot preserve post-quantum bootstrap authorization')


@contextmanager
def _adoption_lock(path):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with path.with_suffix('.adoption.lock').open('a') as lock:
        Path(lock.name).chmod(0o600)
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield path


def adoption_key(path):
    with _adoption_lock(path) as private:
        _adoption_key(private)


def adoption_csr(path,hostname,*,bootstrap_uuid=None):
    with _adoption_lock(path) as private:
        if bootstrap_uuid is not None:
            if not re.fullmatch(UUID_PATTERN,bootstrap_uuid):
                raise ValueError('Invalid adoption bootstrap binding')
            marker=private.with_suffix('.bootstrap')
            if not marker.exists() or marker.read_text()!=bootstrap_uuid:
                if (private.parent/'identity/bootstrap-adoption-intent').exists() or (private.parent/'device.crt').exists():
                    raise ValueError('Authorized adoption key cannot be replaced')
                # A fresh boot has a fresh immutable registration pin. Persist
                # this third key before exposing its CSR, then retain it through
                # reconnects, provisioning and any durable adoption intent.
                atomic(private,command(['genpkey','-algorithm','ML-DSA-65']))
                atomic(marker,bootstrap_uuid.encode())
        _adoption_key(private)
        csr=private.with_suffix('.csr')
        expected=command(['pkey','-in',str(private),'-pubout'])
        if csr.exists():
            public=command(['req','-in',str(csr),'-pubkey','-noout'])
            if public==expected:
                command(['req','-in',str(csr),'-verify','-noout'])
                return csr.read_text()
        value=command(['req','-new','-key',str(private),'-subj','/O=Reefy/OU=Devices/CN='+hostname])
        atomic(csr,value)
        return value.decode()


def wait_ready(control):
    """Bootstrap may start offline; retry without exposing the shared MQTT key."""
    import random
    from reefy.shared import log
    delay=1
    while True:
        try:
            chosen=selected(control.client_cert,control.client_key)
            if chosen is not None and command_checkend(chosen[0],0):
                return
        except (ValueError,OSError):
            pass
        try:
            ensure(control)
            chosen=selected(control.client_cert,control.client_key)
            if chosen is not None and command_checkend(chosen[0],0):
                return
        except Exception as error:
            # Never put key material, signed requests or remote error bodies in
            # boot logs. Existing valid credentials remain selected on renewal.
            log('mqtt','Bootstrap identity enrollment deferred ('+type(error).__name__+')')
        time.sleep(random.uniform(delay*.8,delay))
        delay=min(60,delay*2)
