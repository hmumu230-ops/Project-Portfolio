"""FastAPI 应用工厂和全部路由。

读这份文件时注意三件事：
1. create_app 是工厂——测试每次用临时数据库新建 app，
   「重启恢复」就是用「销毁旧 app、新建 app」直接测出来的。
2. 所有错误统一 {"detail": "中文"}；底层报错（SQLAlchemy、traceback）
   绝不原样返回给前端。
3. 接口不接受 tenant_id 参数——租户在启动时定死，
   以后接登录时从身份取，接口形状不用变。
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

from market_sim.api.brief import draft_brief
from market_sim.api.schemas import BriefRequest, RunRequest
from market_sim.api.tasks import RunQueue, recover_interrupted_runs
from market_sim.config import load_knowledge
from market_sim.core.errors import EngineError
from market_sim.db import (
    create_db_engine,
    init_db,
    list_runs,
    load_report,
    load_run,
)


def _fail(status_code, message):
    return JSONResponse(status_code=status_code, content={"detail": message})


def create_app(tenant_id=None, database_url=None):
    """创建 FastAPI 应用。tenant_id / database_url 缺省时读环境变量。"""
    tenant_id = tenant_id or os.environ.get("MARKET_SIM_TENANT", "demo_company")

    # 租户配置不合法就拒绝启动——宁可启动失败，不要跑起来后每次请求都出错。
    knowledge = load_knowledge(tenant_id)
    config = knowledge.tenant

    engine = create_db_engine(database_url) if database_url else create_db_engine()
    init_db(engine)
    run_queue = RunQueue(engine, tenant_id)

    @asynccontextmanager
    async def lifespan(app):
        # 启动恢复：上次中断的任务标记失败，再开始接新任务。
        recover_interrupted_runs(engine, tenant_id)
        # 实验同款清理：running_* 的实验在服务重启后标 failed（僵尸实验防线）
        from market_sim.db import fail_interrupted_experiments

        fail_interrupted_experiments(engine)
        run_queue.start()
        yield

    app = FastAPI(title="market-sim", lifespan=lifespan)
    app.state.engine = engine
    app.state.tenant_id = tenant_id
    app.state.run_queue = run_queue

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        # FastAPI 默认的 422 英文错误对零基础用户不友好，统一翻成中文 400。
        fields = []
        for error in exc.errors()[:3]:
            location = ".".join(str(part) for part in error.get("loc", []) if part != "body")
            fields.append(location or "请求体")
        return _fail(400, f"请求参数不正确：{'、'.join(fields)}")

    @app.exception_handler(Exception)
    async def fallback_handler(request: Request, exc: Exception):
        # 兜底：任何没预料到的错误都不能把 traceback 泄给前端。
        return _fail(500, "服务器内部错误，请稍后再试")

    # ---------- 健康和租户 ----------

    @app.get("/healthz")
    def healthz():
        # 不查数据库：数据库抖动不该让容器被健康检查杀死。
        return {"ok": True}

    @app.get("/api/tenant")
    def get_tenant():
        return {
            "id": config.tenant_id,
            "display_name": config.display_name,
            "team_label": config.team_label,
        }

    @app.get("/api/products")
    def get_products():
        return [
            {
                "id": product.product_id,
                "name": product.name,
                "price_usd": product.search_card.price_usd,
            }
            for product in knowledge.products.values()
        ]

    # ---------- 简报和发起模拟 ----------

    @app.post("/api/briefs")
    def post_brief(body: BriefRequest):
        try:
            return draft_brief(
                body.question,
                list(knowledge.products.values()),
                list(knowledge.platforms.values()),
                config.simulation,
            )
        except ValueError as exc:
            return _fail(400, str(exc))

    @app.post("/api/runs", status_code=200)
    def post_run(body: RunRequest):
        if body.product_id not in knowledge.products:
            return _fail(400, f"商品不存在：{body.product_id}")
        if body.platform_id not in knowledge.platforms:
            return _fail(400, f"平台未开通：{body.platform_id}")
        max_n = config.simulation.max_personas
        if not 1 <= body.n_personas <= max_n:
            return _fail(400, f"模拟人数必须在 1 到 {max_n} 之间，最多模拟 {max_n} 位买家")
        for question in body.questions:
            if len(question) > 500:
                return _fail(400, "单个问题不能超过 500 字")
        if body.compare is not None:
            # 对照实验：校验白名单后按实验入队（一个任务，内部串行两臂）
            compare_body = body.compare or {}
            if "overrides" not in compare_body:
                # 形状甄别：旧格式 {"field":..., "to":...} 确实从未开放——消息如实，
                # 同时满足锁定测试 test_15 的字面（它防的是「compare 被悄悄忽略」，
                # 大声 400 正是它要的行为）。
                return _fail(
                    400,
                    "compare 的形状不对：旧格式（field/to）的对照实验暂未开放支持；"
                    '请用 {"overrides": {"price_usd": 29.99}} 的形状',
                )
            overrides_flat = compare_body.get("overrides") or {}
            if not overrides_flat:
                return _fail(400, "对照实验至少改一个字段：overrides 不能为空")
            from market_sim.core.experiment import validate_overrides

            try:
                validate_overrides(overrides_flat)
            except EngineError as exc:
                return _fail(400, str(exc))
            exp_question = body.questions[0] if body.questions else ""
            experiment_id = run_queue.enqueue_experiment(
                body.product_id, body.platform_id, body.n_personas, overrides_flat, exp_question
            )
            return {"experiment_id": experiment_id, "is_experiment": True}
        question = body.questions[0] if body.questions else ""
        run_id = run_queue.enqueue(body.product_id, body.platform_id, body.n_personas, question)
        return {"run_id": run_id}

    # ---------- 查询运行 ----------

    def find_run(run_id):
        """按租户隔离查 run；找不到统一返回 None，不提示数据属于谁。"""
        try:
            return load_run(engine, tenant_id, run_id)
        except Exception:  # noqa: BLE001 —— DatabaseError「找不到」也走这里
            return None

    @app.get("/api/runs")
    def get_runs():
        result = []
        for row in list_runs(engine, tenant_id, limit=20):
            product = knowledge.products.get(row["product_id"])
            platform = knowledge.platforms.get(row["platform_id"])
            product_name = product.name if product else row["product_id"]
            platform_label = platform.label if platform else row["platform_id"]
            created = row["created_at"].strftime("%Y-%m-%d %H:%M")
            result.append(
                {
                    "run_id": row["run_id"],
                    "title": f"{product_name} · {row['n_personas']} 人模拟",
                    "subtitle": f"{platform_label} · {created}",
                    "is_compare": False,
                    "href": f"/runs/{row['run_id']}",
                }
            )
        return result

    @app.get("/api/runs/{run_id}/status")
    def get_status(run_id: str):
        run = find_run(run_id)
        if run is None:
            return _fail(404, "找不到这次运行")
        progress = run_queue.progress(run_id)
        total = run.n_personas
        if progress is not None:
            done = progress[0]
        elif run.status == "completed":
            done = total
        else:
            done = 0
        error = None
        if run.status == "failed" and run.errors:
            error = run.errors[-1].get("message") or "运行失败"
        elif run.status == "failed":
            error = "运行失败"
        return {
            "run_id": run_id,
            "status": run.status,
            "progress": {"done": done, "total": total},
            "error": error,
        }

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        run = find_run(run_id)
        if run is None:
            return _fail(404, "找不到这次运行")
        if run.status in ("queued", "running"):
            return _fail(409, f"模拟还在进行中（{run.status}），请稍后再试")
        if run.status == "failed":
            return _fail(409, "这次模拟失败了，请重新发起")
        try:
            report = load_report(engine, tenant_id, run_id)
        except Exception:  # noqa: BLE001 —— 统一按数据异常处理
            return _fail(500, "报告数据缺失")
        return report["structured"]

    @app.get("/api/runs/{run_id}/report.md")
    def get_report_md(run_id: str):
        run = find_run(run_id)
        if run is None:
            return _fail(404, "找不到这次运行")
        if run.status in ("queued", "running"):
            return _fail(409, "模拟还在进行中，报告还没有生成")
        if run.status == "failed":
            return _fail(409, "这次模拟失败了，没有报告")
        try:
            report = load_report(engine, tenant_id, run_id)
        except Exception:  # noqa: BLE001
            return _fail(500, "报告数据缺失")
        return PlainTextResponse(
            report["markdown"],
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{run_id}.md"'},
        )

    # ---------- 对照实验查询 ----------

    @app.get("/api/experiments")
    def get_experiments():
        from market_sim.db import list_experiments

        result = []
        for row in list_experiments(engine, tenant_id, limit=20):
            created = row["created_at"].strftime("%Y-%m-%d %H:%M")
            result.append(
                {
                    "experiment_id": row["experiment_id"],
                    "product_id": row["product_id"],
                    "platform_id": row["platform_id"],
                    "status": row["status"],
                    "n_personas": row["n_personas"],
                    "overrides": row["overrides"],
                    "created_at": created,
                }
            )
        return result

    @app.get("/api/experiments/{experiment_id}")
    def get_experiment_detail(experiment_id: str):
        from market_sim.db import get_experiment

        record = get_experiment(engine, tenant_id, experiment_id)
        if record is None:
            return _fail(404, "找不到这次实验")
        progress = run_queue.progress(experiment_id)
        result = {
            "experiment_id": experiment_id,
            "product_id": record["product_id"],
            "platform_id": record["platform_id"],
            "question": record["question"],
            "status": record["status"],
            "n_personas": record["n_personas"],
            "overrides": record["overrides"],
            "baseline_run_id": record["baseline_run_id"],
            "variant_run_id": record["variant_run_id"],
            "error": record["error"] or None,
            "progress": (
                {"done": progress[0], "total": progress[1]}
                if progress is not None
                else {"done": 0, "total": record["n_personas"] * 2}
            ),
        }
        if record["status"] == "completed":
            result["comparison"] = record["comparison"]
            result["usage"] = record["usage"]
        return result

    return app
