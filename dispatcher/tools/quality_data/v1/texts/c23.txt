"""Create the dispatcher's Postgres password file (once) and print its SCRAM-SHA-256 verifier.

Usage (the password file path is required; nothing is assumed about who owns it):
    /usr/bin/python3 -I tools/pg_secret.py <password_file>
The password stays in the file (mode 600, owned by whoever runs this). Only the verifier is printed: it goes to
`ALTER ROLE llm_dispatcher PASSWORD '<verifier>'`, so the server never receives the password itself.
The unit reads the password through LoadCredential= from a root-owned file: at install time make that file
with this script (as root, at /etc/axiworker/dispatcher/dispatcher-pg.pass) and run ALTER ROLE again with the new verifier, so
the password that was created under another user is rotated and the old file can be deleted.
"""

import base64
import hashlib
import hmac
import os
import secrets
import sys

if len(sys.argv) != 2 or not sys.argv[1].strip():
    sys.exit("usage: pg_secret.py <password_file>")
path = sys.argv[1]
if not os.path.exists(path):
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
password = open(path).read().strip().encode()

iterations = 4096
salt = secrets.token_bytes(16)
salted = hashlib.pbkdf2_hmac("sha256", password, salt, iterations)
client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
stored_key = hashlib.sha256(client_key).digest()
server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
b64 = lambda b: base64.b64encode(b).decode()
print(f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}")
