from alembic import context
from backend.app.config import database_url
from backend.app.db import Base, make_engine


def include_object(obj, name, kind, reflected, compare_to):
    return not (kind == "table" and name == "chat_sessions")


options = dict(target_metadata=Base.metadata, include_object=include_object)
if context.is_offline_mode():
    context.configure(url=database_url(), literal_binds=True, **options)
    with context.begin_transaction():
        context.run_migrations()
else:
    with make_engine(database_url()).connect() as conn:
        context.configure(connection=conn, **options)
        with context.begin_transaction():
            context.run_migrations()
