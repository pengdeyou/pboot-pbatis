"""流式取数：一次只把一批行交给 Python，避免把大结果集整块物化。

两种用法对应两种内存曲线：

- :func:`dtos` —— 结果集小（一页、几百行），一次拿全再映射；
- :func:`stream` —— 结果集大（导出、报表、批处理），按 ``batch`` 分批取，
  每批取完即可处理/丢弃。

两者都走 ``Result.partitions``，配合 ``yield_per`` 让驱动分次取行，而不是
先把整个结果缓冲进内存。
"""

from __future__ import annotations

import typing as t

from .dto import map_rows

__all__ = ["dtos", "stream"]

_T = t.TypeVar("_T")


def _execute(session: t.Any, statement: t.Any, batch: int | None) -> t.Any:
    """执行语句，尽量让驱动按批取行。"""
    if batch:
        try:
            statement = statement.execution_options(yield_per=batch)
        except (AttributeError, TypeError):
            pass

    return session.execute(statement)


def dtos(
    session: t.Any,
    statement: t.Any,
    dto_class: type[_T],
    *,
    batch: int | None = None,
) -> list[_T]:
    """执行查询并把所有行装进 ``dto_class``，返回列表。

    不分批时优先用 ``Session.dtos()``（pbatis 1.2 起提供）：它直接在连接上取值，
    不逐行构造 ``Row`` 再丢掉。旧版 pbatis 没有这个方法，退回
    ``execute().all()`` 再映射。
    """
    if batch is None:
        fast = getattr(session, "dtos", None)
        if fast is not None:
            return t.cast("list[_T]", fast(statement, dto_class))

    result = _execute(session, statement, batch)

    try:
        keys = tuple(result.keys())
        return t.cast("list[_T]", map_rows(dto_class, result.all(), keys))
    finally:
        result.close()


def stream(
    session: t.Any,
    statement: t.Any,
    dto_class: type[_T] | None = None,
    *,
    batch: int = 1000,
) -> t.Iterator[list[_T]]:
    """分批取行，每次产出一批。

    ``dto_class`` 为空时每批是原始行（元组）；给了就映射成该类的对象。
    每批处理完即释放，内存占用与 ``batch`` 成正比，与总行数无关。
    """
    result = _execute(session, statement, batch)

    try:
        keys = tuple(result.keys())

        for part in result.partitions(batch):
            if dto_class is None:
                yield list(part)
            else:
                yield t.cast("list[_T]", map_rows(dto_class, part, keys))
    finally:
        result.close()
