"""规则式假智能体：离线演示和验收测试用，不花一分钱。

它不是真模型——按关键词规则决定调哪个工具，但**协议是真的**：
走同样的 tools schema、同样的 tool_calls 返回格式、同样的循环。
离线跑通 CLI 全链路靠它；真模型的智商不归它管。
"""

import re

from market_sim.llm.client import ChatResult, ToolCall
from market_sim.llm.usage import TokenUsage

_ZERO = TokenUsage()


class FakeAgentClient:
    """按规则模拟智能体的客户端。

    规则（按顺序匹配用户最后一条消息）：
    - 提到数字+「位/人」且超过 50 → 直接文字拒绝的剧本由循环外的工具负责，
      这里按正常流程调 start_simulation（工具的拒绝会回给它）
    - 提到商品相关词（榨汁杯/商品/新品/卖）→ 先 list_products，再 start_simulation
    - 提到「多少钱/费用/成本」→ estimate_cost
    - 其他 → 直接文字回复自我介绍
    """

    def __init__(self):
        self._phase = 0

    def chat(self, messages, *, tools=None, max_tokens=None, **kwargs) -> ChatResult:
        last_user = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                last_user = message.get("content", "")
                break
        tool_results = [m for m in messages if m.get("role") == "tool"]

        # 已经拿到工具结果时的后续反应
        if tool_results:
            latest = tool_results[-1].get("content", "")
            if '"refused": true' in latest or '"error"' in latest:
                return self._text("抱歉，这次没能发起模拟。原因见上一条系统说明。")
            if '"experiment_id"' in latest:
                return self._text(
                    "对照实验已经开始了：同一批买家会分别看原版和改动版，"
                    "耗时约是单次模拟的两倍。跑完系统会自动把对比结果发给你。"
                )
            if '"run_id"' in latest:
                return self._text(
                    "已经开始模拟了：20 位买家，预计 10 分钟左右。"
                    "跑完系统会自动把报告发给你，不用等在这里。"
                )
            if '"products"' in latest:
                if any(word in last_user for word in ("对比", "涨价", "降价", "便宜", "贵")):
                    # 对照实验：从用户话里提取目标价（没有就按 29.99 演示）
                    price = self._extract_price(last_user) or 29.99
                    return ChatResult(
                        content="",
                        model="fake-agent",
                        usage=_ZERO,
                        tool_calls=[
                            ToolCall(
                                id="fake-call-compare",
                                name="start_compare_experiment",
                                arguments={
                                    "product_id": "pulppal-juicer",
                                    "platform": "amazon_us",
                                    "n_personas": self._extract_n(last_user),
                                    "overrides": {"price_usd": price},
                                },
                                arguments_raw="",
                            )
                        ],
                    )
                # 查到商品后发起模拟
                return ChatResult(
                    content="",
                    model="fake-agent",
                    usage=_ZERO,
                    tool_calls=[
                        ToolCall(
                            id="fake-call-start",
                            name="start_simulation",
                            arguments={
                                "product_id": "pulppal-juicer",
                                "platform": "amazon_us",
                                "n_personas": self._extract_n(last_user),
                            },
                            arguments_raw="",
                        )
                    ],
                )
            return self._text("查到了，见上一条结果。还要我做什么？")

        # 第一轮：按用户消息决定动作
        if any(word in last_user for word in ("费用", "多少钱", "成本", "预估")):
            return ChatResult(
                content="",
                model="fake-agent",
                usage=_ZERO,
                tool_calls=[
                    ToolCall(
                        id="fake-call-cost",
                        name="estimate_cost",
                        arguments={"n_personas": 20, "platform": "amazon_us"},
                        arguments_raw="",
                    )
                ],
            )
        if any(
            word in last_user
            for word in ("榨汁杯", "商品", "新品", "卖", "模拟", "看看", "对比", "涨价", "降价")
        ):
            return ChatResult(
                content="",
                model="fake-agent",
                usage=_ZERO,
                tool_calls=[
                    ToolCall(
                        id="fake-call-list",
                        name="list_products",
                        arguments={},
                        arguments_raw="",
                    )
                ],
            )
        return self._text(
            "我是市场模拟助手：你说想分析哪个商品、在哪个平台，"
            "我就替你发起一次上线前买家模拟。可以试试：「帮我看看榨汁杯在美国亚马逊卖不卖得动」"
        )

    @staticmethod
    def _extract_price(text: str) -> float | None:
        match = re.search(r"(\d+(?:\.\d+)?)\s*(?:美元|刀|块|usd|USD)", text)
        if match:
            return float(match.group(1))
        match = re.search(r"(?:降到|涨到|定价|改成)\s*(\d+(?:\.\d+)?)", text)
        return float(match.group(1)) if match else None

    @staticmethod
    def _extract_n(text: str) -> int:
        match = re.search(r"(\d+)\s*[位人个]", text)
        return int(match.group(1)) if match else 20

    @staticmethod
    def _text(content: str) -> ChatResult:
        return ChatResult(content=content, model="fake-agent", usage=_ZERO)
