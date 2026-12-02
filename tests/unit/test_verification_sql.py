import pytest

from src.dbmedic.verification.validator import APPROVED_SQL


@pytest.mark.parametrize("statement", [
    "CREATE INDEX incident_rows_lookup_idx ON {{incident_table}} (lookup_key)",
    "create index if not exists idx on {{incident_table}} using btree (lookup_key, id);",
    "CREATE INDEX ON {{incident_table}}(lookup_key)",
])
def test_plain_indexes_are_accepted(statement):
    assert APPROVED_SQL.fullmatch(statement)


@pytest.mark.parametrize("statement", [
    "COMMIT /* {{incident_table}} */",
    "DO $$ BEGIN CREATE INDEX i ON {{incident_table}} (lookup_key); DROP TABLE other; END $$",
    "DROP TABLE {{incident_table}}",
    "CREATE INDEX i ON {{incident_table}} (lookup_key); DROP TABLE other",
    "CREATE INDEX i ON {{incident_table}} (do_something(lookup_key))",
])
def test_other_statements_are_rejected(statement):
    assert not APPROVED_SQL.fullmatch(statement)
