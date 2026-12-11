#!/usr/bin/env python3
"""Back up just the dev Google ACME identity and certificate. Payloads stay off stdout."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time

DOMAIN = "dev.robo1.app"
ISSUER = "dv.acme-v02.api.pki.goog-directory"
DATA = Path("/var/lib/caddy")
CERT = Path("caddy/certificates") / ISSUER / DOMAIN / DOMAIN
USERS = Path("caddy/acme") / ISSUER / "users"
CA = "tls {\n    ca https://dv.acme-v02.api.pki.goog/directory\n}\n"
SECRET = "robo1-dev-caddy-recovery"


def validate(files):
    cert, key, meta = (str(CERT) + suffix for suffix in (".crt", ".key", ".json"))
    accounts = [p for p in files if p.startswith(str(USERS) + "/") and p.endswith(".key")]
    if len(accounts) != 1:
        raise ValueError("Expected one Google ACME account")
    account = accounts[0]
    account_json = account[:-4] + ".json"
    if ".." in Path(account).parts or set(files) != {cert, key, meta, account, account_json} or not re.fullmatch(
            re.escape(str(USERS)) + r"/[\w@.+-]+/[\w.+-]+\.key", account):
        raise ValueError("Unexpected recovery paths")
    if DOMAIN not in json.loads(files[meta])["sans"] or json.loads(files[account_json])["status"] != "valid":
        raise ValueError("Invalid certificate or ACME account metadata")
    def openssl(args, value):
        return subprocess.run(["openssl", *args], input=value.encode(), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True).stdout
    sans = openssl(["x509", "-noout", "-ext", "subjectAltName"], files[cert]).decode().splitlines()
    if "DNS:" + DOMAIN not in [name.strip() for line in sans[1:] for name in line.split(",")]:
        raise ValueError("Certificate does not cover the dev hostname")
    if openssl(["x509", "-pubkey", "-noout"], files[cert]) != openssl(["pkey", "-pubout"], files[key]):
        raise ValueError("Certificate and private key do not match")
    openssl(["pkey", "-pubout"], files[account])
    return files


def collect(root):
    paths = [Path(str(CERT) + suffix) for suffix in (".crt", ".key", ".json")]
    for key in (root / USERS).glob("*/*.key"):
        paths.extend([key.relative_to(root), key.with_suffix(".json").relative_to(root)])
    return validate({str(p):(root / p).read_text() for p in paths})


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def backup():
    payload = json.dumps(collect(DATA), sort_keys=True).encode()
    stamp = DATA / ".dev-tls-backup-sha256"
    digest = hashlib.sha256(payload).hexdigest()
    if stamp.exists() and stamp.read_text() == digest:
        return
    subprocess.run(["gcloud", "secrets", "versions", "add", SECRET, "--project=robo1-489405",
                    "--data-file=-", "--quiet"], input=payload, stdout=subprocess.DEVNULL, check=True)
    atomic(stamp, digest.encode())


def restore(root):
    payload = sys.stdin.buffer.read(65537)
    if len(payload) > 65536:
        raise ValueError("Oversize recovery payload")
    files = validate(json.loads(payload))
    # Resume an interrupted restore, but do not overwrite a different local identity.
    for name, content in files.items():
        path = root / name
        if path.exists() and path.read_text() != content:
            raise ValueError("Recovery conflicts with existing local state")
    for name, content in files.items():
        atomic(root / name, content.encode())
    atomic(root / "dev-public-ca.caddy", CA.encode())
    recovered = collect(root)
    digest = hashlib.sha256(json.dumps(recovered, sort_keys=True).encode()).hexdigest()
    atomic(root / ".dev-tls-backup-sha256", digest.encode())
    return recovered


def drill():
    with tempfile.TemporaryDirectory(dir="/run") as directory:
        root = Path(directory)
        recovered = restore(root)
        if recovered != collect(DATA):
            raise ValueError("Backup differs from live certificate or account")
        (root / "Caddyfile").write_text(DOMAIN + " {\n import /data/dev-public-ca.caddy\n respond 200\n}\n")
        image = subprocess.check_output(["docker", "inspect", "-f", "{{.Image}}", "caddy"], text=True).strip()
        container = subprocess.check_output(["docker", "run", "-d", "--network=none", "-v",
                    str(root) + ":/data", image, "caddy", "run", "--config", "/data/Caddyfile"], text=True).strip()
        try:
            pid = subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", container], text=True).strip()
            for attempt in range(25):
                handshake = subprocess.run(["nsenter", "-t", pid, "-n", "openssl", "s_client", "-connect",
                           "127.0.0.1:443", "-servername", DOMAIN, "-verify_hostname", DOMAIN, "-verify_return_error"],
                           input=b"", capture_output=True, timeout=5)
                if handshake.returncode == 0:
                    cert = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                                     handshake.stdout.decode(), re.S).group()
                    expected = recovered[str(CERT) + ".crt"].split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----"
                    if ssl.PEM_cert_to_DER_cert(cert) != ssl.PEM_cert_to_DER_cert(expected):
                        raise ValueError("Restored Caddy served a different certificate")
                    print("Isolated Caddy served the backed-up dev certificate; ACME account matches.")
                    return
                time.sleep(.4)
            raise RuntimeError("Restored Caddy did not complete a trusted TLS handshake")
        finally:
            subprocess.run(["docker", "rm", "-f", "-v", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    os.umask(0o077)
    with open("/run/lock/robo1-dev-tls.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        op, = sys.argv[1:]
        if op == "backup":
            backup()
        elif op == "restore":
            restore(DATA)
        elif op == "drill":
            drill()
        elif op == "present":
            try:
                collect(DATA)
            except (FileNotFoundError, ValueError):
                print("missing")
            else:
                print("ready")
        else:
            raise SystemExit("Expected backup, restore, drill or present")
