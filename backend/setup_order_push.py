"""Generate VAPID keys locally in the backend .env, without printing them."""
import base64
import os
import sys
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from dotenv import dotenv_values, set_key


def encode(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


if __name__ == "__main__":
    os.umask(0o077)
    env = dotenv_values(".env")
    if len(sys.argv) != 2 or not sys.argv[1].startswith(("mailto:", "https://")):
        sys.exit("Supply a mailto: or https:// contact URI")
    if not env.get("META_TOKEN_KEY"):
        sys.exit("Configure META_TOKEN_KEY first.")
    if env.get("ORDER_VAPID_PRIVATE") or env.get("ORDER_VAPID_PUBLIC"):
        sys.exit("Existing VAPID keys left intact.")
    key = ec.generate_private_key(ec.SECP256R1())
    set_key(".env", "ORDER_VAPID_PRIVATE", encode(key.private_numbers().private_value.to_bytes(32, "big")))
    set_key(".env", "ORDER_VAPID_PUBLIC", encode(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)))
    set_key(".env", "ORDER_VAPID_CONTACT", sys.argv[1])
    os.chmod(".env", 0o600)
