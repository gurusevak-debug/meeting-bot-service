from django.apps import AppConfig
from django.db.backends.signals import connection_created


def _tune_sqlite(sender, connection, **kwargs):
    """
    Make SQLite friendlier to MANY bots writing at once.

    - WAL (write-ahead logging): readers don't block the writer and vice-versa.
    - synchronous=NORMAL: safe with WAL and faster.
    - busy_timeout=20000: if the DB is briefly locked by another bot, wait up to 20s
      instead of immediately failing with "database is locked".

    Runs for every new SQLite connection. (For real multi-user scale, move to PostgreSQL —
    see REQUIREMENT.md "Scaling & Deployment Notes".)
    """
    if connection.vendor == "sqlite":
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=20000;")


class BotsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'bots'

    def ready(self):
        connection_created.connect(_tune_sqlite)
        from . import checks  # noqa: F401  (registers the settings range checks)
