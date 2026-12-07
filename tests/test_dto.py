from __future__ import annotations

import typing as t
from dataclasses import FrozenInstanceError

import pbatis as sa
import pytest

from pboot.pbatis import dto
from pboot.pbatis import Pbatis
from pboot.pbatis.dto import map_rows


@dto
class Row:
    id: int
    title: str


@dto(frozen=True)
class FrozenRow:
    id: int
    title: str


class User:
    def __init__(self, id: int, title: str) -> None:
        self.id = id
        self.title = title


def test_dto_has_slots_and_no_dict() -> None:
    row = Row(1, "a")
    assert (row.id, row.title) == (1, "a")
    assert not hasattr(row, "__dict__")


def test_dto_to_dict_and_keys() -> None:
    # to_dict / keys / from_rows 是装饰器动态挂上去的，dataclass_transform
    # 只描述构造签名，这三处得单独放过
    row = Row(2, "b")
    assert row.to_dict() == {"id": 2, "title": "b"}  # type: ignore[attr-defined]
    assert Row.keys() == ("id", "title")  # type: ignore[attr-defined]


def test_dto_from_rows() -> None:
    rows = Row.from_rows([(1, "a"), (2, "b")])  # type: ignore[attr-defined]
    assert [(r.id, r.title) for r in rows] == [(1, "a"), (2, "b")]


def test_dto_frozen() -> None:
    row = FrozenRow(1, "a")
    with pytest.raises(FrozenInstanceError):
        row.title = "b"  # type: ignore[misc]


def test_dto_repr() -> None:
    assert repr(Row(3, "c")) == "Row(id=3, title='c')"


def test_map_rows_same_order_is_positional() -> None:
    rows = map_rows(Row, [(1, "a")], ["id", "title"])
    assert rows == [Row(1, "a")]


def test_map_rows_reorders_by_name() -> None:
    rows = map_rows(Row, [("a", 1)], ["title", "id"])
    assert rows == [Row(1, "a")]


def test_map_rows_contiguous_slice() -> None:
    rows = map_rows(Row, [("x", 1, "a", "y")], ["skip", "id", "title", "tail"])
    assert rows == [Row(1, "a")]


def test_map_rows_missing_column_raises() -> None:
    with pytest.raises(TypeError, match="title"):
        map_rows(Row, [(1,)], ["id"])


def _titles(count: int) -> list[str]:
    return [f"t{i}" for i in range(count)]


def test_dtos_returns_dto_list(app: t.Any, db: Pbatis, Todo: t.Any) -> None:
    with app.app_context():
        db.session.add_all([Todo(title=x) for x in _titles(5)])
        db.session.commit()

        rows = db.dtos(sa.select(Todo.id, Todo.title), Row)
        assert [r.title for r in rows] == _titles(5)
        assert not hasattr(rows[0], "__dict__")


def test_dtos_reordered_columns(app: t.Any, db: Pbatis, Todo: t.Any) -> None:
    with app.app_context():
        db.session.add(Todo(title="a"))
        db.session.commit()

        rows = db.dtos(sa.select(Todo.title, Todo.id), Row)
        assert rows[0].title == "a"


def test_dtos_extra_column_ignored_by_name(app: t.Any, db: Pbatis, Todo: t.Any) -> None:
    with app.app_context():
        db.session.add(Todo(title="a"))
        db.session.commit()

        rows = db.dtos(sa.select(Todo.id, Todo.title, Todo.id), Row)
        assert rows[0].id is not None


def test_stream_batches_and_counts(app: t.Any, db: Pbatis, Todo: t.Any) -> None:
    with app.app_context():
        db.session.add_all([Todo(title=x) for x in _titles(10)])
        db.session.commit()

        batches: list[t.Any] = list(db.stream(sa.select(Todo.id, Todo.title), batch=4))
        assert [len(b) for b in batches] == [4, 4, 2]
        assert len(batches[0][0]) == 2

        mapped = list(db.stream(sa.select(Todo.id, Todo.title), Row, batch=6))
        assert [len(b) for b in mapped] == [6, 4]
        assert isinstance(mapped[0][0], Row)


def test_stream_empty(app: t.Any, db: Pbatis, Todo: t.Any) -> None:
    with app.app_context():
        assert list(db.stream(sa.select(Todo.id), batch=3)) == []
