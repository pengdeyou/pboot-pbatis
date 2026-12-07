"""Arrow 的默认策略：谁能自动上、谁必须显式要。

这份表是「实测之后定下来的」，不是随便写的默认值：JSON 与 Arrow 的差别主要
在字节量（Arrow 稳定小 25% 上下）和客户端解析成本（Arrow 零拷贝），服务端
产出成本却要看方言——ClickHouse 原样转发 ``FORMAT ArrowStream``，十万行比
JSON 快 46%；PG / MySQL 得在 Rust 里逐行按列装箱，小结果反而更慢。

所以默认 ``off``（升级前后行为一致），``auto`` 只给 ClickHouse，其余方言要
Arrow 就显式 ``fmt="arrow"``。
"""

from __future__ import annotations

import pytest

from pboot.pbatis.fast import _pick_fmt
from pboot.pbatis.fast import AUTO_ARROW_DIALECTS


def test_default_is_json_everywhere() -> None:
    for dialect in ("sqlite", "postgres", "mysql", "clickhouse"):
        assert _pick_fmt("off", dialect, True, None) == "json"


def test_auto_only_for_clickhouse() -> None:
    assert AUTO_ARROW_DIALECTS == frozenset({"clickhouse"})
    assert _pick_fmt("auto", "clickhouse", True, None) == "arrow"
    for dialect in ("sqlite", "postgres", "mysql"):
        assert _pick_fmt("auto", dialect, True, None) == "json"


def test_auto_without_support_stays_json() -> None:
    assert _pick_fmt("auto", "clickhouse", False, None) == "json"


def test_on_falls_back_when_unsupported() -> None:
    assert _pick_fmt("on", "postgres", True, None) == "arrow"
    assert _pick_fmt("on", "postgres", False, None) == "json"


def test_explicit_arrow_wins_and_errors_when_unsupported() -> None:
    assert _pick_fmt("off", "postgres", True, "arrow") == "arrow"
    assert _pick_fmt("off", "postgres", True, "json") == "json"
    with pytest.raises(ValueError):
        _pick_fmt("on", "postgres", False, "arrow")


def test_unknown_fmt_is_a_mistake_not_a_fallback() -> None:
    with pytest.raises(ValueError):
        _pick_fmt("off", "postgres", True, "csv")
