"""Daily logical backup of the application schema. Run as the unprivileged service user."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
BIN = ROOT / "usr/lib/postgresql/17/bin"
STATE = Path("/var/lib/anytimellm-backup")
CORE = {"businesses", "users", "orders", "messages", "conversations", "meta_connections"}


def command(name, *args, env, **kwargs):
    return subprocess.run([str(BIN / name), *args], env=env, check=True, stderr=subprocess.PIPE,
                          stdout=subprocess.PIPE, **kwargs).stdout


def snapshot(dump, env):
    from dotenv import dotenv_values
    from sqlalchemy.engine import make_url
    import psycopg2
    from psycopg2 import sql
    url = make_url(dotenv_values(".env")["DATABASE_URL"])
    if not url.host or not url.username or not url.database:
        raise ValueError("incomplete database URL")
    port = url.port or 5432
    if port == 6543 and url.host.endswith(".pooler.supabase.com"):
        port = 5432
    remote = dict(env, PGHOST=url.host, PGPORT=str(port), PGUSER=url.username, PGDATABASE=url.database,
                  PGPASSWORD=url.password or "", PGSSLMODE="require", PGCONNECT_TIMEOUT="12")
    conn = psycopg2.connect(host=url.host, port=port, user=url.username, dbname=url.database,
                            password=url.password, sslmode="require", connect_timeout=12)
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_export_snapshot()")
            token = cur.fetchone()[0]
            cur.execute("SELECT tablename, rowsecurity FROM pg_tables WHERE schemaname='public' ORDER BY 1")
            tables = dict(cur.fetchall())
            if not CORE <= tables.keys():
                raise RuntimeError("missing application tables")
            query = sql.SQL("SELECT ") + sql.SQL(",").join(
                sql.SQL("(SELECT count(*) FROM public.{})").format(sql.Identifier(n)) for n in tables)
            cur.execute(query)
            counts = cur.fetchone()
            command("pg_dump", "--schema=public", "--format=custom", "--snapshot", token,
                    "--lock-wait-timeout=10s", "--file", str(dump), env=remote, timeout=600)
            return tables, counts
    finally:
        conn.close()


def verify(work, dump, tables, counts, env):
    # Neither the production DSN nor its credentials are passed to restore tools.
    data = work / "pg"
    local = dict(env, PGHOST=str(work), PGPORT="55432", PGDATABASE="postgres", PGUSER="restore_test")
    command("initdb", "-D", str(data), "-U", "restore_test", "--auth=trust", "--no-locale", "-E", "UTF8",
            env=local, timeout=60)
    command("pg_ctl", "-D", str(data), "-l", str(work/"pg.log"), "-o",
            f"-h '' -k {work} -p 55432 -c shared_buffers=16MB -c max_connections=10 -c jit=off",
            "-w", "start", env=local, timeout=75)
    try:
        def query(statement):
            return command("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-c", statement,
                           env=local, timeout=60).decode().strip()
        if query("SHOW data_directory") != str(data):
            raise RuntimeError("wrong restore target")
        toc = command("pg_restore", "-l", str(dump), env=local, timeout=60)
        if b" SCHEMA - public " in toc:
            query("DROP SCHEMA public")
        command("pg_restore", "--exit-on-error", "--no-owner", "--no-privileges", "-d", "postgres",
                str(dump), env=local, timeout=600)
        actual = json.loads(query("SELECT json_object_agg(tablename,rowsecurity) FROM pg_tables WHERE schemaname='public'"))
        names = ['"' + n.replace('"', '""') + '"' for n in tables]
        rows = query("SELECT " + ",".join(f"(SELECT count(*) FROM public.{n})" for n in names))
        if actual != tables or tuple(map(int, rows.split("|"))) != counts:
            raise RuntimeError("restored data mismatch")
    finally:
        command("pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop", env=local, timeout=75)


def mark(path, now):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(int(now.timestamp())))
    tmp.replace(path)


def prune(folder, now):
    for file in folder.glob("public-*.dump.age"):
        try:
            stamp = datetime.strptime(file.name, "public-%Y%m%dT%H%M%SZ.dump.age").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if stamp < now - timedelta(days=30):
            file.unlink()


def main():
    os.umask(0o077)
    now = datetime.now(timezone.utc)
    env = {"PATH": "/usr/bin:/bin", "LD_LIBRARY_PATH": str(ROOT / "usr/lib/x86_64-linux-gnu"),
           "LC_ALL": "C", "HOME": str(STATE)}
    name = now.strftime("public-%Y%m%dT%H%M%SZ.dump.age")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        work = Path(directory)
        dump = work / "public.dump"
        print("Taking consistent PostgreSQL snapshot", flush=True)
        tables, counts = snapshot(dump, env)
        print("Encrypting backup", flush=True)
        subprocess.run([str(ROOT/"usr/bin/age"), "-R", str(ROOT/"recipient.txt"), "-o", str(STATE/"pending.age"),
                        str(dump)], check=True, env=env, timeout=300)
        print("Checking isolated restore", flush=True)
        verify(work, dump, tables, counts, env)
        (STATE/"pending.age").replace(STATE/name)
    print(f"Restore matched {len(tables)} tables, row counts and RLS flags. Saved {name}", flush=True)
    mark(STATE/"verified", now)
    prune(STATE, now)
    uploaded = STATE/"uploaded"
    result = subprocess.run(["/usr/bin/python3", str(ROOT/"upload.py"), str(STATE/name)], timeout=600)
    if result.returncode == 3 and not uploaded.exists() and os.getenv("REQUIRE_S3") != "true":
        print("Local backup only. Attach the AnytimeLLMBackupWriter instance profile to enable S3.")
    elif result.returncode:
        raise RuntimeError("S3 backup unavailable")
    else:
        mark(uploaded, now)
        print("S3 upload checksum verified.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Backup failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
