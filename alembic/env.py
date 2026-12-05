from alembic import context
from sqlalchemy import engine_from_config, pool

from app.db import sqlalchemy_url
from app.local_env import load_local_env

config = context.config
# Only the `alembic` command line reads .env. The startup migration (app.db.migrate) runs this file
# inside the API process, where cmd_opts is None, so tests and Render never pick up a local .env.
if config.cmd_opts is not None:
    load_local_env()
config.set_main_option("sqlalchemy.url", sqlalchemy_url())


def run_migrations_offline() -> None:
    context.configure(url=sqlalchemy_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section) or {},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
