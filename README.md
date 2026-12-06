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

## 许可证

BSD-3-Clause。见 [LICENSE](LICENSE)。