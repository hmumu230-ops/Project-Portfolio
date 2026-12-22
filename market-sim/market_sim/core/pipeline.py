"""模拟流水线：把生成人设、逐环节模拟、统计、分析、报告串起来。

设计原则：
- 先存一条 running 状态的最小 run，再开始跑。这样即使中途崩溃，
  数据库里也能看出"这次运行开始过"，而不是无声无息消失。
- 个别买家失败不算失败：能统计多少就统计多少，错误写进 errors。
- 一个有效买家都没有、或者人设生成/分析/报告出错，才是整场失败；
  失败也要尽量把已经得到的现场保存下来，方便排查。
"""

import asyncio
import json
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from market_sim.config import load_knowledge, project_root
from market_sim.core.analyze import analyze, select_evidence
from market_sim.core.errors import EngineError
from market_sim.core.personas import generate_personas
from market_sim.core.report import build_run_view, render_markdown
from market_sim.core.simulate import simulate_all
from market_sim.core.stats import compute_stats
from market_sim.db import create_db_engine, init_db, save_run, update_run_status
from market_sim.llm.fake import FakeLLMClient
from market_sim.llm.real import build_real_client
from market_sim.schemas import RUN_ID_PATTERN, SimulationRun

DEFAULT_QUESTION = "帮我评估这个商品上线前的用户接受度"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def make_run_id(now: datetime | None = None) -> str:
    """run-YYYYMMDD-HHMMSS-<12位小写十六进制>，时间用 UTC。"""

    now = now or _utc_now()
    return f"run-{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}"


def run_simulation(
    tenant_id: str,
    product_id: str,
    platform_id: str,
    n: int | None = None,
    *,
    question: str = "",
    seed: int | None = None,
    overrides: dict | None = None,
    fake_llm: bool | None = None,
    llm_mode: str | None = None,
    product_overrides: dict | None = None,
    personas_override: list | None = None,
    engine=None,
    output_root: Path | None = None,
    run_id: str | None = None,
    progress_callback=None,
) -> SimulationRun:
    """执行一次完整的 fake 模拟并写入数据库和本地文件。"""

    mode = _resolve_llm_mode(fake_llm, llm_mode)
    if overrides:
        raise EngineError(
            "overrides 参数已在 A1 由 product_overrides 取代（语义更明确：改的是商品字段）"
        )

    knowledge = load_knowledge(tenant_id)
    if platform_id not in knowledge.platforms:
        raise EngineError(f"租户 {tenant_id} 没有开通平台 {platform_id}")
    if product_id not in knowledge.products:
        raise EngineError(f"租户 {tenant_id} 没有商品 {product_id}")
    platform = knowledge.platforms[platform_id]
    product = knowledge.products[product_id]
    if product_overrides:
        # 评估实验专用：深合并覆盖商品字段（比如改价格做降级对照）。
        # 只在内存里改副本，绝不动磁盘上的商品文件。
        merged = _deep_merge(product.model_dump(), product_overrides)
        product = type(product)(**merged)

    settings = knowledge.tenant.simulation
    if personas_override is not None:
        if not personas_override:
            raise EngineError("personas_override 不能为空列表")
        if n is not None and n != len(personas_override):
            raise EngineError(
                f"personas_override 有 {len(personas_override)} 人，和 n={n} 不一致；"
                "复用人设时人数以人设清单为准，请不要同时传 n"
            )
        n = len(personas_override)
    if n is None:
        n = settings.default_personas
    if not 1 <= n <= settings.max_personas:
        raise EngineError(f"人数 n 必须在 1 到 {settings.max_personas} 之间，实际是 {n}")

    started_at = _utc_now()
    start_clock = time.monotonic()
    if run_id is not None and not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise EngineError(f"run_id 格式不正确：{run_id}")
    run_id = run_id or make_run_id(started_at)
    if seed is None:
        seed = int(run_id[-12:], 16)
    question = question or DEFAULT_QUESTION

    if engine is None:
        engine = create_db_engine()
    init_db(engine)

    # 先保存 running 状态的最小 run，再执行流水线。
    minimal_run = SimulationRun(
        run_id=run_id,
        tenant_id=tenant_id,
        product_id=product_id,
        platform_id=platform_id,
        question=question,
        status="running",
        n_personas=n,
        created_at=started_at,
        updated_at=started_at,
    )
    save_run(engine, minimal_run)

    personas = []
    journeys: dict = {}
    errors: list[dict] = []
    stats: dict = {}
    analysis: dict = {}
    fatal_message = ""

    usage_collector: dict = {}
    if mode == "real":
        # 真实模式按用途分别装配（人设/购物/分析可以用不同模型、不同思考开关）。
        persona_client = UsageRecorder(
            build_real_client("persona", tenant_id), "persona", usage_collector
        )
        shopper_client = UsageRecorder(
            build_real_client("shopper", tenant_id), "shopper", usage_collector
        )
        analysis_client = UsageRecorder(
            build_real_client("analysis", tenant_id), "analysis", usage_collector
        )
    else:
        llm_client = FakeLLMClient()
        # fake 模式同样记账（token 是假客户端编的对象，结构真实、数值无意义），
        # 这样真假模式的 stats 结构完全一致，下游不用分叉。
        persona_client = UsageRecorder(llm_client, "persona", usage_collector)
        shopper_client = UsageRecorder(llm_client, "shopper", usage_collector)
        analysis_client = UsageRecorder(llm_client, "analysis", usage_collector)
    try:
        if personas_override is not None:
            # 对照实验变体臂专用：直接用基准臂的人设正文，跳过生成。
            # 这批人设是上游（experiment.py）从数据库读出并重建的 Persona 对象——
            # 同一批人看改动后的商品，唯一的变量才是商品改动本身。
            personas = list(personas_override)
        else:
            # 人设生成的整体重试：实测免费小模型有随机失败率（同样输入时好时坏），
            # 一批失败不该直接炸掉整个 20 人运行。重试的是整个生成阶段，
            # 校验标准不放松，每次重试的 token 照常记账。
            # 注意：重试在这一层而不是 generate_personas 内部——函数内部的失败语义
            # 是验收合同，不能变。
            personas = []
            last_error = None
            for _attempt in range(3):
                try:
                    personas = generate_personas(platform, product, n, seed, persona_client)
                    break
                except Exception as exc:  # noqa: BLE001 —— 统一成 EngineError，见下面
                    last_error = exc
            else:
                raise EngineError(f"生成人设失败：{last_error}") from last_error

        journeys, errors = asyncio.run(
            simulate_all(
                personas,
                product,
                platform,
                shopper_client,
                settings.max_concurrency,
                progress_callback=progress_callback,
            )
        )

        stats = compute_stats(personas, journeys, platform)
        if not stats["valid_persona_ids"]:
            raise EngineError("没有有效买家：所有人都模拟失败或旅程无效")

        evidence = select_evidence(personas, journeys, platform, stats)
        try:
            analysis = analyze(product, platform, stats, evidence, analysis_client)
        except Exception as exc:
            raise EngineError(f"生成分析失败：{exc}") from exc

        # token_usage 必须在 analyze 之后记账：之前快照的话 analysis 桶永远是 0
        # （区分度实验的真实数据抓住了这个 bug）。
        stats["token_usage"] = _usage_summary(usage_collector, mode)

        finished_at = _utc_now()
        duration_min = (time.monotonic() - start_clock) / 60
        run_view = build_run_view(
            run_id=run_id,
            question=question,
            product=product,
            platform=platform,
            created_at_text=started_at.isoformat(),
            duration_min=duration_min,
            planned_n=n,
            personas=personas,
            journeys=journeys,
            stats=stats,
            analysis=analysis,
            usage=_run_usage(usage_collector, mode),
            is_sample_data=(mode == "fake"),
        )
        markdown = render_markdown(run_view, analysis, stats)

        final_run = SimulationRun(
            run_id=run_id,
            tenant_id=tenant_id,
            product_id=product_id,
            platform_id=platform_id,
            question=question,
            status="completed",
            n_personas=n,
            personas=personas,
            journeys=journeys,
            stats=stats,
            analysis=analysis,
            usage=_run_usage(usage_collector, mode),
            errors=errors,
            created_at=started_at,
            updated_at=finished_at,
            finished_at=finished_at,
        )
        save_run(engine, final_run, run_view, markdown)
        # 文件写出放在 try 外面：写出失败时运行本身其实已经 completed，
        # 不能把数据库里保存好的记录覆盖成 failed。
        completed_run = final_run
        completed_view = run_view
        completed_markdown = markdown

    except EngineError as exc:
        fatal_message = str(exc)
    except Exception as exc:  # noqa: BLE001 —— 兜底，保证现场能留下
        fatal_message = f"模拟运行出现未预期错误：{type(exc).__name__}"

    if not fatal_message:
        _write_output_files(output_root, tenant_id, run_id, completed_view, completed_markdown)
        return completed_run

    # ---- 失败也要尽量保留现场 ----
    finished_at = _utc_now()
    fatal_error = {"persona_id": None, "stage": None, "message": fatal_message[:200]}
    all_errors = errors + [fatal_error]
    try:
        failed_run = SimulationRun(
            run_id=run_id,
            tenant_id=tenant_id,
            product_id=product_id,
            platform_id=platform_id,
            question=question,
            status="failed",
            n_personas=n,
            personas=personas,
            journeys=journeys,
            stats=stats,
            analysis=analysis,
            usage={"total_tokens": 0, "cost_cny": 0, "model_label": "fake-llm（未调用真实模型）"},
            errors=all_errors,
            created_at=started_at,
            updated_at=finished_at,
            finished_at=finished_at,
        )
        save_run(engine, failed_run)
    except Exception:  # noqa: BLE001 —— 保存失败现场本身也可能失败，退化为状态更新
        try:
            update_run_status(engine, tenant_id, run_id, "failed", fatal_message[:500])
        except Exception:  # noqa: BLE001 —— 数据库本身不可用时不重复报错
            pass
    raise EngineError(fatal_message) from None


def _write_output_files(
    output_root, tenant_id: str, run_id: str, run_view: dict, markdown: str
) -> None:
    """把报告写到 outputs/<tenant>/<run_id>/。数据库才是正式记录，本地是副本。"""

    root = output_root or project_root() / "outputs"
    directory = root / tenant_id / run_id
    try:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "report.md").write_text(markdown, encoding="utf-8")
        (directory / "run_view.json").write_text(
            json.dumps(run_view, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        raise EngineError(
            f"数据库已保存但本地文件写出失败：{directory}（{exc.strerror or exc}）"
        ) from exc


def _resolve_llm_mode(fake_llm: bool | None, llm_mode: str | None) -> str:
    """决定本次用 fake 还是真实模型。

    为什么 fake_llm=False 还要报错：这是 B3a 时代的参数形态，那时 False 没有意义；
    A1 起真实模式必须显式写 llm_mode='real'，防止旧脚本在不知情的情况下误花钱。
    （B3a 锁定验收要求 fake_llm=False 报错，这个行为和「显式才花钱」的设计正好一致。）
    """

    if fake_llm is not None and llm_mode is not None:
        raise EngineError("fake_llm 和 llm_mode 只能传一个；新代码请用 llm_mode")
    if llm_mode is not None:
        if llm_mode not in ("fake", "real"):
            raise EngineError(f"llm_mode 只能是 fake 或 real，实际是 {llm_mode!r}")
        return llm_mode
    if fake_llm is None or fake_llm:
        return "fake"
    raise EngineError(
        "fake_llm=False 不能直接启用真实模型：请显式传 llm_mode='real'；"
        "这样设计是为了防止旧脚本误花真实 API 的钱"
    )


def _deep_merge(base: dict, patch: dict) -> dict:
    """深合并两个字典：patch 里的嵌套 dict 逐层合并，其余直接覆盖。"""

    result = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class UsageRecorder:
    """包一层客户端：每次调用把 token 用量按用途记进共享收集器。

    pipeline 只认识 .chat()，所以这里也只做 .chat() 的透明转发；
    记账失败（比如返回结构缺 usage）不挡路，记 0 即可——用量是参考信息，
    绝不能因为它把模拟本身搞挂。
    """

    def __init__(self, inner, use: str, collector: dict):
        self._inner = inner
        self._use = use
        self._collector = collector

    def chat(self, messages, **kwargs):
        result = self._inner.chat(messages, **kwargs)
        bucket = self._collector.setdefault(
            self._use,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "calls": 0,
                "model": getattr(getattr(self._inner, "settings", None), "model", "unknown"),
            },
        )
        usage = getattr(result, "usage", None)
        if usage is not None:
            bucket["input_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
            bucket["output_tokens"] += getattr(usage, "completion_tokens", 0) or 0
        bucket["calls"] += 1
        return result

    def __getattr__(self, name):
        # 其余属性（settings 等）透明转发给内层客户端。
        return getattr(self._inner, name)


def _usage_summary(collector: dict, mode: str) -> dict:
    """stats['token_usage']：用途名平铺在顶层（验收合同），外加 total 和 mode。"""

    empty = {"input_tokens": 0, "output_tokens": 0, "calls": 0, "model": "none"}
    summary = {"mode": mode}
    for use in ("persona", "shopper", "analysis"):
        bucket = collector.get(use)
        summary[use] = dict(bucket) if bucket else dict(empty)
    summary["total"] = {
        "input_tokens": sum(summary[u]["input_tokens"] for u in ("persona", "shopper", "analysis")),
        "output_tokens": sum(
            summary[u]["output_tokens"] for u in ("persona", "shopper", "analysis")
        ),
    }
    return summary


def _run_usage(collector: dict, mode: str) -> dict:
    """SimulationRun.usage / 前端 usage 字段的内容。"""

    total_in = sum(b["input_tokens"] for b in collector.values())
    total_out = sum(b["output_tokens"] for b in collector.values())
    if mode != "real":
        return {
            "total_tokens": total_in + total_out,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cost_cny": 0,
            "model_label": "fake-llm（未调用真实模型）",
        }
    models = sorted({b["model"] for b in collector.values()})
    # 花费折算需要单价，单价在 eval_pricing.yaml；这里只如实记 token，
    # 折算交给报告和成本模块，避免在数据库里存会过期的价格。
    return {
        "total_tokens": total_in + total_out,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cost_cny": None,
        "model_label": " / ".join(models) + "（真实模型）",
    }
