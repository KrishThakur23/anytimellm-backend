"""Check credentials with a read-only PayU lookup before saving."""
from getpass import getpass
import hashlib
import json
import secrets
from http.client import HTTPSConnection, HTTPException
from urllib.parse import urlencode
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


ENDPOINTS = {
    "live": ("info.payu.in", "/merchant/postservice.php?form=2"),
    "test": ("test.payu.in", "/merchant/postservice?form=2"),
}


def verify(mode, key, salt):
    host, path = ENDPOINTS[mode]
    txn = secrets.token_hex(10)
    command = "verify_payment"
    digest = hashlib.sha512(f"{key}|{command}|{txn}|{salt}".encode()).hexdigest()
    body = urlencode(dict(key=key, command=command, var1=txn, hash=digest))
    conn = HTTPSConnection(host, timeout=12)
    try:
        conn.request("POST", path, body,
                     {"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        if response.status != 200:
            sys.exit(f"PayU returned HTTP {response.status}. Nothing saved.")
        result = json.loads(response.read(65536))
    except (OSError, HTTPException, ValueError):
        sys.exit("Could not verify with PayU. Nothing saved.")
    finally:
        conn.close()
    if isinstance(result, dict):
        if "invalid hash" in str(result.get("msg")).lower():
            sys.exit("PayU returned Invalid Hash. Recopy both credentials. Nothing saved.")
        details = result.get("transaction_details")
        if isinstance(details, dict) and isinstance(details.get(txn), dict):
            if str(details[txn].get("status")).lower() == "not found":
                print("PayU accepted the lookup. No payment created.")
                return
    sys.exit("Unexpected PayU response. Verification inconclusive. Nothing saved.")


def setup(mode):
    if mode not in ENDPOINTS or not sys.stdin.isatty():
        sys.exit("Run in an interactive terminal.")
    os.umask(0o077)
    folder = Path.home() / ".config" / "anytimellm"
    target = folder / f"payu-{mode}.json"
    print(f"PayU {mode.upper()} credentials only. Read-only lookup. No checkout changes.")
    key = getpass(f"{mode.upper()} merchant key (hidden): ").strip()
    salt = getpass(f"{mode.upper()} Salt v1 (hidden): ").strip()
    if not key or key == salt or len(salt) != 32 or any(
        not c.isprintable() or c.isspace() or c in "|*•" for c in key + salt
    ):
        sys.exit("Check the unmasked key and 32-character Salt v1. Nothing saved.")
    verify(mode, key, salt)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid():
        sys.exit("Unsafe configuration directory. Nothing saved.")
    folder.chmod(0o700)
    with NamedTemporaryFile(mode="w", dir=folder, delete=False) as temp:
        try:
            json.dump(dict(PAYU_ENV=mode, PAYU_KEY=key, PAYU_SALT=salt), temp)
            temp.flush()
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    print(f"PayU {mode} credentials saved locally. Checkout settings unchanged.")
