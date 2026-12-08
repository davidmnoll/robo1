"""Retire only explicitly identified public keys from completed deployment jobs."""
import base64
import hashlib
import json
import os
import subprocess

retired = set(os.environ.get("RETIRED_DEPLOY_SSH_KEYS", "").split())
if retired:
    result = subprocess.check_output(["gcloud", "compute", "os-login", "ssh-keys", "list", "--format=json"])
    for entry in json.loads(result):
        key = entry["key"]
        digest = hashlib.sha256(base64.b64decode(key.split()[1])).digest()
        fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if fingerprint in retired:
            subprocess.run(["gcloud", "compute", "os-login", "ssh-keys", "remove", "--key", key, "--quiet"], check=True)
