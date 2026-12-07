"""本轮优化的回归测试：粘合层缓存、LRU、默认值计划、prepare、count_only、
insert 取自增 id、onupdate、每连接语句缓存。

这些点都是「行为没变、成本变了」或者「以前根本做不到」，所以测试盯的是结果对不对，
性能只在注释里给实测数字，不进断言（CI 机器速度不一样）。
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
from pboot.pbatis.fast import Prepared
from pboot.pbatis.sqlcompile import cache_size
from pboot.pbatis.sqlcompile import clear_cache
from pboot.pbatis.sqlcompile import compile_write_many

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_opt_round",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'opt.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def db_item(file_app: Pboot) -> tuple[Pboot, Pbatis, t.Any]:
    db = Pbatis(file_app)

    class Item(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)
        kind = sa.Column(sa.String, default="plain")
        bumped = sa.Column(sa.DateTime, onupdate=sa.func.current_timestamp())

    with file_app.app_context():
        db.create_all()
        for i in range(5):
            db.execute(sa.insert(Item), {"title": f"t{i}"})

    clear_cache()
    return file_app, db, Item


# ── 缓存淘汰：满 1024 条不再整表清空 ──────────────────────────────


def test_cache_evicts_oldest_instead_of_clearing(
    db_item: tuple[Pboot, Pbatis, t.Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """装满之后淘汰最旧的一条，其余保留（以前是 clear() 全清，会出 600µs 尖刺）。"""
    app, db, Item = db_item
    import pboot.pbatis.sqlcompile as sc

    monkeypatch.setattr(sc, "_LIMIT", 4)
    with app.app_context():
        # 结构不同才算不同条目：靠叠加 where 造出 4 条互不相同的语句
        for i in range(1, 5):
            stmt = sa.select(Item.title)
            for _ in range(i):
                stmt = stmt.where(Item.id > 0)
            db.query_json(stmt)
        assert cache_size() == 4

        # 再来一条新的：只淘汰最旧的一条，不是整表清空
        extra = sa.select(Item.title)
        for _ in range(5):
            extra = extra.where(Item.id > 0)
        db.query_json(extra)
        assert cache_size() == 4


# ── 批量写：默认值计划只算一次 ────────────────────────────────


def test_write_many_fills_scalar_default_once(
    db_item: tuple[Pboot, Pbatis, t.Any],
) -> None:
    app, db, Item = db_item
    with app.app_context():
        rows = [{"title": f"m{i}"} for i in range(20)]
        sql, params = compile_write_many("sqlite", sa.insert(Item), rows)
        assert params[0] == ["m0", "plain"]
        assert params[-1] == ["m19", "plain"]
        assert len(params) == 20

        db.execute_many(sa.insert(Item), rows)
        got = json.loads(
            db.query_json(sa.select(Item.kind).where(Item.title == "m19"), fmt="json")
        )
        assert got == [{"kind": "plain"}]


# ── prepare：语句构造与编译只做一次 ───────────────────────────


def test_prepare_binds_each_call(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        q = db.prepare(sa.select(Item.title).where(Item.id == sa.bindparam("pk")))
        assert isinstance(q, Prepared)
        assert "?" in q.sql
        assert q.names == ("pk",) or list(q.names) == ["pk"]

        assert json.loads(q.json({"pk": 1})) == [{"title": "t0"}]
        assert json.loads(q.json({"pk": 3})) == [{"title": "t2"}]

        with pytest.raises(TypeError, match="pk"):
            q.json({})


def test_prepare_without_dynamic_params(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    """值全写在语句里时不用传 params。"""
    app, db, Item = db_item
    with app.app_context():
        q = db.prepare(sa.select(Item.title).where(Item.id == 2))
        assert json.loads(q.json()) == [{"title": "t1"}]
        assert q.count() == 1


def test_prepare_rejects_write_statement(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        with pytest.raises(TypeError, match="写语句"):
            db.prepare(sa.insert(Item).values(title="x"))


# ── count_only：由数据库数，不把行传回来 ──────────────────────


def test_query_count_count_only(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        stmt = sa.select(Item.id).where(Item.id > 1)
        assert db.query_count(stmt) == 4
        assert db.query_count(stmt, count_only=True) == 4
        # 带 limit 时两者口径一致：数的是子查询的行数
        limited = sa.select(Item.id).limit(2)
        assert db.query_count(limited, count_only=True) == 2


# ── insert：拿回自增 id ──────────────────────────────────────


def test_insert_returns_autoincrement_id(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        assert db.insert(sa.insert(Item), {"title": "a"}) == 6
        assert db.insert(sa.insert(Item).values(title="b")) == 7
        assert db.insert("insert into item (title) values (?)", ["c"]) == 8

        with db.transaction() as tx:
            assert tx.insert(sa.insert(Item), {"title": "d"}) == 9

        got = json.loads(db.query_json(sa.select(Item.title).where(Item.id == 9)))
        assert got == [{"title": "d"}]


def test_insert_rejects_query(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        with pytest.raises(TypeError, match="只执行 insert"):
            db.insert(sa.select(Item))


# ── onupdate：写路径自己补 ───────────────────────────────────


def test_onupdate_filled_on_update(db_item: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, Item = db_item
    with app.app_context():
        db.execute(sa.update(Item).where(Item.id == 1).values(title="renamed"))
        got = json.loads(db.query_json(sa.select(Item.bumped).where(Item.id == 1)))
        assert got[0]["bumped"] is not None


def test_onupdate_does_not_override_explicit_value(
    db_item: tuple[Pboot, Pbatis, t.Any],
) -> None:
    app, db, Item = db_item
    with app.app_context():
        db.execute(
            sa.update(Item)
            .where(Item.id == 1)
            .values(title="x", bumped=sa.text("'2020-01-01 01:01:01'"))
        )
        got = json.loads(db.query_json(sa.select(Item.bumped).where(Item.id == 1)))
        assert got[0]["bumped"].startswith("2020-01-01")
