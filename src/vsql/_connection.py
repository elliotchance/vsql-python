import datetime
import os
import re
import weakref

from . import _convert
from . import _libvsql as lib
from ._errors import DatabaseError, Error, InterfaceError, NotSupportedError, ProgrammingError

_isolation_levels = {
    "READ UNCOMMITTED": lib.SQL_TRANSACTION_READ_UNCOMMITTED,
    "READ COMMITTED": lib.SQL_TRANSACTION_READ_COMMITTED,
    "REPEATABLE READ": lib.SQL_TRANSACTION_REPEATABLE_READ,
    "SERIALIZABLE": lib.SQL_TRANSACTION_SERIALIZABLE,
}


class Connection:
    """A connection to a database, see vsql.connect.

    Each connection has its own environment, so connections can be used at the
    same time from different threads (see "Threads" in libvsql.h), but a
    connection (and its cursors) can only be used by one thread at a time.
    """

    def __init__(self, database, autocommit=False, isolation_level="READ COMMITTED",
                 read_only=False, *, lock_timeout=None, create_index_timeout=None,
                 cache_size=None, page_size=None, full_fsync=None):
        level = isolation_level.upper() if isinstance(isolation_level, str) else None
        try:
            self._isolation_level = _isolation_levels[level]
        except KeyError:
            raise ProgrammingError(f"unknown isolation level: {isolation_level!r}") from None
        # A READ UNCOMMITTED transaction must be READ ONLY.
        self._access_mode = (lib.SQL_TRANSACTION_READ_ONLY
                             if read_only or level == "READ UNCOMMITTED"
                             else lib.SQL_TRANSACTION_READ_WRITE)
        self._autocommit = bool(autocommit)
        self._in_transaction = False
        self._cursors = weakref.WeakSet()
        # The custom functions and virtual tables, which must stay alive until
        # the connection is closed. While one is running, the connection can't
        # be used (see _check), and when one fails, its exception is kept so
        # that it can be the cause of the error from the statement (see
        # _failed).
        self._routines = []
        self._routines_running = 0
        self._routine_exception = None
        self._dbc = None

        # The connection options are set before connecting (see "Connection
        # options" in libvsql.h). An option that's None isn't set, so it's
        # vsql's default. The isolation level is also the default of the
        # statements outside a transaction (when autocommit is on).
        options = [(lib.SQL_ATTR_VSQL_ISOLATION_LEVEL, self._isolation_level)]
        if lock_timeout is not None:
            options.append((lib.SQL_ATTR_VSQL_LOCK_TIMEOUT, _milliseconds(lock_timeout)))
        if create_index_timeout is not None:
            options.append((lib.SQL_ATTR_VSQL_CREATE_INDEX_TIMEOUT,
                            _milliseconds(create_index_timeout)))
        if cache_size is not None:
            options.append((lib.SQL_ATTR_VSQL_CACHE_SIZE, cache_size))
        if page_size is not None:
            options.append((lib.SQL_ATTR_VSQL_PAGE_SIZE, page_size))
        if full_fsync is not None:
            options.append((lib.SQL_ATTR_VSQL_FULL_FSYNC,
                            lib.SQL_TRUE if full_fsync else lib.SQL_FALSE))

        self._env = lib.alloc_handle(lib.SQL_HANDLE_ENV, lib.SQL_NULL_HANDLE)
        try:
            dbc = lib.alloc_handle(lib.SQL_HANDLE_DBC, self._env)
            try:
                for attribute, value in options:
                    lib.set_connect_attr(dbc, attribute, value)
                lib.connect(dbc, os.fspath(database))
            except BaseException:
                lib.free_handle(lib.SQL_HANDLE_DBC, dbc)
                raise
        except BaseException:
            lib.free_handle(lib.SQL_HANDLE_ENV, self._env)
            raise
        self._dbc = dbc

        # Each statement is committed when it finishes, unless it's in a
        # transaction started by _begin.
        try:
            lib.set_autocommit(self._dbc, True)
        except BaseException:
            self.close()
            raise

    @property
    def closed(self):
        return self._dbc is None

    def _check(self):
        self._check_routines()
        if self._dbc is None:
            raise InterfaceError("the connection is closed")

    def _check_routines(self):
        """libvsql would wait forever for a statement that's running a custom
        function or virtual table to finish, if the function used the same
        connection."""

        if self._routines_running:
            raise ProgrammingError("a custom function or virtual table can't use the "
                                   "connection that it's running on")

    @property
    def autocommit(self):
        """Whether each statement is committed when it finishes. Otherwise, a
        transaction is started by the first statement, and ended by commit or
        rollback. Turning it on commits the transaction."""

        return self._autocommit

    @autocommit.setter
    def autocommit(self, value):
        self._check()
        if value and self._in_transaction:
            self.commit()
        self._autocommit = bool(value)

    @property
    def in_transaction(self):
        return self._in_transaction

    @property
    def file_version(self):
        """The (read, write) versions of the database file's format, which are
        (0, 0) for ":memory:". vsql can open a file when it knows the read
        version, and change it when it knows the write version."""

        self._check()
        return (lib.get_info(self._dbc, lib.SQL_VSQL_FILE_READ_VERSION, False),
                lib.get_info(self._dbc, lib.SQL_VSQL_FILE_WRITE_VERSION, False))

    def _begin(self):
        """Starts a transaction, unless autocommit is on or there already is
        one."""

        if self._autocommit or self._in_transaction:
            return
        lib.start_tran(self._dbc, self._access_mode, self._isolation_level)
        self._in_transaction = True

    def _check_transaction(self, handle_type, handle):
        """Checks whether the transaction is still active after an error. vsql
        rolls back the whole transaction for some errors (such as a 40001
        serialization failure), which closes the cursors, and then the next
        statement starts a new transaction."""

        if self._in_transaction and not lib.transaction_active(handle_type, handle):
            self._in_transaction = False
            for cursor in list(self._cursors):
                cursor._open = False

    def _failed(self, error, handle_type, handle):
        """Called with the DatabaseError of a statement before it's raised.
        It checks the transaction (see _check_transaction), and makes the
        exception raised by a custom function or virtual table the cause of
        the error. An exception that isn't an Exception (such as
        KeyboardInterrupt) is raised instead."""

        self._check_transaction(handle_type, handle)
        exception, self._routine_exception = self._routine_exception, None
        if exception is None:
            return
        if not isinstance(exception, Exception):
            raise exception
        error.__cause__ = exception

    def _end(self, commit):
        self._check()
        if not self._in_transaction:
            return

        # A rollback closes the cursors, but they stay open after a commit
        # (vsql's cursors are holdable).
        if not commit:
            for cursor in list(self._cursors):
                cursor._close_results()
        try:
            lib.end_tran(self._dbc, commit)
        finally:
            # A commit that fails may leave the transaction active, or roll
            # it back.
            self._in_transaction = lib.transaction_active(lib.SQL_HANDLE_DBC, self._dbc)

    def commit(self):
        """Commits the transaction, if there is one. The rows of a query that
        haven't been fetched can still be fetched after it."""

        self._end(True)

    def rollback(self):
        """Rolls back the transaction, if there is one, which closes the
        cursors."""

        self._end(False)

    def rollback_to_savepoint(self, name):
        """Rolls back the transaction to a savepoint, which was made by
        executing SAVEPOINT. vsql doesn't allow ROLLBACK TO SAVEPOINT as a
        statement (like ROLLBACK), so this is how it's done. The cursors of the
        connection stay open (vsql's cursors are holdable). RELEASE SAVEPOINT
        can be executed as a statement.

        The name is an identifier, so a name that isn't quoted is upper case
        (such as "foo", which is FOO), and a quoted name (such as '"foo"') is
        what's inside the quotes."""

        self._check()
        try:
            lib.end_savepoint(self._dbc, name, True)
        except DatabaseError:
            self._check_transaction(lib.SQL_HANDLE_DBC, self._dbc)
            raise

    def create_function(self, create_function, func):
        """Registers func as the body of an SQL function, until the connection
        is closed. create_function is a CREATE FUNCTION statement with
        LANGUAGE C, NO SQL and an EXTERNAL body, such as
        "CREATE FUNCTION no_pennies(amount DOUBLE PRECISION) RETURNS DOUBLE
        PRECISION LANGUAGE C NO SQL EXTERNAL". A function with the same name
        and parameter types as one that already exists is a ProgrammingError
        (42723), and a characteristic that vsql doesn't support is a
        NotSupportedError (0A000).

        func is called with an argument for each parameter (even when one is
        NULL, which is None, unless the function is RETURNS NULL ON NULL
        INPUT), as the Python value of its type (the same as a
        column of that type), and returns the result (cast to the return type,
        like a parameter), or None for NULL. A datetime.timedelta or
        YearMonthInterval result is cast to the fields of an INTERVAL return
        type (like a CAST). If it raises an exception, the
        statement fails with the SQLSTATE of a vsql.Error (or 38000, external
        routine exception, for any other exception), and the exception is the
        __cause__ of the statement's error.

        func can't use this connection (or its cursors), since the statement
        that called it is still running."""

        self._check()
        routine = _Function(self, func)
        lib.create_function(self._dbc, create_function, routine)
        self._routines.append(routine)
        routine.return_type = _return_type(create_function)

    def create_virtual_table(self, create_table, rows):
        """Registers a virtual table, until the connection is closed.
        create_table is a CREATE VIRTUAL TABLE statement, which only has the
        name of the table and the name and type of each column. A table that
        already exists is a ProgrammingError (42P07).

        Each time the table is read, rows is called, and returns an iterable
        of rows, where each row is a sequence of the values of the columns
        (cast to the type of each column, like a parameter). A row with fewer
        values than columns has NULL for the rest. Every row is read before
        the statement goes on, so the iterable must end. If it raises an
        exception, the statement fails in the same way as for a custom
        function (see create_function), and it can't use this connection
        either."""

        self._check()
        routine = _VirtualTable(self, rows)
        lib.create_virtual_table(self._dbc, create_table, routine)
        self._routines.append(routine)
        routine.types = self._column_types(create_table)

    def _column_types(self, create_table):
        """The type of each column of a virtual table (such as "DATE"), from
        preparing a query of it (which doesn't read it)."""

        name = re.match(r"\s*CREATE\s+VIRTUAL\s+TABLE\s+(.*?)\s*\(", create_table,
                        re.I | re.S).group(1)
        stmt = lib.alloc_handle(lib.SQL_HANDLE_STMT, self._dbc)
        try:
            lib.prepare(stmt, f"SELECT * FROM {name}")
            return tuple(_convert.types.get(lib.describe_col(stmt, i)[1], ("",))[0]
                         for i in range(1, lib.num_result_cols(stmt) + 1))
        finally:
            lib.free_handle(lib.SQL_HANDLE_STMT, stmt)

    def cursor(self, scrollable=False):
        """A new cursor. The rows of a query on a scrollable cursor can be
        fetched in any order (see Cursor.scroll), otherwise they can only be
        fetched once, in order."""

        self._check()
        cursor = Cursor(self, scrollable)
        self._cursors.add(cursor)

        return cursor

    def execute(self, operation, parameters=None):
        """Executes a statement with a new cursor, which is returned."""

        return self.cursor().execute(operation, parameters)

    def executemany(self, operation, seq_of_parameters):
        """Executes a statement for each sequence of parameters with a new
        cursor, which is returned."""

        return self.cursor().executemany(operation, seq_of_parameters)

    def close(self):
        """Closes the connection and its cursors. A transaction that hasn't been
        committed is rolled back. It does nothing if it's already closed."""

        if self._dbc is None:
            return
        self._check_routines()

        try:
            for cursor in list(self._cursors):
                cursor.close()
            if self._in_transaction:
                self._in_transaction = False
                lib.end_tran(self._dbc, False)
            lib.disconnect(self._dbc)
        finally:
            dbc, self._dbc = self._dbc, None
            try:
                lib.free_handle(lib.SQL_HANDLE_DBC, dbc)
            finally:
                lib.free_handle(lib.SQL_HANDLE_ENV, self._env)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """Commits the transaction (or rolls it back if there was an exception),
        and closes the connection."""

        try:
            if not self.closed:
                self._end(exc_type is None)
        finally:
            self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class Cursor:
    """A cursor executes statements and reads the rows of a query, see
    Connection.cursor.

    Each cursor has its own statement handle. The statement of the last
    execute with parameters stays prepared, so executing it again (such as with
    executemany) doesn't prepare it again.

    rownumber is the index of the next row of the query (starting at 0), or
    None if the last statement wasn't a query.
    """

    arraysize = 1
    lastrowid = None

    def __init__(self, connection, scrollable=False):
        self.connection = connection
        self.scrollable = bool(scrollable)
        self.description = None
        self.rowcount = -1
        self.rownumber = None
        self._stmt = None
        self._prepared = None
        self._open = False
        self._kinds = b""
        self._converters = None
        self._closed = False

    def _check(self):
        if self._closed:
            raise InterfaceError("the cursor is closed")
        self.connection._check()

    def _close_results(self):
        """Closes the rows of the last query, if they're still open."""

        if self._open:
            self._open = False
            lib.close_cursor(self._stmt)

    def execute(self, operation, parameters=None):
        """Executes a statement, with a "?" for each of the parameters. It
        returns the cursor, so a query can be fetched from it."""

        self._check()
        self._close_results()
        self.description = None
        self.rowcount = -1
        self.rownumber = None
        params = _convert.to_params(parameters)

        self.connection._begin()
        if self._stmt is None:
            self._stmt = lib.alloc_handle(lib.SQL_HANDLE_STMT, self.connection._dbc)
            if self.scrollable:
                lib.set_scrollable(self._stmt, True)

        try:
            if params or operation == self._prepared:
                if operation != self._prepared:
                    self._prepared = None
                    lib.prepare(self._stmt, operation)
                    self._prepared = operation
                lib.execute(self._stmt, params)
            else:
                self._prepared = None
                lib.exec_direct(self._stmt, operation)
        except DatabaseError as e:
            self.connection._failed(e, lib.SQL_HANDLE_STMT, self._stmt)
            raise

        n = lib.num_result_cols(self._stmt)
        if n == 0:
            self.rowcount = lib.row_count(self._stmt)
            return self

        self._open = True
        self.rownumber = 0
        description = []
        kinds = []
        converters = []
        for i in range(1, n + 1):
            name, data_type, size, digits, nullable = lib.describe_col(self._stmt, i)
            type_name, kind, converter = _convert.types.get(data_type, ("", "s", None))
            leading = None
            if data_type in _convert.interval_types:
                leading = lib.col_attribute(self._stmt, i,
                                            lib.SQL_DESC_DATETIME_INTERVAL_PRECISION)
            description.append(_column(name, type_name, size, digits, nullable, leading))
            kinds.append(kind)
            converters.append(converter)
        self.description = tuple(description)
        self._kinds = "".join(kinds).encode()
        self._converters = converters if any(converters) else None

        return self

    def executemany(self, operation, seq_of_parameters):
        """Executes a statement for each sequence of parameters. rowcount is
        the total of the rows affected. It returns the cursor."""

        self._check()
        total = 0
        for parameters in seq_of_parameters:
            self.execute(operation, parameters)
            if self._open:
                raise ProgrammingError("executemany can't be used for a query")
            total += max(self.rowcount, 0)
        self.rowcount = total

        return self

    def fetchone(self):
        """The next row as a tuple, or None if there are no more."""

        self._check()
        if not self._open:
            if self.description is None:
                raise ProgrammingError("the last statement wasn't a query")
            return None

        try:
            if self.scrollable:
                # The rows stay open after the last one, since it can scroll
                # back.
                row = lib.fetch_row(self._stmt, self._kinds, lib.SQL_FETCH_ABSOLUTE,
                                    self.rownumber + 1)
            else:
                row = lib.fetch_row(self._stmt, self._kinds)
        except DatabaseError as e:
            self.connection._failed(e, lib.SQL_HANDLE_STMT, self._stmt)
            raise
        if row is None:
            if not self.scrollable:
                self._close_results()
            return None
        self.rownumber += 1
        if self._converters is None:
            return row

        return tuple(v if f is None or v is None else f(v) for f, v in zip(self._converters, row))

    def fetchmany(self, size=None):
        """The next rows (arraysize by default)."""

        if size is None:
            size = self.arraysize
        rows = []
        while len(rows) < size:
            row = self.fetchone()
            if row is None:
                break
            rows.append(row)

        return rows

    def fetchall(self):
        """The rest of the rows."""

        rows = []
        while True:
            row = self.fetchone()
            if row is None:
                return rows
            rows.append(row)

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration

        return row

    def scroll(self, value, mode="relative"):
        """Moves to another row of the query, so it's the next one fetched.
        With mode "relative" (the default), value is the number of rows to
        move (which can be negative), and with "absolute" it's the index of
        the row (starting at 0). It's an IndexError if the row isn't in the
        query, but it can move to just after the last row.

        A cursor that isn't scrollable (see Connection.cursor) can only move
        forward (NotSupportedError otherwise), by fetching the rows in between.
        """

        self._check()
        if self.rownumber is None:
            raise ProgrammingError("the last statement wasn't a query")
        if mode == "relative":
            target = self.rownumber + value
        elif mode == "absolute":
            target = value
        else:
            raise ProgrammingError(f"unknown scroll mode: {mode!r}")
        if target < 0:
            raise IndexError(f"row {target} is before the first row")

        if self.scrollable:
            # The row before the target must exist (target - 1, which is the
            # row numbered target from 1).
            if target > 0 and lib.fetch_row(self._stmt, b"", lib.SQL_FETCH_ABSOLUTE,
                                            target) is None:
                raise IndexError(f"row {target} is after the last row")
            self.rownumber = target
            return

        if target < self.rownumber:
            raise NotSupportedError("a cursor can only scroll back if it's scrollable, "
                                    "see Connection.cursor")
        while self.rownumber < target:
            if self.fetchone() is None:
                raise IndexError(f"row {target} is after the last row")

    def setinputsizes(self, sizes):
        pass

    def setoutputsize(self, size, column=None):
        pass

    def close(self):
        """Closes the cursor. It does nothing if it's already closed."""

        if self._closed:
            return
        self.connection._check_routines()
        self._closed = True
        if self._stmt is None or self.connection.closed:
            return

        try:
            self._close_results()
        finally:
            stmt, self._stmt = self._stmt, None
            lib.free_handle(lib.SQL_HANDLE_STMT, stmt)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _milliseconds(timeout):
    """A timeout in seconds (an int or float) or a datetime.timedelta, as a
    whole number of milliseconds."""

    if isinstance(timeout, datetime.timedelta):
        timeout = timeout.total_seconds()

    return round(timeout * 1000)


class _Routine:
    """The callable that _libvsql calls for a custom function or virtual table
    (see Connection.create_function), with the handle of the call (or read)
    and a number (the number of arguments, or the batch). It returns True if
    it succeeded, otherwise False after it set the error. It only keeps a weak
    reference to the connection, since the connection keeps it."""

    def __init__(self, connection, func):
        self._connection = weakref.ref(connection)
        self._func = func

    def __call__(self, handle, n):
        connection = self._connection()
        connection._routines_running += 1
        try:
            self._run(handle, n)
            return True
        except lib.RoutineError:
            # libvsql has the error.
            return False
        except BaseException as e:
            connection._routine_exception = e
            if isinstance(e, Error):
                sqlstate, message = e.sqlstate or "38000", e.message
            else:
                sqlstate, message = "38000", f"{type(e).__name__}: {e}"
            # A message can be at most 32766 octets (see _libvsql.set_error),
            # and it's cut between characters.
            message = message.encode()[:32766].decode(errors="ignore")
            try:
                lib.set_error(handle, sqlstate, message)
            except lib.RoutineError:
                # The SQLSTATE isn't an exception condition.
                pass
            return False
        finally:
            connection._routines_running -= 1


class _Function(_Routine):
    # How each argument is read, a tuple of (kind, converter) that's the same
    # as a column of the type of its parameter (see _convert.types), which is
    # described by the first call, and the name of the return type (see
    # _return_type).
    kinds = None
    return_type = ""

    def _run(self, call, argument_count):
        if self.kinds is None:
            self.kinds = tuple(
                _convert.types.get(lib.describe_argument(call, i)[0], ("", "s", None))[1:]
                for i in range(1, argument_count + 1))
        args = []
        for i, (kind, converter) in enumerate(self.kinds, 1):
            value = lib.get_argument(call, i, kind)
            args.append(value if converter is None or value is None else converter(value))
        result = _convert.for_type(self._func(*args), self.return_type)
        value_type, _, _, _, value = _convert.to_param(result)
        lib.set_result(call, value_type, value)


class _VirtualTable(_Routine):
    # The name of the type of each column (see Connection._column_types).
    types = ()

    def _run(self, table, batch):
        for row in self._func():
            for i, value in enumerate(row, 1):
                # A row can have more values than columns, which is an error
                # from set_column.
                type_name = self.types[i - 1] if i <= len(self.types) else ""
                try:
                    value_type, _, _, _, value = _convert.to_param(
                        _convert.for_type(value, type_name))
                except Error as e:
                    e.message = f"column {i}: {e.message}"
                    e.args = (e.message,)
                    raise
                lib.set_column(table, i, value_type, value)
            lib.add_row(table)
        lib.end_table(table)


# The tokens of an SQL statement: a quoted identifier, a string, a word, or any
# other character.
_tokens = re.compile(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'|\w+|\S')

# The words that start a <routine characteristic> or the EXTERNAL body of a
# CREATE FUNCTION, which end its return type.
_characteristics = {
    "CALLED", "CONTAINS", "DETERMINISTIC", "EXTERNAL", "LANGUAGE", "MODIFIES", "NO", "NOT",
    "PARAMETER", "READS", "RETURNS", "SPECIFIC",
}


def _next_word(tokens, words):
    """The next token of tokens that's one of words (in upper case), outside
    parentheses."""

    depth = 0
    while True:
        token = next(tokens)
        text = token.group().upper()
        depth += (text == "(") - (text == ")")
        if not depth and text in words:
            return token


def _return_type(create_function):
    """The name of the return type of a CREATE FUNCTION statement (such as
    "DATE"), which vsql has already checked. The type is after the RETURNS
    that follows the parameters, until a routine characteristic, and its name
    is found by describing a CAST to it, on a ":memory:" database (so that it
    doesn't change the transaction of the connection)."""

    tokens = _tokens.finditer(create_function)
    start = _next_word(tokens, {"RETURNS"}).end()
    end = _next_word(tokens, _characteristics).start()
    with Connection(":memory:", autocommit=True) as conn:
        cursor = conn.execute(f"VALUES CAST(NULL AS {create_function[start:end]})")
        return cursor.description[0][1]


# The PEP 249 description of a column: (name, type_code, display_size,
# internal_size, precision, scale, null_ok). The internal_size is the
# ColumnSize from SQLDescribeCol.
def _column(name, type_name, size, digits, nullable, leading=None):
    display_size = precision = scale = None
    if type_name in ("CHARACTER", "CHARACTER VARYING", "CHARACTER LARGE OBJECT"):
        # The size is in octets, with 4 for each character.
        display_size = size // 4 if size > 0 else None
    elif type_name in ("DECIMAL", "NUMERIC"):
        precision, scale = size, digits
    elif type_name == "DECFLOAT":
        precision = size
    elif type_name.startswith(("TIME", "DATE")):
        # The size is the length of the datetime in positions, and the scale
        # is the fractional seconds precision (a DATE has none).
        display_size = size
        if type_name != "DATE":
            scale = digits
    elif leading is not None:
        # An interval's precision is the leading field precision, and its scale
        # is the fractional seconds precision (if it ends with SECOND). The
        # size is its length in positions.
        precision = leading
        display_size = size
        if type_name.endswith("SECOND"):
            scale = digits

    return (name, type_name, display_size, size, precision, scale,
            nullable != lib.SQL_NO_NULLS)


def build_info():
    """The (major, minor, patch) version of vsql, and a dict of how it was
    built, from SQLGetInfo (which needs a connection, so they're read from a
    ":memory:" database)."""

    fields = {
        "version": lib.SQL_VSQL_BUILD_VERSION,
        "commit": lib.SQL_VSQL_BUILD_COMMIT,
        "date": lib.SQL_VSQL_BUILD_DATE,
        "v_version": lib.SQL_VSQL_BUILD_V_VERSION,
        "v_commit": lib.SQL_VSQL_BUILD_V_COMMIT,
        "c_compiler": lib.SQL_VSQL_BUILD_C_COMPILER,
        "operating_system": lib.SQL_VSQL_OPERATING_SYSTEM,
        "machine": lib.SQL_VSQL_MACHINE,
    }
    conn = Connection(":memory:")
    try:
        info = {name: lib.get_info(conn._dbc, code, True) for name, code in fields.items()}
        # SQL_DBMS_VERSION is "01.07.0058", even if it isn't a release.
        dbms_version = lib.get_info(conn._dbc, lib.SQL_DBMS_VERSION, True)
    finally:
        conn.close()

    return tuple(int(part) for part in dbms_version.split(".")), info

