"""原生快通道：只读查询直出 JSON bytes，中间不建 Python 对象。

普通路径是 ``session.execute(...)`` → ``Row`` 对象 → 映射/dict → ``json.dumps``，
一条 6 万行的查询里绝大部分时间花在造对象和再序列化上。这里的做法是把整段
下沉到 ``pbatis-core``（Rust 扩展）：只给它 dsn、SQL 和参数，它把结果直接写成
JSON bytes 返回。

对上层来说差别只有返回值类型：:func:`query_json` 给 ``bytes``，
:func:`json_response` 给一个已经能直接返回的响应对象（走 RSGI 的
``response_json`` 终态，content-length 由服务端补）。

约束：

* **只读**。这条路没有事务、没有 flush，写语句会报错；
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
    "query_json",
    "query_count",
    "json_response",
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
    return url.render_as_string(hide_password=False)


def _core() -> t.Any:
    from pbatis import core

    return core


#: 池按 (dsn, readonly, max_size) 缓存；进程内共享，fork 后由扩展自己清空连接。
_POOLS: dict[tuple[str, bool, int], t.Any] = {}
_POOLS_LOCK = threading.Lock()


def _pool_settings() -> tuple[bool, int]:
    """从应用配置读池开关与大小，没有应用上下文就按默认（开、8 条）。"""
    try:
        from pboot import current_app, has_app_context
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
        return _pool_for(dsn, readonly, size).query_json(sql, params, fmt=fmt)
    return _core().query_json(dsn, sql, params, fmt=fmt, readonly=readonly)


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
        return _pool_for(dsn, readonly, size).query_count(sql, params)
    return _core().query_count(dsn, sql, params, readonly=readonly)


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