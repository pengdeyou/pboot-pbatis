Configuration
=============


Configuration Keys
------------------

Configuration is loaded from the Pboot ``app.config`` when :meth:`.Pbatis.init_app`
is called. The configuration is not read again after that. Therefore, all configuration
must happen before initializing the application.

A few settings are the exception: :data:`PBATIS_FAST_POOL`, :data:`PBATIS_FAST_POOL_SIZE`
and :data:`PBATIS_ARROW` are read from ``current_app.config`` on every call, so they can
be changed while the application runs.

.. note::

    The application must be created with ``Pboot(__name__, flask_context=True)``.
    :class:`.Pbatis` registers session cleanup through ``app.teardown_appcontext``, and
    without the Flask-style context ``init_app`` raises::

        RuntimeError: teardown_appcontext() needs the Flask request context.

    This is required even for an otherwise pure ASGI-style application.

.. module:: pboot.pbatis.config

.. data:: PBATIS_DATABASE_URI

    The database connection URI used for the default engine. It can be either a string
    or a Pbatis ``URL`` instance. See below and :external:doc:`core/engines` for
    examples.

    At least one of this and :data:`PBATIS_BINDS` must be set.

    .. versionchanged:: 3.0
        No longer defaults to an in-memory SQLite database if not set.

.. data:: PBATIS_ENGINE_OPTIONS

    A dict of arguments to pass to :func:`pbatis.create_engine` for the default
    engine.

    This takes precedence over the ``engine_options`` argument to :class:`.Pbatis`,
    which can be used to set default options for all engines.

    .. versionchanged:: 3.0
        Only applies to the default bind.

    .. versionadded:: 2.4

.. data:: PBATIS_BINDS

    A dict mapping bind keys to engine options. The value can be a string or a
    Pbatis ``URL`` instance. Or it can be a dict of arguments, including the ``url``
    key, that will be passed to :func:`pbatis.create_engine`. The ``None`` key can
    be used to configure the default bind, but :data:`PBATIS_ENGINE_OPTIONS` and
    :data:`PBATIS_DATABASE_URI` take precedence.

    At least one of this and :data:`PBATIS_DATABASE_URI` must be set.

    .. versionadded:: 0.12

.. data:: PBATIS_ECHO

    The default value for ``echo`` and ``echo_pool`` for every engine. This is useful to
    quickly debug the connections and queries issued from Pbatis.

    .. versionchanged:: 3.0
        Sets ``echo_pool`` in addition to ``echo``.

.. data:: PBATIS_RECORD_QUERIES

    If enabled, information about each query during a request will be recorded. Use
    :func:`.get_recorded_queries` to get a list of queries that were issued during the
    request.

    .. versionchanged:: 3.0
        Not enabled automatically in debug or testing mode.

.. data:: PBATIS_TRACK_MODIFICATIONS

    If enabled, all ``insert``, ``update``, and ``delete`` operations on models are
    recorded, then sent in :data:`.models_committed` and
    :data:`.before_models_committed` signals when ``session.commit()`` is called.

    This adds a significant amount of overhead to every session. Prefer using
    Pbatis's :external:doc:`orm/events` directly for the exact information you need.

    .. versionchanged:: 3.0
        Disabled by default.

    .. versionadded:: 2.0

There are no dedicated pool keys: sizing and recycling go through
:data:`PBATIS_ENGINE_OPTIONS` (``pool_size``, ``max_overflow``, ``pool_timeout``,
``pool_recycle``), and ``PBATIS_COMMIT_ON_TEARDOWN`` / ``PBATIS_NATIVE_UNICODE`` do not
exist in this fork.

.. data:: PBATIS_FAST_POOL

    Whether ``db.query_json``, ``db.query_count``, ``db.execute`` and the other
    native-channel methods reuse pooled connections. Defaults to ``True``.

    Pools are cached per ``(dsn, readonly, size)`` and shared inside the process, so
    the same database is not reconnected for every small query. Pass
    ``pool=False`` to a single call to bypass it, or
    :func:`pboot.pbatis.fast.close_pools` to drop every pool after changing the
    configuration or at the end of a test session.

    .. versionadded:: 1.0.2

.. data:: PBATIS_FAST_POOL_SIZE

    Maximum size of each native-channel pool. Defaults to ``8``.

    .. versionadded:: 1.0.2

.. data:: PBATIS_ARROW

    Which format :meth:`.Pbatis.rows_response` emits: ``"off"`` (default, always JSON),
    ``"auto"`` (Arrow only for dialects that can produce it server side, currently
    ClickHouse; everything else stays JSON), or ``"on"`` (Arrow whenever the dialect
    supports it, falling back to JSON).

    A dict selects a value per bind key, with ``"default"`` (or ``"*"``) as the
    fallback::

        app.config["PBATIS_ARROW"] = {"default": "off", "olap": "auto"}

    A view can override it once with ``rows_response(sql, fmt="json")``;
    ``fmt="arrow"`` raises :exc:`ValueError` instead of silently degrading when the
    dialect cannot produce Arrow.

    .. versionadded:: 1.2.0


Connection URL Format
---------------------

See Pbatis's documentation on :external:doc:`core/engines` for a complete
description of syntax, dialects, and options.

A basic database connection URL uses the following format. Username, password, host, and
port are optional depending on the database type and configuration.

.. code-block:: text

    dialect://username:password@host:port/database

Here are some example connection strings:

.. code-block:: text

    # SQLite, relative to Pboot instance path
    sqlite:///project.db

    # PostgreSQL
    postgresql://scott:tiger@localhost/project

    # MySQL / MariaDB
    mysql://scott:tiger@localhost/project

SQLite does not use a user or host, so its URLs always start with _three_ slashes
instead of two. The ``dbname`` value is a file path. Absolute paths start with a
_fourth_ slash (on Linux or Mac). Relative paths are relative to the Pboot application's
:attr:`~pboot.Pboot.instance_path`.


Default Driver Options
----------------------

Some default options are set for SQLite and MySQL engines to make them more usable by
default in web applications.

SQLite relative file paths are relative to the Pboot instance path instead of the
current working directory. In-memory databases use a static pool and
``check_same_thread`` to work across requests.

MySQL (and MariaDB) servers are configured to drop connections that have been idle for
8 hours, which can result in an error like ``2013: Lost connection to MySQL server
during query``. A default ``pool_recycle`` value of 2 hours (7200 seconds) is used to
recreate connections before that timeout.


Engine Configuration Precedence
-------------------------------

Because pboot-pbatis has support for multiple engines, there are rules for which
config overrides other config. Most applications will only have a single database and
only need to use :data:`PBATIS_DATABASE_URI` and :data:`PBATIS_ENGINE_OPTIONS`.

-   If the ``engine_options`` argument is given to :class:`.Pbatis`, it sets default
    options for *all* engines. :data:`PBATIS_ECHO` sets the default value for both
    ``echo`` and ``echo_pool`` for all engines.
-   The options for each engine in :data:`.PBATIS_BINDS` override those defaults.
-   :data:`.PBATIS_ENGINE_OPTIONS` overrides the ``None`` key in
    ``PBATIS_BINDS``, and :data:`.PBATIS_DATABASE_URI` overrides the ``url`` key
    in that engine's options.


Timeouts
--------

Certain databases may be configured to close inactive connections after a period of
time. MySQL and MariaDB are configured for this by default, but database services may
also configure this type of limit. This can result in an error like
``2013: Lost connection to MySQL server during query``.

If you encounter this error, try setting ``pool_recycle`` in the engine options to
a value less than the database's timeout.

Alternatively, you can try setting ``pool_pre_ping`` if you expect the database to close
connections often, such as if it's running in a container that may restart.

See Pbatis's docs on `dealing with disconnects`_ for more information.

.. _dealing with disconnects: https://docs.pbatis.org/core/pooling.html#dealing-with-disconnects


Upgrading an Older Configuration
--------------------------------

The configuration keys are prefixed ``PBATIS_``. There is no fallback for the older
prefix: unknown keys sit in ``app.config`` unused, and ``init_app`` then fails with::

    RuntimeError: Either 'PBATIS_DATABASE_URI' or 'PBATIS_BINDS' must be set.

Rename them before starting the application:

+--------------------------------------+-----------------------------------+
| Old key                              | Key to use                        |
+======================================+===================================+
| ``SQLALCHEMY_DATABASE_URI``          | ``PBATIS_DATABASE_URI``           |
+--------------------------------------+-----------------------------------+
| ``SQLALCHEMY_BINDS``                 | ``PBATIS_BINDS``                  |
+--------------------------------------+-----------------------------------+
| ``SQLALCHEMY_ENGINE_OPTIONS``        | ``PBATIS_ENGINE_OPTIONS``         |
+--------------------------------------+-----------------------------------+
| ``SQLALCHEMY_ECHO``                  | ``PBATIS_ECHO``                   |
+--------------------------------------+-----------------------------------+
| ``SQLALCHEMY_RECORD_QUERIES``        | ``PBATIS_RECORD_QUERIES``         |
+--------------------------------------+-----------------------------------+
| ``SQLALCHEMY_TRACK_MODIFICATIONS``   | ``PBATIS_TRACK_MODIFICATIONS``    |
+--------------------------------------+-----------------------------------+

Four more things change on the way in:

-   Create the app with ``Pboot(__name__, flask_context=True)`` (see the note at the
    top of this page).
-   ``PBATIS_FAST_POOL``, ``PBATIS_FAST_POOL_SIZE`` and ``PBATIS_ARROW`` are new; the
    defaults keep the previous behaviour, so nothing has to be set to upgrade.
-   The native channel needs the ``fast`` extra. Without it ``db.query_json`` and
    friends raise ``ImportError: pbatis.core 需要原生扩展，请先安装：pip install
    pbatis-core``; the ORM (``db.session``, ``db.Model``) works without it.
-   A SQLite in-memory database (``sqlite:///:memory:``) cannot use the native channel,
    because it does not share the connection across the pool. Use a file database in
    tests that call those methods.

The Chinese quick start for this upgrade, with the full key table, is in the Pboot
docs under ``upgrade-to-pbatis``.
