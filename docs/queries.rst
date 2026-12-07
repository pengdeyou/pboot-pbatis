Modifying and Querying Data
===========================


Insert, Update, Delete
----------------------

See Pbatis's `ORM tutorial`_ and other Pbatis documentation for more information
about modifying data with the ORM.

.. _ORM tutorial: https://docs.pbatis.org/tutorial/orm_data_manipulation.html

To insert data, pass the model object to ``db.session.add()``:

.. code-block:: python

    user = User()
    db.session.add(user)
    db.session.commit()

To update data, modify attributes on the model objects:

.. code-block:: python

    user.verified = True
    db.session.commit()

To delete data, pass the model object to ``db.session.delete()``:

.. code-block:: python

    db.session.delete(user)
    db.session.commit()

After modifying data, you must call ``db.session.commit()`` to commit the changes to
the database. Otherwise, they will be discarded at the end of the request.


Select
------

See Pbatis's `Querying Guide`_ and other Pbatis documentation for more
information about querying data with the ORM.

.. _Querying Guide: https://docs.pbatis.org/orm/queryguide.html

Queries are executed through ``db.session.execute()``. They can be constructed
using :func:`~pbatis.sql.expression.select`. Executing a select returns a
:class:`~pbatis.engine.Result` object that has many methods for working with the
returned rows.

.. code-block:: python

    user = db.session.execute(db.select(User).filter_by(username=username)).scalar_one()

    users = db.session.execute(db.select(User).order_by(User.username)).scalars()


Queries for Views
-----------------

If you write a Pboot view function it's often useful to return a ``404 Not Found`` error
for missing entries. pboot-pbatis provides some extra query methods.

-   :meth:`.Pbatis.get_or_404` will raise a 404 if the row with the given id doesn't
    exist, otherwise it will return the instance.
-   :meth:`.Pbatis.first_or_404` will raise a 404 if the query does not return any
    results, otherwise it will return the first result.
-   :meth:`.Pbatis.one_or_404` will raise a 404 if the query does not return exactly
    one result, otherwise it will return the result.

.. code-block:: python

    @app.route("/user-by-id/<int:id>")
    def user_by_id(id):
        user = db.get_or_404(User, id)
        return render_template("show_user.html", user=user)

    @app.route("/user-by-username/<username>")
    def user_by_username(username):
        user = db.one_or_404(db.select(User).filter_by(username=username))
        return render_template("show_user.html", user=user)

You can add a custom message to the 404 error:

    .. code-block:: python

        user = db.one_or_404(
            db.select(User).filter_by(username=username),
            description=f"No user named '{username}'."
        )


Native fast path
----------------

装配了 ``pbatis-core``（Rust 扩展）时，查询可以整条下沉到原生侧：给 dsn、
SQL 和参数，它把结果直接写成 JSON bytes，Python 这边不建 ``Row``、也不
``json.dumps``。适合“接口就是把一张表原样吐出去”的场景。

.. code-block:: python

    @app.get("/orders")
    def orders():
        # 查询 + 序列化都在 Rust 里完成，返回一个普通响应对象
        return db.json_response("select id, amount from orders where state = ?", [1])

三种用法：

-   :meth:`.Pbatis.query_json` 返回 ``JSON bytes``，可以自己塞进别的响应；
-   :meth:`.Pbatis.json_response` 直接返回响应对象，RSGI 下由服务端补
    ``content-length``，一次 FFI 写出；
-   :meth:`.Pbatis.query_count` 只要行数。

参数用 ``?`` 位置式（序列）或 ``:name`` 命名式（dict）。SQLite 的 ``:memory:``
库不共享连接，走不了。

写和事务也在这条路上，走读写池（与只读池分开，读写互不挤占）：

.. code-block:: python

    # 单条写，自动提交，返回影响行数（DDL 给 0）
    db.execute("update todo set done = 1 where id = ?", [7])

    # 一条语句跑多组参数，整批一个事务：有一条失败就全退
    db.execute_many("insert into todo (title) values (?)", [["a"], ["b"]])

    # 事务：正常退出提交，抛异常回滚，事务里可以接着写和查
    with db.transaction() as tx:
        tx.execute("update account set balance = balance - ? where id = ?", [100, 1])
        tx.execute("update account set balance = balance + ? where id = ?", [100, 2])
        rows = tx.query_json("select balance from account where id = ?", [1])

这条路和 ``db.session`` 是两套连接：session 里没 flush 的改动它看不见，反过来
它提交的数据 session 也要重新查才看得到。两件事混用时要明确分工——接口层用原生
通道直出、后台逻辑用 session 走 ORM。

实测（60 000 行 × 4 列，SQLite，RSGI，串行请求 P50）：常规
``select`` + ``json.dumps`` 约 950 ms，``db.query_json`` 约 100 ms。

快通道默认走连接池，同一 dsn 的连接复用，小查询不用每次建连。配置项：
``PBATIS_FAST_POOL``（默认开）、``PBATIS_FAST_POOL_SIZE``（默认 8）；单次绕过用
``db.query_json(sql, pool=False)``。小查询实测 P50：SQLite 425 µs → 60 µs、
PostgreSQL 57 ms → 10 ms、MySQL 38 ms → 6 ms。

ORM 语句直接进快通道（编译桥）
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

快通道的入口原本只认 SQL 字符串——Rust 那边的边界就是「SQL + 参数」。想让
``select(...)`` 也走这条路，就多了一步「把语句编成 SQL 和位置参数」，这步在
Python 侧做，Rust 一行不用改：

.. code-block:: python

    from pbatis import select

    @app.get("/todos")
    def todos():
        return db.rows_response(
            select(Todo.id, Todo.title).where(Todo.done == 0).order_by(Todo.id).limit(50)
        )

``db.query_json`` / ``db.query_arrow`` / ``db.rows_response`` 都直接吃语句，配置
``PBATIS_ARROW`` 照旧生效——也就是说同一份 ORM 写法，出 JSON 还是出 Arrow 还是由
配置决定。

编译结果按**语句结构**缓存（键里带上 ``IN`` 的元素个数，因为 SQL 文本随长度变）。
缓存命中后不再编译，只是从语句的 bind 上把新值按占位符顺序排一遍；建配方时会拿
编译器自己给的参数对一次，对不上一律退回现编现用——正确优先，宁慢不错。

不缓存的情况：``.params(...)`` 显式补值的语句、含不可哈希元素的语句，都会自动走
「每次现编」，结果一样，只是少了那点加速。

能走这条路的范围就是「能编成单条 SELECT 的那部分」：``where`` / ``join`` /
``order_by`` / ``limit`` + ``offset`` / ``group_by`` / ``having`` / ``distinct`` /
子查询 / ``union`` / ``in_`` 都可以。走不了的是只有 session 才做的事——关系装配
（``selectinload`` 这类）、身份映射、``TypeDecorator``、ORM 事件。

写语句也走同一条通道：``db.execute`` / ``db.execute_many`` 以及
``db.transaction()`` 里的 ``tx.execute`` / ``tx.execute_many`` 都直接吃
``insert(...)`` / ``update(...)`` / ``delete(...)``：

.. code-block:: python

    db.execute(insert(Todo).values(title="写一版文档"))

    stmt = insert(Todo).values(title=bindparam("t"), done=bindparam("d"))
    db.execute_many(stmt, [{"t": "a", "d": 0}, {"t": "b", "d": 1}])

    with db.transaction() as tx:
        tx.execute(insert(Todo).values(title="同一事务里"))
        tx.execute(update(Todo).where(Todo.id == 1).values(done=1))

写语句一律按 executemany 风格编译，PostgreSQL 因此不会带上 ``RETURNING``；值按
占位符顺序排好后走同一条原生通道，返回影响行数。语句里写了值的直接执行，传 dict
的按模板取值——少参数会报出缺的是哪几个，空列表直接 ``ValueError``，非 dict 报
「要是 dict」，把 ``select(...)`` 传进来会明确拒绝。

和 session 对齐的两件事，快通道自己做：

-  ``default=`` 的列会在这里补上（标量直接取，``lambda: 42`` 这类按 0 参试一次；
  ``lambda ctx: ctx.get_current_parameters()`` 这种需要上下文的不补，报错让你改用
  ``server_default``）。显式传 ``None`` 的列保持 ``NULL``，不拿默认值覆盖。
-  ``onupdate`` 会补进 UPDATE 的 SET 里：``func.now()`` 这类 SQL 表达式交给编译器
  渲染，Python 可调用按 0 参求值；已经在 ``values(...)`` 里显式写了的列不覆盖。

插入要拿回自增主键，用 ``db.insert``：

.. code-block:: python

    new_id = db.insert(insert(Todo), {"title": "写文档"})        # 6
    new_id = db.insert(insert(Todo).values(title="再来一条"))     # 7

    with db.transaction() as tx:
        new_id = tx.insert(insert(Todo), {"title": "事务里"})

SQLite / MySQL 由驱动直接给；PostgreSQL 没有 ``last_insert_id``，给语句时会自动补
``RETURNING 主键`` 读回来（表得是单列主键），字符串 SQL 在 PG 上会明确报错而不是
猜一个 id。

写语句的编译缓存同样按语句结构命中：``values(title="a")`` 与 ``values(title="two")``
共用一条形状，各取各的值，命中后约 10µs。缓存满了按 LRU 淘汰最旧的一条，不会整表
清空。

分页要 total 时别把行取回来数：

.. code-block:: python

    total = db.query_count(select(Todo.id).where(Todo.done == 0), count_only=True)

``count_only=True`` 会把查询包进 ``select count(*) from (...)``，只回一行一列。

一条查询在一个请求里要跑很多次时（详情页、循环取值），把语句 prepare 一次：

.. code-block:: python

    Q_ONE = db.prepare(select(Todo).where(Todo.id == bindparam("pk")))

    @app.get("/todo/<int:pk>")
    def one(pk: int):
        return Q_ONE.json({"pk": pk})

语句构造约 180µs、编译缓存命中约 10µs——prepare 之后这两段都不再花。实测单条查询
61µs → 41µs（SQLite，池化，1000 次中位数）。只用于查询；写语句请用
``db.execute`` / ``db.insert``。

参数类型照常传：``datetime`` / ``date`` / ``time`` / ``Decimal`` / ``UUID`` 都可以
直接放进表达式，绑定层会转成文本、由方言按列类型解析；PostgreSQL 的 ``numeric``
（金额）也支持 ``int`` / ``float`` / ``Decimal`` 直绑，不必再在 SQL 里写
``$1::text::numeric``。日期转文本用的是 SQL 写法（``2026-01-03 10:30:00.000000``），
和 SQLite 里 SQLAlchemy 的存法一致——用 ``isoformat()`` 那种 ``T`` 分隔会让字符串
比较得出的 ``>=`` 结论偏小，边界那一行会被静默漏掉。

方言与占位符：SQLite 和 MySQL 用 ``?``，PostgreSQL 用 ``$1, $2 …``（借 asyncpg 的
编译器生成，但去掉了它的类型 cast，让服务端按列推断，避免把 BIGINT 的值悄悄窄化成
32 位）。ClickHouse 只认 ``{name:Type}`` 命名参数、类型得由调用方给，这一版直接报
``NotImplementedError``，请照旧写 SQL 字符串并用 dict 传参。

实测（SQLite，3 列，``db.session`` + ``json.dumps`` 对比 ``db.query_json(select(...))``）：
单行 0.58 ms → 0.39 ms；万行 139 ms → 8.7 ms。语句构造本身约 180 µs、首次编译约
0.6 ms，都在缓存与构造之外一次付清；万行规模下这几十微秒在噪声里，单行查询省下的
主要是对象映射和序列化那一段。

列式出口（Arrow）
~~~~~~~~~~~~~~~~~

同一条路还能出 Arrow IPC stream，前端 ``tableFromIPC()`` 直接拿到列式表，不用
``JSON.parse`` 再建对象；同样的数据体积通常小三成左右。四种说法：

-   :meth:`.Pbatis.query_arrow` 拿 bytes；
-   :meth:`.Pbatis.arrow_response` 拿响应对象（content-type 是
    ``application/vnd.apache.arrow.stream``）；
-   :meth:`.Pbatis.arrow_available` 问一句这条库能不能出（不连库）；
-   :meth:`.Pbatis.rows_response` 不用选：出什么由配置决定（见下）。

自动切：``PBATIS_ARROW`` 取 ``off``（默认，永远 JSON）/ ``auto`` / ``on``。
``auto`` 只在「服务端自己就更省」的方言上选 Arrow——目前只有 ClickHouse（它内部
就是列存，``FORMAT ArrowStream`` 只是换个写法，实测十万行比 JSON 快 46%、体积小
47%）。PostgreSQL / MySQL / SQLite 要在 Rust 里逐行按列装箱：三点列的扫描实测
1k 行打平、5k–20k 行慢 10% 上下、100k 行反超 14%，字节稳定少 25%，没有一条能
指望的拐点，所以不自动开；要 Arrow（典型是浏览器端用 Arrow 表直接画图，省掉
JSON 解析）就显式 ``fmt="arrow"``。``on`` 是能出就出，出不了（老 core、内存库）
安静退回 JSON。

也可以按 bind_key 分开配：

.. code-block:: python

    app.config["PBATIS_ARROW"] = {"default": "off", "olap": "auto"}

视图里一行，前后端的接口不用改：

.. code-block:: python

    @app.get("/rows")
    def rows():
        return db.rows_response("select id, name from todo order by id")

某次想强制指定就传 ``fmt``（适合把 ``?format=`` 透进来做调试开关）：

.. code-block:: python

    return db.rows_response(sql, fmt=request.args.get("format"))

``fmt="arrow"`` 在不支持的方言上会直接抛 ``ValueError``，不悄悄降级——那种情况是
调用方写错了，不是环境问题。


分块查询（边查边发）
~~~~~~~~~~~~~~~~~~~~~

一次性取回要先在内存里攒满整个结果，``stream_json`` 不用：

.. code-block:: python

    @app.route("/export")
    def export():
        # 视图像这样直接返回就行，框架负责分块发出去
        return db.stream_json(select(Log).order_by(Log.id), chunk=65536)

拼起来与 ``db.query_json`` 逐字节一致（同样的行序、同样的 JSON 文本），差别只在
什么时候给。110 MB 结果的端到端实测：首字节从 1.93 s 提前到 0.13 s，进程 RSS
峰值 160 MB → 71 MB，代价是总时长多 12%（多出的是分块与线程跳的开销）。

返回值是可迭代对象，带 ``close()``：

- 客户端断开时框架会调它，生产端 20 ms 内收手，连接照常归还；PostgreSQL 上还会
  发 ``CancelRequest``，让库里那条查询立刻停，而不是「断开一个客户端 = 让数据库
  跑完」。
- 所以别靠丢对象来取消——生产端正卡在「等下一块」上，不会自己知道。

``fmt`` 默认 ``ndjson``（一行一个对象，适合日志/导出）；``fmt="json"`` 是第一块
``[``、最后一块 ``]`` 的数组片段，浏览器那边拼起来再 ``JSON.parse`` 也行，但流式
消费一般用 ndjson 更省事。

视图里也不一定非用它：**同步生成器**同样会分块发（``yield`` 几段就发几段），
要自己控制格式时更灵活。

Legacy Query Interface
----------------------

You may see uses of ``Model.query`` or ``session.query`` to build queries. That query
interface is considered legacy in Pbatis. Prefer using the
``session.execute(select(...))`` instead.

See :doc:`legacy-query` for documentation.
