"""原生快通道（``db.query_json`` / ``query_count`` / ``json_response``）。

这些用例覆盖三件容易出错的事：

* bytes 与普通 JSON 接口逐字节一致；
* ``json_response`` 走的是 RSGI 的快终态（``_FastJSONResponse``），不重新 dumps；
* 内存库、坏 SQL 这类边界给的是人话，不是 Rust 侧看不懂的错。
"""

from __future__ import annotations

import json
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import native_available

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_fast",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'fast.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def file_db(file_app: Pboot, tmp_path: Path) -> Pbatis:
    db = Pbatis(file_app)

    class Item(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)

    with file_app.app_context():
        db.create_all()
        db.session.add_all([Item(title=f"t{i}") for i in range(5)])
        db.session.commit()

    return db


def test_query_json_matches_orm_output(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_json("select id, title from item order by id")
        assert json.loads(raw) == [{"id": i + 1, "title": f"t{i}"} for i in range(5)]


def test_query_json_positional_params(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_json("select title from item where id > ? order by id", [3])
        assert json.loads(raw) == [{"title": "t3"}, {"title": "t4"}]


def test_query_json_named_params(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_json(
            "select title from item where title = :name", {"name": "t1"}
        )
        assert json.loads(raw) == [{"title": "t1"}]


def test_query_json_ndjson(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_json(
            "select id from item order by id limit 3", fmt="ndjson"
        )
        assert [json.loads(line) for line in raw.splitlines()] == [
            {"id": 1},
            {"id": 2},
            {"id": 3},
        ]


def test_query_count_does_not_return_rows(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        assert file_db.query_count("select * from item") == 5


def test_json_response_is_fast_path(file_app: Pboot, file_db: Pbatis) -> None:
    from pboot.web._internal.json_fast import _FastJSONResponse

    with file_app.app_context():
        response = file_db.json_response("select id from item order by id limit 1")
        assert type(response) is _FastJSONResponse
        assert response.status_code == 200
        assert response.raw_headers == [
            (b"content-length", b"%d" % len(response.body)),
            (b"content-type", b"application/json"),
        ]
        # body 的类型是 bytes | memoryview
        assert json.loads(bytes(response.body)) == [{"id": 1}]


def test_memory_db_refused(file_app: Pboot) -> None:
    file_app.config["PBATIS_DATABASE_URI"] = "sqlite://"
    db = Pbatis(file_app)

    with file_app.app_context(), pytest.raises(RuntimeError, match="memory"):
        db.query_json("select 1")


def test_bad_sql_raises_with_sql_hint(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context(), pytest.raises(RuntimeError) as info:
        file_db.query_json("select nope from item")
    assert "nope" in str(info.value)


def test_write_is_refused_by_default(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context(), pytest.raises(RuntimeError):
        file_db.query_json("insert into item (title) values ('x')", readonly=True)


def test_multiple_binds_use_right_engine(tmp_path: Path) -> None:
    """bind_key 选的是对应引擎，别串库。"""
    app = Pboot("test_fast_bind", instance_path=str(tmp_path / "i"), flask_context=True)
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'a.db'}"
    app.config["PBATIS_BINDS"] = {"other": f"sqlite:///{tmp_path / 'b.db'}"}
    app.config["PBATIS_RECORD_QUERIES"] = False
    db = Pbatis(app)

    with app.app_context():
        db.engines[None].connect().exec_driver_sql(
            "create table t (n int)"
        ).connection.commit()
        db.engines["other"].connect().exec_driver_sql(
            "create table t (n int)"
        ).connection.commit()
        db.query_json("insert into t values (1)", readonly=False)
        assert db.query_count("select * from t") == 1
        assert db.query_count("select * from t", bind_key="other") == 0


def test_pool_is_reused_and_can_be_bypassed(file_app: Pboot, file_db: Pbatis) -> None:
    from pboot.pbatis import fast

    with file_app.app_context():
        fast.close_pools()
        file_db.query_json("select 1")
        first = dict(fast._POOLS)
        file_db.query_json("select 2")
        assert dict(fast._POOLS) == first  # 第二次没新建池

        file_db.query_json("select 3", pool=False)  # 绕过池也能跑
        assert dict(fast._POOLS) == first

        fast.close_pools()
        assert fast._POOLS == {}


def test_config_can_disable_pool(file_app: Pboot, file_db: Pbatis) -> None:
    """配置关掉池后，查询仍能跑，但不再建池。"""
    from pboot.pbatis import fast

    file_app.config["PBATIS_FAST_POOL"] = False
    with file_app.app_context():
        fast.close_pools()
        assert json.loads(file_db.query_json("select id from item limit 1")) == [
            {"id": 1}
        ]
        assert fast._POOLS == {}


def test_missing_database_file_says_so(file_app: Pboot, tmp_path: Path) -> None:
    """文件库不存在时，报错要点明路径，别只给一句 unable to open。"""
    file_app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'nope.db'}"
    db = Pbatis(file_app)

    with file_app.app_context(), pytest.raises(RuntimeError, match="nope.db"):
        db.query_json("select 1")


def test_execute_returns_affected_rows(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        assert file_db.execute("update item set title = 'x' where id <= ?", [2]) == 2
        assert file_db.query_count("select * from item where title = 'x'") == 2
        assert file_db.execute("insert into item (title) values (?)", ["new"]) == 1


def test_execute_many_runs_in_one_transaction(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        n = file_db.execute_many(
            "insert into item (id, title) values (?, ?)",
            [(10, "a"), (11, "b"), (12, "c")],
        )
        assert n == 3
        assert file_db.query_count("select * from item where id >= 10") == 3


def test_execute_many_rolls_back_the_whole_batch(
    file_app: Pboot, file_db: Pbatis
) -> None:
    """第三条撞主键：前两条也不能留下来。"""
    with file_app.app_context(), pytest.raises(RuntimeError):
        file_db.execute_many(
            "insert into item (id, title) values (?, ?)",
            [(20, "a"), (21, "b"), (1, "dup")],
        )
    with file_app.app_context():
        assert file_db.query_count("select * from item where id >= 20") == 0


def test_transaction_commits_and_is_visible(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        with file_db.transaction() as tx:
            assert tx.execute("insert into item (title) values (?)", ["tx"]) == 1
            # 事务里看得见自己没提交的数据
            assert tx.query_count("select * from item where title = 'tx'") == 1
        assert file_db.query_count("select * from item where title = 'tx'") == 1


def test_transaction_rolls_back_on_error(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        with pytest.raises(RuntimeError):
            with file_db.transaction() as tx:
                tx.execute("insert into item (title) values (?)", ["boom"])
                raise RuntimeError("boom")
        assert file_db.query_count("select * from item where title = 'boom'") == 0


def test_transaction_manual_rollback(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        tx = file_db.transaction()
        tx.execute("insert into item (title) values (?)", ["manual"])
        assert tx.active
        tx.rollback()
        assert not tx.active
        assert file_db.query_count("select * from item where title = 'manual'") == 0


def test_transaction_query_json_inside(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        with file_db.transaction() as tx:
            tx.execute("insert into item (id, title) values (?, ?)", [99, "inside"])
            assert json.loads(
                tx.query_json("select title from item where id = 99")
            ) == [{"title": "inside"}]


def test_write_pool_is_separate_from_read_pool(
    file_app: Pboot, file_db: Pbatis
) -> None:
    from pboot.pbatis import fast

    with file_app.app_context():
        fast.close_pools()
        file_db.query_json("select 1")
        assert len(fast._POOLS) == 1
        file_db.execute("update item set title = 'y' where id = 1")
        assert len(fast._POOLS) == 2  # 读写各一只池，别互相挤占


def test_readonly_pool_still_rejects_writes(
    file_app: Pboot, file_db: Pbatis, tmp_path: Path
) -> None:
    from pboot.pbatis import fast

    pool = fast._pool_for(f"sqlite:///{tmp_path / 'fast.db'}", True, 8)
    with pytest.raises(Exception, match="只读"):
        pool.execute("delete from item")


def test_concurrent_writes_share_the_write_pool(
    file_app: Pboot, file_db: Pbatis
) -> None:
    """8 条线程同时写同一个 sqlite 文件：靠池 + busy_timeout，不该报 BUSY。"""
    import threading

    errors: list[BaseException] = []

    def worker(k: int) -> None:
        try:
            with file_app.app_context():
                for i in range(20):
                    file_db.execute(
                        "insert into item (title) values (?)", [f"c{k}-{i}"]
                    )
        except BaseException as exc:  # noqa: BLE001 - 线程里只负责回传
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert errors == []
    with file_app.app_context():
        assert file_db.query_count("select * from item where title like 'c%'") == 160
