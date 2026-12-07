"""ClickHouse 编译桥：``?`` 改写成 ``{pN:Type}``，参数改成 dict。

CH 的 HTTP 接口只认命名参数，位置参数会直接被服务端拒；所以这一层做两件事——
把占位符改写成带类型的命名形式，把位置值排成 ``{"p1": ...}``。字面量与注释里的
``?`` 不能被误伤，这是最容易写错的地方。

有真库时（``PBATIS_LIVE_CH``）再验一遍「编出来的东西 CH 认」。
"""

from __future__ import annotations

import os
import typing as t

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import native_available
from pboot.pbatis.sqlcompile import _ch_casts
from pboot.pbatis.sqlcompile import clear_cache
from pboot.pbatis.sqlcompile import compile_prepared
from pboot.pbatis.sqlcompile import compile_statement
from pboot.pbatis.sqlcompile import compile_write_many

CH_DSN = os.environ.get("PBATIS_LIVE_CH", "")


def _table() -> t.Any:
    meta = sa.MetaData()
    return sa.Table(
        "ch_probe",
        meta,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(40)),
        sa.Column("amt", sa.Numeric(10, 2)),
        sa.Column("hired", sa.DateTime),
        sa.Column("ok", sa.Boolean),
    )


def test_casts_skip_literal_and_comment() -> None:
    sql = "select '?', ? -- ?\n/* ? */ , ?"
    out = _ch_casts(sql, ("Int64", "String"))
    assert out == "select '?', {p1:Int64} -- ?\n/* ? */ , {p2:String}"


def test_casts_doubled_quote_is_escape() -> None:
    sql = "select 'it''s ?' , ?"
    assert _ch_casts(sql, ("Int64",)) == "select 'it''s ?' , {p1:Int64}"


def test_select_types_and_named_params() -> None:
    t = _table()
    sql, params = compile_statement(
        "clickhouse", sa.select(t.c.id).where(t.c.id == 7, t.c.name == "x")
    )
    assert "?" not in sql
    assert "{p1:Int64}" in sql
    assert "{p2:String}" in sql
    assert params == {"p1": 7, "p2": "x"}


def test_insert_statement_maps_types() -> None:
    t = _table()
    sql, params = compile_statement(
        "clickhouse", sa.insert(t).values(id=1, amt="3.50", ok=True)
    )
    assert sql.startswith("INSERT INTO ch_probe")
    assert "{p1:Int64}" in sql
    assert "{p2:Float64}" in sql
    assert "{p3:UInt8}" in sql
    assert params == {"p1": 1, "p2": "3.50", "p3": True}


def test_template_insert_with_dict() -> None:
    t = _table()
    sql, params = compile_statement("clickhouse", sa.insert(t), {"id": 5, "name": "a"})
    assert "{p1:Int64}" in sql and "{p2:String}" in sql
    assert params == {"p1": 5, "p2": "a"}


def test_write_many_rows_are_dicts() -> None:
    t = _table()
    sql, rows = compile_write_many(
        "clickhouse", sa.insert(t), [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    )
    assert "?" not in sql
    assert rows == [{"p1": 1, "p2": "a"}, {"p1": 2, "p2": "b"}]


def test_prepare_rewrites_placeholders() -> None:
    t = _table()
    sql, names, baked, dynamic = compile_prepared(
        "clickhouse", sa.select(t.c.id).where(t.c.id == sa.bindparam("pk"))
    )
    assert names == ("pk",)
    assert dynamic == frozenset({"pk"})
    assert sql.count("{p1:Int64}") == 1
    # 数据库名会带上（借 sqlite 编译器），这里只要求没有裸 ?
    assert "?" not in sql


def test_repeated_compile_hits_cache() -> None:
    t = _table()
    stmt = sa.select(t.c.id).where(t.c.id == 3)
    clear_cache()
    first = compile_statement("clickhouse", stmt)
    second = compile_statement("clickhouse", stmt)
    assert first == second
    assert first[1] == {"p1": 3}


@pytest.mark.skipif(not CH_DSN, reason="没有 PBATIS_LIVE_CH")
@pytest.mark.skipif(not native_available(), reason="没装 pbatis-core")
def test_live_clickhouse_roundtrip() -> None:
    app = Pboot("ch", flask_context=True)
    app.config["PBATIS_DATABASE_URI"] = CH_DSN
    db = Pbatis(app)

    t_sql = "ch_live_rt"
    with app.app_context():
        clear_cache()
        db.execute(f"drop table if exists {t_sql}")
        db.execute(
            f"create table {t_sql} (id Int64, name Nullable(String)) "
            "engine = MergeTree order by id"
        )

        class Rt(db.Model):
            __tablename__ = t_sql
            id = sa.Column(sa.Integer, primary_key=True)
            name = sa.Column(sa.String(40))

        tbl = Rt.__table__
        assert db.execute(sa.insert(tbl).values(id=1, name="a")) == 1
        assert (
            db.execute_many(
                sa.insert(tbl), [{"id": 2, "name": "b"}, {"id": 3, "name": "c"}]
            )
            == 2
        )
        # CH 没有自增 id，insert() 只能写进去、给不出 id
        assert db.insert(sa.insert(tbl).values(id=4, name="d")) is None

        rows = db.query_json(sa.select(tbl.c.id).order_by(tbl.c.id))
        assert rows == b'[{"id":1},{"id":2},{"id":3},{"id":4}]'
        hit = db.query_json(sa.select(tbl.c.name).where(tbl.c.id == 3))
        assert hit == b'[{"name":"c"}]'
        assert db.query_count(sa.select(tbl.c.id)) == 4
        assert db.query_count(sa.select(tbl.c.id), count_only=True) == 4

        q = db.prepare(sa.select(tbl.c.name).where(tbl.c.id == sa.bindparam("pk")))
        assert q.json({"pk": 2}) == b'[{"name":"b"}]'
