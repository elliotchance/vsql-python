"""Tests of custom functions (Connection.create_function) and virtual tables
(Connection.create_virtual_table)."""

import datetime
import decimal
import threading

import pytest

import vsql


@pytest.fixture
def conn():
    c = vsql.connect(":memory:", autocommit=True)
    yield c
    c.close()


PLUS_0530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def no_pennies(amount):
    if amount is None:
        return None
    if amount < 0:
        raise vsql.DataError("amount is negative", "22003")
    return round(amount / 0.05) * 0.05


def test_function(conn):
    conn.create_function("CREATE FUNCTION no_pennies(amount DOUBLE PRECISION) "
                         "RETURNS DOUBLE PRECISION LANGUAGE C NO SQL EXTERNAL", no_pennies)
    assert conn.execute("VALUES no_pennies(1.23)").fetchone() == (1.25,)
    assert conn.execute("VALUES no_pennies(?)", [2.01]).fetchone() == (2.0,)
    # The function is called for a NULL argument.
    assert conn.execute("VALUES no_pennies(CAST(NULL AS DOUBLE PRECISION))").fetchone() == (None,)

    # The error that the function raises, with its SQLSTATE.
    with pytest.raises(vsql.DataError, match="amount is negative") as e:
        conn.execute("VALUES no_pennies(-1)")
    assert e.value.sqlstate == "22003"
    assert isinstance(e.value.__cause__, vsql.DataError)

    # The connection still works, and the exception isn't kept for the next
    # error.
    with pytest.raises(vsql.ProgrammingError) as e:
        conn.execute("SELECT * FROM nope")
    assert e.value.__cause__ is None


def test_no_pennies(conn):
    """The example in the README."""

    conn.create_function("CREATE FUNCTION no_pennies(amount DOUBLE PRECISION) "
                         "RETURNS DOUBLE PRECISION LANGUAGE C NO SQL EXTERNAL", no_pennies)
    conn.execute("CREATE TABLE products (product_name VARCHAR(20), price DOUBLE PRECISION)")
    conn.executemany("INSERT INTO products (product_name, price) VALUES (?, ?)",
                     [("Bolt", 1.23), ("Nut", None)])
    cur = conn.execute("SELECT product_name, no_pennies(price) AS total FROM products "
                       "ORDER BY product_name")
    assert cur.fetchall() == [("Bolt", 1.25), ("Nut", None)]

    conn.execute("INSERT INTO products (product_name, price) VALUES ('Washer', -1)")
    with pytest.raises(vsql.DataError, match="amount is negative") as e:
        conn.execute("SELECT product_name, no_pennies(price) AS total FROM products").fetchall()
    assert e.value.sqlstate == "22003"


def test_function_overloads(conn):
    """The overload is chosen by the types of the arguments. An INTEGER doesn't
    match a SMALLINT parameter, and a parameter needs a CAST."""

    conn.create_function("CREATE FUNCTION kind(SMALLINT) RETURNS VARCHAR(10)"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: "smallint")
    with pytest.raises(vsql.ProgrammingError):
        conn.execute("VALUES kind(CAST(1 AS INTEGER))")
    conn.create_function("CREATE FUNCTION kind(BIGINT) RETURNS VARCHAR(10)"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: "bigint")
    assert conn.execute("VALUES kind(CAST(1 AS SMALLINT)), kind(CAST(1 AS INTEGER)), "
                        "kind(CAST(? AS SMALLINT))", [1]).fetchall() == [
        ("smallint",), ("bigint",), ("smallint",)]
    with pytest.raises(vsql.ProgrammingError) as e:
        conn.execute("VALUES kind(?)", [1])
    assert e.value.sqlstate == "42601"


@pytest.mark.parametrize(
    "param, arg, want",
    [
        ("SMALLINT", "CAST(3 AS SMALLINT)", 3),
        ("INTEGER", "3", 3),
        ("x INT", "3", 3),
        ("BIGINT", "3", 3),
        ("REAL", "1.5", 1.5),
        ("DOUBLE PRECISION", "1.5", 1.5),
        ("x DOUBLE PRECISION", "1.5", 1.5),
        ("FLOAT", "1.5", 1.5),
        ("NUMERIC(5,2)", "1.25", decimal.Decimal("1.25")),
        ("x DECIMAL(5, 2)", "1.25", decimal.Decimal("1.25")),
        ("DECFLOAT", "1.5", decimal.Decimal("1.5")),
        ("DECFLOAT(34)", "15", decimal.Decimal("15")),
        ("BOOLEAN", "TRUE", True),
        # An argument isn't padded to the length of the parameter
        # (https://github.com/elliotchance/vsql/issues/1942).
        ("CHARACTER(3)", "CAST('a' AS CHARACTER(3))", "a  "),
        ("VARCHAR(10)", "'hé'", "hé"),
        ('"my arg" CHARACTER VARYING(10)', "'hé'", "hé"),
        ("VARCHAR(1000)", "'" + "x" * 1000 + "'", "x" * 1000),
        ("VARBINARY(10)", "X'0001'", b"\x00\x01"),
        ("BINARY VARYING(1000)", "X'" + "ab" * 1000 + "'", b"\xab" * 1000),
        # A large object parameter takes a character or binary string.
        ("CLOB(100)", "'hé'", "hé"),
        ("CHARACTER LARGE OBJECT(100)", "CAST('hé' AS VARCHAR(10))", "hé"),
        ("BLOB(100)", "X'0001'", b"\x00\x01"),
        ("DATE", "DATE '2026-11-28'", datetime.date(2026, 11, 28)),
        ("TIME(3)", "TIME '10:20:30.5'", datetime.time(10, 20, 30, 500000)),
        ("t TIMESTAMP(6) WITH TIME ZONE", "TIMESTAMP '2026-11-28 10:20:30+05:30'",
         datetime.datetime(2026, 11, 28, 10, 20, 30,
                           tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))),
        ("INTERVAL YEAR TO MONTH", "INTERVAL -'1-02' YEAR TO MONTH",
         vsql.YearMonthInterval(years=-1, months=-2)),
        ("INTERVAL MONTH", "INTERVAL '5' MONTH", vsql.YearMonthInterval(months=5)),
        ("i INTERVAL DAY(3) TO SECOND(6)", "INTERVAL '-3 04:05:06.5' DAY TO SECOND",
         -datetime.timedelta(days=3, hours=4, minutes=5, seconds=6.5)),
        ("INTERVAL HOUR TO MINUTE", "INTERVAL '1:30' HOUR TO MINUTE",
         datetime.timedelta(hours=1, minutes=30)),
        ("INTERVAL SECOND(2, 3)", "INTERVAL '5.25' SECOND", datetime.timedelta(seconds=5.25)),
    ],
)
def test_function_arguments(conn, param, arg, want):
    got = []
    conn.create_function(f"CREATE FUNCTION f({param}) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda value: got.append(value))
    conn.execute(f"VALUES f({arg})")
    assert got == [want]
    assert type(got[0]) is type(want)


def test_function_with_many_parameters(conn):
    conn.create_function("CREATE FUNCTION f(a INTEGER, b VARCHAR(10), c DATE) RETURNS VARCHAR(100)"
                         " LANGUAGE C NO SQL EXTERNAL",
                         lambda a, b, c: f"{a} {b} {c}")
    conn.create_function("CREATE FUNCTION f() RETURNS VARCHAR(100)"
                         " LANGUAGE C NO SQL EXTERNAL", lambda: "none")
    assert conn.execute("VALUES f(1, 'x', DATE '2026-11-28'), f()").fetchall() == [
        ("1 x 2026-11-28",), ("none",)]


@pytest.mark.parametrize(
    "return_type, result, want",
    [
        ("INTEGER", 3, 3),
        ("INTEGER", None, None),
        ("BIGINT", 2**62, 2**62),
        ("DOUBLE PRECISION", 1.5, 1.5),
        ("NUMERIC(5,2)", decimal.Decimal("1.25"), decimal.Decimal("1.25")),
        ("BOOLEAN", False, False),
        ("VARCHAR(10)", "hé", "hé"),
        ("VARCHAR(10)", "", ""),
        ("VARBINARY(10)", b"\x00\x01", b"\x00\x01"),
        ("VARBINARY(10)", b"", b""),
        ("DATE", datetime.date(2026, 11, 28), datetime.date(2026, 11, 28)),
        # The result is cast to the return type.
        ("DATE", "2026-11-28", datetime.date(2026, 11, 28)),
        ("INTEGER", "12", 12),
        ("TIMESTAMP(6)", datetime.datetime(2026, 11, 28, 10, 20, 30, 5),
         datetime.datetime(2026, 11, 28, 10, 20, 30, 5)),
        ("DECFLOAT", decimal.Decimal("1.5"), decimal.Decimal("1.5")),
        # A datetime is converted for the return type.
        ("DATE", datetime.datetime(2026, 11, 28, 10, 20, 30), datetime.date(2026, 11, 28)),
        ("TIME", datetime.datetime(2026, 11, 28, 10, 20, 30, tzinfo=PLUS_0530),
         datetime.time(10, 20, 30)),
        ("TIME WITH TIME ZONE", datetime.datetime(2026, 11, 28, 10, 20, 30, tzinfo=PLUS_0530),
         datetime.time(10, 20, 30, tzinfo=PLUS_0530)),
        ("TIMESTAMP", datetime.date(2026, 11, 28), datetime.datetime(2026, 11, 28)),
        ("INTERVAL YEAR TO MONTH", vsql.YearMonthInterval(years=1, months=2),
         vsql.YearMonthInterval(years=1, months=2)),
        ("INTERVAL DAY TO SECOND(6)", -datetime.timedelta(days=3, microseconds=5),
         -datetime.timedelta(days=3, microseconds=5)),
        ("INTERVAL DAY(8)", datetime.timedelta(days=99999999), datetime.timedelta(days=99999999)),
        # An interval is cast to the fields of the return type.
        ("INTERVAL HOUR TO MINUTE", datetime.timedelta(hours=1, minutes=30),
         datetime.timedelta(hours=1, minutes=30)),
        ("INTERVAL HOUR", datetime.timedelta(hours=1, minutes=30), datetime.timedelta(hours=1)),
        ("INTERVAL SECOND(2, 3)", datetime.timedelta(seconds=5.25),
         datetime.timedelta(seconds=5.25)),
        ("INTERVAL YEAR", vsql.YearMonthInterval(years=2, months=3),
         vsql.YearMonthInterval(years=2)),
        ("INTERVAL MONTH", vsql.YearMonthInterval(years=1, months=2),
         vsql.YearMonthInterval(months=14)),
        # A string is the value or the literal of an interval.
        ("INTERVAL YEAR TO MONTH", "1-2", vsql.YearMonthInterval(years=1, months=2)),
        ("INTERVAL YEAR TO MONTH", "INTERVAL '1-2' YEAR TO MONTH",
         vsql.YearMonthInterval(years=1, months=2)),
    ],
)
def test_function_results(conn, return_type, result, want):
    # A function without parameters that returns a NUMERIC panics
    # (https://github.com/elliotchance/vsql/issues/1938).
    conn.create_function(f"CREATE FUNCTION f(INTEGER) RETURNS {return_type}"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: result)
    assert conn.execute("VALUES f(1)").fetchone() == (want,)


@pytest.mark.parametrize(
    "result, error, sqlstate",
    [
        # A result that can't be cast to the return type.
        ("x", vsql.DataError, "22018"),
        # A result that can't be a parameter.
        (object(), vsql.DatabaseError, "38000"),
        # A result that isn't finite.
        (float("nan"), vsql.DataError, "22003"),
        (float("-inf"), vsql.DataError, "22003"),
    ],
)
def test_function_result_errors(conn, result, error, sqlstate):
    conn.create_function("CREATE FUNCTION f() RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda: result)
    with pytest.raises(error) as e:
        conn.execute("VALUES f()")
    assert e.value.sqlstate == sqlstate


@pytest.mark.parametrize(
    "return_type, result, error, sqlstate",
    [
        # An interval with more days than the leading field precision.
        ("INTERVAL DAY(2)", datetime.timedelta(days=100), vsql.DataError, "22015"),
        ("INTERVAL DAY TO SECOND", datetime.timedelta(days=10**8), vsql.DatabaseError, "38000"),
        # A year-month interval can't be a day-time interval.
        ("INTERVAL DAY TO SECOND", vsql.YearMonthInterval(years=1), vsql.DataError, "22006"),
    ],
)
def test_function_interval_result_errors(conn, return_type, result, error, sqlstate):
    conn.create_function(f"CREATE FUNCTION f(INTEGER) RETURNS {return_type}"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: result)
    with pytest.raises(error) as e:
        conn.execute("VALUES f(1)")
    assert e.value.sqlstate == sqlstate


def test_function_intervals(conn):
    """The example in the README."""

    def overtime(worked):
        return max(worked - datetime.timedelta(hours=8), datetime.timedelta())

    conn.create_function("CREATE FUNCTION overtime(worked INTERVAL HOUR TO MINUTE) "
                         "RETURNS INTERVAL HOUR TO MINUTE LANGUAGE C NO SQL EXTERNAL", overtime)
    cur = conn.execute("VALUES overtime(INTERVAL '9:45' HOUR TO MINUTE), "
                       "overtime(INTERVAL '7:30' HOUR TO MINUTE)")
    assert cur.fetchall() == [(datetime.timedelta(hours=1, minutes=45),),
                              (datetime.timedelta(),)]

    conn.create_function("CREATE FUNCTION half(i INTERVAL YEAR TO MONTH) "
                         "RETURNS INTERVAL YEAR TO MONTH LANGUAGE C NO SQL EXTERNAL",
                         lambda i: vsql.YearMonthInterval(months=i.total_months // 2))
    assert conn.execute("VALUES half(INTERVAL '1-03' YEAR TO MONTH)").fetchone() == (
        vsql.YearMonthInterval(months=7),)


def test_function_errors(conn):
    def fail(exception):
        raise exception

    conn.create_function("CREATE FUNCTION fail(INTEGER) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: fail(ValueError("nope")))
    with pytest.raises(vsql.DatabaseError, match=r"ValueError: nope \(SQLSTATE 38000\)") as e:
        conn.execute("VALUES fail(1)")
    assert isinstance(e.value.__cause__, ValueError)

    # A vsql.Error without an SQLSTATE.
    conn.create_function("CREATE FUNCTION fail(VARCHAR(10)) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: fail(vsql.Error("oops")))
    with pytest.raises(vsql.DatabaseError, match=r"^oops \(SQLSTATE 38000\)$"):
        conn.execute("VALUES fail('x')")

    # An SQLSTATE that isn't an exception condition is an invalid attribute
    # value.
    conn.create_function("CREATE FUNCTION fail(BOOLEAN) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL",
                         lambda _: fail(vsql.Error("oops", "01000")))
    with pytest.raises(vsql.InterfaceError) as e:
        conn.execute("VALUES fail(TRUE)")
    assert e.value.sqlstate == "HY024"

    # A message that's too long is cut short (between characters).
    conn.create_function("CREATE FUNCTION fail(DATE) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: fail(ValueError("é" * 20000)))
    with pytest.raises(vsql.DatabaseError) as e:
        conn.execute("VALUES fail(DATE '2026-11-28')")
    assert e.value.message == "ValueError: " + "é" * ((32766 - len("ValueError: ")) // 2)

    # An exception that isn't an Exception is raised instead.
    conn.create_function("CREATE FUNCTION fail(REAL) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda _: fail(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        conn.execute("VALUES fail(CAST(1 AS REAL))")


def test_function_called_while_fetching(conn):
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.executemany("INSERT INTO t (x) VALUES (?)", [(1,), (0,)])
    conn.create_function("CREATE FUNCTION inverse(INTEGER) RETURNS DOUBLE PRECISION"
                         " LANGUAGE C NO SQL EXTERNAL", lambda x: 1 / x)

    # The function is called when the row is fetched (or when it's executed,
    # if vsql reads every row first).
    with pytest.raises(vsql.DatabaseError) as e:
        conn.execute("SELECT inverse(x) FROM t ORDER BY x DESC").fetchall()
    assert isinstance(e.value.__cause__, ZeroDivisionError)


def test_function_errors_when_created(conn):
    conn.create_function("CREATE FUNCTION f(INTEGER) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda x: x)
    with pytest.raises(vsql.ProgrammingError) as e:
        conn.create_function("CREATE FUNCTION f(INTEGER) RETURNS INTEGER"
                             " LANGUAGE C NO SQL EXTERNAL", lambda x: x)
    assert e.value.sqlstate == "42723"
    for statement in ["f",
                      "f(INTEGER) INTEGER",
                      "CREATE FUNCTION f() RETURNS INTEGER EXTERNAL",
                      "CREATE FUNCTION f() RETURNS INTEGER LANGUAGE C EXTERNAL",
                      "CREATE FUNCTION f() RETURNS INTEGER LANGUAGE C NO SQL NO SQL EXTERNAL"]:
        with pytest.raises(vsql.ProgrammingError) as e:
            conn.create_function(statement, lambda: 1)
        assert e.value.sqlstate == "42601"
    for characteristic in ["DETERMINISTIC", "PARAMETER STYLE GENERAL", "SPECIFIC g"]:
        with pytest.raises(vsql.NotSupportedError) as e:
            conn.create_function("CREATE FUNCTION f() RETURNS INTEGER LANGUAGE C NO SQL "
                                 f"{characteristic} EXTERNAL", lambda: 1)
        assert e.value.sqlstate == "0A000"
    with pytest.raises(vsql.ProgrammingError) as e:
        conn.create_function("CREATE FUNCTION f(nope) RETURNS INTEGER"
                             " LANGUAGE C NO SQL EXTERNAL", lambda: 1)
    assert e.value.sqlstate == "42601"

    conn.close()
    with pytest.raises(vsql.InterfaceError):
        conn.create_function("CREATE FUNCTION g() RETURNS INTEGER"
                             " LANGUAGE C NO SQL EXTERNAL", lambda: 1)
    with pytest.raises(vsql.InterfaceError):
        conn.create_virtual_table("CREATE VIRTUAL TABLE t (x INTEGER)", list)


@pytest.mark.parametrize(
    "create_function",
    [
        "CREATE FUNCTION f(DATE) RETURNS DATE LANGUAGE C NO SQL EXTERNAL",
        # The characteristics can be in any order, and the statement can be in
        # any case, with any whitespace.
        "create function f(d date)\n  returns date\n  no sql\n  language c\n  external",
        "CREATE FUNCTION VSQL.f(DATE) RETURNS DATE CALLED ON NULL INPUT NOT DETERMINISTIC "
        "NO SQL LANGUAGE C EXTERNAL NAME my_f PARAMETER STYLE SQL "
        "EXTERNAL SECURITY INVOKER",
        # A parameter name with a RETURNS and a parenthesis in it.
        'CREATE FUNCTION f("RETURNS (" DATE) RETURNS DATE LANGUAGE C NO SQL EXTERNAL',
    ],
)
def test_function_characteristics(conn, create_function):
    """The return type (a DATE, so a datetime.datetime result is converted to
    its date) is found in a CREATE FUNCTION with any characteristics."""

    got = []

    def f(d):
        got.append(d)
        return datetime.datetime(2026, 11, 29, 10, 20, 30)

    conn.create_function(create_function, f)
    assert conn.execute("VALUES f(DATE '2026-11-28'), f(CAST(NULL AS DATE))").fetchall() == [
        (datetime.date(2026, 11, 29),), (datetime.date(2026, 11, 29),)]
    assert got == [datetime.date(2026, 11, 28), None]


def test_function_returns_null_on_null_input(conn):
    """A RETURNS NULL ON NULL INPUT function isn't called when an argument is
    NULL. Its return type has a parenthesis, before a characteristic that
    starts with RETURNS."""

    got = []

    def f(a, b):
        got.append((a, b))
        return a + b

    conn.create_function("CREATE FUNCTION f(a NUMERIC(5, 2), b NUMERIC(5, 2)) "
                         "RETURNS NUMERIC(6, 2) RETURNS NULL ON NULL INPUT "
                         "LANGUAGE C NO SQL EXTERNAL", f)
    null = "CAST(NULL AS NUMERIC(5, 2))"
    assert conn.execute(f"VALUES f(1.25, 2.5), f({null}, 1.0), f(1.0, {null})").fetchall() == [
        (decimal.Decimal("3.75"),), (None,), (None,)]
    assert got == [(decimal.Decimal("1.25"), decimal.Decimal("2.50"))]


def test_function_in_transaction(conn):
    conn.autocommit = False
    conn.create_function("CREATE FUNCTION twice(INTEGER) RETURNS INTEGER"
                         " LANGUAGE C NO SQL EXTERNAL", lambda x: x * 2)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t (x) VALUES (twice(?))", [3])
    assert conn.in_transaction
    conn.rollback()
    assert conn.execute("VALUES twice(4)").fetchone() == (8,)


def test_function_cannot_use_its_connection(conn):
    cur = conn.cursor()
    calls = [
        lambda: conn.execute("VALUES 1"),
        lambda: conn.commit(),
        lambda: conn.close(),
        lambda: cur.execute("VALUES 1"),
        lambda: cur.close(),
    ]
    for i, call in enumerate(calls):
        conn.create_function(
            f"CREATE FUNCTION f{i}() RETURNS INTEGER LANGUAGE C NO SQL EXTERNAL", call)
        with pytest.raises(vsql.DatabaseError, match="can't use the connection") as e:
            conn.execute(f"VALUES f{i}()")
        assert isinstance(e.value.__cause__, vsql.ProgrammingError)

    # The connection and cursor still work.
    assert cur.execute("VALUES 1").fetchone() == (1,)


def test_function_can_use_another_connection(conn):
    other = vsql.connect(":memory:", autocommit=True)
    conn.create_function("CREATE FUNCTION f(INTEGER) RETURNS INTEGER LANGUAGE C NO SQL EXTERNAL",
                         lambda x: other.execute("VALUES ? + 1", [x]).fetchone()[0])
    assert conn.execute("VALUES f(1)").fetchone() == (2,)
    other.close()


def test_virtual_table(conn):
    reads = []

    def numbers():
        reads.append(1)
        yield 1, "one", datetime.date(2026, 11, 28)
        yield [2, None, "2026-11-29"]
        # A column that isn't set is NULL.
        yield (3,)
        yield ()

    conn.create_virtual_table("CREATE VIRTUAL TABLE numbers (n INTEGER, word VARCHAR(10), d DATE)",
                              numbers)
    assert conn.execute("SELECT * FROM numbers").fetchall() == [
        (1, "one", datetime.date(2026, 11, 28)),
        (2, None, datetime.date(2026, 11, 29)),
        (3, None, None),
        (None, None, None),
    ]
    assert conn.execute("SELECT a.n FROM numbers a JOIN numbers b ON a.n = b.n + 1 "
                        "ORDER BY a.n").fetchall() == [(2,), (3,)]
    assert len(reads) == 3

    # An empty table.
    conn.create_virtual_table("CREATE VIRTUAL TABLE nothing (x INTEGER)", list)
    assert conn.execute("SELECT * FROM nothing").fetchall() == []


def test_produce(conn):
    """The example in the README."""

    conn.create_virtual_table(
        "CREATE VIRTUAL TABLE produce (name VARCHAR(50), price NUMERIC(5, 2), organic BOOLEAN, "
        "picked DATE)",
        lambda: [
            ("Apple", "0.42", True, datetime.date(2026, 11, 20)),
            ("Banana", "0.28", False, datetime.date(2026, 11, 25)),
            ("Avocado", "1.67", True, None),
        ])
    cur = conn.execute("SELECT name, price, picked FROM produce WHERE organic ORDER BY price")
    assert cur.fetchall() == [
        ("Apple", decimal.Decimal("0.42"), datetime.date(2026, 11, 20)),
        ("Avocado", decimal.Decimal("1.67"), None),
    ]
    assert [str(row[1]) for row in conn.execute("SELECT name, price FROM produce")] == [
        "0.42", "0.28", "1.67"]


def test_virtual_table_datetimes(conn):
    """A datetime is converted for the type of its column."""

    when = datetime.datetime(2026, 11, 28, 10, 20, 30, tzinfo=PLUS_0530)
    conn.create_virtual_table(
        'CREATE VIRTUAL TABLE "When" (d DATE, t TIME, tz TIME WITH TIME ZONE, ts TIMESTAMP)',
        lambda: [(when, when, when, when.date())])
    assert conn.execute('SELECT * FROM "When"').fetchall() == [(
        datetime.date(2026, 11, 28),
        datetime.time(10, 20, 30),
        datetime.time(10, 20, 30, tzinfo=PLUS_0530),
        datetime.datetime(2026, 11, 28),
    )]


def test_virtual_table_intervals(conn):
    """An interval is cast to the fields of its column."""

    conn.create_virtual_table(
        "CREATE VIRTUAL TABLE shifts (worked INTERVAL HOUR TO MINUTE, term INTERVAL YEAR)",
        lambda: [(datetime.timedelta(hours=7, minutes=30, seconds=10),
                  vsql.YearMonthInterval(years=2, months=5))])
    assert conn.execute("SELECT * FROM shifts").fetchall() == [
        (datetime.timedelta(hours=7, minutes=30), vsql.YearMonthInterval(years=2))]


def test_routines_on_many_threads():
    """Each thread has its own connection, with the same function and virtual
    table, which take the GIL back while they run."""

    errors = []

    def work():
        try:
            with vsql.connect(":memory:", autocommit=True) as conn:
                conn.create_function("CREATE FUNCTION twice(INTEGER) RETURNS INTEGER"
                                     " LANGUAGE C NO SQL EXTERNAL", lambda x: x * 2)
                conn.create_virtual_table("CREATE VIRTUAL TABLE n (x INTEGER)",
                                          lambda: [(i,) for i in range(100)])
                for _ in range(20):
                    total = conn.execute("SELECT SUM(twice(x)) FROM n").fetchone()[0]
                    assert total == 9900
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_virtual_table_errors(conn):
    def rows():
        yield (1,)
        raise ValueError("nope")

    conn.create_virtual_table("CREATE VIRTUAL TABLE t (x INTEGER)", rows)
    with pytest.raises(vsql.DatabaseError, match=r"ValueError: nope \(SQLSTATE 38000\)") as e:
        conn.execute("SELECT * FROM t").fetchall()
    assert isinstance(e.value.__cause__, ValueError)

    # A value that can't be a parameter.
    conn.create_virtual_table("CREATE VIRTUAL TABLE u (x INTEGER)", lambda: [(object(),)])
    with pytest.raises(vsql.DatabaseError, match="column 1: unsupported type object"):
        conn.execute("SELECT * FROM u").fetchall()

    # A value that can't be cast to the type of its column, or too many
    # values.
    for name, row in [("v", ("x",)), ("w", (1, 2))]:
        conn.create_virtual_table(f"CREATE VIRTUAL TABLE {name} (x INTEGER)",
                                  lambda row=row: [row])
        with pytest.raises(vsql.DatabaseError) as e:
            conn.execute(f"SELECT * FROM {name}").fetchall()
        assert e.value.sqlstate != "38000"

    with pytest.raises(vsql.ProgrammingError) as e:
        conn.create_virtual_table("CREATE VIRTUAL TABLE t (x INTEGER)", list)
    assert e.value.sqlstate == "42P07"
    for create_table in ["CREATE nope",
                         # Only a CREATE VIRTUAL TABLE, without constraints or
                         # defaults.
                         "CREATE TABLE v (x INTEGER)",
                         "CREATE VIRTUAL TABLE v (x INTEGER NOT NULL)",
                         "CREATE VIRTUAL TABLE v (x INTEGER PRIMARY KEY)",
                         "CREATE VIRTUAL TABLE v (x INTEGER DEFAULT 1)"]:
        with pytest.raises(vsql.ProgrammingError) as e:
            conn.create_virtual_table(create_table, list)
        assert e.value.sqlstate == "42601"
