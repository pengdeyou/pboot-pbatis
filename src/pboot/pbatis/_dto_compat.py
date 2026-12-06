"""只读查询的行映射（本地实现，pbatis < 1.2 时的后备）。

正式实现已经上移到 :mod:`pbatis.dto`，这里保留一份等价实现，让 pboot-pbatis
能在旧版 pbatis 上照常工作。

ORM 实例为了支持脏检查、identity map 与关系加载，每行都要建一套状态对象。
报表、列表、导出这类只读查询用不到这些，把它们映射成 ``__slots__`` 的普通对象
就够了，行成本能从微秒级降到亚微秒级。

用法::

    from pboot.pbatis import dto

    @dto
    class UserOut:
        id: int
        name: str
        email: str

    rows = db.dtos(select(User.id, User.name, User.email), UserOut)

字段顺序默认按查询列的先后位置赋值；列名与字段名一致但顺序不同，会按名字重排；
缺列或多列直接报错，不静默留空。
"""

from __future__ import annotations

import dataclasses
import typing as t

__all__ = ["DTO", "dto", "map_rows"]

_T = t.TypeVar("_T", bound="DTO")


class DTO:
    """``@dto`` 生成的类的基类，提供 ``from_rows`` / ``to_dict``。

    一般不直接继承它，用装饰器就行::

        @dto
        class Row:
            id: int
    """

    __slots__ = ()

    #: 由装饰器填入的字段名（声明顺序）
    _dto_fields: t.ClassVar[tuple[str, ...]] = ()

    @classmethod
    def from_row(cls: t.Type[_T], row: t.Sequence[t.Any]) -> _T:
        """按字段声明顺序，从一行元组构造。"""
        return cls(*row)

    @classmethod
    def from_rows(
        cls: t.Type[_T], rows: t.Iterable[t.Sequence[t.Any]]
    ) -> list[_T]:
        """批量构造，返回列表。"""
        return [cls(*row) for row in rows]

    def to_dict(self) -> dict[str, t.Any]:
        """转成字典（``__slots__`` 类没有 ``__dict__``，所以显式取）。"""
        return {name: getattr(self, name) for name in self._dto_fields}

    @classmethod
    def keys(cls) -> tuple[str, ...]:
        """字段名，按声明顺序。"""
        return cls._dto_fields

    def __repr__(self) -> str:
        body = ", ".join(f"{n}={getattr(self, n)!r}" for n in self._dto_fields)
        return f"{type(self).__name__}({body})"


def dto(
    cls: type | None = None,
    /,
    *,
    frozen: bool = False,
    kw_only: bool = False,
) -> t.Any:
    """把一个普通类变成只读行对象：``__slots__`` + 位置参数 ``__init__``。

    等价于 ``dataclasses.dataclass(slots=True)`` 再挂上 ``DTO`` 的几个方法，
    区别只是省掉一层继承：类本身不带 ORM 基类，也不进 metadata。
    """

    def wrap(target: type) -> type:
        built = dataclasses.dataclass(  # type: ignore[call-overload]
            target, slots=True, frozen=frozen, kw_only=kw_only
        )
        fields = tuple(f.name for f in dataclasses.fields(built))
        built._dto_fields = fields
        built.DTO = DTO  # type: ignore[attr-defined]
        built.from_row = classmethod(DTO.from_row.__func__)  # type: ignore[attr-defined]
        built.from_rows = classmethod(DTO.from_rows.__func__)  # type: ignore[attr-defined]
        built.to_dict = DTO.to_dict  # type: ignore[attr-defined]
        built.keys = classmethod(DTO.keys.__func__)  # type: ignore[attr-defined]
        built.__repr__ = DTO.__repr__  # type: ignore[attr-defined]
        return built

    if cls is None:
        return wrap
    return wrap(cls)


def map_rows(
    dto_class: type[_T],
    rows: t.Iterable[t.Sequence[t.Any]],
    keys: t.Sequence[str],
) -> list[_T]:
    """按结果集列名把行装进 ``dto_class``。

    列名与字段名完全同序时走位置解包（最快），否则按名字重排；有字段在结果集里
    找不到就抛 ``TypeError``——静默补 ``None`` 只会让 bug 跑到更远的地方。
    """
    fields = dto_class._dto_fields  # type: ignore[attr-defined]
    mapping = tuple(keys)

    if mapping[: len(fields)] == fields and len(mapping) == len(fields):
        return [dto_class(*row) for row in rows]

    if set(fields) - set(mapping):
        missing = ", ".join(sorted(set(fields) - set(mapping)))
        raise TypeError(
            f"{dto_class.__name__} 需要列 {missing}，但查询只返回 {', '.join(mapping)}"
        )

    index = tuple(mapping.index(name) for name in fields)
    contiguous = index == tuple(range(index[0], index[0] + len(fields)))
    if contiguous:
        start, end = index[0], index[0] + len(fields)
        return [dto_class(*row[start:end]) for row in rows]

    return [dto_class(*(row[i] for i in index)) for row in rows]