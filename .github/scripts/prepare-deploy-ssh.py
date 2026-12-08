"""Retire only explicitly identified public keys from completed deployment jobs."""
import base64
import hashlib
import json
import os
import subprocess

retired = set(os.environ.get("RETIRED_DEPLOY_SSH_KEYS", "").split())
if retired:
    result = subprocess.check_output(["gcloud", "compute", "os-login", "describe-profile", "--format=json"])
    for entry in json.loads(result).get("sshPublicKeys", {}).values():
        key = entry["key"]
        parts = key.split()
        if len(parts) < 2:
            continue
        digest = hashlib.sha256(base64.b64decode(parts[1])).digest()
        fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if fingerprint in retired:
            subprocess.run(["gcloud", "compute", "os-login", "ssh-keys", "remove", "--key", key, "--quiet"], check=True)
