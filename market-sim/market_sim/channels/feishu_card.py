"""飞书消息卡片构建：按 docs/design/Feishu.dc.html 手写 card JSON。

为什么手写而不用卡片搭建工具导出：导出的 JSON 是死模板，
下单率、Top3 这些值没法参数化；手写模板用代码填值，
字段缺失时还能降级（缺啥省啥，但三个硬字段必须在）。
"""

from typing import Any

DISCLAIMER = "模拟结果 ≠ 真实用户，用于发现问题，不代表销量。"


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_result_card(report: dict[str, Any], report_url: str, cost_cny: float | None) -> dict:
    """用报告的结构化数据（run_view）构建飞书卡片。

    硬要求：下单率、报告链接、免责声明必须在——缺了这三样，
    用户收到的是一张没有灵魂的卡片，不如不发（调用方应该检查 build 的返回值）。
    其余字段缺失时降级：缺啥省啥。
    """

    n = report.get("n_personas") or 0
    purchased = report.get("purchased") or 0
    if not n or not report_url:
        raise ValueError("卡片缺硬字段：人数或报告链接为空")
    rate_text = f"{purchased / n * 100:.0f}%"

    product = report.get("product") or {}
    title = f"模拟完成 · {product.get('name', '商品')}"
    platform = report.get("platform") or {}
    subtitle = f"{platform.get('name', platform.get('label', '平台'))} · {n} 位买家"

    elements: list[dict] = []

    # 第一屏：下单率 + 流失最多环节（对照设计稿的两栏）
    # funnel 里的 stage 是英文 id（如 reviews），中文名在 stages 列表里，先建翻译表
    stage_labels = {
        stage.get("id"): stage.get("label")
        for stage in (report.get("stages") or [])
        if isinstance(stage, dict)
    }
    funnel = report.get("funnel") or []
    worst_stage = ""
    if funnel:
        worst = max(
            (stage for stage in funnel if stage.get("left")),
            key=lambda stage: stage.get("left", 0),
            default=None,
        )
        if worst:
            stage_id = worst.get("stage", "")
            worst_stage = worst.get("stage_label") or stage_labels.get(stage_id) or stage_id
    metric_fields = [
        {
            "is_short": True,
            "text": {
                "tag": "lark_md",
                "content": f"**模拟下单率**\n{rate_text}",
            },
        }
    ]
    if worst_stage:
        metric_fields.append(
            {
                "is_short": True,
                "text": {"tag": "lark_md", "content": f"**流失最多**\n{worst_stage}"},
            }
        )
    elements.append({"tag": "div", "fields": metric_fields})

    # 结论（截 100 字）
    conclusion = report.get("conclusion") or ""
    if isinstance(conclusion, dict):
        conclusion = conclusion.get("text", "")
    if conclusion:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**结论：**{_truncate(str(conclusion), 100)}",
                },
            }
        )

    # 买家最担心 Top3
    concerns = report.get("concerns") or []
    if concerns:
        top = concerns[:3]
        parts = []
        for item in top:
            label = item.get("label") or item.get("topic_label") or item.get("topic", "")
            count = item.get("mentions", item.get("count", 0))
            parts.append(f"{label} {count} 位")
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "**买家最担心**\n" + " · ".join(parts),
                },
            }
        )

    # 先改这 3 件事（取建议前 3 条，各截 40 字）
    recommendations = report.get("recommendations") or []
    if isinstance(recommendations, dict):
        # 真实 API 形状：{"product": [...], "ops": [...]}，按 priority 合并排序
        merged = []
        for group in ("product", "ops"):
            for item in recommendations.get(group) or []:
                if isinstance(item, dict):
                    merged.append(item)
        merged.sort(key=lambda item: item.get("priority", 99))
        recommendations = merged
    if recommendations:
        lines = []
        marks = ["①", "②", "③"]
        for index, item in enumerate(recommendations[:3]):
            if isinstance(item, dict):
                text = item.get("title") or item.get("text") or ""
            else:
                text = str(item)
            lines.append(f"{marks[index]} {_truncate(str(text or ''), 40)}")
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": "**先改这 3 件事**\n" + "\n".join(lines)},
            }
        )

    # 页脚：免责声明 + 花费
    footer = DISCLAIMER
    if cost_cny is not None:
        footer += f" 花费 ¥{cost_cny:.2f}。"
    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": footer}],
        }
    )

    # 按钮：打开完整报告
    elements.append(
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "打开完整报告"},
                    "type": "primary",
                    "url": report_url,
                }
            ],
        }
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            "template": "blue",
        },
        "elements": elements,
    }


def validate_card(card: dict) -> list[str]:
    """结构自检：返回问题列表，空列表 = 可以发。

    不是飞书官方的完整校验，只查我们自己在乎的硬结构——
    真正的终审是飞书服务器收不收。
    """

    problems = []
    header = card.get("header") or {}
    if not (header.get("title") or {}).get("content"):
        problems.append("缺标题")
    elements = card.get("elements") or []
    if not elements:
        problems.append("没有任何元素")
    text_dump = str(elements)
    if DISCLAIMER.split("，")[0] not in text_dump:
        problems.append("缺免责声明")
    if not any(
        action.get("url")
        for element in elements
        if element.get("tag") == "action"
        for action in element.get("actions", [])
    ):
        problems.append("缺报告链接按钮")
    return problems


def build_compare_card(
    comparison: dict, product_name: str, experiment_id: str, cost_cny: float | None
) -> dict:
    """对照实验完成卡片：两臂下单率对比 + 诚实结论。

    诚信红线（验收 test_30）：inconclusive 时绝不能出现「更好/更差」字样——
    噪声不能说成结论，这是这个工具的立身之本。
    """

    baseline = comparison.get("baseline") or {}
    variant = comparison.get("variant") or {}
    verdict = comparison.get("verdict", "inconclusive")
    verdict_text = comparison.get("verdict_text") or ""

    b_rate = round((baseline.get("rate") or 0) * 100)
    v_rate = round((variant.get("rate") or 0) * 100)
    overrides = comparison.get("overrides") or {}
    changes = "、".join(f"{key} → {value}" for key, value in overrides.items()) or "（无改动）"

    elements: list[dict] = [
        {
            "tag": "div",
            "fields": [
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**原版下单率**\n{b_rate}%"},
                },
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**改动版下单率**\n{v_rate}%"},
                },
            ],
        },
        {"tag": "div", "text": {"tag": "lark_md", "content": f"**改动：**{changes}"}},
        {"tag": "div", "text": {"tag": "lark_md", "content": f"**结论：**{verdict_text}"}},
    ]

    qualitative = comparison.get("qualitative") or ""
    if qualitative:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**定性对比（参考）**\n{_truncate(qualitative, 150)}",
                },
            }
        )

    footer = DISCLAIMER
    if cost_cny is not None:
        footer += f" 花费 ¥{cost_cny:.2f}。"
    elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"对照实验完成 · {product_name}"},
            "subtitle": {"tag": "plain_text", "content": f"实验 {experiment_id}"},
            "template": "green" if verdict == "variant_better" else "blue",
        },
        "elements": elements,
    }
