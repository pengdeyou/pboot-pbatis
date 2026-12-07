"""原生快通道：查询直出 JSON bytes，写与事务也走同一条路。

普通路径是 ``session.execute(...)`` → ``Row`` 对象 → 映射/dict → ``json.dumps``，
一条 6 万行的查询里绝大部分时间花在造对象和再序列化上。这里的做法是把整段
下沉到 ``pbatis-core``（Rust 扩展）：只给它 dsn、SQL 和参数，它把结果直接写成
JSON bytes 返回。

对上层来说差别只有返回值类型：:func:`query_json` 给 ``bytes``，
:func:`json_response` 给一个已经能直接返回的响应对象（走 RSGI 的
``response_json`` 终态，content-length 由服务端补）。

入口既吃 SQL 字符串，也吃 ORM 语句：``select(...)`` 会先在 Python 侧编成
「一条 SQL + 位置参数」（见 :mod:`pboot.pbatis.sqlcompile`，带编译缓存），再走同一条
路。关系装配、身份映射、TypeDecorator、事件这些只有 session 才做的事不在其中——
编译桥只保证「能编成单条 SELECT」的那部分。

写与事务：

* :func:`execute` 发单条写语句，返回影响行数；
* :func:`execute_many` 同一语句跑多组参数，整体一个事务；
* :func:`transaction` 借一条连接开事务，``with`` 块正常结束提交、抛异常回滚。
  事务里可以接着执行写和查询，看到的都是自己未提交的数据。

这三条同样吃 ORM 语句：``insert(...)`` / ``update(...)`` / ``delete(...)`` 先编成
SQL 加位置参数，``execute_many`` 还可以配一个不带值的模板语句加一串 dict。写语句
一律按 executemany 风格编译，PG 因此不会带上 ``RETURNING``。INSERT 里没写、又带
``default=`` 的列会把默认值补进占位符（标量直接取；可调用对象按无参调一次，非要
执行上下文的就报错）。session 的 ``onupdate``、ORM 事件与身份映射不会发生——写什么
就是什么。

约束：

* 写与事务走**读写池**（同一 dsn 的另一只池，读写互不挤占），
  不走 SQLAlchemy 的 session，所以和 ``db.session`` 里未 flush 的改动互不可见；
* dsn 取自 SQLAlchemy ``Engine`` 的 url，驱动后缀（``+pysqlite`` 等）由
  ``pbatis-core`` 归一化；
* SQLite 的 ``:memory:`` 不共享连接，这条路走不了——原生侧另开一条连接就是另
  一个库；
* 没装 ``pbatis-core`` 时直接抛 ``ImportError``，调用方可以用
  :func:`native_available` 先探测。
"""

from __future__ import annotations

import json
import threading
import typing as t
import weakref

try:  # 有应用上下文时用它读配置；只装 pboot.pbatis 的极端情况下面会兜住
    from pboot import current_app
    from pboot import has_app_context
except ImportError:  # pragma: no cover
    current_app = None
    has_app_context = None

from .extension import Pbatis
from .sqlcompile import compile_prepared
from .sqlcompile import compile_statement
from .sqlcompile import compile_write_many
from .sqlcompile import is_write
from .sqlcompile import Statement

__all__ = [
    "native_available",
    "arrow_available",
    "query_json",
    "query_arrow",
    "query_count",
    "prepare",
    "Prepared",
    "execute",
    "execute_many",
    "transaction",
    "insert",
    "json_response",
    "arrow_response",
    "close_pools",
]


def native_available() -> bool:
    """``pbatis-core`` 是否装好（快通道能否用）。"""
    try:
        import pbatis_core  # noqa: F401
    except ImportError:
        return False
    return True


#: engine → (dsn, 方言名)。同一只 engine 的 url 不会变，取一次就够；用弱引用，
#: 应用被回收时跟着走。以前每次查询都重新拼一遍 URL，2.3µs，看着不多但白花。
_ENGINES: weakref.WeakKeyDictionary[t.Any, tuple[str, str]] = (
    weakref.WeakKeyDictionary()
)


def _engine_info(engine: t.Any) -> tuple[str, str]:
    info = _ENGINES.get(engine)
    if info is None:
        info = _ENGINES[engine] = (_dsn_of(engine), str(engine.url.get_backend_name()))
    return info


def _dsn_of(engine: t.Any) -> str:
    """把 SQLAlchemy 的 url 交给 core；内存库提前拦掉，给一句人话。"""
    url = engine.url
    backend = url.get_backend_name()
    if backend == "sqlite" and (url.database in (None, "", ":memory:")):
        raise RuntimeError(
            "快通道不共享进程内连接，sqlite 的 :memory: 库走不了；"
            "请改用文件库（sqlite:///path/to.db）或普通 session 查询。"
        )
    # 密码要留给 core 建连接，不能 hide
    return t.cast("str", url.render_as_string(hide_password=False))


def _core() -> t.Any:
    from pbatis import core

    return core


def _split(
    db: Pbatis, sql: str | Statement, params: t.Any, bind_key: str | None
) -> tuple[str, t.Any]:
    """SQL 字符串原样用；ORM 语句先编成「SQL + 位置参数」。"""
    if isinstance(sql, str):
        return sql, params
    return compile_statement(_dialect_of(db, bind_key), sql, params)


def _split_write(
    db: Pbatis, sql: str | Statement, params: t.Any, bind_key: str | None
) -> tuple[str, t.Any]:
    """同 :func:`_split`，但拦住查询语句——写入口不跑 SELECT。"""
    if not isinstance(sql, str) and not is_write(sql):
        raise TypeError(
            "这条入口只执行写语句（insert / update / delete）或 SQL 字符串；"
            "查询请用 query_json / query_count / rows_response"
        )
    return _split(db, sql, params, bind_key)


#: 池按 (dsn, readonly, max_size) 缓存；读写各一只，进程内共享，
#: fork 后由扩展自己清空连接。
_POOLS: dict[tuple[str, bool, int], t.Any] = {}
_POOLS_LOCK = threading.Lock()


def _pool_settings() -> tuple[bool, int]:
    """从应用配置读池开关与大小，没有应用上下文就按默认（开、8 条）。"""
    if has_app_context is None or not has_app_context():
        return True, 8
    config = current_app.config
    return (
        bool(config.get("PBATIS_FAST_POOL", True)),
        max(1, int(config.get("PBATIS_FAST_POOL_SIZE", 8))),
    )


def _pool_for(dsn: str, readonly: bool, size: int) -> t.Any:
    key = (dsn, readonly, size)
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            from pbatis.core import Pool

            pool = _POOLS[key] = Pool(dsn, max_size=size, readonly=readonly)
        return pool


def close_pools() -> None:
    """丢掉所有池（改配置、测试收尾时用）。池里的连接随对象释放关闭。"""
    with _POOLS_LOCK:
        _POOLS.clear()


def query_json(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
    fmt: str = "json",
    pool: bool | None = None,
) -> bytes:
    """执行只读查询，返回 JSON bytes（``fmt="ndjson"`` 时每行一个对象）。

    ``sql`` 可以是 SQL 字符串，也可以是 ``select(...)`` 这类 ORM 语句——后者会先编译
    成 SQL 和位置参数，编译结果按语句结构缓存，重复调用不再编译。

    默认走连接池：同一 dsn 的连接复用，小查询省掉每次建连的开销。
    ``pool=False`` 或配置 ``PBATIS_FAST_POOL = False`` 时，一次查询一条连接。
    """
    sql, params = _split(db, sql, params, bind_key)
    return _run(db, sql, params, bind_key, readonly=readonly, fmt=fmt, pool=pool)


def _run(
    db: Pbatis,
    sql: str,
    params: t.Any,
    bind_key: str | None,
    *,
    readonly: bool,
    fmt: str = "json",
    pool: bool | None = None,
) -> bytes:
    """已经编好的 SQL 直接跑：池化就进池，否则一次一连接。"""
    dsn = _engine_info(db.engines[bind_key])[0]
    pooled, size = _pool_settings()
    if pool is not None:
        pooled = pool
    if pooled:
        pool_ = _pool_for(dsn, readonly, size)
        return t.cast("bytes", pool_.query_json(sql, params, fmt=fmt))
    return t.cast(
        "bytes",
        _core().query_json(dsn, sql, params, fmt=fmt, readonly=readonly),
    )


class Prepared:
    """一条预先编好的查询：语句构造与编译只做一次，之后每次只排值。

    单请求里 ORM 语句本身的构造要 180µs 左右，编译缓存命中只要 10µs——真正贵的是
    构造。把语句在启动时 prepare 一次、请求里只传 ``bindparam`` 的值，这两段都省了。

    .. code-block:: python

        Q_TODO = db.prepare(
            select(Todo.id, Todo.title).where(Todo.id == bindparam("pk"))
        )

        @app.get("/todo/<int:pk>")
        def one(pk: int):
            return Q_TODO.json({"pk": pk})

    只用于查询；写语句请直接 ``db.execute`` / ``db.execute_many``。
    """

    __slots__ = (
        "_db",
        "_stmt",
        "_bind_key",
        "_sql",
        "_names",
        "_baked",
        "_dynamic",
        "_named",
    )

    def __init__(
        self, db: Pbatis, stmt: Statement, bind_key: str | None = None
    ) -> None:
        self._db = db
        self._stmt = stmt
        self._bind_key = bind_key
        backend = _dialect_of(db, bind_key)
        self._sql, self._names, self._baked, self._dynamic = compile_prepared(
            backend, stmt
        )
        # ClickHouse 只认命名参数，values() 得排成 {"pN": 值}
        self._named = backend == "clickhouse"

    @property
    def sql(self) -> str:
        """编好的 SQL（占位符已经按方言排好）。"""
        return self._sql

    @property
    def names(self) -> tuple[str, ...]:
        """占位符名，按 SQL 里的顺序。"""
        return self._names

    def values(self, params: t.Mapping[str, t.Any] | None = None) -> t.Any:
        """按占位符顺序排好的参数：``bindparam`` 的现取，其余用编好的常量。

        ClickHouse 上返回的是 ``{"p1": 值, ...}``（它只认命名参数）。
        """
        return _named(self._order(params)) if self._named else self._order(params)

    def _order(self, params: t.Mapping[str, t.Any] | None) -> list[t.Any]:
        dynamic = self._dynamic
        if params is None:
            if dynamic:
                raise TypeError(
                    f"这条语句还要 {sorted(dynamic)} 这几个参数，params 里没有"
                )
            return [self._baked[name] for name in self._names]
        missing = [name for name in dynamic if name not in params]
        if missing:
            raise TypeError(f"这条语句还差 {missing} 这几个参数，params 里没有")
        baked = self._baked
        return [
            params[name] if name in dynamic else baked[name] for name in self._names
        ]

    def json(
        self,
        params: t.Mapping[str, t.Any] | None = None,
        *,
        fmt: str = "json",
        pool: bool | None = None,
    ) -> bytes:
        """跑一次，拿 JSON（或 ``fmt="ndjson"``）bytes。"""
        return _run(
            self._db,
            self._sql,
            self.values(params),
            self._bind_key,
            readonly=True,
            fmt=fmt,
            pool=pool,
        )

    def count(self, params: t.Mapping[str, t.Any] | None = None) -> int:
        """只数行数，不把结果传回来。"""
        return query_count(
            self._db,
            self._sql,
            self.values(params),
            bind_key=self._bind_key,
        )

    def __repr__(self) -> str:
        return f"<Prepared {self._sql!r} names={self._names}>"


def prepare(db: Pbatis, stmt: Statement, *, bind_key: str | None = None) -> Prepared:
    """把一条查询编成可复用的 :class:`Prepared`。"""
    return Prepared(db, stmt, bind_key)


def query_count(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
    count_only: bool = False,
) -> int:
    """只要行数，不把结果带回 Python。走同一条池。

    ``count_only=True`` 时把整条查询包进 ``select count(*) from (...)``，由数据库
    数，不把行传回来——分页要 total 时用这个，别再自己 ``len(rows)``。
    """
    sql, params = _split(db, sql, params, bind_key)
    if count_only:
        # 让数据库数，只回一行一列；名字定死，省得去猜方言怎么标 count
        body = sql.strip().rstrip(";")
        sql = f"select count(*) as n from ({body}) as pbatis_count"
        counted = json.loads(
            query_json(db, sql, params, bind_key=bind_key, readonly=readonly)
        )
        return int(counted[0]["n"]) if counted else 0
    dsn = _engine_info(db.engines[bind_key])[0]
    pooled, size = _pool_settings()
    if pooled:
        pool_ = _pool_for(dsn, readonly, size)
        return t.cast("int", pool_.query_count(sql, params))
    return t.cast("int", _core().query_count(dsn, sql, params, readonly=readonly))


def stream_json(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    fmt: str = "ndjson",
    chunk: int = 65536,
    readonly: bool = True,
) -> JsonStreamResult:
    """分块查询：编译一次，之后一块一块地吐 bytes。"""
    if not isinstance(sql, str):
        sql, params = _split(db, sql, params, bind_key)
    dsn = _engine_info(db.engines[bind_key])[0]
    core_stream = _core().stream_json

    def make() -> t.Iterator[bytes]:
        return t.cast(
            "t.Iterator[bytes]",
            core_stream(dsn, sql, params, fmt=fmt, chunk=chunk, readonly=readonly),
        )

    # 返回可 close() 的迭代器而不是生成器：客户端中途断开时，框架调 close()，
    # 生产端 20ms 内收手、连接照常归还。
    return JsonStreamResult(make)


class JsonStreamResult(t.Iterator[bytes]):
    """分块查询的返回值：惰性、可迭代、可 :meth:`close`。

    第一次取块时才真正建 Rust 那边那条流，所以「视图返回了但服务器还没开始发」
    的这段时间里一条 SQL 都没出去。``close()`` 是线程安全的：客户端断开时框架
    在别的线程调它，生产端下一次要发的时候就会发现并收手。
    """

    __slots__ = ("_make", "_stream", "_closed")

    def __init__(self, make: t.Callable[[], t.Iterator[bytes]]) -> None:
        self._make = make
        self._stream: t.Iterator[bytes] | None = None
        self._closed = False

    def __iter__(self) -> JsonStreamResult:
        return self

    def __next__(self) -> bytes:
        if self._closed:
            # 关过的流不再重开：重开等于又偷偷发一条 SQL
            raise StopIteration
        if self._stream is None:
            self._stream = self._make()
        return next(self._stream)

    def close(self) -> None:
        self._closed = True
        stream, self._stream = self._stream, None
        if stream is not None:
            close = getattr(stream, "close", None)
            if close is not None:
                close()

    def __del__(self) -> None:  # pragma: no cover - 兜底，不靠它正确性
        try:
            self.close()
        except Exception:  # noqa: BLE001 - 析构里不能再抛
            pass


def _named(values: list[t.Any]) -> dict[str, t.Any]:
    """位置值 → ClickHouse 的 ``{"p1": ...}`` 命名参数。"""
    return {f"p{i + 1}": v for i, v in enumerate(values)}


def _ch_execute(db: Pbatis, sql: str, params: t.Any, bind_key: str | None) -> int:
    """ClickHouse 的写入：没有事务、没有池，一次一条直连就发。

    CH 的 HTTP 接口没有会话状态，``BEGIN`` 直接报错，所以这里绕开写入池，走
    core 的模块级 ``execute``。想批量快就用一条多值 ``INSERT``。
    """
    dsn = _engine_info(db.engines[bind_key])[0]
    return t.cast("int", _core().execute(dsn, sql, params))


def _write_pool(db: Pbatis, bind_key: str | None) -> t.Any:
    dsn = _engine_info(db.engines[bind_key])[0]
    _pooled, size = _pool_settings()
    return _pool_for(dsn, False, size)


def execute(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
) -> int:
    """执行一条写语句（INSERT / UPDATE / DELETE / DDL），返回影响行数。

    给 SQL 字符串就走字符串；给 ``insert(...)`` / ``update(...)`` / ``delete(...)``
    就先编成 SQL 加位置参数。DDL 返回 0。跑在读写池上，自动提交；要成组提交请用
    :func:`transaction`。

    .. code-block:: python

        db.execute("update todo set done = 1 where id = ?", [7])
        db.execute(sa.update(Todo).where(Todo.id == 7).values(done=1))
    """
    sql, params = _split_write(db, sql, params, bind_key)
    if _dialect_of(db, bind_key) == "clickhouse":
        return _ch_execute(db, sql, params, bind_key)
    return t.cast("int", _write_pool(db, bind_key).execute(sql, params))


def _primary_key_of(stmt: Statement) -> t.Any:
    """语句背后的表只有一列主键时把它交出来，多列/没有都算没有。"""
    table = getattr(stmt, "table", None)
    pk = getattr(table, "primary_key", None)
    columns = list(getattr(pk, "columns", ()) or ())
    if len(columns) == 1:
        return columns[0]
    return None


def insert(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
) -> int | None:
    """插入一行，返回自增主键；拿不到就是 None。

    SQLite / MySQL 由驱动直接给；PostgreSQL 没有这个机制，所以给语句时会自动补
    ``RETURNING 主键`` 再把值读回来（表得单列主键）。字符串 SQL 在 PG 上不给 id：
    没法猜是哪一列，自己写 ``RETURNING id`` 配 :meth:`query_json` 更可靠。

    .. code-block:: python

        new_id = db.insert(insert(Todo), {"title": "写文档"})
        new_id = db.insert(insert(Todo).values(title="写文档"))
    """
    backend = _engine_info(db.engines[bind_key])[1]

    if backend == "clickhouse":
        # CH 没有 last_insert_id：写进去就完了，给不出 id（表引擎也不保证唯一）
        text, values = _split_write(db, sql, params, bind_key)
        _ch_execute(db, text, values, bind_key)
        return None

    if isinstance(sql, str):
        if backend == "postgresql":
            raise RuntimeError(
                "postgres 没有 last_insert_id；要 id 请自己写 "
                "'insert ... returning id' 再用 db.query_json 取值"
            )
        rows, last_id = _write_pool(db, bind_key).execute_id(sql, params)
        return t.cast("int | None", last_id)

    if not is_write(sql):
        raise TypeError("db.insert 只执行 insert 语句；查询请用 db.query_json")

    if backend == "postgresql":
        pk = _primary_key_of(sql)
        if pk is None:
            raise RuntimeError(
                "postgres 要自增 id 得知道主键列；这张表不是单列主键，"
                "请自己写 'insert ... returning id' 再用 db.query_json 取值"
            )
        stmt = t.cast("t.Any", sql).returning(pk)
        sql, params = _split(db, stmt, params, bind_key)
        body = _write_pool(db, bind_key).query_json(sql, params)
        rows = json.loads(body)
        return t.cast("int | None", rows[0][pk.key] if rows else None)

    sql, params = _split_write(db, sql, params, bind_key)
    _, last_id = _write_pool(db, bind_key).execute_id(sql, params)
    return t.cast("int | None", last_id)


def execute_many(
    db: Pbatis,
    sql: str | Statement,
    many: t.Iterable[t.Any],
    *,
    bind_key: str | None = None,
) -> int:
    """同一条语句跑多组参数，返回影响行数之和。

    整批在一个事务里：中途任何一条失败，前面写的全部回滚。

    给语句时 ``many`` 里每项要是 dict，一次编译、逐行取值：

    .. code-block:: python

        db.execute_many(
            sa.insert(Todo), [{"title": "a"}, {"title": "b"}, {"title": "c"}]
        )
    """
    backend = _dialect_of(db, bind_key)
    if backend == "clickhouse":
        # 没有事务可用，只能一条条发；行数照 CH 的口径累加
        total = 0
        if isinstance(sql, str):
            for one in many:
                total += _ch_execute(db, sql, one, bind_key)
            return total
        sql_text, rows = compile_write_many(backend, sql, many)
        for one in rows:
            total += _ch_execute(db, sql_text, one, bind_key)
        return total

    if isinstance(sql, str):
        return t.cast("int", _write_pool(db, bind_key).execute_many(sql, list(many)))

    sql_text, rows = compile_write_many(backend, sql, many)
    return t.cast("int", _write_pool(db, bind_key).execute_many(sql_text, rows))


def transaction(db: Pbatis, *, bind_key: str | None = None) -> _Tx:
    """开一个事务，返回可以 ``with`` 的句柄。

    .. code-block:: python

        with db.transaction() as tx:
            tx.execute(
                "update account set balance = balance - ? where id = ?", [100, 1]
            )
            tx.execute(
                "update account set balance = balance + ? where id = ?", [100, 2]
            )

    ``with`` 正常退出提交，抛异常回滚；忘写 ``with`` 也可以手动
    ``tx.commit()`` / ``tx.rollback()``，对象销毁时未结束的事务会自动回滚。
    """
    tx = _write_pool(db, bind_key).transaction()
    return _Tx(db, tx, bind_key)


class _Tx:
    """事务句柄：core 的 Transaction 外加一层 ``json_response`` 便利方法。

    里面的 ``execute`` / ``execute_many`` / ``query_json`` / ``query_count`` 同样既吃
    SQL 字符串也吃 ORM 语句。
    """

    __slots__ = ("_db", "_tx", "_bind_key")

    def __init__(self, db: Pbatis, tx: t.Any, bind_key: str | None) -> None:
        self._db = db
        self._tx = tx
        self._bind_key = bind_key

    def execute(self, sql: str | Statement, params: t.Any = None) -> int:
        sql, params = _split_write(self._db, sql, params, self._bind_key)
        return t.cast("int", self._tx.execute(sql, params))

    def insert(self, sql: str | Statement, params: t.Any = None) -> int | None:
        """事务里插入一行，返回自增主键（口径同 :func:`insert`）。"""
        backend = _engine_info(self._db.engines[self._bind_key])[1]
        if isinstance(sql, str):
            if backend == "postgresql":
                raise RuntimeError(
                    "postgres 没有 last_insert_id；要 id 请自己写 "
                    "'insert ... returning id' 再用 tx.query_json 取值"
                )
            _, last_id = self._tx.execute_id(sql, params)
            return t.cast("int | None", last_id)
        if backend == "postgresql":
            pk = _primary_key_of(sql)
            if pk is None:
                raise RuntimeError("postgres 要自增 id 得知道单列主键，这张表不满足")
            stmt = t.cast("t.Any", sql).returning(pk)
            sql, params = _split(self._db, stmt, params, self._bind_key)
            rows = json.loads(self._tx.query_json(sql, params))
            return t.cast("int | None", rows[0][pk.key] if rows else None)
        sql, params = _split_write(self._db, sql, params, self._bind_key)
        _, last_id = self._tx.execute_id(sql, params)
        return t.cast("int | None", last_id)

    def execute_many(self, sql: str | Statement, many: t.Iterable[t.Any]) -> int:
        if isinstance(sql, str):
            return t.cast("int", self._tx.execute_many(sql, list(many)))
        sql_text, rows = compile_write_many(
            _dialect_of(self._db, self._bind_key), sql, many
        )
        return t.cast("int", self._tx.execute_many(sql_text, rows))

    def query_json(
        self, sql: str | Statement, params: t.Any = None, *, fmt: str = "json"
    ) -> bytes:
        sql, params = _split(self._db, sql, params, self._bind_key)
        return t.cast("bytes", self._tx.query_json(sql, params, fmt=fmt))

    def query_count(self, sql: str | Statement, params: t.Any = None) -> int:
        sql, params = _split(self._db, sql, params, self._bind_key)
        return t.cast("int", self._tx.query_count(sql, params))

    def json_response(
        self, sql: str | Statement, params: t.Any = None, *, status_code: int = 200
    ) -> t.Any:
        from pboot.web import json_bytes_response

        return json_bytes_response(
            self.query_json(sql, params), status_code=status_code
        )

    def commit(self) -> None:
        self._tx.commit()

    def rollback(self) -> None:
        self._tx.rollback()

    @property
    def active(self) -> bool:
        """事务是否还没收尾。"""
        return t.cast("bool", self._tx.active)

    def __enter__(self) -> _Tx:
        self._tx.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: t.Any,
    ) -> bool:
        return t.cast("bool", self._tx.__exit__(exc_type, exc, tb))


def json_response(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    status_code: int = 200,
) -> t.Any:
    """查询并直接返回响应对象，视图里 ``return`` 就行。

    .. code-block:: python

        @app.get("/rows")
        def rows():
            return db.json_response("select id, name from todo order by id")
    """
    from pboot.web import json_bytes_response

    return json_bytes_response(
        query_json(db, sql, params, bind_key=bind_key), status_code=status_code
    )


def arrow_available(db: Pbatis, *, bind_key: str | None = None) -> bool:
    """这只库能不能出 Arrow（取决于 pbatis-core 版本与方言）。

    只做探测，不真的查：``ImportError``、没有 ``query_arrow``、内存库都算不行。
    前端可以先打一个 ``/capabilities`` 之类的端点问一句，再决定要不要走 Arrow。
    """
    from pbatis import core

    if not core.arrow_available():
        return False
    try:
        dsn = _engine_info(db.engines[bind_key])[0]
    except Exception:  # bind_key 没配、内存库：都不能出 Arrow
        return False
    # 方言能力位：sqlite / postgres / mysql / clickhouse 都是 True
    return bool(core.supports_arrow(dsn))


#: ``PBATIS_ARROW = "auto"`` 时会自动选 Arrow 的方言。
#:
#: 只有 ClickHouse 在这张表里：它自己就是列存，``FORMAT ArrowStream`` 只是换个写法，
#: 实测十万行比 JSON 快 46%、体积小 47%；其余方言要在 Rust 里逐行按列装箱，反而更慢
#: （PG 十万行慢 17%），所以 auto 不替它们做主。
AUTO_ARROW_DIALECTS = frozenset({"clickhouse"})

#: 配置里能用的人来说人话的别名。
_ARROW_MODE_ALIASES = {
    "off": "off",
    "false": "off",
    "0": "off",
    "no": "off",
    "auto": "auto",
    "on": "on",
    "true": "on",
    "1": "on",
    "yes": "on",
}


def _normalize_mode(value: t.Any) -> str:
    mode = _ARROW_MODE_ALIASES.get(str(value).strip().lower())
    if mode is None:
        raise ValueError(f"PBATIS_ARROW 只能是 off / auto / on，收到的是 {value!r}")
    return mode


def arrow_mode(*, bind_key: str | None = None) -> str:
    """读应用配置 ``PBATIS_ARROW``：``off`` / ``auto`` / ``on``。

    也支持按 bind_key 分域写：``PBATIS_ARROW = {"default": "off", "olap": "auto"}``。
    """
    try:
        from pboot import current_app
        from pboot import has_app_context
    except ImportError:  # pragma: no cover - 只装了 pboot.pbatis 的极端情况
        return "off"
    if not has_app_context():
        return "off"
    raw = current_app.config.get("PBATIS_ARROW", "off")
    if isinstance(raw, dict):
        key = bind_key or "default"
        raw = raw.get(key, raw.get("*", "off"))
    return _normalize_mode(raw)


def _pick_fmt(mode: str, dialect: str, available: bool, fmt: str | None) -> str:
    """决定这一次出 JSON 还是 Arrow（纯函数，方便单测）。

    优先级：视图显式要的 ``fmt`` > 配置 ``mode``。

    - ``fmt="json"`` 一定 JSON；``fmt="arrow"`` 在方言不支持时直接报错，
      不悄悄降级——那是调用方写错了。
    - ``mode="off"`` 走 JSON（默认，保持升级前后行为一致）。
    - ``mode="on"`` 能出 Arrow 就出，出不了退回 JSON。
    - ``mode="auto"`` 只在 :data:`AUTO_ARROW_DIALECTS` 上选 Arrow。
    """
    if fmt is not None:
        want = str(fmt).strip().lower()
        if want == "json":
            return "json"
        if want != "arrow":
            raise ValueError(f"fmt 只能是 'json' 或 'arrow'，收到的是 {fmt!r}")
        if not available:
            raise ValueError(
                f"{dialect or '这个方言'} 出不了 Arrow（pbatis-core 版本或方言不支持）"
            )
        return "arrow"
    if mode == "on":
        return "arrow" if available else "json"
    if mode == "auto":
        return "arrow" if available and dialect in AUTO_ARROW_DIALECTS else "json"
    return "json"


def _dialect_of(db: Pbatis, bind_key: str | None) -> str:
    try:
        return _engine_info(db.engines[bind_key])[1]
    except Exception:  # bind_key 没配：当作没有方言
        return ""


def rows_response(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    fmt: str | None = None,
    status_code: int = 200,
) -> t.Any:
    """一条 SQL 出去，是 JSON 还是 Arrow 由配置决定。

    默认 ``PBATIS_ARROW = "off"``，行为和以前一模一样。改成 ``"auto"`` 后，
    ClickHouse 这类「服务端自己就能出 Arrow」的库自动走 Arrow，其余库照旧 JSON；
    改成 ``"on"`` 则是能出就出。视图里想临时指定就传 ``fmt``：

    .. code-block:: python

        @app.get("/rows")
        def rows():
            return db.rows_response("select id, name from todo order by id")

        @app.get("/rows/debug")
        def rows_json():          # ?format=json 这种由视图自己接
            return db.rows_response(sql, fmt=request.args.get("format"))

    ``sql`` 也可以直接给 ORM 语句，一样吃这套配置::

        @app.get("/todos")
        def todos():
            return db.rows_response(select(Todo).order_by(Todo.id).limit(50))
    """
    sql, params = _split(db, sql, params, bind_key)
    dialect = _dialect_of(db, bind_key)
    chosen = _pick_fmt(
        arrow_mode(bind_key=bind_key),
        dialect,
        arrow_available(db, bind_key=bind_key),
        fmt,
    )
    if chosen == "arrow":
        return arrow_response(
            db, sql, params, bind_key=bind_key, status_code=status_code
        )
    return json_response(db, sql, params, bind_key=bind_key, status_code=status_code)


def query_arrow(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
    pool: bool | None = None,
) -> bytes:
    """查询并返回 Arrow IPC stream bytes（列式，前端用 Arrow JS 解）。

    默认复用与 :func:`query_json` 同一只连接池；``pool=False`` 时一次一条连接。
    ``sql`` 同样可以是 ORM 语句。
    """
    sql, params = _split(db, sql, params, bind_key)
    from pbatis import core

    dsn = _engine_info(db.engines[bind_key])[0]
    pooled, size = _pool_settings()
    if pool is not None:
        pooled = pool
    if pooled and core._poolable(dsn):
        native_pool = _pool_for(dsn, readonly, size)
        arrow = getattr(native_pool, "query_arrow", None)
        # 老扩展（<0.9）的池没有 query_arrow，退回单连接那条
        if arrow is not None:
            return t.cast("bytes", arrow(sql, params))
    return core.query_arrow(dsn, sql, params, readonly=readonly)


def arrow_response(
    db: Pbatis,
    sql: str | Statement,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    status_code: int = 200,
) -> t.Any:
    """查询并直接返回 Arrow 响应，前端 ``tableFromIPC(arrayBuffer)`` 解码。

    .. code-block:: python

        @app.get("/rows/arrow")
        def rows_arrow():
            return db.arrow_response("select id, name from todo order by id")
    """
    from pboot.web import arrow_bytes_response

    return arrow_bytes_response(
        query_arrow(db, sql, params, bind_key=bind_key),
        status_code=status_code,
    )
