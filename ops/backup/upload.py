"""Upload only age-encrypted files to the current EC2 account's Mumbai bucket."""
import base64
import hashlib
from pathlib import Path
import re
import sys

REGION = "ap-south-1"


def require_new(request, **kwargs):
    # Earlier botocore versions have no PutObject IfNoneMatch parameter.
    request.headers["If-None-Match"] = "*"


def upload(session, path):
    if not re.fullmatch(r"public-\d{8}T\d{6}Z\.dump\.age", path.name):
        raise ValueError("unexpected file")
    credentials = session.get_credentials()
    if not credentials or credentials.method != "iam-role":
        return False
    who = session.client("sts", region_name=REGION).get_caller_identity()
    account = who["Account"]
    if not who["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/AnytimeLLMBackupWriter/"):
        return False
    s3 = session.client("s3", region_name=REGION)
    s3.meta.events.register("before-sign.s3.PutObject", require_new)
    with path.open("rb") as dump:
        if dump.readline(64) != b"age-encryption.org/v1\n":
            raise ValueError("unencrypted archive")
        dump.seek(0)
        checksum = base64.b64encode(hashlib.file_digest(dump, "sha256").digest()).decode()
        dump.seek(0)
        response = s3.put_object(Bucket=f"anytimellm-db-{account}-{REGION}", ExpectedBucketOwner=account,
                                 Key="database/"+path.name, Body=dump, ServerSideEncryption="AES256",
                                 ChecksumSHA256=checksum)
    if response.get("ChecksumSHA256") != checksum:
        raise RuntimeError("S3 checksum missing or incorrect")
    return True


if __name__ == "__main__":
    import boto3
    try:
        success = upload(boto3.Session(), Path(sys.argv[1]))
    except Exception as exc:
        print("S3 upload failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
    sys.exit(0 if success else 3)
