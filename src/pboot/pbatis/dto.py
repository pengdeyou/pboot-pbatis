"""只读查询的行映射：把结果集直接装进轻量对象，不构造 ORM 实例。

实现以 :mod:`pbatis.dto` 为准（pbatis 1.2 起提供）；pbatis 还是旧版时退回本仓
自带的等价实现，所以 pboot-pbatis 不强制依赖新版本。

用法::

    from pboot.pbatis import dto

    @dto
    class UserOut:
        id: int
        name: str
        email: str

    rows = db.dtos(select(User.id, User.name, User.email), UserOut)
"""

from __future__ import annotations

try:  # pbatis >= 1.2
    from pbatis.dto import DTO
    from pbatis.dto import dto
    from pbatis.dto import map_rows
except ImportError:  # pragma: no cover - 旧版 pbatis
    from ._dto_compat import DTO  # type: ignore[assignment]
    from ._dto_compat import dto
    from ._dto_compat import map_rows  # type: ignore[assignment]

__all__ = ["DTO", "dto", "map_rows"]
