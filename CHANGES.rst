变更记录
==========

Version 1.6.1
-------------

- **修文档里的配置键**：``docs/config.rst``、``binds.rst``、``quickstart.rst``、
  ``record-queries.rst``、``track-modifications.rst`` 里还写着 ``SQLALCHEMY_*``——
  这些键在代码里根本不存在（实现只读 ``PBATIS_*``），照着抄会得到
  「Either 'PBATIS_DATABASE_URI' or 'PBATIS_BINDS' must be set」。
- ``docs/config.rst`` 补上 ``PBATIS_FAST_POOL`` / ``PBATIS_FAST_POOL_SIZE`` /
  ``PBATIS_ARROW`` 三个键，开头写明应用必须 ``Pboot(..., flask_context=True)``，
  末尾新增「Upgrading an Older Configuration」：旧键对照表、静默忽略后的报错原文、
  ``fast`` 额外依赖、内存库走不了快通道。
- ``docs/quickstart.rst`` 的示例补上 ``flask_context=True``。

Version 1.6.0
-------------

- **``db.stream_json(sql, params=None, *, bind_key=None, fmt="ndjson", chunk=65536, readonly=True)``：
  分块查询**。返回一个可迭代对象，每块是几百 KB 以内的 ``bytes``，拼起来与
  ``db.query_json`` 逐字节一致；在视图里 ``return db.stream_json(stmt)`` 就是分块响应，
  第一个字节在「查完」之前就发出去。内存只占 ``chunk`` 那么多：110 MB 结果的
  端到端样例里，进程 RSS 峰值 71 MB（一次性取回要 160 MB，回落后还挂着 345 MB）。
- **返回的是可关闭的迭代器，不是生成器**。客户端断开时框架调 ``close()``，底层
  立刻取消（PG 会连带发 ``CancelRequest`` 让库里的查询停下）。靠丢对象不管用：
  生产端会卡在「等下一块」上。
- **视图返回同步生成器就能分块**：``make_response`` 新增一条分支，把同步可迭代
  搬成异步迭代器（每块一次线程跳），空行、元组语义都保持原样。
- **ClickHouse 编译桥**：``sqlcompile`` 支持 ``clickhouse``——ORM 语句编译成
  ``{p1:Int64}`` 命名参数，``db.execute`` / ``execute_many`` / ``insert`` 直连 CH，
  ``db.prepare`` 的 ``values()`` 给出 dict。CH 没有事务和自增主键：``db.insert``
  返回 ``None``，写操作逐行执行、行数累加。
- 依赖下限提到 ``pbatis-core>=0.11.0``（``stream_json`` / ``JsonStream.close``）。
- 新增 ``tests/test_stream.py``、``tests/test_arrow_policy.py``、
  ``tests/test_clickhouse_compile.py``。

Version 1.5.0
-------------

- **``db.prepare(stmt)``：语句只构造、编译一次**。返回的句柄每次只排
  ``bindparam`` 的值：``Q_ONE = db.prepare(select(Todo).where(Todo.id == bindparam("pk")))``，
  请求里 ``Q_ONE.json({"pk": 5})`` / ``Q_ONE.count(...)``。语句构造约 180µs、编译缓存
  命中约 10µs，prepare 之后这两段都没了；实测单条查询 61µs → 41µs（sqlite，池化）。
  只用于查询，写语句会明确报错。
- **``db.insert(stmt, params)``：插入一行并返回自增主键**。SQLite / MySQL 由驱动
  直接给；PostgreSQL 自动补 ``RETURNING 主键`` 读回来（表得是单列主键），字符串 SQL
  在 PG 上明确报错而不是瞎猜。事务里对应 ``tx.insert(...)``。
- **``db.query_count(stmt, count_only=True)``**：把查询包进
  ``select count(*) from (...)``，由数据库数，只回一行一列。分页要 total 时用这个，
  别再 ``len(rows)``。
- **``onupdate`` 在写路径生效**：``Column(onupdate=...)`` 会被补进 UPDATE 的 SET 里
  （SQL 表达式交给编译器渲染，Python 可调用按 0 参求值），显式写在 ``values(...)``
  里的列不覆盖。以前这一列在快通道上永远不动。
- **编译缓存改成 LRU**：满 1024 条只淘汰最旧的一条，不再整表 ``clear()``（原来会在
  那一刻出 600µs 量级的尖刺）。
- **``execute_many`` 的默认值计划只算一次**：以前每行都重建列字典，1000 行
  ``1.97ms → 1.08ms``（约 1µs/行）。
- **粘合层缓存**：dsn / 方言 / 池配置按 engine 记住（``WeakKeyDictionary``），
  ``pboot`` 的 import 提到模块级。``select 1`` 走池化通道 19.0µs → 14.7µs。
- ``fast`` 下限提到 ``pbatis-core>=0.10.0``（新增 ``execute_id``，PostgreSQL 每连接
  语句缓存，SQLite ``prepare_cached``）。

Version 1.4.0
-------------

- **写与事务也吃语句**：``db.execute`` / ``db.execute_many`` / ``db.transaction()``
  里的 ``tx.execute`` / ``tx.execute_many`` 现在接受 ``insert(...)`` / ``update(...)``
  / ``delete(...)``，不用再自己拼 SQL 字符串。写语句一律按 executemany 风格编译
  （PostgreSQL 因此不会带 ``RETURNING``），值按占位符顺序排好走同一条原生通道。
- ``db.execute(stmt)`` 直接用语句里写的值；``db.execute(stmt, {...})`` 与
  ``db.execute_many(stmt, [rows])`` 把语句当模板，按命名参数取值。模板少传参数会
  明确报「这一行少了 [...] 这几个参数」，空列表报 ``ValueError``，非 dict 报
  「要是 dict」。
- Python 侧 ``default=`` 的列自动补默认值（标量直接取，可调用对象按 0 参试一次）；
  显式传 ``None`` 的列保持 ``NULL``，不拿默认值覆盖。``onupdate`` 与 ``server_default``
  由数据库负责，快通道不模拟——写路径不经过 session，``onupdate`` 不会自动生效。
- 写语句的编译缓存修好了：DML 的 values 绑定会被编译器克隆，原来按对象身份匹配
  位置永远落空，等于每次现编（首次 622µs 之后仍是 622µs）；现在按名字兜底匹配，
  同形语句命中约 10µs，``values(title="a")`` 与 ``values(title="two")`` 共用一条形状
  但各取各的值。
- 传 ``select(...)`` 进写入口会明确 ``TypeError``（只执行写语句），别指望它返回行。
- 新增两个测试矩阵：``tests/test_compile_bridge_matrix.py``（SQLite 上 34 个用例，
  覆盖比较/集合/聚合/连接/子查询/联合/CTE/窗口/函数/字面量，以及 insert 三形态、
  insert-from-select、update 含自增表达式、update_many 命名绑定、delete、默认值与
  显式 NULL、写缓存复用、事务提交与回滚）；``tests/test_compile_bridge_live.py``
  （PostgreSQL / MySQL 真库，配 ``PBATIS_LIVE_PG`` / ``PBATIS_LIVE_MYSQL`` 才跑）。
- ``fast`` 下限提到 ``pbatis-core>=0.9.4``：日期参数改成 SQL 写法
  （``2026-01-03 10:30:00.000000``），SQLite 上 ``WHERE ts >= :t`` 不再漏掉边界行。

Version 1.3.0
-------------

- 新增**编译桥**：``db.query_json`` / ``db.query_arrow`` / ``db.rows_response``
  现在直接吃 ORM 语句（``select(...)``），会在 Python 侧编成「SQL + 位置参数」再走
  同一条快通道，Rust 不用改。``PBATIS_ARROW`` 对语句一样生效。
- 编译结果按语句结构缓存（键里带 ``IN`` 的元素个数），命中后不再编译，只按占位符
  顺序取新值；建配方时用编译器自己的参数校验一遍，对不上就退回现编现用。
  ``.params(...)`` 这类显式补值的语句不改结果，只是不缓存。
- 支持范围是「能编成单条 SELECT」的那部分：``where`` / ``join`` / ``order_by`` /
  ``limit`` / ``offset`` / ``group_by`` / ``having`` / ``distinct`` / 子查询 /
  ``union`` / ``in_``。关系装配、身份映射、``TypeDecorator``、ORM 事件与写操作不走。
- 方言占位符：SQLite / MySQL 用 ``?``，PostgreSQL 用 ``$1, $2 …``（asyncpg 的编译器
  生成，但去掉类型 cast，交给服务端按列推断）。ClickHouse 只认 ``{name:Type}``，
  这一版直接 ``NotImplementedError``。
- 传语句时不能再传 ``params``（值写在表达式里），误传会明确 ``TypeError``。
- ``fast`` 额外依赖下限提到 ``pbatis-core>=0.9.3``：日期与定点数参数、PostgreSQL 的
  ``numeric`` 直绑都在那个版本里。

Version 1.2.0
-------------

- 新增 ``db.rows_response()``：一条 SQL 出去，JSON 还是 Arrow 由配置决定，视图
  不用再选方法。
- 新增配置 ``PBATIS_ARROW``：``off``（默认，永远 JSON，与升级前完全一致）/
  ``auto`` / ``on``，支持按 bind_key 写字典。``auto`` 只对 ClickHouse 这类服务端
  自己就能出 Arrow 的方言生效（十万行实测比 JSON 快 46%、体积小 47%），其余方言
  仍走 JSON——它们在 Rust 里逐行装箱，反而更慢。
- 新增 ``db.arrow_mode()``，返回当前生效的模式。
- ``rows_response(..., fmt="json"|"arrow")`` 可单次覆盖配置；``fmt="arrow"`` 在不
  支持的方言上直接 ``ValueError``，不悄悄降级。

Version 1.1.8
-------------

- ClickHouse 也走 Arrow 了（``pbatis-core 0.9.2`` 用服务端 ``FORMAT ArrowStream``
  直出），``arrow_available()`` 现在是四个方言全 True。
- ``fast`` 额外依赖注释更新：Arrow 出口要 ``pbatis-core>=0.9.2``。

Version 1.1.7
-------------

- ``arrow_available()`` 改用 ``pbatis.core.supports_arrow(dsn)`` 判断方言能力位，
  不再只看「装了 pbatis-core 没有」。ClickHouse 现在会如实回答 False，而不是等到
  查询时才抛错。
- 依赖下限提到 ``pbatis>=1.3.1``；Arrow 方言从 sqlite 扩到 PostgreSQL / MySQL。

Version 1.1.6
-------------

- 1.1.5 的 ``typing`` 任务红了一格：``fast.query_arrow`` 里对 ``core.query_arrow``
  的返回值多套了一层 ``t.cast``，mypy 的 ``redundant-cast`` 直接判死。去掉即可，
  行为不变（纯类型标注问题，wheel 内容等价）。

Version 1.1.5
-------------

- 1.1.4 的 wheel 是在方法还没挂上 ``Pbatis`` 时打出来的（PyPI 上那版只有
  ``fast.*`` 函数，``db.query_arrow`` 会掉到 ``__getattr__``）。本版补齐
  ``Pbatis.query_arrow`` / ``arrow_response`` / ``arrow_available``，并把
  ``tests/test_fast_arrow.py`` 一并带上；功能与依赖要求同 1.1.4。

Version 1.1.4
-------------

- 新增 Arrow 出口：``db.query_arrow()`` / ``db.arrow_response()`` /
  ``db.arrow_available()``，以及同名的 ``fast.*`` 函数。查询直出 Arrow IPC stream，
  ``return db.arrow_response("select ...")`` 就能给前端
  ``tableFromIPC(await res.arrayBuffer())`` 解码。走与 ``query_json`` 同一只连接池，
  需要 ``pbatis>=1.3.0`` + ``pbatis-core>=0.9.0``（方言侧目前只有 sqlite 接好，
  其余方言会明确报「还没有 Arrow 输出」）。
- 依赖下限提到 ``pboot-web>=7.0.5``、``pbatis>=1.3.0``：前者有
  ``arrow_bytes_response``，后者有 ``core.query_arrow``。

Version 1.1.3
-------------

- 依赖下限提到 ``pbatis>=1.2.7``：上游给 ``@dto`` 补了 ``@dataclass_transform``，
  又修掉 ``map_rows`` 类型变量绑错 ``DTO`` 的问题，pboot-pbatis 的测试才可能通过
  类型检查。
- mypy 范围回到 ``src`` + ``tests``（33 个文件零报错）。测试里只剩三处
  ``to_dict`` / ``keys`` / ``from_rows`` 的 ``# type: ignore[attr-defined]``——
  那几个方法是装饰器运行时挂上去的，类型系统描述不了。

Version 1.1.2
-------------

- 静态类型检查转绿：mypy 跑 ``src`` 零报错（CI 的 ``typing`` job 之前是红的）。
  做法是给源码 tree 里的 ``src/pboot/__init__.py`` 命名空间 shim 加 PEP 562
  ``__getattr__``——它会挡住真正的 ``pboot`` 包，导致 ``from pboot import Pboot``
  在类型检查时解析不到。
- ``fast`` 里对 ``pbatis_core`` 的调用补 ``cast``（Rust 扩展没有 stub），
  ``_Tx.__exit__`` 补全注解。
- 新增并发写回归用例：8 线程 × 20 次 ``db.execute`` 写同一个 SQLite 文件，
  验证池复用与 ``busy_timeout`` 不会抛 SQLITE_BUSY。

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
