变更记录
==========

Version 1.0.0
-------------

- 首个 pboot 版本：把 ``pbatis`` 接进 pboot 应用，提供 ``Pbatis`` 扩展、
  请求级 session 与 ``db.session`` / ``db.paginate()`` / ``db.get_or_404()`` 等门面。
- 只读查询走 DTO 通道：
  ``@dto`` 装饰的类配合 ``db.dtos(stmt, Dto)`` 直接映射结果集，
  不构造 ORM 实例；``db.stream(stmt, Dto, batch=500)`` 分批拉取，用于导出与大报表。
- DTO 实现优先使用 ``pbatis.dto``（pbatis 1.2 起提供），旧版 pbatis 自动退回
  本仓自带的等价实现，不强依赖新版本。

从 1.0.0 起只记录 pboot 自身的变更。
