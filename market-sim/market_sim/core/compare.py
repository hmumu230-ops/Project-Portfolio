"""对比分析：两臂数字的诚实对比。

最重要的设计决定：**verdict 是代码算的，不是 LLM 算的。**
A1 用真实运行证明了 n=20 时下单率差异的噪声地板约 15 个百分点——
小于这个数的「涨跌」是随机波动，不是结论。LLM 不懂这个，
它看到 35% vs 30% 就会写「明显提升」，所以定量结论永远不许它碰。
LLM 只写定性对比（哪类买家态度变了、原声例证），并且写完要用
数字一致性检查过一遍——A1 发现分析报告会编数字，这里同一套防线。
"""

import re

NOISE_FLOOR_AT_20_PP = 15.0  # A1 实测：n=20 时的噪声地板（百分点）


def noise_floor_pp(n: int) -> float:
    """噪声地板随样本量缩放：15 × √(20/n)。n<10 时返回无穷大——一律不可下结论。"""

    if n < 10:
        return float("inf")
    return NOISE_FLOOR_AT_20_PP * (20 / n) ** 0.5


def verdict_of(delta_pp: float, n: int) -> str:
    """根据差异和样本量下结论。返回 inconclusive / variant_better / variant_worse。"""

    if abs(delta_pp) < noise_floor_pp(n):
        return "inconclusive"
    return "variant_better" if delta_pp > 0 else "variant_worse"


VERDICT_TEXTS = {
    "inconclusive": "两臂差异在噪声范围内，不能下结论——需要更大样本或更大改动才能分辨",
    "variant_better": "变体明显更好（超出噪声地板；仍是模拟结果，需真实数据验证）",
    "variant_worse": "变体明显更差（超出噪声地板；仍是模拟结果，需真实数据验证）",
    "analysis_failed": "对比分析失败，两臂报告可单独查看",
}


def _rate(stats: dict) -> tuple[int, int, float]:
    """从 stats 提取 (下单人数, 有效人数, 下单率)。"""

    valid = len(stats.get("valid_persona_ids") or [])
    purchased = stats.get("purchased") or 0
    return purchased, valid, (purchased / valid if valid else 0.0)


def funnel_diff(baseline_stats: dict, variant_stats: dict) -> list[dict]:
    """两臂各环节离开人数对照，按平台环节顺序。"""

    variant_by_stage = {stage["stage"]: stage for stage in (variant_stats.get("funnel") or [])}
    rows = []
    for stage in baseline_stats.get("funnel") or []:
        other = variant_by_stage.get(stage["stage"], {})
        rows.append(
            {
                "stage": stage["stage"],
                "baseline_left": stage.get("left", 0),
                "variant_left": other.get("left", 0),
                "baseline_top_reason": stage.get("top_reason", ""),
                "variant_top_reason": other.get("top_reason", ""),
            }
        )
    return rows


def check_numbers_consistent(text: str, allowed_numbers: set[str]) -> list[str]:
    """提取文本里的数字，返回不在允许集合里的（疑似编造）。

    和 A1 一致性检查器同款思路：LLM 写的数字必须能在真实统计里找到。
    只查整数和一位小数形式的百分比/人数；小数点、千分位不管（定性文本很少用）。
    """

    found = re.findall(r"\d+(?:\.\d+)?", text)
    return [num for num in found if num not in allowed_numbers]


def compare_runs(baseline, variant, overrides_flat: dict, *, tenant_id: str, llm_mode=None) -> dict:
    """对比两臂运行结果，返回 comparison dict。

    baseline / variant：SimulationRun 对象（已完成）。
    定量部分纯代码计算；定性部分调分析模型（fake 模式用假客户端，结构一致）。
    """

    b_purchased, b_valid, b_rate = _rate(baseline.stats)
    v_purchased, v_valid, v_rate = _rate(variant.stats)
    n = min(b_valid or 0, v_valid or 0)
    delta_pp = (v_rate - b_rate) * 100
    floor = noise_floor_pp(n)
    verdict = verdict_of(delta_pp, n)

    comparison = {
        "overrides": dict(overrides_flat),
        "baseline": {"purchased": b_purchased, "n": b_valid, "rate": round(b_rate, 4)},
        "variant": {"purchased": v_purchased, "n": v_valid, "rate": round(v_rate, 4)},
        "delta_pp": round(delta_pp, 1),
        "noise_floor_pp": round(floor, 1) if floor != float("inf") else None,
        "verdict": verdict,
        "verdict_text": VERDICT_TEXTS[verdict],
        "funnel_diff": funnel_diff(baseline.stats, variant.stats),
        "qualitative": "",
        "qualitative_note": "",
    }

    # ---- 定性对比：LLM 只写定性，写完数字过筛 ----
    try:
        qualitative, usage = _write_qualitative(
            baseline, variant, overrides_flat, verdict, tenant_id=tenant_id, llm_mode=llm_mode
        )
        allowed = {
            str(b_purchased),
            str(v_purchased),
            str(b_valid),
            str(v_valid),
            str(round(b_rate * 100)),
            str(round(v_rate * 100)),
            str(abs(round(delta_pp, 1))),
            str(round(delta_pp, 1)),
        }
        bad = check_numbers_consistent(qualitative, allowed) if qualitative else []
        if bad:
            # 编数字的定性宁可不发——A1 的教训：错误数字比没有数字更糟糕
            comparison["qualitative"] = ""
            comparison["qualitative_note"] = (
                "定性对比因数字与统计不一致被拦截（疑似模型编造），请直接看两臂报告原文。"
            )
        else:
            comparison["qualitative"] = qualitative
            comparison["qualitative_note"] = "定性参考：AI 对买家原声变化的解读，不是统计结论"
        comparison["qualitative_usage"] = usage
    except Exception as exc:  # noqa: BLE001 —— 定性是锦上添花，失败不挡定量
        comparison["qualitative"] = ""
        comparison["qualitative_note"] = (
            f"定性对比生成失败（{type(exc).__name__}），定量结果不受影响。"
        )
    return comparison


def _write_qualitative(
    baseline, variant, overrides_flat, verdict, *, tenant_id: str, llm_mode=None
) -> tuple[str, dict]:
    """调分析模型写定性对比。返回 (文本, usage dict)。

    prompt 设计要点：明确禁止下定量结论（verdict 代码已经算完），
    只许解读「哪类买家态度变了、原声怎么变」。
    """

    changes = "、".join(f"{k} 改为 {v}" for k, v in overrides_flat.items())
    b_quotes = _collect_quotes(baseline)
    v_quotes = _collect_quotes(variant)
    system = (
        "你是电商模拟的对比分析员。给你同一批模拟买家在两版商品下的表现差异。"
        "你的任务只是定性解读：哪类买家的态度变了、从他们的原声里找证据。"
        "硬性规定：不许下「变体更好/更差」的定量结论（系统已判定）；"
        "不许编造原文里没有的数字；200 字以内；简体中文。"
    )
    user = (
        f"商品改动：{changes}\n"
        f"系统判定：{verdict}\n"
        f"基准版买家原声摘录：\n{b_quotes}\n"
        f"改动版买家原声摘录：\n{v_quotes}\n"
        "请写定性对比（200 字以内）。"
    )

    if llm_mode == "real":
        from market_sim.llm.real import build_real_client

        client = build_real_client("analysis", tenant_id)
    else:
        from market_sim.llm.fake import FakeLLMClient

        client = FakeLLMClient()
    result = client.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=512,
    )
    text = (result.content or "").strip()
    usage = {
        "input_tokens": getattr(getattr(result, "usage", None), "prompt_tokens", 0) or 0,
        "output_tokens": getattr(getattr(result, "usage", None), "completion_tokens", 0) or 0,
    }
    return text, usage


def _collect_quotes(run) -> str:
    """从运行的 journeys 里收集买家原声（每臂最多 6 条，防 prompt 爆炸）。"""

    quotes = []
    for persona_id, journey in (run.journeys or {}).items():
        if len(quotes) >= 6:
            break
        stages = journey.get("stages") if isinstance(journey, dict) else None
        if not stages:
            continue
        for stage in stages:
            inner_monologue = (stage or {}).get("inner_monologue") or ""
            if inner_monologue:
                quotes.append(f"- {inner_monologue[:80]}")
                break
    return "\n".join(quotes) or "（无原声）"
