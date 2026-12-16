import pytest

from app.integrations.postgres.client import describe_table


@pytest.mark.parametrize("schema", ["pg_catalog", "PG_CATALOG", "information_schema", "pg_toast", "pg_temp_1"])
def test_system_schemas_are_not_described(schema):
    with pytest.raises(ValueError):
        describe_table(schema, "pg_authid")
