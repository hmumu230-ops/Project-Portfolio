"""SQLite / PostgreSQL 数据库访问层。

只使用 SQLAlchemy Core 和两种数据库都支持的写法。所有查询都显式带 tenant_id，
避免一家公司的数据被另一家公司读到。
"""

import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from pydantic import ValidationError
from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    event,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from market_sim.config import ConfigError, load_env, project_root, read_secret
from market_sim.schemas import SimulationRun


class DatabaseError(RuntimeError):
    """数据库错误。对外只给中文概括，不暴露 SQL 参数或连接密码。"""


metadata = MetaData()

runs = Table(
    "runs",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("run_id", String(64), primary_key=True),
    Column("product_id", String(128), nullable=False),
    Column("platform_id", String(64), nullable=False),
    Column("question", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("n_personas", Integer, nullable=False),
    Column("overrides", JSON, nullable=False),
    Column("stats", JSON, nullable=False),
    Column("analysis", JSON, nullable=False),
    Column("usage", JSON, nullable=False),
    Column("errors", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Index("ix_runs_tenant_created", "tenant_id", "created_at"),
)

personas = Table(
    "personas",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("run_id", String(64), primary_key=True),
    Column("persona_id", String(64), primary_key=True),
    Column("sort_order", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "run_id"], ["runs.tenant_id", "runs.run_id"], ondelete="CASCADE"
    ),
)

stage_results = Table(
    "stage_results",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("run_id", String(64), primary_key=True),
    Column("persona_id", String(64), primary_key=True),
    Column("stage_id", String(64), primary_key=True),
    Column("stage_order", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "run_id", "persona_id"],
        ["personas.tenant_id", "personas.run_id", "personas.persona_id"],
        ondelete="CASCADE",
    ),
)

reports = Table(
    "reports",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("run_id", String(64), primary_key=True),
    Column("structured", JSON, nullable=False),
    Column("markdown", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "run_id"], ["runs.tenant_id", "runs.run_id"], ondelete="CASCADE"
    ),
)

chat_messages = Table(
    "chat_messages",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("chat_id", String(128), primary_key=True),
    Column("message_id", String(128), primary_key=True),
    Column("role", String(16), nullable=False),
    Column("user_id", String(128), nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Index("ix_chat_tenant_chat_created", "tenant_id", "chat_id", "created_at"),
)

SECRET_KEYS = {"api_key", "apikey", "secret", "token", "password", "authorization", "cookie"}
TENANT_ID_PATTERN = re.compile(r"^[a-z0-9_]+$")
VALID_STATUSES = {"queued", "running", "completed", "failed"}


def check_tenant_id(tenant_id: str) -> None:
    if (
        not isinstance(tenant_id, str)
        or len(tenant_id) > 64
        or not TENANT_ID_PATTERN.fullmatch(tenant_id)
    ):
        raise DatabaseError("租户 id 格式不正确")


def require_aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None:
        raise DatabaseError(f"{name} 必须带时区，统一使用 UTC")
    return value.astimezone(UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    # SQLite 读出来时可能没有时区；这里按写入约定补回 UTC，其他时区也统一换算。
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _fail(message: str) -> None:
    raise DatabaseError(message) from None


def _check_json_basic(value: Any, name: str) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{name} 里的数字必须是有限值")
        return
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                _fail(f"{name} 里的对象键必须是字符串")
            _check_json_basic(child, name)
        return
    if isinstance(value, list):
        for child in value:
            _check_json_basic(child, name)
        return
    _fail(f"{name} 必须只包含 JSON 基本类型")


def _scan_secret_keys(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise DatabaseError("JSON 字段里的对象键必须是字符串")
            key_text = key
            normalized_key = key_text.lower().replace("-", "_")
            looks_secret = normalized_key in SECRET_KEYS or any(
                normalized_key.endswith("_" + secret_key) for secret_key in SECRET_KEYS
            )
            if looks_secret:
                raise DatabaseError(f"不能保存包含密钥样式字段的数据：{path + key_text}")
            _scan_secret_keys(child, f"{path}{key_text}.")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _scan_secret_keys(child, f"{path}{index}.")


def _check_json(value: Any, name: str) -> None:
    _check_json_basic(value, name)
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        _fail(f"{name} 包含无法写入 JSON 字段的数据")
    _scan_secret_keys(value)


def mask_database_url(database_url: str) -> str:
    """给连接串中的密码打码；只用于运维日志，不用于常规报错。"""

    parts = urlsplit(database_url)
    query_has_secret = False
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        key_name = key.lower().replace("-", "_")
        if key_name in SECRET_KEYS or key_name.endswith(
            ("password", "secret", "token", "api_key", "apikey")
        ):
            query_has_secret = True
    query = "masked=***" if query_has_secret else parts.query
    if parts.password is None:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    user = parts.username or ""
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    auth = f"{user}:***@" if user else "***@"
    return urlunsplit((parts.scheme, auth + host + port, parts.path, query, parts.fragment))


def normalize_database_url(database_url: str) -> str:
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url[len("postgres://") :]
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://") :]
    return database_url


def get_database_url() -> str:
    load_env()
    try:
        value = read_secret("DATABASE_URL")
    except ConfigError as exc:
        raise DatabaseError(str(exc)) from None
    if value:
        return normalize_database_url(value)
    path = project_root() / "outputs" / "market_sim.db"
    return "sqlite:///" + path.as_posix()


def create_db_engine(database_url: str | None = None) -> Engine:
    url = normalize_database_url(database_url or get_database_url())
    try:
        parsed = make_url(url)
    except SQLAlchemyError:
        _fail("数据库地址格式不正确；请检查 DATABASE_URL")
    backend = parsed.get_backend_name()
    if backend not in {"sqlite", "postgresql"}:
        _fail("B2 目前只支持 SQLite 和 PostgreSQL")
    if backend == "sqlite" and parsed.database not in {None, "", ":memory:"}:
        try:
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            _fail("创建 SQLite 数据目录失败")
    try:
        if backend == "sqlite":
            # timeout=30：另一个连接正在写入时最多等 30 秒，而不是立刻报
            # 「database is locked」。后端 worker 线程写进度时 API 线程也在读写，
            # 没有这个超时就会偶发 500（B3b 联调时实际踩到过）。
            engine = create_engine(url, connect_args={"timeout": 30})
        else:
            engine = create_engine(url)
    except SQLAlchemyError:
        _fail("创建数据库连接失败；请检查数据库地址")
    if backend == "sqlite":

        @event.listens_for(engine, "connect")
        def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            # WAL 模式允许「一个写 + 多个读」同时进行；不写 WAL 时任何写入
            # 都会锁整个数据库，接口读状态都要等。busy_timeout 是双保险。
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


experiments = Table(
    "experiments",
    metadata,
    Column("tenant_id", String(64), primary_key=True),
    Column("experiment_id", String(64), primary_key=True),
    Column("product_id", String(128), nullable=False),
    Column("platform_id", String(64), nullable=False),
    Column("question", Text, nullable=False),
    Column("status", String(24), nullable=False),
    Column("n_personas", Integer, nullable=False),
    Column("overrides", JSON, nullable=False),
    Column("baseline_run_id", String(64), nullable=False),
    Column("variant_run_id", String(64), nullable=True),
    Column("comparison", JSON, nullable=False),
    Column("usage", JSON, nullable=False),
    Column("error", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_experiments_tenant_created", "tenant_id", "created_at"),
)


def init_db(engine: Engine) -> None:
    try:
        metadata.create_all(engine)
    except SQLAlchemyError:
        _fail("创建数据库表失败")


def _run_values(run: SimulationRun) -> dict[str, Any]:
    return {
        "tenant_id": run.tenant_id,
        "run_id": run.run_id,
        "product_id": run.product_id,
        "platform_id": run.platform_id,
        "question": run.question,
        "status": run.status,
        "n_personas": run.n_personas,
        "overrides": run.overrides,
        "stats": run.stats,
        "analysis": run.analysis,
        "usage": run.usage,
        "errors": run.errors,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "finished_at": run.finished_at,
    }


def save_run(
    engine: Engine,
    run: SimulationRun,
    report_structured: dict | None = None,
    report_markdown: str | None = None,
) -> None:
    if (report_structured is None) != (report_markdown is None):
        raise DatabaseError("报告的结构化内容和 Markdown 必须同时提供")
    if report_markdown is not None and not isinstance(report_markdown, str):
        raise DatabaseError("报告 Markdown 必须是字符串")
    try:
        run_data = run.model_dump(mode="json")
        _check_json(run_data, "模拟运行数据")
        for name in ["overrides", "stats", "analysis", "usage", "errors"]:
            _check_json(getattr(run, name), name)
        if report_structured is not None:
            _check_json(report_structured, "报告结构化内容")
        with engine.begin() as conn:
            exists = conn.execute(
                select(runs.c.tenant_id).where(
                    runs.c.tenant_id == run.tenant_id, runs.c.run_id == run.run_id
                )
            ).first()
            if exists:
                conn.execute(
                    delete(stage_results).where(
                        stage_results.c.tenant_id == run.tenant_id,
                        stage_results.c.run_id == run.run_id,
                    )
                )
                conn.execute(
                    delete(personas).where(
                        personas.c.tenant_id == run.tenant_id,
                        personas.c.run_id == run.run_id,
                    )
                )
                conn.execute(
                    delete(reports).where(
                        reports.c.tenant_id == run.tenant_id,
                        reports.c.run_id == run.run_id,
                    )
                )
                conn.execute(
                    update(runs)
                    .where(runs.c.tenant_id == run.tenant_id, runs.c.run_id == run.run_id)
                    .values(**_run_values(run))
                )
            else:
                conn.execute(insert(runs).values(**_run_values(run)))
            for order, persona in enumerate(run.personas):
                conn.execute(
                    insert(personas).values(
                        tenant_id=run.tenant_id,
                        run_id=run.run_id,
                        persona_id=persona.id,
                        sort_order=order,
                        payload=persona.model_dump(mode="json"),
                    )
                )
                for stage_order, stage in enumerate(run.journeys.get(persona.id, [])):
                    conn.execute(
                        insert(stage_results).values(
                            tenant_id=run.tenant_id,
                            run_id=run.run_id,
                            persona_id=persona.id,
                            stage_id=stage.stage,
                            stage_order=stage_order,
                            payload=stage.model_dump(mode="json"),
                        )
                    )
            if report_structured is not None:
                conn.execute(
                    insert(reports).values(
                        tenant_id=run.tenant_id,
                        run_id=run.run_id,
                        structured=report_structured,
                        markdown=report_markdown,
                        created_at=utc_now(),
                    )
                )
    except DatabaseError:
        raise
    except SQLAlchemyError:
        _fail("保存模拟运行失败")


def load_run(engine: Engine, tenant_id: str, run_id: str) -> SimulationRun:
    check_tenant_id(tenant_id)
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(
                    select(runs).where(runs.c.tenant_id == tenant_id, runs.c.run_id == run_id)
                )
                .mappings()
                .first()
            )
            if row is None:
                raise DatabaseError(f"找不到模拟运行：{run_id}")
            persona_rows = (
                conn.execute(
                    select(personas)
                    .where(personas.c.tenant_id == tenant_id, personas.c.run_id == run_id)
                    .order_by(personas.c.sort_order)
                )
                .mappings()
                .all()
            )
            stage_rows = (
                conn.execute(
                    select(stage_results)
                    .where(stage_results.c.tenant_id == tenant_id, stage_results.c.run_id == run_id)
                    .order_by(stage_results.c.persona_id, stage_results.c.stage_order)
                )
                .mappings()
                .all()
            )
        journeys: dict[str, list] = {}
        for stage_row in stage_rows:
            journeys.setdefault(stage_row["persona_id"], []).append(stage_row["payload"])
        return SimulationRun.model_validate(
            {
                **{key: row[key] for key in _run_values_schema_keys()},
                "personas": [persona_row["payload"] for persona_row in persona_rows],
                "journeys": journeys,
                "created_at": as_utc(row["created_at"]),
                "updated_at": as_utc(row["updated_at"]),
                "finished_at": as_utc(row["finished_at"]) if row["finished_at"] else None,
            }
        )
    except DatabaseError:
        raise
    except ValidationError:
        _fail("读取模拟运行失败：数据库里的数据格式不正确")
    except SQLAlchemyError:
        _fail("读取模拟运行失败")


def _run_values_schema_keys() -> list[str]:
    return [
        "run_id",
        "tenant_id",
        "product_id",
        "platform_id",
        "question",
        "status",
        "n_personas",
        "overrides",
        "stats",
        "analysis",
        "usage",
        "errors",
    ]


def list_runs(engine: Engine, tenant_id: str, limit: int = 20) -> list[dict]:
    check_tenant_id(tenant_id)
    if not 1 <= limit <= 100:
        raise DatabaseError("limit 必须在 1 到 100 之间")
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    select(runs)
                    .where(runs.c.tenant_id == tenant_id)
                    .order_by(runs.c.created_at.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
        keys = [
            "run_id",
            "tenant_id",
            "product_id",
            "platform_id",
            "question",
            "status",
            "n_personas",
            "created_at",
            "updated_at",
            "finished_at",
        ]
        result = []
        for row in rows:
            item = {key: row[key] for key in keys}
            for time_key in ["created_at", "updated_at", "finished_at"]:
                if item[time_key] is not None:
                    item[time_key] = as_utc(item[time_key])
            result.append(item)
        return result
    except SQLAlchemyError:
        _fail("列出模拟运行失败")


def update_run_status(
    engine: Engine, tenant_id: str, run_id: str, status: str, error: str | None = None
) -> None:
    check_tenant_id(tenant_id)
    if status not in VALID_STATUSES:
        raise DatabaseError("运行状态不正确")
    try:
        with engine.begin() as conn:
            row = conn.execute(
                select(runs.c.errors).where(runs.c.tenant_id == tenant_id, runs.c.run_id == run_id)
            ).first()
            if row is None:
                raise DatabaseError(f"找不到模拟运行：{run_id}")
            errors = list(row.errors or [])
            if error:
                errors.append({"message": error[:500]})
            now = utc_now()
            conn.execute(
                update(runs)
                .where(runs.c.tenant_id == tenant_id, runs.c.run_id == run_id)
                .values(
                    status=status,
                    errors=errors,
                    updated_at=now,
                    finished_at=now if status in {"completed", "failed"} else None,
                )
            )
    except DatabaseError:
        raise
    except SQLAlchemyError:
        _fail("更新模拟运行状态失败")


def save_report(
    engine: Engine, tenant_id: str, run_id: str, structured: dict, markdown: str
) -> None:
    check_tenant_id(tenant_id)
    if not isinstance(markdown, str):
        raise DatabaseError("报告 Markdown 必须是字符串")
    _check_json(structured, "报告结构化内容")
    try:
        with engine.begin() as conn:
            exists = conn.execute(
                select(runs.c.tenant_id).where(
                    runs.c.tenant_id == tenant_id, runs.c.run_id == run_id
                )
            ).first()
            if exists is None:
                raise DatabaseError(f"找不到模拟运行：{run_id}")
            conn.execute(
                delete(reports).where(reports.c.tenant_id == tenant_id, reports.c.run_id == run_id)
            )
            conn.execute(
                insert(reports).values(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    structured=structured,
                    markdown=markdown,
                    created_at=utc_now(),
                )
            )
    except DatabaseError:
        raise
    except SQLAlchemyError:
        _fail("保存报告失败")


def load_report(engine: Engine, tenant_id: str, run_id: str) -> dict:
    check_tenant_id(tenant_id)
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(
                    select(reports).where(
                        reports.c.tenant_id == tenant_id, reports.c.run_id == run_id
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise DatabaseError(f"找不到报告：{run_id}")
        return {
            "structured": row["structured"],
            "markdown": row["markdown"],
            "created_at": as_utc(row["created_at"]),
        }
    except DatabaseError:
        raise
    except SQLAlchemyError:
        _fail("读取报告失败")


def _check_chat_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise DatabaseError(f"{name} 必须是 1 到 128 个字符")


def append_chat_message(
    engine: Engine,
    tenant_id: str,
    chat_id: str,
    message_id: str,
    role: str,
    user_id: str,
    content: str,
    created_at: datetime | None = None,
    retention_days: int | None = None,
) -> bool:
    check_tenant_id(tenant_id)
    if role not in {"user", "assistant"}:
        raise DatabaseError("消息 role 只能是 user 或 assistant")
    for value, name in [(chat_id, "chat_id"), (message_id, "message_id"), (user_id, "user_id")]:
        _check_chat_id(value, name)
    if not isinstance(content, str):
        raise DatabaseError("消息内容必须是字符串")
    if retention_days is not None:
        cleanup_expired_chat_messages(engine, tenant_id, retention_days)
    created_at = require_aware_utc(created_at, "created_at") if created_at else utc_now()
    try:
        with engine.begin() as conn:
            exists = conn.execute(
                select(chat_messages.c.tenant_id).where(
                    chat_messages.c.tenant_id == tenant_id,
                    chat_messages.c.chat_id == chat_id,
                    chat_messages.c.message_id == message_id,
                )
            ).first()
            if exists:
                return False
            conn.execute(
                insert(chat_messages).values(
                    tenant_id=tenant_id,
                    chat_id=chat_id,
                    message_id=message_id,
                    role=role,
                    user_id=user_id,
                    content=content,
                    created_at=created_at,
                )
            )
            return True
    except IntegrityError:
        return False
    except SQLAlchemyError:
        _fail("保存对话消息失败")


def list_chat_messages(engine: Engine, tenant_id: str, chat_id: str, limit: int = 20) -> list[dict]:
    check_tenant_id(tenant_id)
    if not 1 <= limit <= 100:
        raise DatabaseError("limit 必须在 1 到 100 之间")
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    select(chat_messages)
                    .where(
                        chat_messages.c.tenant_id == tenant_id, chat_messages.c.chat_id == chat_id
                    )
                    .order_by(chat_messages.c.created_at.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
        result = []
        for row in reversed(rows):
            item = dict(row)
            item["created_at"] = as_utc(item["created_at"])
            result.append(item)
        return result
    except SQLAlchemyError:
        _fail("读取对话消息失败")


def cleanup_expired_chat_messages(
    engine: Engine, tenant_id: str, retention_days: int, now: datetime | None = None
) -> int:
    check_tenant_id(tenant_id)
    if not 1 <= retention_days <= 3650:
        raise DatabaseError("retention_days 必须在 1 到 3650 之间")
    now = require_aware_utc(now, "now") if now else utc_now()
    cutoff = now - timedelta(days=retention_days)
    try:
        with engine.begin() as conn:
            result = conn.execute(
                delete(chat_messages).where(
                    chat_messages.c.tenant_id == tenant_id,
                    chat_messages.c.created_at < cutoff,
                )
            )
        return int(result.rowcount or 0)
    except SQLAlchemyError:
        _fail("清理过期对话失败")


def count_tenant_rows(engine: Engine, tenant_id: str) -> dict[str, int]:
    """统计一个租户在每张表里的行数；purge 预览时使用，不会修改数据。"""

    check_tenant_id(tenant_id)
    try:
        counts = {}
        with engine.connect() as conn:
            for table in [runs, personas, stage_results, reports, chat_messages]:
                value = conn.execute(
                    select(func.count()).select_from(table).where(table.c.tenant_id == tenant_id)
                ).scalar_one()
                counts[table.name] = int(value)
        return counts
    except SQLAlchemyError:
        _fail("统计租户数据失败")


def purge_tenant(engine: Engine, tenant_id: str) -> dict[str, int]:
    check_tenant_id(tenant_id)
    counts: dict[str, int] = {}
    try:
        with engine.begin() as conn:
            for table in [stage_results, personas, reports, chat_messages, runs]:
                result = conn.execute(delete(table).where(table.c.tenant_id == tenant_id))
                counts[table.name] = int(result.rowcount or 0)
        return counts
    except SQLAlchemyError:
        _fail("删除租户数据失败")


VALID_EXPERIMENT_STATUS = {
    "queued",
    "running_baseline",
    "running_variant",
    "analyzing",
    "completed",
    "failed",
}


def create_experiment(
    engine: Engine,
    tenant_id: str,
    experiment_id: str,
    *,
    product_id: str,
    platform_id: str,
    question: str,
    n_personas: int,
    overrides: dict,
    baseline_run_id: str,
) -> None:
    """写入一条 queued 状态的实验记录（编排开始时调用）。"""

    check_tenant_id(tenant_id)
    _check_json(overrides, "实验 overrides")
    now = utc_now()
    require_aware_utc(now, "now")
    with engine.begin() as conn:
        conn.execute(
            experiments.insert().values(
                tenant_id=tenant_id,
                experiment_id=experiment_id,
                product_id=product_id,
                platform_id=platform_id,
                question=question,
                status="queued",
                n_personas=n_personas,
                overrides=overrides,
                baseline_run_id=baseline_run_id,
                variant_run_id=None,
                comparison={},
                usage={},
                error="",
                created_at=now,
                updated_at=now,
            )
        )


def update_experiment(
    engine: Engine,
    tenant_id: str,
    experiment_id: str,
    *,
    status: str | None = None,
    variant_run_id: str | None = None,
    comparison: dict | None = None,
    usage: dict | None = None,
    error: str | None = None,
) -> None:
    """按字段更新实验；只更新给了的字段。状态机合法性由编排层保证。"""

    check_tenant_id(tenant_id)
    values: dict = {"updated_at": utc_now()}
    if status is not None:
        if status not in VALID_EXPERIMENT_STATUS:
            raise DatabaseError(f"实验状态不合法：{status}")
        values["status"] = status
    if variant_run_id is not None:
        values["variant_run_id"] = variant_run_id
    if comparison is not None:
        _check_json(comparison, "实验 comparison")
        values["comparison"] = comparison
    if usage is not None:
        _check_json(usage, "实验 usage")
        values["usage"] = usage
    if error is not None:
        values["error"] = error[:2000]
    with engine.begin() as conn:
        result = conn.execute(
            experiments.update()
            .where(
                experiments.c.tenant_id == tenant_id,
                experiments.c.experiment_id == experiment_id,
            )
            .values(**values)
        )
    if result.rowcount == 0:
        raise DatabaseError(f"实验不存在：{experiment_id}")


def get_experiment(engine: Engine, tenant_id: str, experiment_id: str) -> dict | None:
    """按租户读实验；跨租户或不存在返回 None（不报错——是否存在不该泄露）。"""

    check_tenant_id(tenant_id)
    with engine.begin() as conn:
        row = conn.execute(
            experiments.select().where(
                experiments.c.tenant_id == tenant_id,
                experiments.c.experiment_id == experiment_id,
            )
        ).first()
    if row is None:
        return None
    return dict(row._mapping)


def fail_interrupted_experiments(engine: Engine) -> int:
    """服务重启时把 running_* 状态的实验标成 failed。

    和 fail_interrupted_runs 同一个理由：worker 随进程死了，
    实验永远到不了终态——不标失败就会永远显示「进行中」（僵尸实验）。
    返回标记了多少条。
    """

    with engine.begin() as connection:
        result = connection.execute(
            update(experiments)
            .where(experiments.c.status.in_(["queued", "running_baseline", "running_variant"]))
            .values(
                status="failed",
                error="服务在实验进行中重启了，实验中断；请重新发起",
            )
        )
    return result.rowcount


def list_experiments(engine: Engine, tenant_id: str, limit: int = 20) -> list[dict]:
    """按租户列实验，新的在前。只读摘要字段，列表页用。"""

    check_tenant_id(tenant_id)
    with engine.begin() as conn:
        rows = conn.execute(
            experiments.select()
            .where(experiments.c.tenant_id == tenant_id)
            .order_by(experiments.c.created_at.desc())
            .limit(limit)
        ).all()
    return [dict(row._mapping) for row in rows]
