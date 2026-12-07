"""Arrow 出口（``db.query_arrow`` / ``db.arrow_response``）。

要点：

* 出来的是真 Arrow IPC stream，``pyarrow`` 能直接读；
* 与 ``query_json`` 同一份数据，列名、行序都不变；
* ``arrow_response`` 走 RSGI 的快终态，content-type 是 Arrow 的媒体类型。
"""

from __future__ import annotations

from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import arrow_available
from pboot.pbatis.fast import native_available

pa = pytest.importorskip("pyarrow")

pytestmark = pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_fast_arrow",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'fast_arrow.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def file_db(file_app: Pboot) -> Pbatis:
    db = Pbatis(file_app)

    class Item(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)
        price = sa.Column(sa.Float)

    with file_app.app_context():
        db.create_all()
        db.session.add_all([Item(title=f"t{i}", price=i * 1.5) for i in range(5)])
        db.session.commit()

    return db


def _read(raw: bytes) -> pa.Table:
    return pa.ipc.open_stream(pa.py_buffer(raw)).read_all()


def test_query_arrow_roundtrip(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_arrow("select id, title, price from item order by id")
    table = _read(raw)
    assert table.column_names == ["id", "title", "price"]
    assert table.num_rows == 5
    assert table.column("title").to_pylist() == [f"t{i}" for i in range(5)]
    assert table.column("price").to_pylist() == [i * 1.5 for i in range(5)]


def test_query_arrow_matches_json(file_app: Pboot, file_db: Pbatis) -> None:
    import json

    with file_app.app_context():
        sql = "select id, title from item where id > ? order by id"
        arrow_rows = _read(file_db.query_arrow(sql, [2])).to_pylist()
        json_rows = json.loads(file_db.query_json(sql, [2]))
    assert arrow_rows == json_rows


def test_query_arrow_single_connection(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        raw = file_db.query_arrow("select id from item order by id", pool=False)
    assert _read(raw).column("id").to_pylist() == [1, 2, 3, 4, 5]


def test_arrow_response_is_fast_path(file_app: Pboot, file_db: Pbatis) -> None:
    from pboot.web._internal.arrow_fast import _FastArrowResponse
    from pboot.web._internal.arrow_fast import ARROW_STREAM_MEDIA_TYPE

    with file_app.app_context():
        response = file_db.arrow_response("select id from item order by id limit 2")
        assert type(response) is _FastArrowResponse
        assert response.raw_headers == [
            (b"content-length", b"%d" % len(response.body)),
            (b"content-type", ARROW_STREAM_MEDIA_TYPE.encode()),
        ]
        assert _read(bytes(response.body)).column("id").to_pylist() == [1, 2]


def test_arrow_available_on_sqlite(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        assert arrow_available(file_db) is True
        assert arrow_available(file_db, bind_key=None) is True


def test_arrow_available_false_for_memory_db(file_app: Pboot) -> None:
    file_app.config["PBATIS_DATABASE_URI"] = "sqlite://"
    db = Pbatis(file_app)
    with file_app.app_context():
        assert arrow_available(db) is False
