from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.config import get_settings

# 含 app/ 的项目根；SQLite 相对路径据此解析，避免从其它 cwd 启动 uvicorn 时误连到另一份库文件
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_sqlite_database_url(url: str) -> str:
    """把 ``sqlite:///相对路径`` 固定到项目根目录；``:memory:``、绝对路径、非 SQLite 保持不变。"""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return url
    rest = url[len(prefix) :]
    if not rest or rest == ":memory:" or rest.startswith("file:"):
        return url
    # POSIX 绝对路径
    if rest.startswith("/"):
        return url
    # Windows 盘符路径 ``C:/...`` 或 ``C:\...``
    if len(rest) >= 2 and rest[1] == ":":
        return prefix + Path(rest).resolve().as_posix()
    return prefix + (_PROJECT_ROOT / rest).resolve().as_posix()


settings = get_settings()
database_url = _resolve_sqlite_database_url(settings.database_url)

if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
    db_path = database_url.replace("sqlite:///", "", 1)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

connect_args = {}
if database_url.startswith("sqlite"):
    # timeout：多线程批量分析/回测时等待写锁，避免立刻 "database is locked"
    connect_args = {"check_same_thread": False, "timeout": 30}
engine = create_engine(database_url, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
Base = declarative_base()


# 旧库增量补列（create_all 不会给已存在的表加列）：表 → [(列名, 列定义)]
_ADDED_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "reports": [("user_note", "TEXT")],
    "prompt_versions": [("web_search", "BOOLEAN DEFAULT 0"), ("deep_think", "BOOLEAN DEFAULT 1")],
    "backtest_results": [
        ("benchmark_return_pct", "FLOAT"),
        ("buy_trade_date", "DATE"),
        ("buy_price", "FLOAT"),
    ],
}


def init_schema(bind: Engine | None = None) -> list[str]:
    """建表并补齐旧库缺的列；只对真正缺的列执行 ALTER，出错直接抛出。返回补上的 ``表.列``。

    调用前须已导入 ``app.models``（否则 metadata 里没有表）。
    """
    bind = bind or engine
    Base.metadata.create_all(bind=bind)
    added: list[str] = []
    insp = inspect(bind)
    with bind.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            existing = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in columns:
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
    return added


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
