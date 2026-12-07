"""``db.rows_response`` 与 ``PBATIS_ARROW``：一条 SQL 出去，格式由配置定。

要点：

* 默认 ``off``，行为和以前完全一样（永远 JSON）；
* ``auto`` 只在 ClickHouse 这类「服务端更省」的方言上选 Arrow；
* ``on`` 能出就出，出不了（老 core / 内存库）安静退回 JSON；
* 视图传 ``fmt`` 可以压过配置，``fmt="arrow"`` 在不支持的方言上直接报错。
"""

from __future__ import annotations

import typing as t
from pathlib import Path

import pbatis as sa
import pytest

from pboot import Pboot
from pboot.pbatis import Pbatis
from pboot.pbatis.fast import arrow_available
from pboot.pbatis.fast import arrow_mode
from pboot.pbatis.fast import native_available
from pboot.pbatis.fast import rows_response
from pboot.web._internal.arrow_fast import ARROW_STREAM_MEDIA_TYPE


@pytest.fixture
def file_app(tmp_path: Path) -> Pboot:
    app = Pboot(
        "test_auto_fmt",
        instance_path=str(tmp_path / "instance"),
        flask_context=True,
    )
    app.config["PBATIS_DATABASE_URI"] = f"sqlite:///{tmp_path / 'auto_fmt.db'}"
    app.config["PBATIS_RECORD_QUERIES"] = False
    return app


@pytest.fixture
def file_db(file_app: Pboot) -> Pbatis:
    db = Pbatis(file_app)

    class Item(db.Model):
        id = sa.Column(sa.Integer, primary_key=True)
        title = sa.Column(sa.String)

    with file_app.app_context():
        db.create_all()
        db.session.add_all([Item(title=f"t{i}") for i in range(3)])
        db.session.commit()

    return db


def _ctype(resp: t.Any) -> str:
    headers: dict[bytes, bytes] = dict(resp.raw_headers)
    return headers[b"content-type"].decode()


# ---- 纯函数：优先级与边界，不连库 ----------------------------------------


def test_pick_off_always_json() -> None:
    from pboot.pbatis.fast import _pick_fmt

    assert _pick_fmt("off", "clickhouse", True, None) == "json"
    assert _pick_fmt("off", "sqlite", True, None) == "json"


def test_pick_auto_only_on_cheap_dialects() -> None:
    from pboot.pbatis.fast import (
        AUTO_ARROW_DIALECTS,
        _pick_fmt,
    )

    assert "clickhouse" in AUTO_ARROW_DIALECTS
    assert _pick_fmt("auto", "clickhouse", True, None) == "arrow"
    assert _pick_fmt("auto", "postgresql", True, None) == "json"
    assert _pick_fmt("auto", "clickhouse", False, None) == "json"


def test_pick_on_falls_back_when_unavailable() -> None:
    from pboot.pbatis.fast import _pick_fmt

    assert _pick_fmt("on", "sqlite", True, None) == "arrow"
    assert _pick_fmt("on", "mysql", False, None) == "json"


def test_pick_explicit_wins() -> None:
    from pboot.pbatis.fast import _pick_fmt

    assert _pick_fmt("on", "sqlite", True, "json") == "json"
    assert _pick_fmt("off", "sqlite", True, "arrow") == "arrow"


def test_pick_explicit_arrow_unavailable_raises() -> None:
    from pboot.pbatis.fast import _pick_fmt

    with pytest.raises(ValueError, match="出不了 Arrow"):
        _pick_fmt("auto", "mysql", False, "arrow")


def test_pick_rejects_unknown_fmt() -> None:
    from pboot.pbatis.fast import _pick_fmt

    with pytest.raises(ValueError, match="只能是"):
        _pick_fmt("off", "sqlite", True, "parquet")


# ---- 配置读取 ------------------------------------------------------------


def test_mode_defaults_off(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        assert arrow_mode() == "off"
        assert file_db.arrow_mode() == "off"


@pytest.mark.parametrize(
    ("raw", "want"),
    [("on", "on"), ("Auto", "auto"), (" FALSE ", "off"), (True, "on"), (0, "off")],
)
def test_mode_aliases(file_app: Pboot, raw: t.Any, want: str) -> None:
    file_app.config["PBATIS_ARROW"] = raw
    with file_app.app_context():
        assert arrow_mode() == want


def test_mode_per_bind_key(file_app: Pboot, file_db: Pbatis) -> None:
    file_app.config["PBATIS_ARROW"] = {"default": "off", "olap": "auto"}
    with file_app.app_context():
        assert arrow_mode() == "off"
        assert arrow_mode(bind_key="olap") == "auto"
        assert arrow_mode(bind_key="nope") == "off"


def test_mode_typo_raises(file_app: Pboot) -> None:
    file_app.config["PBATIS_ARROW"] = "arow"
    with file_app.app_context(), pytest.raises(ValueError, match="off / auto / on"):
        arrow_mode()


# ---- 端到端（sqlite：支持 Arrow，看看配置怎么落到响应头） -----------------


@pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)
def test_rows_response_off_is_json(file_app: Pboot, file_db: Pbatis) -> None:
    with file_app.app_context():
        assert arrow_available(file_db)
        resp = file_db.rows_response("select id, title from item order by id")
        assert _ctype(resp) == "application/json"
        assert b"t0" in resp.body


@pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)
def test_rows_response_on_is_arrow(file_app: Pboot, file_db: Pbatis) -> None:
    file_app.config["PBATIS_ARROW"] = "on"
    with file_app.app_context():
        resp = rows_response(file_db, "select id, title from item order by id")
        assert _ctype(resp) == ARROW_STREAM_MEDIA_TYPE
        assert resp.body[:4] == b"\xff\xff\xff\xff"


@pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)
def test_rows_response_auto_keeps_json_on_sqlite(file_app: Pboot, file_db: Pbatis) -> None:
    file_app.config["PBATIS_ARROW"] = "auto"
    with file_app.app_context():
        resp = file_db.rows_response("select id, title from item order by id")
        assert _ctype(resp) == "application/json"


@pytest.mark.skipif(
    not native_available(), reason="没装 pbatis-core，快通道没有原生实现"
)
def test_rows_response_fmt_overrides_config(file_app: Pboot, file_db: Pbatis) -> None:
    file_app.config["PBATIS_ARROW"] = "on"
    with file_app.app_context():
        resp = file_db.rows_response(
            "select id from item order by id", fmt="json"
        )
        assert _ctype(resp) == "application/json"
