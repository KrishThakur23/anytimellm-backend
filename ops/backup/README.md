# AnytimeLLM restore and backup runbook

The daily systemd job takes a PostgreSQL custom archive of the public schema using a read-only exported snapshot shared by the table counts and pg_dump. Each run restores into a new, disposable PostgreSQL 17 cluster with TCP disabled and a private socket directory. Only after counts and table RLS flags match does the encrypted archive replace the staging file. The service uses a private temporary directory. Local encrypted archives expire after 30 days on successful runs.

This covers public tables including uploaded document data stored there. It excludes other Supabase schemas, Storage objects, external vector indexes, service configuration, and encryption keys. Keep a separate secure copy of the age identity, the original Meta token encryption key and other service configuration. Restore checks skip original ownership and grants. Review roles, grants, RLS policies and Data API settings before cutover.

## Operations

The EC2 service runs as ubuntu from the backend directory with the existing venv and the backend .env. Scripts and the public recipient list are root-owned under /opt/anytimellm-backup. The private age identity belongs off the server. The Ubuntu host needs python3-boto3 and age. The installed tools under /opt/anytimellm-backup/usr are a private copy of the PostgreSQL 17 server and client packages, libpq5 and age from signed apt repositories. Keep those binaries patched separately. No permanent PostgreSQL server runs on the EC2 instance.

To reinstall, provide those files under usr/lib/postgresql/17, usr/share/postgresql/17, usr/lib/x86_64-linux-gnu and usr/bin/age. Put the public age recipient in recipient.txt, install backup.py and upload.py beside it and both units in /etc/systemd/system. Run systemctl daemon-reload, start the service and enable --now the timer. Check logs and verify decryption before relying on a new installation.

```bash
sudo systemctl start anytimellm-backup.service
sudo journalctl -u anytimellm-backup.service -n 15 --no-pager
systemctl list-timers anytimellm-backup.timer
```

The monitor checks job results, timer status, and a 30-hour freshness limit. A failed backup does not stop the API. Check disk space, Supabase connection limits and whether the client version still supports the Supabase server. A host outage also stops these local checks.

## S3

With AWS credentials authorized to provision resources in the production account, run `bash enable-s3.sh INSTANCE_ID` with s3.yaml alongside it in AWS CloudShell. This deploys a CloudFormation stack in ap-south-1 with a retained private bucket, 30-day expiration and an append-only role. The standalone copy prepared for CloudShell contains the template and instance ID inline. Do not replace unrelated profiles. Allow IAM propagation, then start the service and check for "S3 upload checksum verified" and the matching object in the S3 console. Earlier local files are not automatically backfilled.

Until the first successful upload, absent role credentials permit local-only runs. Setting REQUIRE_S3=true in /etc/anytimellm-backup.env makes missing credentials fatal immediately. Once the uploaded marker exists, subsequent missing credentials fail automatically. This job uses one PutObject per archive and cannot upload more than 5 GB in a single object.

## Recovery

Use an authorized administrator to download the desired encrypted archive. The writer role cannot retrieve data. In a secure recovery environment with age, PostgreSQL 17 and pg_virtualenv installed, set ARCHIVE and IDENTITY to the absolute archive and private key paths and export both variables. Use a clean shell without production PG variables.

```bash
pg_virtualenv -v 17 bash -euc '
set -o pipefail
umask 077
work=$(mktemp -d)
trap "rm -rf -- \"$work\"" EXIT
age -d -i "$IDENTITY" -o "$work/app.dump" "$ARCHIVE"
createdb restore_test
pg_restore -l "$work/app.dump" | grep -v " SCHEMA - public " > "$work/list"
pg_restore --no-owner --no-privileges --exit-on-error -L "$work/list" -d restore_test "$work/app.dump"
psql -X -d restore_test -c "\\dt public.*"
'
```

This drill removes its disposable cluster on exit. For real recovery use a fresh isolated project, test workspace isolation, logins and order history, and reconcile messages and payments since the snapshot. Freeze writes before switching. Never start two active schedulers or replay live deliveries during validation.
