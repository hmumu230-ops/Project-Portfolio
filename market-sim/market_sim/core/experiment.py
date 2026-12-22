"""对照实验编排：同一批买家，看两遍商品——原版一遍、改动版一遍。

为什么串行而不并行：变体臂要复用基准臂的人设正文（决定 1），
必须等基准臂生成完。牺牲一半速度，换来「唯一的变量是商品改动」——
对照实验的全部意义就在这句话里。

失败语义：基准臂失败 → 实验失败且变体臂不启动（不浪费钱）；
变体臂失败 → 实验失败但基准臂报告完好（现场保留）。
"""

import uuid
from datetime import UTC, datetime

from market_sim.core.errors import EngineError
from market_sim.core.pipeline import make_run_id, run_simulation
from market_sim.db import (
    create_db_engine,
    create_experiment,
    init_db,
    load_run,
    update_experiment,
)

# 用户面对的扁平键 → 商品数据里的嵌套路径。
# 白名单之外的一律拒绝：商品 identity（product_id/name）和文案（description/卖点）
# 不是对照实验该改的东西——改文案的实验结论没法归因到单一变量。
OVERRIDE_WHITELIST = {
    "price_usd": ("search_card", "price_usd"),
    "list_price_usd": ("search_card", "list_price_usd"),
    "rating": ("search_card", "rating"),
    "review_count": ("search_card", "review_count"),
    "delivery_promise": ("search_card", "delivery_promise"),
    "delivery_days": ("shipping_returns", "delivery_days"),
    "return_window_days": ("shipping_returns", "return_window_days"),
}


def make_experiment_id(now: datetime | None = None) -> str:
    """exp-YYYYMMDD-HHMMSS-<12位小写十六进制>，与 run_id 同款风格。"""

    now = now or datetime.now(UTC)
    return f"exp-{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}"


def validate_overrides(overrides: dict) -> dict:
    """把扁平白名单键翻译成嵌套 overrides；非法输入中文报错。

    返回深合并就绪的嵌套 dict。空 dict、非白名单字段、非数字值都是用户输入错误，
    必须在花钱之前拦住。
    """

    if not isinstance(overrides, dict) or not overrides:
        raise EngineError(
            "对照实验至少改一个字段：用 --set price_usd=29.99 这样的形式。"
            f"可改的字段：{'、'.join(sorted(OVERRIDE_WHITELIST))}"
        )
    nested: dict = {}
    for key, value in overrides.items():
        if key not in OVERRIDE_WHITELIST:
            raise EngineError(
                f"字段 {key!r} 不能用来对照：只允许改 {'、'.join(sorted(OVERRIDE_WHITELIST))}。"
                "（对照实验只改标量字段，这样结论才能归因到单一变量）"
            )
        section, field = OVERRIDE_WHITELIST[key]
        if not isinstance(value, (int, float, str)) or isinstance(value, bool):
            raise EngineError(f"字段 {key} 的值必须是数字或字符串，实际是 {type(value).__name__}")
        nested.setdefault(section, {})[field] = value
    return nested


def prepare_experiment(
    engine,
    tenant_id: str,
    product_id: str,
    platform_id: str,
    n: int | None,
    overrides_flat: dict,
    question: str = "",
    experiment_id: str | None = None,
) -> tuple[str, str]:
    """校验 + 写 queued 记录，返回 (experiment_id, baseline_run_id)。

    API 入队时调用：记录先存在，worker 什么时候启动都不怕 404。
    """

    validate_overrides(overrides_flat)  # 只校验，嵌套翻译在 execute 里再做（幂等）
    init_db(engine)
    experiment_id = experiment_id or make_experiment_id()
    baseline_run_id = make_run_id()
    question = question or f"对照实验：{product_id} 改 {sorted(overrides_flat)} 前后对比"
    create_experiment(
        engine,
        tenant_id,
        experiment_id,
        product_id=product_id,
        platform_id=platform_id,
        question=question,
        n_personas=n or 20,
        overrides=dict(overrides_flat),
        baseline_run_id=baseline_run_id,
    )
    return experiment_id, baseline_run_id


def execute_experiment(
    engine,
    tenant_id: str,
    experiment_id: str,
    *,
    seed: int | None = None,
    llm_mode: str | None = None,
    output_root=None,
    progress_callback=None,
) -> dict:
    """跑已入队的实验（两臂串行 + 分析），返回最终记录。worker 和 CLI 共用。"""

    from market_sim.db import get_experiment

    record = get_experiment(engine, tenant_id, experiment_id)
    if record is None:
        raise EngineError(f"实验不存在：{experiment_id}")
    product_id = record["product_id"]
    platform_id = record["platform_id"]
    n = record["n_personas"]
    overrides_flat = record["overrides"]
    question = record["question"]
    baseline_run_id = record["baseline_run_id"]
    nested_overrides = validate_overrides(overrides_flat)

    try:
        # ---- 基准臂：正常生成人设 ----
        update_experiment(engine, tenant_id, experiment_id, status="running_baseline")
        baseline = run_simulation(
            tenant_id,
            product_id,
            platform_id,
            n,
            question=question,
            seed=seed,
            llm_mode=llm_mode,
            engine=engine,
            output_root=output_root,
            run_id=baseline_run_id,
            progress_callback=_arm_progress(progress_callback, 0),
        )
    except EngineError as exc:
        update_experiment(
            engine,
            tenant_id,
            experiment_id,
            status="failed",
            error=f"基准臂失败：{exc}",
        )
        raise EngineError(f"对照实验失败：基准臂没跑完——{exc}") from None

    try:
        # ---- 变体臂：复用基准臂人设（db 往返后已是 Persona 对象，直接用）----
        update_experiment(engine, tenant_id, experiment_id, status="running_variant")
        baseline_reload = load_run(engine, tenant_id, baseline_run_id)
        variant_run_id = make_run_id()
        variant = run_simulation(
            tenant_id,
            product_id,
            platform_id,
            len(baseline_reload.personas),
            question=question,
            seed=seed,
            llm_mode=llm_mode,
            product_overrides=nested_overrides,
            personas_override=baseline_reload.personas,
            engine=engine,
            output_root=output_root,
            run_id=variant_run_id,
            progress_callback=_arm_progress(progress_callback, len(baseline_reload.personas)),
        )
    except EngineError as exc:
        update_experiment(
            engine,
            tenant_id,
            experiment_id,
            status="failed",
            error=f"变体臂失败：{exc}",
        )
        raise EngineError(f"对照实验失败：变体臂没跑完（基准臂报告完好）——{exc}") from None

    # ---- 对比分析 ----
    update_experiment(
        engine, tenant_id, experiment_id, status="analyzing", variant_run_id=variant_run_id
    )
    try:
        from market_sim.core.compare import compare_runs

        comparison = compare_runs(
            baseline,
            variant,
            overrides_flat,
            tenant_id=tenant_id,
            llm_mode=llm_mode,
        )
    except Exception as exc:  # noqa: BLE001 —— 分析失败不该毁掉两臂成果
        comparison = {
            "verdict": "analysis_failed",
            "verdict_text": f"对比分析失败：{type(exc).__name__}。两臂报告都完好，可单独查看。",
            "error": str(exc)[:500],
        }

    usage = {
        "baseline": baseline.usage,
        "variant": variant.usage,
        "total_tokens": (baseline.usage.get("total_tokens") or 0)
        + (variant.usage.get("total_tokens") or 0),
        "cost_cny": (baseline.usage.get("cost_cny") or 0) + (variant.usage.get("cost_cny") or 0),
    }
    update_experiment(
        engine,
        tenant_id,
        experiment_id,
        status="completed",
        comparison=comparison,
        usage=usage,
    )
    return get_experiment(engine, tenant_id, experiment_id)


def _arm_progress(progress_callback, offset: int):
    """实验进度的适配器：两臂合计进度（变体臂加偏移量）。

    progress_callback 收的是 (done, total)——total 固定为两臂人数之和，
    变体臂的 done 加基准臂人数偏移。没传回调时返回 None。
    """

    if progress_callback is None:
        return None

    def report(done, total):
        progress_callback(done + offset, total * 2)

    return report


def run_experiment(
    tenant_id: str,
    product_id: str,
    platform_id: str,
    n: int | None,
    overrides_flat: dict,
    *,
    question: str = "",
    seed: int | None = None,
    llm_mode: str | None = None,
    engine=None,
    output_root=None,
    experiment_id: str | None = None,
    progress_callback=None,
) -> dict:
    """prepare + execute 的组合：CLI 和测试用的一站式入口。失败抛 EngineError（中文）。"""

    if engine is None:
        engine = create_db_engine()
    experiment_id, _baseline_run_id = prepare_experiment(
        engine, tenant_id, product_id, platform_id, n, overrides_flat, question, experiment_id
    )
    return execute_experiment(
        engine,
        tenant_id,
        experiment_id,
        seed=seed,
        llm_mode=llm_mode,
        output_root=output_root,
        progress_callback=progress_callback,
    )
