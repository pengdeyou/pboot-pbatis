"""分块查询（``db.stream_json``）与视图里的同步生成器。

三件事要盯住：

* 拼起来必须跟 ``query_json`` 逐字节一致（同样的行序、同样的 JSON 文本）；
* 真的一块一块给，不是攒完再切；
* 中途 ``close()`` 要立刻停，且之后迭代正常结束（不然客户端一断，查询就挂到
  数据库上跑完为止）。
"""

from __future__ import annotations

import asyncio
import json
import typing as t
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import JsonStreamResult
from pboot.pbatis.fast import native_available

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_stream",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'stream.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def file_db(file_app: Pboot) -> Pbatis:
    db = Pbatis(file_app)

    class Row(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)

    with file_app.app_context():
        db.create_all()
        db.session.add_all([Row(title=f"title-{i:04d}") for i in range(500)])
        db.session.commit()

    return db


def test_returns_closeable_iterator(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        stream = file_db.stream_json("select id from row order by id")
        assert isinstance(stream, JsonStreamResult)
        assert callable(stream.close)


def test_chunks_join_to_whole(file_app: Pboot, file_db: Pbatis) -> None:
    sql = "select id, title from row order by id"
    with file_app.app_context():
        whole = file_db.query_json(sql, fmt="ndjson")
        parts = list(file_db.stream_json(sql, chunk=1024))
        assert len(parts) > 1, "chunk=1024 应该切出多块"
        assert b"".join(parts) == whole


def test_json_fmt_frames_with_brackets(file_app: Pboot, file_db: Pbatis) -> None:
    sql = "select id from row order by id"
    with file_app.app_context():
        parts = list(file_db.stream_json(sql, fmt="json", chunk=1024))
        assert parts[0].startswith(b"[")
        assert parts[-1].endswith(b"]")
        assert len(json.loads(b"".join(parts))) == 500


def test_lazy_until_first_chunk(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        # 建流不发 SQL：表不存在也不该在这一步报错
        stream = file_db.stream_json("select * from no_such_table")
        with pytest.raises(RuntimeError):
            next(stream)


def test_close_stops_iteration(file_app: Pboot, file_db: Pbatis) -> None:
    sql = "select id, title from row order by id"
    with file_app.app_context():
        stream = file_db.stream_json(sql, chunk=256)
        first = next(stream)
        assert first
        stream.close()
        with pytest.raises(StopIteration):
            next(stream)
        # 关两次不炸
        stream.close()


def test_params_are_passed(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        parts = list(
            file_db.stream_json(
                "select title from row where id > ?", [497], fmt="json", chunk=64
            )
        )
        rows = json.loads(b"".join(parts))
        assert [r["title"] for r in rows] == [
            "title-0497",
            "title-0498",
            "title-0499",
        ]


def test_make_response_bridges_sync_generator(file_app: Pboot) -> None:
    """视图返回同步生成器 → 分块响应，且块是逐块到的。"""
    from pboot.web.helpers import make_response

    def body() -> t.Iterator[bytes]:
        yield b"aa"
        yield b"bb"

    with file_app.app_context():
        response = make_response(body())
        assert hasattr(response, "body_iterator")

        async def drain() -> list[bytes]:
            return [chunk async for chunk in response.body_iterator]

        assert asyncio.run(drain()) == [b"aa", b"bb"]


def test_make_response_keeps_tuple_semantics(file_app: Pboot) -> None:
    """``(body, status)`` 不能被当成同步可迭代吞掉。"""
    from pboot.web.helpers import make_response

    with file_app.app_context():
        response = make_response(("hi", 201))
        assert response.status_code == 201
