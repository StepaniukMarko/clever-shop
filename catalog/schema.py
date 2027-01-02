"""Schema-version guard. Fail closed with a clear message instead of cryptic 'column does not exist'."""
import os

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "migrations")


def head_revision(migrations_dir=MIGRATIONS_DIR):
    cfg = Config()
    cfg.set_main_option("script_location", migrations_dir)
    return ScriptDirectory.from_config(cfg).get_current_head()


def schema_state(engine, migrations_dir=MIGRATIONS_DIR):
    """'fresh' (no app tables), 'current' (at head) or 'outdated' (legacy/behind)."""
    tables = set(inspect(engine).get_table_names())
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if not ({"product", "category"} & tables):
        return "fresh"
    return "current" if current == head_revision(migrations_dir) else "outdated"


def stamp_head(engine, migrations_dir=MIGRATIONS_DIR):
    cfg = Config()
    cfg.set_main_option("script_location", migrations_dir)
    script = ScriptDirectory.from_config(cfg)
    with engine.begin() as conn:
        MigrationContext.configure(conn).stamp(script, "head")


OUTDATED_MESSAGE = (
    "Database schema is not at the catalog migration head. Back up the database, then run:\n"
    "    CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db upgrade\n"
    "(see dev/MIGRATIONS.md). The application refuses to start on an outdated schema."
)
