# pboot-pbatis

pboot-pbatis 是 [Pboot][] 的扩展，把 [Pbatis][] 接进 pboot 应用：会话跟随应用上下文，
请求结束自动回收，模型基类与查询入口由扩展提供。

[Pboot]: https://gitee.com/pboot-org/pboot
[Pbatis]: https://pypi.org/project/pbatis/

## 安装

```console
$ pip install pboot-pbatis
```

## 最小示例

```python
from pboot import Pboot
from pboot.pbatis import Pbatis
from pbatis.orm import DeclarativeBase, Mapped, mapped_column

app = Pboot(__name__, instance_path="/tmp/example")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///example.sqlite"


class Base(DeclarativeBase):
    pass


db = Pbatis(app, model_class=Base)


class User(db.Model):
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)


with app.app_context():
    db.create_all()

    db.session.add(User(username="example"))
    db.session.commit()

    users = db.session.scalars(db.select(User))
```

`model_class` 传自己的 `DeclarativeBase` 子类，不要直接传 `DeclarativeBase` 本身。

## 分页

`db.paginate(db.select(User), page=1, per_page=20)` 接受请求参数里的 `page` / `per_page`，
缺省回落到默认值，非法值（小于 1 或非整数）返回 404。

## 只读查询：DTO 与流式

列表页、报表、导出这类只读查询不需要 ORM 实例（identity map、脏检查都白搭）。
用 `@dto` 把结果集直接装进 `__slots__` 对象：

```python
from pboot.pbatis import dto


@dto
class UserOut:
    id: int
    username: str


rows = db.dtos(db.select(User.id, User.username), UserOut)
data = [r.to_dict() for r in rows]
```

数据量大时用 `db.stream()`，按批拉取，内存只驻留一个批次：

```python
for batch in db.stream(db.select(User.id, User.username), UserOut, batch=500):
    write_csv(batch)
```

同一条查询下，DTO 通道比 `scalars().all()` 快 4～5 倍（6 万行实测：约 190 ms vs 983 ms）。
DTO 实现优先用 `pbatis.dto`（pbatis 1.2 起提供），旧版 pbatis 自动退回本仓自带实现。

## 许可证

BSD-3-Clause。见 [LICENSE](LICENSE)。
