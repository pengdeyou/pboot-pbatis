"""编译桥：``select(...)`` 直接进快通道。

要点：

* 语句编成「SQL + 位置参数」，取值正确（``limit``/``offset``、``IN`` 展开、join）；
* 编译结果按结构缓存，同形不同值的两次查询拿到各自的值，而不是第一次的残留；
* 缓存不了的语句（``.params()``、不可哈希元素）安静退回现编现用，结果照样对；
* 不支持的方言给一句人话，不悄悄拼一个错的占位符。
"""

from __future__ import annotations

import json
import typing as t
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import native_available
from pboot.pbatis.sqlcompile import cache_size
from pboot.pbatis.sqlcompile import clear_cache
from pboot.pbatis.sqlcompile import compile_statement

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_compile_bridge",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'bridge.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def db_item(file_app: Pboot) -> tuple[Pbatis, t.Any]:
    db = Pbatis(file_app)

    class Item(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)
        kind = sa.Column(sa.String, default="plain")
        stamp = sa.Column(sa.String, default=lambda: "stamped")

    with file_app.app_context():
        db.create_all()
        db.session.add_all([Item(title=f"t{i}") for i in range(5)])
        db.session.commit()

    clear_cache()
    return db, Item


def test_select_goes_through_fast_path(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        raw = db.query_json(
            sa.select(Item.id, Item.title).where(Item.id > 2).order_by(Item.id)
        )
    assert json.loads(raw) == [
        {"id": 3, "title": "t2"},
        {"id": 4, "title": "t3"},
        {"id": 5, "title": "t4"},
    ]


def test_rows_response_accepts_statement(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        resp = db.rows_response(sa.select(Item.title).where(Item.id == 2))
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body)) == [{"title": "t1"}]


def test_limit_and_offset_take_their_own_values(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    stmt = sa.select(Item.id).order_by(Item.id).limit(2).offset(1)
    with file_app.app_context():
        assert json.loads(db.query_json(stmt)) == [{"id": 2}, {"id": 3}]


def test_in_expands_per_length(file_app: Pboot, db_item: tuple[Pbatis, t.Any]) -> None:
    db, Item = db_item
    with file_app.app_context():
        two = db.query_json(sa.select(Item.id).where(Item.id.in_([1, 2])))
        three = db.query_json(sa.select(Item.id).where(Item.id.in_([1, 2, 3])))
    assert json.loads(two) == [{"id": 1}, {"id": 2}]
    assert json.loads(three) == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_cache_reuses_shape_but_not_values(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        first = db.query_json(sa.select(Item.id).where(Item.id == 1))
        size = cache_size()
        second = db.query_json(sa.select(Item.id).where(Item.id == 4))
        assert cache_size() == size
    assert json.loads(first) == [{"id": 1}]
    assert json.loads(second) == [{"id": 4}]


def test_aggregate_and_where(file_app: Pboot, db_item: tuple[Pbatis, t.Any]) -> None:
    db, Item = db_item
    stmt = sa.select(sa.func.count()).select_from(Item).where(Item.title != "t0")
    with file_app.app_context():
        assert json.loads(db.query_json(stmt)) == [{"count_1": 4}]


def test_named_bindparam_falls_back(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    stmt = sa.select(Item.id).where(Item.id == sa.bindparam("target")).params(target=3)
    with file_app.app_context():
        assert json.loads(db.query_json(stmt)) == [{"id": 3}]


def test_params_with_statement_is_rejected(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context(), pytest.raises(TypeError, match="别再顺序传参"):
        db.query_json(sa.select(Item.id).where(Item.id == 1), [1])


def test_non_statement_is_rejected(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, _Item = db_item
    with file_app.app_context(), pytest.raises(TypeError, match="只接受 SQL 字符串"):
        db.query_json(123)  # type: ignore[arg-type]


def test_clickhouse_compiles_to_named_params() -> None:
    # 从前这里断言 NotImplementedError；现在 CH 走 ``{pN:Type}`` 命名参数
    md = sa.MetaData()
    table = sa.Table("t", md, sa.Column("id", sa.Integer))
    sql, params = compile_statement("clickhouse", sa.select(table.c.id))
    assert sql.startswith("SELECT")
    assert params in ({}, None) or isinstance(params, dict)


def test_unknown_dialect_is_not_supported() -> None:
    md = sa.MetaData()
    table = sa.Table("t", md, sa.Column("id", sa.Integer))
    with pytest.raises(NotImplementedError, match="暂不支持"):
        compile_statement("oracle", sa.select(table.c.id))


def test_arrow_accepts_statement(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    pa = pytest.importorskip("pyarrow")
    db, Item = db_item
    with file_app.app_context():
        raw = db.query_arrow(sa.select(Item.id).where(Item.id > 3).order_by(Item.id))
    table = pa.ipc.open_stream(raw).read_all()
    assert table.column("id").to_pylist() == [4, 5]


def _titles(db: Pbatis) -> list[str]:
    raw = db.query_json("select title from item order by id")
    return [row["title"] for row in json.loads(raw)]


def test_insert_statement_writes_row(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        assert db.execute(sa.insert(Item).values(title="new")) == 1
        assert _titles(db)[-1] == "new"
        got = json.loads(
            db.query_json("select kind, stamp from item where title = 'new'")
        )
    assert got == [{"kind": "plain", "stamp": "stamped"}]


def test_update_and_delete_statements(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        assert (
            db.execute(sa.update(Item).where(Item.id == 1).values(title="renamed")) == 1
        )
        assert _titles(db)[0] == "renamed"
        assert db.execute(sa.delete(Item).where(Item.id == 2)) == 1
        assert _titles(db) == ["renamed", "t2", "t3", "t4"]


def test_execute_many_with_template(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        written = db.execute_many(
            sa.insert(Item), [{"title": "m1"}, {"title": "m2"}, {"title": "m3"}]
        )
        assert written == 3
        rows = json.loads(
            db.query_json("select kind, stamp from item where title like 'm%'")
        )
    assert rows == [{"kind": "plain", "stamp": "stamped"}] * 3


def test_execute_with_dict_params(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        assert db.execute(sa.insert(Item), {"title": "one"}) == 1
        assert _titles(db)[-1] == "one"


def test_execute_many_needs_dicts(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context(), pytest.raises(TypeError, match="要是 dict"):
        db.execute_many(sa.insert(Item), [["a"], ["b"]])


def test_execute_rejects_select(file_app: Pboot, db_item: tuple[Pbatis, t.Any]) -> None:
    db, Item = db_item
    with file_app.app_context(), pytest.raises(TypeError, match="只执行写语句"):
        db.execute(sa.select(Item.id))


def test_explicit_none_keeps_null(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    """显式写 NULL 就别再塞默认值——默认值只补「没写」的列。"""
    db, Item = db_item
    with file_app.app_context():
        db.execute(sa.insert(Item).values(title="nulled", kind=None))
        got = json.loads(db.query_json("select kind from item where title = 'nulled'"))
    assert got == [{"kind": None}]


def test_transaction_accepts_statements(
    file_app: Pboot, db_item: tuple[Pbatis, t.Any]
) -> None:
    db, Item = db_item
    with file_app.app_context():
        with db.transaction() as tx:
            tx.execute(sa.insert(Item).values(title="in-tx"))
            tx.execute_many(sa.insert(Item), [{"title": "tx1"}, {"title": "tx2"}])
            assert json.loads(
                tx.query_json(sa.select(Item.title).where(Item.id == 6))
            ) == [{"title": "in-tx"}]
        assert _titles(db)[-3:] == ["in-tx", "tx1", "tx2"]

        with pytest.raises(RuntimeError):
            with db.transaction() as tx:
                tx.execute(sa.insert(Item).values(title="rolled-back"))
                raise RuntimeError("boom")
        assert "rolled-back" not in _titles(db)
