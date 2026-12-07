"""Namespace shim so ``pboot.pbatis`` imports work from a source checkout.

``extend_path`` merges this directory with the installed ``pboot`` package, so
the framework and its other components stay importable while testing from a
checkout. This file is not part of the wheel.
"""

from pkgutil import extend_path
from typing import Any

__path__ = extend_path(__path__, __name__)


def __getattr__(name: str) -> Any:
    """源码树专用：让类型检查把 ``pboot`` 的符号当动态属性看。

    安装后 ``pboot`` 是 pboot-web 提供的真实包，根本不会走到这里；只有从
    源码 tree 里检查 ``pboot.pbatis`` 时，本文件会挡在真正的包前面，于是
    ``from pboot import Pboot`` 这类引用全都解析不到。走 PEP 562 让它们在
    类型检查阶段退化成 Any，比给每个符号手写桩可靠。
    """
    raise AttributeError(name)
