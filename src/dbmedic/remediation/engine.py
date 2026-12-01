"""Execute one approved SQL statement inside a sandbox transaction."""

from psycopg import sql as pg_sql


def execute_approved_sql(connection, statement: str) -> None:
    """Use PostgreSQL's extended protocol to reject multi-statement input."""
    connection.execute("SET LOCAL statement_timeout = '30s'")
    connection.execute("SET LOCAL lock_timeout = '5s'")
    connection.execute(pg_sql.SQL(statement), prepare=True)
