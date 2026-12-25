from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import get_settings
from app.models import Base

config = context.config
if config.config_file_name is not None:
    # Not the default: that switches off every logger that exists already, for a program that migrates in-process
    # (the tests do), and its errors are then never seen (ADR-253).
    fileConfig(config.config_file_name, disable_existing_loggers=False)
# The config is a ConfigParser: a % in the URL (a percent-encoded password, or a socket folder as in
# ?host=%2Ftmp%2F..., ADR-172) must be written %% or reading it back fails ("invalid interpolation syntax").
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.",
                                     poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
