"""Tests of the connection options (vsql's SQL_ATTR_VSQL_* connection
attributes)."""

import datetime
import time

import pytest

import vsql


@pytest.fixture
def path(tmp_path):
    """The path of a new database file."""

    return tmp_path / "test.vsql"


@pytest.mark.parametrize(
    "options",
    [
        {"lock_timeout": 1},
        {"lock_timeout": 0.25},
        {"lock_timeout": datetime.timedelta(milliseconds=250)},
        # 0 is a value, not the default.
        {"lock_timeout": 0},
        {"create_index_timeout": 0},
        {"create_index_timeout": datetime.timedelta(minutes=2)},
        {"cache_size": 0},
        {"cache_size": 10000},
        # 17 is the smallest page size that can be set, but it's too small for
        # the keys of a new database.
        {"page_size": 512},
        {"page_size": 65535},
        {"full_fsync": True},
        {"full_fsync": False},
        {"lock_timeout": 1, "create_index_timeout": 1, "cache_size": 100, "page_size": 8192,
         "full_fsync": True},
    ],
)
def test_options(path, options):
    for database in [path, ":memory:"]:
        with vsql.connect(database, autocommit=True, **options) as conn:
            conn.execute("CREATE TABLE t (x VARCHAR(100))")
            conn.executemany("INSERT INTO t (x) VALUES (?)", [("x" * 100,)] * 100)
            conn.execute("CREATE INDEX t_x ON t (x)")
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone() == (100,)


@pytest.mark.parametrize(
    "options, error",
    [
        ({"lock_timeout": -1}, vsql.InterfaceError),
        ({"create_index_timeout": -0.5}, vsql.InterfaceError),
        ({"cache_size": -1}, vsql.InterfaceError),
        ({"page_size": 16}, vsql.InterfaceError),
        ({"page_size": 65536}, vsql.InterfaceError),
        # It doesn't fit in an SQLINTEGER.
        ({"cache_size": 2**31}, OverflowError),
        ({"lock_timeout": 2**31}, OverflowError),
        ({"cache_size": "100"}, TypeError),
        ({"lock_timeout": "1"}, TypeError),
    ],
)
def test_invalid_options(path, options, error):
    with pytest.raises(error) as e:
        vsql.connect(path, **options)
    if error is vsql.InterfaceError:
        assert e.value.sqlstate == "HY024"


def test_lock_timeout(path):
    """A SERIALIZABLE transaction (the default) waits for another
    connection for up to lock_timeout, then fails with 40001."""

    with vsql.connect(path, autocommit=True) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")

    with vsql.connect(path) as a, vsql.connect(path, lock_timeout=0.1) as b:
        a.execute("INSERT INTO t (x) VALUES (1)")
        start = time.monotonic()
        with pytest.raises(vsql.OperationalError) as e:
            b.execute("INSERT INTO t (x) VALUES (2)")
        assert e.value.sqlstate == "40001"
        # Much less than the default of 5 seconds.
        assert time.monotonic() - start < 2.5


def test_lock_timeout_outside_transactions(path):
    """With autocommit on, a SERIALIZABLE statement waits for another
    connection's transaction too, and a lock timeout of 0 doesn't wait."""

    with vsql.connect(path, autocommit=True) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")

    with vsql.connect(path, isolation_level="SERIALIZABLE") as a, \
            vsql.connect(path, autocommit=True, isolation_level="SERIALIZABLE",
                         lock_timeout=0) as b:
        a.execute("INSERT INTO t (x) VALUES (1)")
        start = time.monotonic()
        with pytest.raises(vsql.OperationalError) as e:
            b.execute("INSERT INTO t (x) VALUES (2)")
        assert e.value.sqlstate == "40001"
        assert time.monotonic() - start < 2.5


def test_read_uncommitted(path):
    """READ UNCOMMITTED is read only, outside a transaction too."""

    with vsql.connect(path, autocommit=True) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t (x) VALUES (1)")

    with vsql.connect(path, autocommit=True, isolation_level="READ UNCOMMITTED") as conn:
        assert conn.execute("SELECT x FROM t").fetchall() == [(1,)]
        with pytest.raises(vsql.OperationalError) as e:
            conn.execute("INSERT INTO t (x) VALUES (2)")
        assert e.value.sqlstate == "25006"


@pytest.mark.parametrize("new", ["new.vsql", ":memory:"])
def test_read_uncommitted_new(tmp_path, new):
    """READ UNCOMMITTED can create a new file and open ":memory:", which are
    read only too."""

    database = new if new == ":memory:" else tmp_path / new
    with vsql.connect(database, autocommit=True, isolation_level="READ UNCOMMITTED") as conn:
        assert conn.execute("SELECT 1").fetchall() == [(1,)]
        with pytest.raises(vsql.OperationalError) as e:
            conn.execute("CREATE TABLE t (x INTEGER)")
        assert e.value.sqlstate == "25006"


def test_long_path(tmp_path):
    """A path can be longer than 128 octets."""

    path = tmp_path / ("d" * 100) / ("f" * 100 + ".vsql")
    path.parent.mkdir()
    assert len(str(path).encode()) > 128
    with vsql.connect(path, autocommit=True) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
    with vsql.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchall() == [(0,)]
