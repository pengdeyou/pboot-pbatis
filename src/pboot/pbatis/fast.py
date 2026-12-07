"""原生快通道：查询直出 JSON bytes，写与事务也走同一条路。

普通路径是 ``session.execute(...)`` → ``Row`` 对象 → 映射/dict → ``json.dumps``，
一条 6 万行的查询里绝大部分时间花在造对象和再序列化上。这里的做法是把整段
下沉到 ``pbatis-core``（Rust 扩展）：只给它 dsn、SQL 和参数，它把结果直接写成
JSON bytes 返回。

对上层来说差别只有返回值类型：:func:`query_json` 给 ``bytes``，
:func:`json_response` 给一个已经能直接返回的响应对象（走 RSGI 的
``response_json`` 终态，content-length 由服务端补）。

写与事务：

* :func:`execute` 发单条写语句，返回影响行数；
* :func:`execute_many` 同一语句跑多组参数，整体一个事务；
* :func:`transaction` 借一条连接开事务，``with`` 块正常结束提交、抛异常回滚。
  事务里可以接着执行写和查询，看到的都是自己未提交的数据。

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

import threading
import typing as t

from .extension import Pbatis

__all__ = [
    "native_available",
    "arrow_available",
    "query_json",
    "query_arrow",
    "query_count",
    "execute",
    "execute_many",
    "transaction",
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


#: 池按 (dsn, readonly, max_size) 缓存；读写各一只，进程内共享，
#: fork 后由扩展自己清空连接。
_POOLS: dict[tuple[str, bool, int], t.Any] = {}
_POOLS_LOCK = threading.Lock()


def _pool_settings() -> tuple[bool, int]:
    """从应用配置读池开关与大小，没有应用上下文就按默认（开、8 条）。"""
    try:
        from pboot import current_app
        from pboot import has_app_context
    except ImportError:  # pragma: no cover - 只装了 pboot.pbatis 的极端情况
        return True, 8
    if not has_app_context():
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
    sql: str,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
    fmt: str = "json",
    pool: bool | None = None,
) -> bytes:
    """执行只读查询，返回 JSON bytes（``fmt="ndjson"`` 时每行一个对象）。

    默认走连接池：同一 dsn 的连接复用，小查询省掉每次建连的开销。
    ``pool=False`` 或配置 ``PBATIS_FAST_POOL = False`` 时，一次查询一条连接。
    """
    dsn = _dsn_of(db.engines[bind_key])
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


def query_count(
    db: Pbatis,
    sql: str,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
) -> int:
    """只要行数，不把结果带回 Python。走同一条池。"""
    dsn = _dsn_of(db.engines[bind_key])
    pooled, size = _pool_settings()
    if pooled:
        pool_ = _pool_for(dsn, readonly, size)
        return t.cast("int", pool_.query_count(sql, params))
    return t.cast("int", _core().query_count(dsn, sql, params, readonly=readonly))


def _write_pool(db: Pbatis, bind_key: str | None) -> t.Any:
    dsn = _dsn_of(db.engines[bind_key])
    _pooled, size = _pool_settings()
    return _pool_for(dsn, False, size)


def execute(
    db: Pbatis, sql: str, params: t.Any = None, *, bind_key: str | None = None
) -> int:
    """执行一条写语句（INSERT / UPDATE / DELETE / DDL），返回影响行数。

    DDL 返回 0。跑在读写池上，自动提交；要成组提交请用 :func:`transaction`。

    .. code-block:: python

        n = db.execute("update todo set done = 1 where id = ?", [7])
    """
    return t.cast("int", _write_pool(db, bind_key).execute(sql, params))


def execute_many(
    db: Pbatis, sql: str, many: t.Iterable[t.Any], *, bind_key: str | None = None
) -> int:
    """同一条语句跑多组参数，返回影响行数之和。

    整批在一个事务里：中途任何一条失败，前面写的全部回滚。
    """
    pool_ = _write_pool(db, bind_key)
    return t.cast("int", pool_.execute_many(sql, list(many)))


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
    return _Tx(tx, bind_key)


class _Tx:
    """事务句柄：core 的 Transaction 外加一层 ``json_response`` 便利方法。"""

    __slots__ = ("_tx", "_bind_key")

    def __init__(self, tx: t.Any, bind_key: str | None) -> None:
        self._tx = tx
        self._bind_key = bind_key

    def execute(self, sql: str, params: t.Any = None) -> int:
        return t.cast("int", self._tx.execute(sql, params))

    def execute_many(self, sql: str, many: t.Iterable[t.Any]) -> int:
        return t.cast("int", self._tx.execute_many(sql, list(many)))

    def query_json(self, sql: str, params: t.Any = None, *, fmt: str = "json") -> bytes:
        return t.cast("bytes", self._tx.query_json(sql, params, fmt=fmt))

    def query_count(self, sql: str, params: t.Any = None) -> int:
        return t.cast("int", self._tx.query_count(sql, params))

    def json_response(
        self, sql: str, params: t.Any = None, *, status_code: int = 200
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
    sql: str,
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
        dsn = _dsn_of(db.engines[bind_key])
    except Exception:  # bind_key 没配、内存库：都不能出 Arrow
        return False
    # 方言能力位（sqlite / postgres / mysql 都是 True，clickhouse 是 False）
    return bool(core.supports_arrow(dsn))


def query_arrow(
    db: Pbatis,
    sql: str,
    params: t.Any = None,
    *,
    bind_key: str | None = None,
    readonly: bool = True,
    pool: bool | None = None,
) -> bytes:
    """查询并返回 Arrow IPC stream bytes（列式，前端用 Arrow JS 解）。

    默认复用与 :func:`query_json` 同一只连接池；``pool=False`` 时一次一条连接。
    """
    from pbatis import core

    dsn = _dsn_of(db.engines[bind_key])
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
    sql: str,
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
