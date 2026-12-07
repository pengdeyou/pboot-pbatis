"""把 ORM 语句编译成「一条 SQL + 位置参数」，并缓存编译结果。

快通道（:func:`pboot.pbatis.fast.query_json` 等）的入口只认 SQL 字符串，因为 Rust
那边的边界就是「SQL 字符串 + 参数」。这个模块补上从 ``select(...)`` 到那个边界的
一步，让 ORM 写法也能吃到直出 JSON / Arrow 的收益；``insert`` / ``update`` /
``delete`` 走同一个函数，给 :func:`compile_write_many` 用（写与事务那条线）。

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
from collections import OrderedDict
from collections.abc import Mapping

__all__ = [
    "SUPPORTED_BACKENDS",
    "Statement",
    "cache_size",
    "clear_cache",
    "compile_prepared",
    "compile_statement",
    "compile_write_many",
    "is_write",
]


class Statement(t.Protocol):
    """能编成一条 SQL 的语句对象：``select(...)``、``update(...)``、``delete(...)``。"""

    def compile(self, *args: t.Any, **kwargs: t.Any) -> t.Any: ...

    def _generate_cache_key(self) -> t.Any: ...


#: 能走编译桥的方言。ClickHouse 只认 ``{name:Type}`` 命名参数、且类型得由调用方给，
#: 这一版不做。
SUPPORTED_BACKENDS = frozenset({"sqlite", "postgresql", "mysql", "clickhouse"})

_SUFFIX = re.compile(r"^(.*)_(\d+)$")

#: 缓存上限。超了一条一条挤掉最久没用的（LRU）：整表清空虽然更便宜，但会在语句种类
#: 一多的时候把命中率打到零，表现为偶发的 600µs 尖刺。
_LIMIT = 1024


class _Shape(t.NamedTuple):
    """一条语句编译后的形态：SQL 文本，加上「第 i 个占位符取第几个 bind 的什么」。"""

    sql: str
    #: ``(bind 下标, 展开偏移)``；偏移 ``-1`` 表示整取（``IN`` 展开时是列表里第 n 个）
    recipe: tuple[tuple[int, int], ...]
    nbinds: int
    #: 占位符名字，按 SQL 里的顺序（补默认值时要拿它对列）
    names: tuple[str, ...]
    #: 每个占位符的 ClickHouse 类型名（只有 clickhouse 用得上，别的方言留空）
    types: tuple[str, ...] = ()


_CACHE: OrderedDict[t.Any, _Shape] = OrderedDict()
#: 模板语句（没有自带值、靠每行的 dict 填）的编译结果：SQL + 占位符名字
_TEMPLATES: dict[t.Any, tuple[str, tuple[str, ...], tuple[str, ...]]] = {}
_DIALECTS: dict[str, t.Any] = {}
_LOCK = threading.Lock()


def is_write(stmt: t.Any) -> bool:
    """是不是写语句（``insert`` / ``update`` / ``delete``）。"""
    return bool(
        getattr(stmt, "is_insert", False)
        or getattr(stmt, "is_update", False)
        or getattr(stmt, "is_delete", False)
    )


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

    if backend in ("sqlite", "clickhouse"):
        # ClickHouse 借 sqlite 的 qmark 编译器出 ``?``，之后由 _ch_casts 改写成
        # ``{pN:Type}``；CH 没有原生方言包，这样比手写编译器省事也不会走偏。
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
        if not backend:
            # 方言名是从 engine 的 URL 里取的；取不到基本只有一种情形：不在应用上下文里
            raise RuntimeError(
                "拿不到这个库的方言（多半是不在应用上下文里，db.engines 读不到）；"
                "把调用放进 with app.app_context(): 再试，或直接写 SQL 字符串。"
            )
        raise NotImplementedError(
            f"{backend} 暂不支持把 ORM 语句编译进快通道；直接写 SQL 字符串即可。"
        )
    _DIALECTS[backend] = dialect
    return dialect


def _compile(
    stmt: Statement,
    backend: str,
    *,
    column_keys: t.Sequence[str] | None = None,
    for_executemany: bool = False,
) -> t.Any:
    """编一次。写语句一律按「executemany 风格」编：这样 PG 不会带上 ``RETURNING``。"""
    return stmt.compile(
        dialect=_dialect_for(backend),
        column_keys=list(column_keys) if column_keys is not None else None,
        for_executemany=for_executemany,
        compile_kwargs={"render_postcompile": True},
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


def _positions(binds: t.Sequence[t.Any]) -> tuple[dict[int, int], dict[str, int]]:
    """cache key 上的 bind 位置表：按对象身份一份，按名字一份。

    查询语句的编译产物直接复用 cache key 上的 bind 对象，身份就能对上；INSERT /
    UPDATE 的 values 会被编译器克隆一份，只剩 ``key`` 相同，所以还要一张按名字的表。
    """
    by_id = {id(bp): index for index, bp in enumerate(binds)}
    by_key = {bp.key: index for index, bp in enumerate(binds) if bp.key is not None}
    return by_id, by_key


def _position_of(
    bind: t.Any, positions: tuple[dict[int, int], dict[str, int]]
) -> int | None:
    by_id, by_key = positions
    found = by_id.get(id(bind))
    if found is not None:
        return found
    return by_key.get(bind.key)


# ── ClickHouse：占位符是 ``{name:Type}``，参数走服务端 param_xxx ──────────


def _ch_type(sa_type: t.Any) -> str:
    """SQLAlchemy 类型 → ClickHouse 参数类型名。

    只求「能把值解析进去、与列比较不报类型错」，不求精确对应列声明：整数给
    ``Int64``（负数也收），浮点/定点给 ``Float64``，时间给 ``DateTime64(6)``
    （毫秒微秒都吃得下），其余一律 ``String``——ClickHouse 会按它解析文本。
    """
    if sa_type is None:
        return "String"
    name = type(sa_type).__name__.lower()
    try:
        py = sa_type.python_type
    except (NotImplementedError, AttributeError):
        py = None
    if py is int or "int" in name:
        return "Int64"
    if py is float or "float" in name or "numeric" in name or "decimal" in name:
        return "Float64"
    if py is bool or "bool" in name:
        return "UInt8"
    if "datetime" in name:
        return "DateTime64(6)"
    if name == "date" or (py is not None and py.__name__ == "date"):
        return "Date"
    return "String"


def _ch_casts(sql: str, types: t.Sequence[str]) -> str:
    """把 qmark 的 ``?`` 换成 ``{pN:Type}``，跳过字符串字面量与注释里的问号。"""
    out: list[str] = []
    i = 0
    n = len(sql)
    slot = 0
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:  # 重复引号是转义
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i : j + 1])
            i = j + 1
            continue
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(sql[i:j])
            i = j
            continue
        if ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(sql[i:j])
            i = j
            continue
        if ch == "?":
            kind = types[slot] if slot < len(types) else "String"
            out.append(f"{{p{slot + 1}:{kind}}}")
            slot += 1
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _to_clickhouse(
    sql: str, values: t.Sequence[t.Any], types: t.Sequence[str]
) -> tuple[str, dict[str, t.Any]]:
    """``(qmark SQL, 位置值)`` → ``({pN:Type} SQL, 命名参数字典)``。"""
    return _ch_casts(sql, types), {f"p{i + 1}": v for i, v in enumerate(values)}


def _ch_types(compiled: t.Any, names: t.Sequence[str]) -> tuple[str, ...]:
    by_name = {name: bind for bind, name in getattr(compiled, "bind_names", {}).items()}
    return tuple(_ch_type(getattr(by_name.get(name), "type", None)) for name in names)


def _build(stmt: Statement, backend: str, cache_key: t.Any) -> _Shape | None:
    """编译一次，建配方并自检；建不出来就返回 ``None``（调用方退回现编现用）。"""
    compiled = _compile(stmt, backend, for_executemany=is_write(stmt))
    names = list(compiled.positiontup or ())
    binds = list(cache_key.bindparams)
    positions = _positions(binds)
    by_name = {name: bp for bp, name in compiled.bind_names.items()}

    recipe: list[tuple[int, int]] = []
    for name in names:
        bind = by_name.get(name)
        if bind is not None:
            pos = _position_of(bind, positions)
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
        pos = _position_of(parent, positions)
        if pos is None:
            return None
        recipe.append((pos, offset))

    shape = _Shape(
        str(compiled),
        tuple(recipe),
        len(binds),
        tuple(names),
        _ch_types(compiled, names) if backend == "clickhouse" else (),
    )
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
        while len(_CACHE) >= _LIMIT:
            _CACHE.popitem(last=False)
        _CACHE[key] = shape


def _store_template(
    key: t.Any, value: tuple[str, tuple[str, ...], tuple[str, ...]]
) -> None:
    with _LOCK:
        while len(_TEMPLATES) >= _LIMIT:
            # 形状缓存比模板缓存大一个量级也无所谓，这里只是别让它无限长
            _TEMPLATES.pop(next(iter(_TEMPLATES)))
        _TEMPLATES[key] = value


def _hit(key: t.Any) -> _Shape | None:
    """取缓存并把这条挪到队尾（LRU 的「最近用过」）。"""
    with _LOCK:
        shape = _CACHE.get(key)
        if shape is not None:
            _CACHE.move_to_end(key)
        return shape


def _provided(stmt: Statement) -> set[str]:
    """语句自己已经写明的列名（``insert(t).values(a=1)`` 里的 ``a``）。"""
    values = getattr(stmt, "_values", None)
    if isinstance(values, dict):
        # 声明式模型上键可能是 Column 对象，``str(Column)`` 会带表名前缀
        return {getattr(key, "key", None) or str(key) for key in values}
    return set()


def _apply_onupdate(stmt: Statement) -> Statement:
    """把 ``Column(onupdate=...)`` 补进 UPDATE 的取值里。

    SQLAlchemy 的 onupdate 是 ORM/Core 执行期做的事，编译桥自己拼 SQL 就得自己补，
    否则 ``updated_at`` 这类列在快通道上永远不动。已经在 ``values(...)`` 里显式写了的
    列不覆盖——显式值优先。
    """
    if type(stmt).__name__ != "Update":
        return stmt
    table = getattr(stmt, "table", None)
    if table is None:
        return stmt
    values = getattr(stmt, "_values", None) or {}
    # values(...) 的键既可能是列名字符串，也可能是列对象，统一摊成名字再比
    provided = {getattr(key, "key", key) for key in values}
    provided |= {getattr(key, "name", key) for key in values}
    extra: dict[t.Any, t.Any] = {}
    for column in table.columns:
        onupdate = column.onupdate
        if onupdate is None:
            continue
        if column.key in provided or column.name in provided:
            continue
        value = onupdate.arg if hasattr(onupdate, "arg") else onupdate
        # SQL 表达式（func.now() 这类）直接交给编译器渲染；只有真 Python 可调用才求值
        if callable(value) and not hasattr(value, "_compiler_dispatch"):
            # SQLAlchemy 把无参 callable 包成接 ctx 的 lambda，跟 default= 一样传 None
            value = value(None)
        extra[column] = value
    if not extra:
        return stmt
    # Protocol 上不声明 values()/returning()（只有 DML 才有），这里明确按任意可调用处理
    stmt_values = t.cast("t.Any", stmt).values
    return t.cast("Statement", stmt_values(extra))


def _columns_of(stmt: Statement) -> dict[str, t.Any]:
    table = getattr(stmt, "table", None)
    if table is None:
        return {}
    return {column.key: column for column in table.columns}


def _default_value(column: t.Any) -> t.Any:
    """取一列 Python 侧 ``default=`` 的值。

    标量直接用；可调用对象按「无参调用」试一次（``datetime.now``、``uuid4`` 这种都是
    0 参）。非要执行上下文的（``lambda ctx: ctx.get_current_parameters()``）直接报错，
    不猜一个可能错的值。
    """
    default = column.default
    if not default.is_callable:
        return default.arg
    try:
        return default.arg(None)
    except Exception as exc:  # pragma: no cover - 依赖用户写的默认值
        raise TypeError(
            f"{column.table.name}.{column.name} 的 Python 默认值要执行上下文，"
            "快通道不跑 session 的默认值机制；请显式给这个值，"
            "或把它改成 server_default。"
        ) from exc


def _default_plan(
    stmt: Statement, names: t.Sequence[str], provided: set[str]
) -> tuple[list[tuple[int, t.Any]], list[tuple[int, t.Any]]]:
    """哪些位置要补默认值：``(标量位置, 可调用位置)``。

    一次算好、每行复用——批量写里以前是每行重建一遍列表，1000 行要 2ms。
    """
    table = getattr(stmt, "table", None)
    if table is None or not getattr(stmt, "is_insert", False):
        return [], []
    columns = _columns_of(stmt)
    scalars: list[tuple[int, t.Any]] = []
    calls: list[tuple[int, t.Any]] = []
    for index, name in enumerate(names):
        if name in provided:
            continue
        column = columns.get(name)
        if column is None or column.default is None:
            continue
        if column.default.is_callable:
            calls.append((index, column))
        else:
            scalars.append((index, column.default.arg))
    return scalars, calls


def _fill_plan(
    values: list[t.Any],
    plan: tuple[list[tuple[int, t.Any]], list[tuple[int, t.Any]]],
) -> list[t.Any]:
    """按计划补值：只补还是 ``None`` 的位置（显式传 ``None`` 的列保持原样）。"""
    scalars, calls = plan
    for index, value in scalars:
        if values[index] is None:
            values[index] = value
    for index, column in calls:
        if values[index] is None:
            values[index] = _default_value(column)
    return values


def _fill_defaults(
    stmt: Statement,
    names: t.Sequence[str],
    values: list[t.Any],
    provided: set[str],
) -> list[t.Any]:
    """INSERT 里没写、又带 ``default=`` 的列，把值补进占位符。

    编译时这类列会被渲染成 ``?, NULL``：不补的话等于显式插了一堆 NULL。补的是
    「用户没写」的那些——显式传 ``None`` 的列尊重原样。
    """
    return _fill_plan(values, _default_plan(stmt, names, provided))


def _template(
    backend: str, stmt: Statement, keys: t.Iterable[str]
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """编出「只含给定列」的模板语句，返回 SQL 和占位符名字（按 SQL 顺序）。"""
    ordered = tuple(sorted(keys))
    cache_key = None
    try:
        generated = stmt._generate_cache_key()
        cache_key = None if generated is None else generated.key
    except Exception:  # 有 lambda 之类不可缓存的元素，现编现用
        cache_key = None

    key = None
    if cache_key is not None:
        key = (backend, cache_key, ordered)
        cached = _TEMPLATES.get(key)
        if cached is not None:
            return cached

    compiled = _compile(
        stmt,
        backend,
        column_keys=ordered if is_write(stmt) else None,
        for_executemany=True,
    )
    slots = tuple(compiled.positiontup or ())
    result = (
        str(compiled),
        slots,
        _ch_types(compiled, slots) if backend == "clickhouse" else (),
    )
    if key is not None:
        _store_template(key, result)
    return result


def compile_statement(
    backend: str, stmt: Statement, params: t.Any = None
) -> tuple[str, t.Any]:
    """``select(...)`` / ``insert(...)`` … → ``(SQL, 位置参数)``。

    ``params`` 一般不用给：值写在表达式里。给的是一份 dict 时按「模板 + 命名参数」
    处理，适合 ``insert(T)`` 这种没有自带值的语句。
    """
    stmt = _apply_onupdate(stmt)
    if not hasattr(stmt, "compile"):
        raise TypeError(
            "只接受 SQL 字符串或 pbatis 语句对象（select(...) 等），"
            f"收到的是 {type(stmt).__name__}"
        )
    if params is not None and not isinstance(params, Mapping):
        raise TypeError(
            "传了语句就别再顺序传参；要补值请用 dict（列名 → 值），"
            "或者把值写进表达式里（如 where(t.c.id == 7)）"
        )

    if params:
        sql, names, types = _template(backend, stmt, params.keys())
        columns = _columns_of(stmt)
        missing = [
            name
            for name in names
            if name not in params
            and (columns.get(name) is None or columns[name].default is None)
        ]
        if missing:
            raise TypeError(f"这条语句还要 {missing} 这几个参数，params 里没有")
        values = [params[name] if name in params else None for name in names]
        filled = _fill_defaults(stmt, names, values, set(params))
        if backend == "clickhouse":
            return _to_clickhouse(sql, filled, types)
        return sql, filled

    cache_key = None
    try:
        cache_key = stmt._generate_cache_key()
    except Exception:  # 有 lambda/不可缓存元素时这里会抛，退回现编现用
        cache_key = None

    if cache_key is not None:
        key = _key(backend, cache_key)
        if key is not None:
            shape = _hit(key)
            if shape is None:
                shape = _build(stmt, backend, cache_key)
                if shape is not None:
                    _store(key, shape)
            if shape is not None:
                cached = _values(cache_key, shape)
                if cached is not None:
                    filled = _fill_defaults(stmt, shape.names, cached, _provided(stmt))
                    if backend == "clickhouse":
                        return _to_clickhouse(shape.sql, filled, shape.types)
                    return shape.sql, filled

    compiled = _compile(stmt, backend, for_executemany=is_write(stmt))
    slots = list(compiled.positiontup or ())
    bound = compiled.construct_params()
    fresh = [bound[name] for name in slots]
    filled = _fill_defaults(stmt, slots, fresh, _provided(stmt))
    if backend == "clickhouse":
        return _to_clickhouse(str(compiled), filled, _ch_types(compiled, slots))
    return str(compiled), filled


def compile_prepared(
    backend: str, stmt: Statement
) -> tuple[str, tuple[str, ...], dict[str, t.Any], frozenset[str]]:
    """把一条**查询**编成可复用的模板：``(SQL, 占位符名, 已定值, 动态参数名)``。

    和 :func:`compile_statement` 的区别是「值从哪来」：这里把编译期就能定的值
    （字面量、``literal_column``）固定下来，只留 ``bindparam(...)`` 那几个每次传。
    这样调用方可以拿着同一份 SQL 反复跑，既不用重新构造语句，也不用重新编译。
    """
    if not hasattr(stmt, "compile"):
        raise TypeError(
            f"prepare 只接受语句对象（select(...)），收到的是 {type(stmt).__name__}"
        )
    if is_write(stmt):
        raise TypeError(
            "prepare 只用于查询；写语句请用 db.execute / "
            "db.execute_many（编译同样有缓存）"
        )

    compiled = _compile(stmt, backend)
    names = tuple(compiled.positiontup or ())
    # 没有值、等调用方每次给的，就是动态参数。别去看 stmt._bindparams：这个分叉里
    # 语句对象不挂它，编译产物的 bind_names 才是权威。
    dynamic = frozenset(
        name
        for bind, name in getattr(compiled, "bind_names", {}).items()
        if getattr(bind, "required", False)
    )
    # bindparam 的那几个先塞个哨兵，好让编译器把其余的值算出来
    sentinel = object()
    try:
        params = compiled.construct_params({name: sentinel for name in dynamic})
    except Exception as exc:
        raise TypeError(
            "这条语句有占位符既没有值、也不是 bindparam(...)；"
            "要每次传的字段请写成 bindparam(名字)"
        ) from exc
    baked = {name: params[name] for name in names if name not in dynamic}
    sql = str(compiled)
    if backend == "clickhouse":
        # CH 要的占位符不是 ``?``，prepare 出去的 SQL 得先改写好
        sql = _ch_casts(sql, _ch_types(compiled, names))
    return sql, names, baked, dynamic


def compile_write_many(
    backend: str, stmt: Statement, rows: t.Iterable[t.Mapping[str, t.Any]]
) -> tuple[str, list[t.Any]]:
    """``insert(T)`` + 一串 dict → ``(SQL, 每行的位置参数)``，一次编译。

    每行都要给齐语句要的占位符；缺了直接报错，别让某个参数悄悄绑成 NULL。
    """
    if not hasattr(stmt, "compile"):
        raise TypeError(
            "只接受 pbatis 语句对象（insert(...) / update(...) / delete(...)），"
            f"收到的是 {type(stmt).__name__}"
        )
    if not is_write(stmt):
        raise TypeError(
            "这条路只执行写语句；查询请用 query_json / query_count / rows_response"
        )

    batch = list(rows)
    if not batch:
        raise ValueError("many 是空的，没有要写的东西")
    if not isinstance(batch[0], Mapping):
        raise TypeError("给语句时 many 里每一项都要是 dict（列名 → 值）")

    keys = set(batch[0])
    sql, names, types = _template(backend, stmt, keys)
    if backend == "clickhouse":
        sql = _ch_casts(sql, types)
    columns = _columns_of(stmt)
    plan = _default_plan(stmt, names, _provided(stmt))
    out: list[t.Any] = []
    for row in batch:
        missing = [
            name
            for name in names
            if name not in row
            and (columns.get(name) is None or columns[name].default is None)
        ]
        if missing:
            raise TypeError(f"这一行少了 {missing} 这几个参数：{row!r}")
        values = [row[name] if name in row else None for name in names]
        filled = _fill_plan(values, plan)
        if backend == "clickhouse":
            # CH 只认命名参数：位置值换成 {"p1": …}，类型在 SQL 里写死
            ch_row: dict[str, t.Any] = {f"p{i + 1}": v for i, v in enumerate(filled)}
            out.append(ch_row)
        else:
            out.append(filled)
    return sql, out


def clear_cache() -> None:
    """清空编译缓存（测试收尾或改了语句构造方式时用）。"""
    with _LOCK:
        _CACHE.clear()
        _TEMPLATES.clear()


def cache_size() -> int:
    """当前缓存了多少种语句形态。"""
    return len(_CACHE)
