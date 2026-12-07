"""编译桥的语法矩阵：能想到的写法都过一遍，结果和 ``db.session`` 对得上。

左边是 ORM 语句，右边是同一份查询用 session 执行的结果——两边必须一致。这样比的
不是「SQL 文本是否漂亮」，而是「编出来的 SQL 和参数到底对不对」。

分两块：

* ``SELECT``：比较、集合、聚合、连接、子查询、联合、CTE、窗口、函数、字面量；
* 写与事务：insert（带值 / 模板 / 从查询来）、update（含自增表达式）、delete、
  默认值、显式 NULL、以及事务里的提交与回滚。
"""

from __future__ import annotations

import datetime
import decimal
import json
import typing as t
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import native_available
from pboot.pbatis.sqlcompile import clear_cache

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def env(tmp_path: Path) -> tuple[Pboot, Pbatis, t.Any]:
    app = Pboot(
        "test_bridge_matrix",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'matrix.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    db = Pbatis(app)

    class Dept(db.Model):
        __tablename__ = "dept"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String(20))

    class Emp(db.Model):
        __tablename__ = "emp"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String(20))
        dept_id = sa.Column(sa.Integer)
        salary = sa.Column(sa.Integer)
        hired = sa.Column(sa.DateTime)
        active = sa.Column(sa.Boolean)
        note = sa.Column(sa.String(20))
        tag = sa.Column(sa.String(10), default="t")
        seq = sa.Column(sa.Integer, default=lambda: 42)

    with app.app_context():
        db.create_all()
        db.session.add_all([Dept(name="eng"), Dept(name="ops"), Dept(name="empty")])
        db.session.add_all(
            [
                Emp(
                    name="a",
                    dept_id=1,
                    salary=100,
                    hired=datetime.datetime(2026, 1, 1, 9, 0),
                    active=True,
                ),
                Emp(
                    name="b",
                    dept_id=1,
                    salary=200,
                    hired=datetime.datetime(2026, 2, 1, 9, 0),
                    active=False,
                ),
                Emp(
                    name="c",
                    dept_id=2,
                    salary=300,
                    hired=datetime.datetime(2026, 3, 1, 9, 0),
                    active=True,
                    note="x",
                ),
                Emp(
                    name="d",
                    dept_id=2,
                    salary=400,
                    hired=datetime.datetime(2026, 4, 1, 9, 0),
                    active=True,
                    note="x",
                ),
                Emp(
                    name="e",
                    dept_id=None,
                    salary=500,
                    hired=datetime.datetime(2026, 5, 1, 9, 0),
                    active=False,
                ),
            ]
        )
        db.session.commit()

    clear_cache()
    return app, db, (Dept, Emp)


def fast_rows(db: Pbatis, stmt: t.Any, params: t.Any = None) -> list[t.Any]:
    return t.cast("list[t.Any]", json.loads(db.query_json(stmt, params)))


def session_rows(app: Pboot, db: Pbatis, stmt: t.Any) -> list[dict[str, t.Any]]:
    result = db.session.execute(stmt)
    return [dict(row._mapping) for row in result]


def check(env: tuple[Pboot, Pbatis, t.Any], stmt: t.Any) -> list[dict[str, t.Any]]:
    """同一语句两条路都跑，结果必须一致，并返回快通道的那份。"""
    app, db, _ = env
    with app.app_context():
        fast = fast_rows(db, stmt)
        slow = [dict(row) for row in session_rows(app, db, stmt)]
    assert fast == slow, f"{stmt}\n  fast={fast}\n  slow={slow}"
    return fast


# ---------------------------------------------------------------- SELECT 矩阵


def test_columns_and_labels(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    got = check(
        env, sa.select(Emp.name, (Emp.salary * 2).label("twice")).where(Emp.id <= 2)
    )
    assert got == [{"name": "a", "twice": 200}, {"name": "b", "twice": 400}]


def test_comparisons(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    for stmt in (
        sa.select(Emp.name).where(Emp.salary == 200),
        sa.select(Emp.name).where(Emp.salary != 200),
        sa.select(Emp.name).where(Emp.salary > 200),
        sa.select(Emp.name).where(Emp.salary >= 400),
        sa.select(Emp.name).where(Emp.salary < 300),
        sa.select(Emp.name).where(Emp.salary <= 100),
    ):
        check(env, stmt)


def test_membership_and_ranges(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    check(env, sa.select(Emp.name).where(Emp.id.in_([1, 3, 5])))
    check(env, sa.select(Emp.name).where(Emp.id.notin_([1, 2])))
    check(env, sa.select(Emp.name).where(Emp.salary.between(200, 400)))
    check(env, sa.select(Emp.name).where(Emp.name.like("a%")))


def test_null_checks(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    got = check(env, sa.select(Emp.name).where(Emp.note.is_(None)))
    assert {row["name"] for row in got} == {"a", "b", "e"}
    check(env, sa.select(Emp.name).where(Emp.note.is_not(None)))


def test_boolean_and_logic(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    check(env, sa.select(Emp.name).where(Emp.active.is_(True)))
    check(
        env, sa.select(Emp.name).where(sa.and_(Emp.active.is_(True), Emp.salary > 200))
    )
    check(env, sa.select(Emp.name).where(sa.or_(Emp.salary < 150, Emp.salary > 450)))
    check(env, sa.select(Emp.name).where(sa.not_(Emp.active.is_(True))))


def test_ordering_and_paging(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    got = check(env, sa.select(Emp.name).order_by(Emp.salary.desc()).limit(2))
    assert [row["name"] for row in got] == ["e", "d"]
    got = check(
        env,
        sa.select(Emp.name)
        .order_by(Emp.dept_id.asc(), Emp.salary.desc())
        .limit(2)
        .offset(1),
    )
    # 排序是 dept_id 升序、salary 降序：NULL 组在前（e），再是 1 组的 b、a
    assert [row["name"] for row in got] == ["b", "a"]


def test_distinct(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    got = check(env, sa.select(Emp.dept_id).distinct().order_by(Emp.dept_id))
    assert got == [{"dept_id": None}, {"dept_id": 1}, {"dept_id": 2}]


def test_aggregates_and_having(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    stmt = (
        sa.select(
            Emp.dept_id, sa.func.count().label("n"), sa.func.sum(Emp.salary).label("s")
        )
        .group_by(Emp.dept_id)
        .having(sa.func.sum(Emp.salary) > 250)
        .order_by(Emp.dept_id)
    )
    got = check(env, stmt)
    # dept_id 为 NULL 的 e 也成一组（sum=500 过 having），排序时排在最前
    assert got == [
        {"dept_id": None, "n": 1, "s": 500},
        {"dept_id": 1, "n": 2, "s": 300},
        {"dept_id": 2, "n": 2, "s": 700},
    ]
    # 表达式列起名再比：没名字时快通道给 SQL 别名（count_1），session 的 Row 给
    # 去重后的名字（count），键名本来就不一样。
    got = check(env, sa.select(sa.func.count(sa.distinct(Emp.dept_id)).label("c")))
    assert got == [{"c": 2}]
    got = check(
        env,
        sa.select(
            sa.func.min(Emp.salary).label("lo"),
            sa.func.max(Emp.salary).label("hi"),
            sa.func.avg(Emp.salary).label("mean"),
        ),
    )
    assert got == [{"lo": 100, "hi": 500, "mean": 300}]


def test_joins(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (Dept, Emp) = env
    inner = (
        sa.select(Emp.name, Dept.name.label("dept"))
        .join(Dept, Emp.dept_id == Dept.id)
        .order_by(Emp.id)
    )
    got = check(env, inner)
    assert len(got) == 4
    left = (
        sa.select(Emp.name, Dept.name.label("dept"))
        .outerjoin(Dept, Emp.dept_id == Dept.id)
        .order_by(Emp.id)
    )
    got = check(env, left)
    assert got[-1] == {"name": "e", "dept": None}


def test_subqueries(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (Dept, Emp) = env
    # FROM 子查询 + 别名
    sub = (
        sa.select(Emp.dept_id, sa.func.sum(Emp.salary).label("total"))
        .group_by(Emp.dept_id)
        .subquery()
    )
    stmt = sa.select(sub.c.dept_id, sub.c.total).where(sub.c.total > 300)
    check(env, stmt)
    # 标量子查询
    avg_salary = sa.select(sa.func.avg(Emp.salary)).scalar_subquery()
    got = check(
        env, sa.select(Emp.name).where(Emp.salary > avg_salary).order_by(Emp.id)
    )
    assert [row["name"] for row in got] == ["d", "e"]
    # EXISTS
    exists = sa.select(1).where(Emp.dept_id == Dept.id, Emp.salary > 300).exists()
    got = check(env, sa.select(Dept.name).where(exists))
    assert got == [{"name": "ops"}]


def test_union_intersect_except(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    check(
        env,
        sa.union_all(
            sa.select(Emp.id).where(Emp.id <= 2), sa.select(Emp.id).where(Emp.id >= 2)
        ),
    )
    check(
        env,
        sa.union(
            sa.select(Emp.id).where(Emp.id <= 2), sa.select(Emp.id).where(Emp.id >= 2)
        ),
    )
    check(
        env,
        sa.intersect(
            sa.select(Emp.id).where(Emp.id <= 3), sa.select(Emp.id).where(Emp.id >= 2)
        ),
    )
    check(env, sa.except_(sa.select(Emp.id), sa.select(Emp.id).where(Emp.id <= 3)))


def test_case_and_functions(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    level = sa.case(
        (Emp.salary >= 400, "high"), (Emp.salary >= 200, "mid"), else_="low"
    )
    got = check(
        env, sa.select(Emp.name, level.label("lv")).where(Emp.id <= 3).order_by(Emp.id)
    )
    assert [row["lv"] for row in got] == ["low", "mid", "mid"]
    # 函数列要自己起名：SQLAlchemy 的 Row 会把没名的列去重成 upper_1，核心给的是
    # 语句里的第一个标签 upper，两边键名天然不同，不是编译差异。
    got = check(
        env,
        sa.select(
            sa.func.upper(Emp.name).label("up"),
            sa.func.length(Emp.name).label("len"),
        ).where(Emp.id == 1),
    )
    assert got == [{"up": "A", "len": 1}]
    got = check(
        env,
        sa.select(sa.func.coalesce(Emp.note, "none").label("note")).where(Emp.id == 1),
    )
    assert got == [{"note": "none"}]
    got = check(
        env, sa.select(sa.func.substr(Emp.name, 1, 1).label("head")).where(Emp.id == 1)
    )
    assert got == [{"head": "a"}]


def test_window_function(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    rn = sa.func.row_number().over(partition_by=Emp.dept_id, order_by=Emp.salary.desc())
    got = check(
        env,
        sa.select(Emp.name, rn.label("rn")).where(Emp.dept_id == 1).order_by(Emp.id),
    )
    assert [row["rn"] for row in got] == [2, 1]


def test_cte(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    rich = sa.select(Emp.id, Emp.name).where(Emp.salary >= 300).cte("rich")
    got = check(env, sa.select(rich.c.name).order_by(rich.c.id))
    assert [row["name"] for row in got] == ["c", "d", "e"]


def test_text_and_literal_fallbacks(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, _ = env
    with app.app_context():
        got = fast_rows(
            db,
            sa.select(
                sa.literal_column("1").label("one"),
                sa.literal_column("'x'").label("x"),
            ),
        )
    assert got == [{"one": 1, "x": "x"}]


def test_bindparam_with_dict(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    stmt = (
        sa.select(Emp.name).where(Emp.salary > sa.bindparam("floor")).order_by(Emp.id)
    )
    with app.app_context():
        got = fast_rows(db, stmt, {"floor": 300})
    assert [row["name"] for row in got] == ["d", "e"]


def test_datetime_and_decimal_params(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        got = fast_rows(
            db,
            sa.select(Emp.name).where(Emp.hired >= datetime.datetime(2026, 4, 1, 9, 0)),
        )
        assert [row["name"] for row in got] == ["d", "e"]
        got = fast_rows(
            db, sa.select(Emp.name).where(Emp.salary > decimal.Decimal("350"))
        )
        assert [row["name"] for row in got] == ["d", "e"]


def test_order_by_nulls_last(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    got = check(env, sa.select(Emp.name).order_by(Emp.note.asc().nulls_last()))
    assert got[-1]["name"] == "e"


# ------------------------------------------------------------- 写与事务矩阵


def test_insert_variants(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        assert db.execute(sa.insert(Emp).values(name="kw", salary=1)) == 1
        assert db.execute(sa.insert(Emp).values({"name": "dict", "salary": 2})) == 1
        assert db.execute(sa.insert(Emp), {"name": "tpl", "salary": 3}) == 1
        assert (
            db.execute_many(
                sa.insert(Emp),
                [{"name": "m1", "salary": 4}, {"name": "m2", "salary": 5}],
            )
            == 2
        )
        got = fast_rows(
            db,
            sa.select(Emp.name).where(Emp.name.in_(["kw", "dict", "tpl", "m1", "m2"])),
        )
    assert {row["name"] for row in got} == {"kw", "dict", "tpl", "m1", "m2"}


def test_insert_from_select(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        source = sa.select(Emp.name, Emp.salary).where(Emp.id <= 2)
        assert db.execute(sa.insert(Emp).from_select(["name", "salary"], source)) == 2
        assert db.query_count("select id from emp where salary in (100, 200)") == 4


def test_update_variants(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        assert db.execute(sa.update(Emp).where(Emp.id == 1).values(salary=111)) == 1
        assert (
            db.execute(sa.update(Emp).where(Emp.id == 2).values({"salary": 222})) == 1
        )
        # 自增表达式
        assert (
            db.execute(sa.update(Emp).where(Emp.id == 3).values(salary=Emp.salary + 10))
            == 1
        )
        got = fast_rows(
            db, sa.select(Emp.id, Emp.salary).where(Emp.id <= 3).order_by(Emp.id)
        )
    assert got == [
        {"id": 1, "salary": 111},
        {"id": 2, "salary": 222},
        {"id": 3, "salary": 310},
    ]


def test_update_many_with_bindparam(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    stmt = (
        sa.update(Emp)
        .where(Emp.id == sa.bindparam("pk"))
        .values(salary=sa.bindparam("sal"))
    )
    with app.app_context():
        assert db.execute_many(stmt, [{"pk": 1, "sal": 11}, {"pk": 2, "sal": 22}]) == 2
        got = fast_rows(db, sa.select(Emp.salary).where(Emp.id <= 2).order_by(Emp.id))
    assert [row["salary"] for row in got] == [11, 22]


def test_delete_variants(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        assert db.execute(sa.delete(Emp).where(Emp.id.in_([4, 5]))) == 2
        assert db.query_count(sa.select(Emp.id)) == 3
        assert db.execute(sa.delete(Emp)) == 3
        assert db.query_count(sa.select(Emp.id)) == 0


def test_defaults_applied_and_explicit_null_kept(
    env: tuple[Pboot, Pbatis, t.Any],
) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        db.execute(sa.insert(Emp).values(name="d1", salary=1))
        db.execute(sa.insert(Emp).values(name="d2", salary=1, tag=None))
        got = fast_rows(
            db,
            sa.select(Emp.tag, Emp.seq)
            .where(Emp.name.in_(["d1", "d2"]))
            .order_by(Emp.name),
        )
    assert got == [{"tag": "t", "seq": 42}, {"tag": None, "seq": 42}]


def test_write_cache_reuses_shape(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    """同形不同值：第二次不该再编译，但值必须是各自的。"""
    app, db, (_, Emp) = env
    with app.app_context():
        for salary in (1, 2, 3):
            db.execute(sa.insert(Emp).values(name=f"cc{salary}", salary=salary))
        got = fast_rows(
            db, sa.select(Emp.salary).where(Emp.name.like("cc%")).order_by(Emp.id)
        )
    assert [row["salary"] for row in got] == [1, 2, 3]


def test_transaction_commit_and_rollback(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        with db.transaction() as tx:
            tx.execute(sa.insert(Emp).values(name="tx", salary=9))
            assert tx.query_count(sa.select(Emp.id)) == 6
        assert db.query_count(sa.select(Emp.id)) == 6

        with pytest.raises(ValueError):
            with db.transaction() as tx:
                tx.execute(sa.insert(Emp).values(name="rb", salary=9))
                tx.execute_many(sa.insert(Emp), [{"name": "rb2", "salary": 9}])
                raise ValueError("boom")
        assert db.query_count(sa.select(Emp.id)) == 6


def test_write_errors(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        with pytest.raises(TypeError, match="只执行写语句"):
            db.execute(sa.select(Emp.id))
        with pytest.raises(TypeError, match="要是 dict"):
            db.execute_many(sa.insert(Emp), [[1, 2]])
        with pytest.raises(TypeError, match="少了"):
            db.execute_many(sa.insert(Emp), [{"name": "x"}, {"salary": 1}])
        with pytest.raises(ValueError, match="空的"):
            db.execute_many(sa.insert(Emp), [])


def test_in_subquery_and_not_exists(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (Dept, Emp) = env
    expensive = sa.select(Emp.dept_id).where(Emp.salary >= 300)
    got = check(
        env, sa.select(Emp.name).where(Emp.dept_id.in_(expensive)).order_by(Emp.id)
    )
    assert [row["name"] for row in got] == ["c", "d"]
    idle = ~sa.select(1).where(Dept.id == Emp.dept_id, Emp.salary > 100).exists()
    got = check(env, sa.select(Dept.name).where(idle))
    assert got == [{"name": "empty"}]


def test_group_by_expression(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    tier = sa.case((Emp.salary >= 300, "hi"), else_="lo")
    got = check(
        env,
        sa.select(tier.label("tier"), sa.func.count().label("n"))
        .group_by(tier)
        .order_by(tier),
    )
    assert got == [{"tier": "hi", "n": 3}, {"tier": "lo", "n": 2}]


def test_compound_with_order_and_limit(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (_, Emp) = env
    stmt = sa.union_all(
        sa.select(Emp.name).where(Emp.salary >= 300),
        sa.select(Emp.name).where(Emp.dept_id == 1),
    ).limit(3)
    check(env, stmt)


def test_cte_join(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    _, db, (Dept, Emp) = env
    totals = (
        sa.select(Emp.dept_id, sa.func.sum(Emp.salary).label("total"))
        .group_by(Emp.dept_id)
        .cte("totals")
    )
    got = check(
        env,
        sa.select(Dept.name, totals.c.total)
        .join(totals, totals.c.dept_id == Dept.id)
        .order_by(Dept.id),
    )
    assert got == [{"name": "eng", "total": 300}, {"name": "ops", "total": 700}]


def test_insert_multiple_values_rows(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    """`values([{...}, {...}])` 是多行 INSERT，不是模板。"""
    app, db, (_, Emp) = env
    with app.app_context():
        assert (
            db.execute(
                sa.insert(Emp).values(
                    [{"name": "m1", "salary": 1}, {"name": "m2", "salary": 2}]
                )
            )
            == 2
        )
        got = fast_rows(
            db, sa.select(Emp.salary).where(Emp.name.like("m_")).order_by(Emp.name)
        )
    assert [row["salary"] for row in got] == [1, 2]


def test_update_and_delete_with_subquery(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    app, db, (_, Emp) = env
    with app.app_context():
        rich = sa.select(Emp.id).where(Emp.salary >= 300)
        assert (
            db.execute(sa.update(Emp).where(Emp.id.in_(rich)).values(note="rich")) == 3
        )
        got = fast_rows(db, sa.select(Emp.note).where(Emp.id.in_(rich)))
        assert {row["note"] for row in got} == {"rich"}
        assert db.execute(sa.delete(Emp).where(Emp.id.in_(rich))) == 3
        assert db.query_count(sa.select(Emp.id)) == 2


def test_statement_needs_app_context(env: tuple[Pboot, Pbatis, t.Any]) -> None:
    """不在应用上下文里拿不到方言，报错要说清楚是上下文的问题。"""
    _, db, (_, Emp) = env
    with pytest.raises(RuntimeError, match="应用上下文"):
        db.query_json(sa.select(Emp.name))
