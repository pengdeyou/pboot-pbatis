"""编译桥在真库上的冒烟矩阵：PostgreSQL 与 MySQL。

SQLite 上的语法矩阵（``test_compile_bridge_matrix.py``）证明的是「编出来的语句自洽」；
这里证明的是「同一份语句在真驱动上也能跑」——占位符风格、类型推断、默认值、事务语义
在三种方言里并不完全一样，只靠 SQLite 过不去等于没验。

没有库就整体跳过。要跑就给两个环境变量：

    PBATIS_LIVE_PG=postgresql+psycopg2://user:pass@127.0.0.1:5432/db
    PBATIS_LIVE_MYSQL=mysql+pymysql://user:pass@127.0.0.1:3306/db
"""

from __future__ import annotations

import datetime
import decimal
import json
import os
import typing as t
import uuid
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import native_available
from pboot.pbatis.sqlcompile import clear_cache
from pboot.pbatis.sqlcompile import compile_statement

DSNS = {
    "postgresql": os.environ.get("PBATIS_LIVE_PG", ""),
    "mysql": os.environ.get("PBATIS_LIVE_MYSQL", ""),
}

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


def _models(app: Pboot, db: Pbatis) -> t.Any:
    class LvDept(db.Model):
        __tablename__ = "lv_dept"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String(20))

    class LvItem(db.Model):
        __tablename__ = "lv_item"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String(40), unique=True)
        dept_id = sa.Column(sa.Integer)
        amt = sa.Column(sa.Numeric(10, 2))
        hired = sa.Column(sa.DateTime)
        note = sa.Column(sa.String(20), default="dflt")
        seq = sa.Column(sa.Integer, default=lambda: 7)

    return LvDept, LvItem


@pytest.fixture(params=sorted(DSNS))
def backend(request: pytest.FixtureRequest) -> str:
    dsn = DSNS[request.param]
    if not dsn:
        pytest.skip(f"没配 {request.param} 的测试库")
    return t.cast("str", request.param)


@pytest.fixture
def env(backend: str, tmp_path: Path) -> t.Any:
    app = Pboot(
        f"test_bridge_live_{backend}",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = DSNS[backend]
    app.config["PBATIS_RECORD_QUERIES"] = False
    db = Pbatis(app)
    Dept, Item = _models(app, db)

    with app.app_context():
        db.metadata.drop_all(db.engine, tables=[Item.__table__, Dept.__table__])
        db.metadata.create_all(db.engine, tables=[Dept.__table__, Item.__table__])
        # 主键交给自增：手写 id 会让 PG 的序列停在原地，后面的 insert 撞主键
        db.session.execute(Dept.__table__.insert(), [{"name": "ops"}, {"name": "dev"}])
        db.session.execute(
            Item.__table__.insert(),
            [
                {
                    "name": "a",
                    "dept_id": 1,
                    "amt": decimal.Decimal("10.50"),
                    "hired": datetime.datetime(2026, 3, 1, 8, 0),
                },
                {
                    "name": "b",
                    "dept_id": 1,
                    "amt": decimal.Decimal("20.00"),
                    "hired": datetime.datetime(2026, 4, 1, 9, 0),
                },
                {
                    "name": "c",
                    "dept_id": 2,
                    "amt": decimal.Decimal("30.25"),
                    "hired": datetime.datetime(2026, 5, 1, 10, 0),
                },
            ],
        )
        db.session.commit()
        clear_cache()

    yield app, db, (Dept, Item)

    with app.app_context():
        db.metadata.drop_all(db.engine, tables=[Item.__table__, Dept.__table__])


def rows(db: Pbatis, stmt: t.Any, params: t.Any = None) -> list[dict[str, t.Any]]:
    return t.cast("list[dict[str, t.Any]]", json.loads(db.query_json(stmt, params)))


def test_placeholders_follow_dialect(env: t.Any, backend: str) -> None:
    app, db, (_, Item) = env
    with app.app_context():
        sql, params = compile_statement(
            backend, sa.select(Item.name).where(Item.amt > 15), None
        )
    assert params == [15]
    # PG 用 $n；MySQL / SQLite 都交 qmark，驱动自己转成 %s
    assert ("$1" in sql) if backend == "postgresql" else ("?" in sql)


def test_select_matrix(env: t.Any, backend: str) -> None:
    app, db, (Dept, Item) = env
    with app.app_context():
        # 比较 + 排序 + 分页
        got = rows(
            db,
            sa.select(Item.name)
            .where(Item.amt >= 20)
            .order_by(Item.amt.desc())
            .limit(1),
        )
        assert got == [{"name": "c"}]
        # 连接
        got = rows(
            db,
            sa.select(Item.name, Dept.name.label("dept"))
            .join(Dept, Item.dept_id == Dept.id)
            .order_by(Item.id),
        )
        assert got == [
            {"name": "a", "dept": "ops"},
            {"name": "b", "dept": "ops"},
            {"name": "c", "dept": "dev"},
        ]
        # 聚合 + having
        got = rows(
            db,
            sa.select(
                Item.dept_id,
                sa.func.count().label("n"),
                sa.func.sum(Item.amt).label("s"),
            )
            .group_by(Item.dept_id)
            .having(sa.func.count() > 1),
        )
        assert got == [
            {"dept_id": 1, "n": 2, "s": decimal.Decimal("30.50")}
        ] or got == [{"dept_id": 1, "n": 2, "s": 30.5}]
        # 标量子查询
        avg = sa.select(sa.func.avg(Item.amt)).scalar_subquery()
        got = rows(db, sa.select(Item.name).where(Item.amt > avg).order_by(Item.id))
        assert [r["name"] for r in got] == ["c"]
        # 日期参数（原先是 isoformat 的 T，SQLite 会漏边界行）
        got = rows(
            db,
            sa.select(Item.name).where(
                Item.hired >= datetime.datetime(2026, 4, 1, 9, 0)
            ),
        )
        assert [r["name"] for r in got] == ["b", "c"]
        # 定点数参数
        got = rows(db, sa.select(Item.name).where(Item.amt > decimal.Decimal("20.10")))
        assert [r["name"] for r in got] == ["c"]


def test_write_matrix(env: t.Any, backend: str) -> None:
    app, db, (_, Item) = env
    with app.app_context():
        # 单行 insert：Python 侧默认值要补上
        assert (
            db.execute(sa.insert(Item).values(name="w1", amt=decimal.Decimal("1.25")))
            == 1
        )
        # 模板 + 参数
        assert (
            db.execute(sa.insert(Item), {"name": "w2", "amt": decimal.Decimal("2.50")})
            == 1
        )
        # 批量
        assert (
            db.execute_many(
                sa.insert(Item),
                [
                    {"name": "w3", "amt": decimal.Decimal("3.75")},
                    {"name": "w4", "amt": decimal.Decimal("4.00")},
                ],
            )
            == 2
        )
        got = rows(
            db,
            sa.select(Item.name, Item.note, Item.seq)
            .where(Item.name.in_(["w1", "w2", "w3", "w4"]))
            .order_by(Item.name),
        )
        assert got == [
            {"name": "w1", "note": "dflt", "seq": 7},
            {"name": "w2", "note": "dflt", "seq": 7},
            {"name": "w3", "note": "dflt", "seq": 7},
            {"name": "w4", "note": "dflt", "seq": 7},
        ]

        # update / delete
        assert (
            db.execute(
                sa.update(Item)
                .where(Item.name == "w1")
                .values(amt=decimal.Decimal("9.99"))
            )
            == 1
        )
        assert db.execute(sa.delete(Item).where(Item.name == "w4")) == 1
        got = rows(db, sa.select(Item.amt).where(Item.name == "w1"))
        assert got == [{"amt": decimal.Decimal("9.99")}] or got == [{"amt": 9.99}]

        # update_many 走命名绑定
        stmt = (
            sa.update(Item)
            .where(Item.name == sa.bindparam("nm"))
            .values(seq=sa.bindparam("sq"))
        )
        assert (
            db.execute_many(stmt, [{"nm": "w2", "sq": 21}, {"nm": "w3", "sq": 22}]) == 2
        )
        got = rows(
            db,
            sa.select(Item.name, Item.seq)
            .where(Item.name.in_(["w2", "w3"]))
            .order_by(Item.name),
        )
        assert got == [{"name": "w2", "seq": 21}, {"name": "w3", "seq": 22}]


def test_unique_violation_rolls_back_whole_batch(env: t.Any, backend: str) -> None:
    app, db, (_, Item) = env
    with app.app_context():
        before = db.query_count(sa.select(Item.id))
        with pytest.raises(RuntimeError):  # 唯一键冲突，方言各自报各自的文案
            db.execute_many(
                sa.insert(Item),
                [{"name": "dup1"}, {"name": "a"}],  # a 已存在
            )
        assert db.query_count(sa.select(Item.id)) == before


def test_transaction_commit_and_rollback(env: t.Any, backend: str) -> None:
    app, db, (_, Item) = env
    with app.app_context():
        with db.transaction() as tx:
            tx.execute(sa.insert(Item).values(name="tx1"))
            assert tx.query_count(sa.select(Item.id)) == 4
        assert db.query_count(sa.select(Item.id)) == 4

        with pytest.raises(RuntimeError):
            with db.transaction() as tx:
                tx.execute(sa.insert(Item).values(name="tx2"))
                tx.execute_many(sa.insert(Item), [{"name": "tx3"}])
                raise RuntimeError("boom")
        assert db.query_count(sa.select(Item.id)) == 4


def test_uuid_param(env: t.Any, backend: str) -> None:
    """UUID 参数走文本：只验能绑进去、不出错，不验证方言的 uuid 类型。"""
    app, db, _ = env
    with app.app_context():
        got = rows(db, sa.text("select :u as u"), {"u": uuid.uuid4()})
    assert len(got[0]["u"]) == 36
