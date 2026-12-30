"""Single systemd timer invocation. Intentionally independent of the API venv."""
from datetime import datetime, timezone
from email.message import EmailMessage
import json
import os
from pathlib import Path
import shutil
import smtplib
import ssl
import subprocess
import sys
from urllib.request import urlopen

BACKEND = Path(__file__).resolve().parents[1] / "backend"
ISSUES = {
    "payments": "PayU order requires review or has been pending for over 45 minutes",
    "backup": "Database backup, restore check or configured S3 upload failed or overdue",
    "local": "Backend health check failed on EC2",
    "public": "Public HTTPS API health check failed",
    "database": "PostgreSQL unavailable",
    "meta": "WhatsApp configuration invalid",
    "inbox": "WhatsApp events pending for over 10 minutes",
    "disk": "Disk usage at or above 95%",
    "errors": "At least 10 API server errors in five minutes",
    "probe": "Database or WhatsApp monitor could not run",
}


def healthy(url):
    try:
        with urlopen(url, timeout=4) as response:
            data = json.loads(response.read(4096))
            return (response.status == 200 and response.geturl() == url
                    and data.get("service") == "AnytimeLLM Backend" and data.get("status") == "healthy")
    except Exception:
        return False


def backup_healthy(folder):
    try:
        result = subprocess.run(
            ["systemctl", "show", "anytimellm-backup.service", "-p", "Result", "--value"],
            capture_output=True, timeout=3, check=True, env={"PATH": "/usr/bin:/bin"})
        if result.stdout.strip() != b"success":
            return False
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "anytimellm-backup.timer"],
            capture_output=True, timeout=3, env={"PATH": "/usr/bin:/bin"})
        if active.returncode:
            return False
        now = datetime.now(timezone.utc).timestamp()
        for marker in ("verified", "uploaded"):
            path = folder / marker
            if marker == "uploaded" and not path.exists():
                continue  # First successful S3 upload enables freshness monitoring.
            if not 0 <= now - int(path.read_text()) < 30 * 3600:
                return False
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def run_checks():
    checks = {"local": healthy("http://127.0.0.1:8000/")}
    if public := os.getenv("MONITOR_PUBLIC_URL"):
        checks["public"] = public.startswith("https://") and healthy(public)
    if Path("/etc/systemd/system/anytimellm-backup.timer").exists():
        checks["backup"] = backup_healthy(Path("/var/lib/anytimellm-backup"))
    disk = shutil.disk_usage(BACKEND)
    checks["disk"] = disk.free > disk.total * .05
    if disk.free <= disk.total * .10:
        print("Low disk space (10% or less available)", file=sys.stderr)

    try:
        result = subprocess.run(
            ["venv/bin/python", "-m", "app.monitor_probe"], cwd=BACKEND,
            env={k: v for k, v in os.environ.items() if not k.startswith("SMTP_")},
            capture_output=True, timeout=12, check=True)
        data = json.loads(result.stdout)
        if not isinstance(data.get("database"), bool):
            raise ValueError
        checks.update(data)
        checks.setdefault("probe", True)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        checks["probe"] = False

    try:
        result = subprocess.run(
            ["journalctl", "--system", "-u", "anytimellm.service", "--since=-5min", "--no-pager",
             "-q", "-o", "cat", "--grep=ANYTIMELLM_HTTP_5XX$", "-n", "10"],
            capture_output=True, timeout=4, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        if result.returncode not in (0, 1) or result.stderr:
            raise ValueError
        checks["errors"] = len(result.stdout.splitlines()) < 10
    except (OSError, subprocess.SubprocessError, ValueError):
        print("API error counts unavailable. Check journal access.", file=sys.stderr)
    return checks


def notify(failing, recovered):
    message = EmailMessage()
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = os.environ["MONITOR_TO"]
    message["Subject"] = "[AnytimeLLM] " + ("Critical incident" if failing else "Recovery")
    lines = [datetime.now(timezone.utc).isoformat(timespec="seconds")]
    for label, keys in (("Critical", failing), ("Resolved", recovered)):
        lines.extend(f"{label} — {ISSUES[key]}" for key in sorted(keys))
    lines.append("Check the EC2 system journal for anytimellm and anytimellm-check.")
    message.set_content("\n".join(lines))
    port = int(os.getenv("SMTP_PORT", "587"))
    context = ssl.create_default_context()
    options = dict(host=os.environ["SMTP_HOST"], port=port, timeout=6)
    with (smtplib.SMTP_SSL(**options, context=context) if port == 465 else smtplib.SMTP(**options)) as smtp:
        if port != 465:
            smtp.starttls(context=context)
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(message)


def evaluate(checks, state, send):
    """Only resolve on positive checks. Missing samples are not recoveries."""
    failing, recovered = set(), set()
    for key, ok in checks.items():
        row = state.setdefault(key, {"bad": 0, "good": 0, "sent": False})
        row["bad"] = 0 if ok else min(3, row["bad"] + 1)
        row["good"] = min(2, row["good"] + 1) if ok else 0
        if row["bad"] == 3 and not row["sent"]:
            failing.add(key)
        if row["good"] == 2 and row["sent"]:
            recovered.add(key)
    if send and (failing or recovered):
        send(failing, recovered)
        for key in failing | recovered:
            state[key]["sent"] = key in failing


def main():
    path = Path(os.environ["STATE_DIRECTORY"]) / "incidents.json"
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    checks = run_checks()
    failed = [ISSUES[k] for k, ok in checks.items() if not ok]
    for issue in failed:
        print(issue, file=sys.stderr)
    send = notify if os.getenv("MONITOR_EMAIL_ENABLED") == "true" else None
    if not send and failed:
        print("SMTP notifications disabled", file=sys.stderr)
    try:
        evaluate(checks, state, send)
    except (KeyError, ValueError, OSError, smtplib.SMTPException):
        print("Alert delivery failed. Check SMTP configuration and connectivity.", file=sys.stderr)
        failed.append("SMTP")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
