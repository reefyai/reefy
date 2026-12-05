"""Per-boot terminal proof, separate from the persistent adoption private key."""
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

KEY_DIR = '/run/reefy/bootstrap-terminal'
AUDIENCE = 'reefy:bootstrap-terminal'


def key_path(device_uuid):
    if not isinstance(device_uuid,str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',device_uuid):
        raise ValueError('Invalid bootstrap terminal identity')
    root = Path(KEY_DIR)
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    path = root/(device_uuid+'.key')
    # Control and terminal may start concurrently. Never rotate an existing
    # key on reconnect, and never expose a partly written PEM file.
    with (root/(device_uuid+'.lock')).open('a') as lock:
        os.chmod(lock.name,0o600)
        fcntl.flock(lock,fcntl.LOCK_EX)
        if not path.exists():
            fd, temporary = tempfile.mkstemp(dir=root,prefix='.key-')
            os.close(fd)
            try:
                subprocess.run(['openssl','genpkey','-algorithm','ML-DSA-65','-out',temporary],
                               check=True,capture_output=True,timeout=30)
                os.chmod(temporary,0o600)
                os.replace(temporary,path)
            finally:
                if os.path.exists(temporary):os.unlink(temporary)
    return str(path)


def registration_csr(device_uuid):
    key = key_path(device_uuid)
    root = Path(KEY_DIR)
    path = root/(device_uuid+'.csr')
    with (root/(device_uuid+'.csr.lock')).open('a') as lock:
        os.chmod(lock.name,0o600)
        fcntl.flock(lock,fcntl.LOCK_EX)
        if not path.exists():
            result = subprocess.run(['openssl','req','-new','-key',key,
                '-subj','/O=Reefy/OU=Bootstrap terminal/CN=terminal'],
                check=True,capture_output=True,text=True,timeout=10)
            from reefy.identity_migration import atomic
            atomic(path,result.stdout.encode())
    return path.read_text()


def connection_proof(device_uuid, public_id):
    """A domain-separated ML-DSA proof for every CONNECT, including reconnects."""
    from reefy.bootstrap_identity import TERMINAL_PROFILE, canonical
    from reefy.identity_migration import b64, command
    now = int(time.time())
    claims = dict(profile=TERMINAL_PROFILE,iss=public_id,sub=device_uuid,aud=AUDIENCE,
                  iat=now,exp=now+300,jti=secrets.token_hex(16))
    raw = canonical(claims)
    signature = command(['pkeyutl','-sign','-rawin','-inkey',key_path(device_uuid)],
                        data=b'reefy-bootstrap-terminal-v1\n'+raw)
    return 'rbp1.'+b64(raw)+'.'+b64(signature)
