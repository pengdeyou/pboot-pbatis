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

装配了 ``pbatis-core``（Rust 扩展）时，只读查询可以整条下沉到原生侧：给 dsn、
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

参数用 ``?`` 位置式（序列）或 ``:name`` 命名式（dict）。这条路没有事务、没有
flush，只给只读查询用；SQLite 的 ``:memory:`` 库不共享连接，走不了。

实测（60 000 行 × 4 列，SQLite，RSGI，串行请求 P50）：常规
``select`` + ``json.dumps`` 约 950 ms，``db.query_json`` 约 100 ms。

快通道默认走连接池，同一 dsn 的连接复用，小查询不用每次建连。配置项：
``PBATIS_FAST_POOL``（默认开）、``PBATIS_FAST_POOL_SIZE``（默认 8）；单次绕过用
``db.query_json(sql, pool=False)``。小查询实测 P50：SQLite 425 µs → 60 µs、
PostgreSQL 57 ms → 10 ms、MySQL 38 ms → 6 ms。


Legacy Query Interface
----------------------

You may see uses of ``Model.query`` or ``session.query`` to build queries. That query
interface is considered legacy in Pbatis. Prefer using the
``session.execute(select(...))`` instead.

See :doc:`legacy-query` for documentation.
