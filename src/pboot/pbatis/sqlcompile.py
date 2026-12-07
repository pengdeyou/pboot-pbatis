"""把 ORM 语句编译成「一条 SQL + 位置参数」，并缓存编译结果。

快通道（:func:`pboot.pbatis.fast.query_json` 等）的入口只认 SQL 字符串，因为 Rust
那边的边界就是「SQL 字符串 + 参数」。这个模块补上从 ``select(...)`` 到那个边界的
一步，让 ORM 写法也能吃到直出 JSON / Arrow 的收益。

不查一次编一次，是因为 ``select(...).compile()`` 在一条小语句上实测就要 500µs 上下，
比一次池化查询本身还贵。所以这里缓存的是**结构**：SQL 文本 + 一张「参数取值配方」，
缓存键用语句自己的 ``_generate_cache_key()``，命中之后取值只要几微秒。

配方怎么来的：编译产物的 ``positiontup`` 是「SQL 里占位符的顺序」，cache key 上挂的
``bindparams`` 是「编译器遍历到的 bind 对象顺序」，两者是同一批对象（实测身份相同），
所以按对象身份建一次映射，后续调用就能直接从 cache key 上取新值，不再编译。映射建好
之后立刻用 ``construct_params()`` 对一遍，对不上就不缓存、退回现编现用——正确优先。
"""

from __future__ import annotations

import re
import threading
import typing as t

__all__ = [
    "SUPPORTED_BACKENDS",
    "Statement",
    "cache_size",
    "clear_cache",
    "compile_statement",
]


class Statement(t.Protocol):
    """能编成一条 SQL 的语句对象：``select(...)``、``update(...)``、``delete(...)``。"""

    def compile(self, *args: t.Any, **kwargs: t.Any) -> t.Any: ...

    def _generate_cache_key(self) -> t.Any: ...


#: 能走编译桥的方言。ClickHouse 只认 ``{name:Type}`` 命名参数、且类型得由调用方给，
#: 这一版不做。
SUPPORTED_BACKENDS = frozenset({"sqlite", "postgresql", "mysql"})

_SUFFIX = re.compile(r"^(.*)_(\d+)$")

#: 缓存上限。超了整表清空，比 LRU 便宜，也避免有人拿动态拼接的语句把内存吃掉。
_LIMIT = 1024


class _Shape(t.NamedTuple):
    """一条语句编译后的形态：SQL 文本，加上「第 i 个占位符取第几个 bind 的什么」。"""

    sql: str
    #: ``(bind 下标, 展开偏移)``；偏移 ``-1`` 表示整取（``IN`` 展开时是列表里第 n 个）
    recipe: tuple[tuple[int, int], ...]
    nbinds: int


_CACHE: dict[t.Any, _Shape] = {}
_DIALECTS: dict[str, t.Any] = {}
_LOCK = threading.Lock()


def _dialect_for(backend: str) -> t.Any:
    """每种方言备一只「只为编译」的 dialect，参数风格对齐 pbatis-core 的驱动。

    - sqlite 用 qmark（rusqlite 就是 ``?``）；
    - mysql 也改成 qmark（mysql_async 只认 ``?``，默认的 ``format`` 是 ``%s``）；
    - postgresql 借 asyncpg 的编译器直接出 ``$1``（tokio-postgres 只认这个），
      同时把 bind cast 关掉：让服务端按列推断类型，别让 ``$1::INTEGER`` 把一个
      BIGINT 的值悄悄窄化成 32 位。
    """
    dialect: t.Any = _DIALECTS.get(backend)
    if dialect is not None:
        return dialect

    from pbatis.dialects import mysql
    from pbatis.dialects import postgresql
    from pbatis.dialects import sqlite

    if backend == "sqlite":
        dialect = sqlite.dialect()
    elif backend == "mysql":
        dialect = mysql.dialect()
        dialect.paramstyle = "qmark"
    elif backend == "postgresql":
        dialect = t.cast("t.Any", postgresql.asyncpg.dialect())  # type: ignore[no-untyped-call]
        dialect.statement_compiler = type(
            "_NoCastCompiler",
            (dialect.statement_compiler,),
            {"render_bind_cast": lambda self, type_, dbapi_type, sqltext: sqltext},
        )
    else:
        raise NotImplementedError(
            f"{backend or '这个方言'} 暂不支持把 ORM 语句编译进快通道；"
            "直接写 SQL 字符串即可（ClickHouse 还要用 dict 传命名参数）。"
        )
    _DIALECTS[backend] = dialect
    return dialect


def _compile(stmt: Statement, backend: str) -> t.Any:
    return stmt.compile(
        dialect=_dialect_for(backend), compile_kwargs={"render_postcompile": True}
    )


def _verify(
    recipe: tuple[tuple[int, int], ...],
    binds: list[t.Any],
    names: list[str],
    expected: dict[str, t.Any],
) -> bool:
    """映射到底对不对：拿 cache key 上的值按配方排一遍，和编译器自己给的比。"""
    values = [bp.effective_value for bp in binds]
    for (pos, offset), name in zip(recipe, names, strict=False):
        try:
            value = values[pos] if offset < 0 else values[pos][offset]
            if value != expected[name]:
                return False
        except Exception:  # 取值本身出错（比如自定义类型重载了比较）
            return False
    return True


def _build(stmt: Statement, backend: str, cache_key: t.Any) -> _Shape | None:
    """编译一次，建配方并自检；建不出来就返回 ``None``（调用方退回现编现用）。"""
    compiled = _compile(stmt, backend)
    names = list(compiled.positiontup or ())
    binds = list(cache_key.bindparams)
    positions = {id(bp): i for i, bp in enumerate(binds)}
    by_name = {name: bp for bp, name in compiled.bind_names.items()}

    recipe: list[tuple[int, int]] = []
    for name in names:
        bind = by_name.get(name)
        if bind is not None:
            pos = positions.get(id(bind))
            if pos is None:
                return None
            recipe.append((pos, -1))
            continue
        # 没直接命中，只可能是 ``IN`` 展开出来的 ``id_1_2`` 这种
        match = _SUFFIX.match(name)
        if match is None:
            return None
        parent = by_name.get(match.group(1))
        offset = int(match.group(2)) - 1
        if parent is None or not parent.expanding or offset < 0:
            return None
        pos = positions.get(id(parent))
        if pos is None:
            return None
        recipe.append((pos, offset))

    shape = _Shape(str(compiled), tuple(recipe), len(binds))
    if not _verify(shape.recipe, binds, names, compiled.construct_params()):
        return None
    return shape


def _key(backend: str, cache_key: t.Any) -> t.Any:
    """缓存键：语句结构 + ``IN`` 的元素个数（后者不进 cache key，得自己补）。"""
    lengths = []
    for bind in cache_key.bindparams:
        if bind.expanding:
            try:
                lengths.append(len(bind.value))
            except TypeError:
                return None
    key = (backend, cache_key.key, len(cache_key.bindparams), tuple(lengths))
    try:
        hash(key)
    except TypeError:  # 语句里有不可哈希的元素，别缓存
        return None
    return key


def _values(cache_key: t.Any, shape: _Shape) -> list[t.Any] | None:
    values = [bp.effective_value for bp in cache_key.bindparams]
    if len(values) != shape.nbinds:
        return None
    out: list[t.Any] = []
    for pos, offset in shape.recipe:
        if offset < 0:
            out.append(values[pos])
        else:
            try:
                out.append(values[pos][offset])
            except (IndexError, TypeError):
                return None
    return out


def _store(key: t.Any, shape: _Shape) -> None:
    with _LOCK:
        if len(_CACHE) >= _LIMIT:
            _CACHE.clear()
        _CACHE[key] = shape


def compile_statement(
    backend: str, stmt: Statement, params: t.Any = None
) -> tuple[str, t.Any]:
    """``select(...)`` → ``(SQL, 位置参数)``。

    ``params`` 只为了在谁把值又传了一遍时给一句人话——ORM 语句的值写在表达式里。
    """
    if params:
        raise TypeError(
            "传了 ORM 语句就不要再传 params，值直接写在表达式里"
            "（如 where(t.c.id == 7)）"
        )
    if not hasattr(stmt, "compile"):
        raise TypeError(
            "只接受 SQL 字符串或 pbatis 语句对象（select(...) 等），"
            f"收到的是 {type(stmt).__name__}"
        )

    cache_key = None
    try:
        cache_key = stmt._generate_cache_key()
    except Exception:  # 有 lambda/不可缓存元素时这里会抛，退回现编现用
        cache_key = None

    if cache_key is not None:
        key = _key(backend, cache_key)
        if key is not None:
            shape = _CACHE.get(key)
            if shape is None:
                shape = _build(stmt, backend, cache_key)
                if shape is not None:
                    _store(key, shape)
            if shape is not None:
                values = _values(cache_key, shape)
                if values is not None:
                    return shape.sql, values

    compiled = _compile(stmt, backend)
    names = list(compiled.positiontup or ())
    values = compiled.construct_params()
    return str(compiled), [values[name] for name in names]


def clear_cache() -> None:
    """清空编译缓存（测试收尾或改了语句构造方式时用）。"""
    with _LOCK:
        _CACHE.clear()


def cache_size() -> int:
    """当前缓存了多少种语句形态。"""
    return len(_CACHE)
