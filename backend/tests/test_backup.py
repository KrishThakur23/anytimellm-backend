from datetime import datetime, timezone
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

OPS = Path(__file__).resolve().parents[2] / "ops"


def load(name):
    spec = importlib.util.spec_from_file_location("test_subject", OPS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup = load("backup/backup.py")
upload = load("backup/upload.py")
monitor = load("monitor.py")


class BackupTest(unittest.TestCase):
    def test_prune_only_archives_over_30_days(self):
        with TemporaryDirectory() as d:
            folder = Path(d)
            names = ["public-20260101T000000Z.dump.age", "public-20260102T000000Z.dump.age",
                     "public-unknown.dump.age", "verified"]
            for name in names:
                (folder/name).touch()
            backup.prune(folder, datetime(2026, 2, 1, tzinfo=timezone.utc))
            self.assertEqual(sorted(f.name for f in folder.iterdir()), names[1:])

    def test_stale_backup_and_failed_job_alert(self):
        with TemporaryDirectory() as d, patch.object(monitor.subprocess, "run") as run:
            run.return_value.stdout = b"success\n"
            run.return_value.returncode = 0
            folder = Path(d)
            self.assertFalse(monitor.backup_healthy(folder))
            backup.mark(folder/"verified", datetime.now(timezone.utc))
            self.assertTrue(monitor.backup_healthy(folder))
            run.return_value.stdout = b"exit-code"
            self.assertFalse(monitor.backup_healthy(folder))
            run.return_value.stdout = b"success"
            (folder/"uploaded").write_text("0")
            self.assertFalse(monitor.backup_healthy(folder))

    def test_upload_requires_role_encryption_and_matching_checksum(self):
        session, sts, s3 = Mock(), Mock(), Mock()
        session.client.side_effect = lambda service, **kw: {"sts": sts, "s3": s3}[service]
        sts.get_caller_identity.return_value = {
            "Account": "123", "Arn": "arn:aws:sts::123:assumed-role/AnytimeLLMBackupWriter/i-test"}
        with TemporaryDirectory() as d:
            path = Path(d)/"public-20260102T000000Z.dump.age"
            path.write_bytes(b"PGDMP")
            session.get_credentials.return_value = None
            self.assertFalse(upload.upload(session, path))
            session.get_credentials.return_value = Mock(method="iam-role")
            with self.assertRaises(ValueError):
                upload.upload(session, path)
            s3.put_object.assert_not_called()
            path.write_bytes(b"age-encryption.org/v1\nexample")
            s3.put_object.return_value = {"ChecksumSHA256": "incorrect"}
            with self.assertRaises(RuntimeError):
                upload.upload(session, path)
            s3.put_object.side_effect = lambda **kw: {"ChecksumSHA256": kw["ChecksumSHA256"]}
            self.assertTrue(upload.upload(session, path))
            self.assertEqual(s3.put_object.call_args.kwargs["ExpectedBucketOwner"], "123")
