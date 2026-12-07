变更记录
==========

Version 1.1.1
-------------

- 元数据修正：``requires-python`` 从 ``>=3.8`` 抬到 ``>=3.11``。依赖的
  ``pbatis`` 1.2.x 本身就要求 3.11+，之前声明 3.8 的结果是 pip 在 3.8–3.10 上
  装完 pboot-pbatis 再报 pbatis 装不上。
- 补 ``uv.lock``，CI 的 ``uv run --locked`` 才跑得起来；``tests`` 依赖组补
  ``pytest-asyncio``（pyproject 里配了 ``asyncio_default_fixture_loop_scope``，
  缺插件在 ``filterwarnings=error`` 下会直接把 pytest 打挂）。
- tox/CI 矩阵同步收窄到 3.11 / 3.12（原 3.8–3.10 在 Ubuntu 26.04 runner 上
  setup-python 也拿不到解释器）。

Version 1.1.0
-------------

- 原生快通道补上写与事务：``db.execute()`` 单条写（返回影响行数）、
  ``db.execute_many()`` 一条语句多组参数（整批一个事务）、``db.transaction()``
  返回可 ``with`` 的事务句柄（正常退出提交、抛异常回滚，事务里可继续写和查）。
  写与事务走独立的读写池，不和只读池互相挤占。依赖 ``pbatis-core>=0.8.0``。

Version 1.0.2
-------------

- 快通道默认走连接池：同一 dsn 复用连接（``PBATIS_FAST_POOL`` 开关、
  ``PBATIS_FAST_POOL_SIZE`` 默认 8），``db.query_json(..., pool=False)`` 可单次绕过。
  小查询实测 P50：SQLite 425 µs → 60 µs、PostgreSQL 57 ms → 10 ms、
  MySQL 38 ms → 6 ms。
- ``fast.close_pools()`` 可在改配置或测试收尾时丢掉全部池。

Version 1.0.1
-------------

- 原生快通道：``db.query_json()`` 把只读查询整条下沉到 ``pbatis-core``，
  直接拿 JSON bytes；``db.json_response()`` 直接返回响应对象，RSGI 下由服务端
  补 content-length，Python 侧不 ``json.dumps``；``db.query_count()`` 只要行数。
  60000 行 × 4 列实测：P50 从约 950 ms 降到约 100 ms。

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
