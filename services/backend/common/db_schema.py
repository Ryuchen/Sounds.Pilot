"""Per-database table name cache to avoid repeated information_schema scans."""


_TABLE_NAMES = {}


def table_names(connection=None, cursor=None):
    """Return a cached frozenset of base table names for the target database.

    Keyed by resolved alias and configured database NAME. Tests simulating
    missing tables should patch this function directly.
    """
    if connection is None:
        from stores.db import connection as store_connection
        connection = store_connection
    connection.ensure_connection()
    key = (connection.alias, connection.settings_dict.get('NAME'))
    cached = _TABLE_NAMES.get(key)
    if cached is not None:
        return cached
    names = frozenset(connection.introspection.table_names(cursor))
    _TABLE_NAMES[key] = names
    return names


def clear_table_cache():
    _TABLE_NAMES.clear()
