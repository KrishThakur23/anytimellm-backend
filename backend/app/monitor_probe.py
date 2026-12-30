"""Read-only worker. Run in the backend venv under the monitor's hard timeout."""
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import select, text

from app.config import settings
from app.database import engine
from app.models import MetaInbox, PayUOrder
from app.services.meta_cloud import ready


def probe():
    checks = {"database": False}
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            checks["database"] = True
            if settings.PAYU_ENABLED:
                overdue = datetime.now(timezone.utc) - timedelta(minutes=45)
                attention = select(PayUOrder.status).where(
                    PayUOrder.environment == settings.PAYU_ENV,
                    (PayUOrder.status == "review") |
                    ((PayUOrder.status == "pending") & (PayUOrder.created_at < overdue))
                ).limit(1)
                checks["payments"] = connection.execute(attention).first() is None
            if settings.META_COEXISTENCE_ENABLED:
                checks["meta"] = bool(ready())
                cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
                # Check queue age without reading message contents or customer IDs.
                stale = select(MetaInbox.created_at).where(MetaInbox.created_at < cutoff).limit(1)
                checks["inbox"] = connection.execute(stale).first() is None
    except Exception:
        if checks["database"]:
            checks["probe"] = False
    return checks


if __name__ == "__main__":
    print(json.dumps(probe()))
