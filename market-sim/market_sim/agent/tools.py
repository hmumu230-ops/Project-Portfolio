"""智能体的五个工具：查商品、查平台、估费用、发起模拟。

最重要的安全设计：tenant_id 不是工具参数。
创建工具集时把它绑进执行环境，模型在工具描述里根本看不到这个参数——
它就算想跨租户也无处可指。这是「模型不可信」原则在代码里的落实。
"""

import json
import urllib.error
import urllib.request
from typing import Any

from market_sim.config import load_knowledge
from market_sim.core.cost import load_pricing


class AgentTools:
    """绑定了租户和 API 地址的工具集。

    schemas 给模型看（不含 tenant_id），execute 真正执行。
    """

    def __init__(
        self,
        tenant_id: str,
        api_base: str,
        on_run_started=None,
        poster=None,
        on_experiment_started=None,
    ):
        self.tenant_id = tenant_id
        self.api_base = api_base.rstrip("/")
        # 发起成功时的回调（参数是 run_id）：通道层靠它注册完成推送。
        # 智能体循环本身不知道也不关心谁在等结果。
        self._on_run_started = on_run_started
        # 对照实验发起成功的回调（参数是 experiment_id）。
        self._on_experiment_started = on_experiment_started
        # HTTP 传输层可注入：生产用 urllib 真打，测试喂 TestClient 的 post——
        # 路由、校验、队列全是真跑，只省掉 TCP 那一层（测试不需要开端口）。
        self._poster = poster or _urllib_poster

    @property
    def schemas(self) -> list[dict[str, Any]]:
        """OpenAI 格式的工具描述。注意：没有任何一个参数叫 tenant_id。"""

        return [
            {
                "type": "function",
                "function": {
                    "name": "list_products",
                    "description": "列出本公司的商品，可选按关键词过滤",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "keyword": {"type": "string", "description": "过滤关键词，可省略"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_product",
                    "description": "查看一个商品的摘要（价格、评分、卖点）",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "string", "description": "商品 id"},
                        },
                        "required": ["product_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_platforms",
                    "description": "列出本公司开通了哪些电商平台",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "estimate_cost",
                    "description": "预估一次模拟的费用和耗时",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "n_personas": {"type": "integer", "description": "模拟买家数"},
                            "platform": {"type": "string", "description": "平台 id"},
                        },
                        "required": ["n_personas"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "start_simulation",
                    "description": "启动一次后台模拟，立即返回任务 ID，不等结果",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "string"},
                            "platform": {"type": "string"},
                            "n_personas": {"type": "integer"},
                        },
                        "required": ["product_id", "platform", "n_personas"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "start_compare_experiment",
                    "description": "启动对照实验：同一批买家分别看原版和改动版商品，"
                    "比较下单率差异。用户说「对比/试试涨价/降价会怎样」时用",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "string"},
                            "platform": {"type": "string"},
                            "n_personas": {"type": "integer"},
                            "overrides": {
                                "type": "object",
                                "description": '要改的商品字段，如 {"price_usd": 29.99}。'
                                "可改：price_usd、rating、review_count、list_price_usd、"
                                "delivery_promise、delivery_days、return_window_days",
                            },
                        },
                        "required": ["product_id", "platform", "n_personas", "overrides"],
                    },
                },
            },
        ]

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """执行一个工具，永远返回 dict（错误也是 dict，不抛给循环）。"""

        handler = {
            "list_products": self._list_products,
            "get_product": self._get_product,
            "list_platforms": self._list_platforms,
            "estimate_cost": self._estimate_cost,
            "start_simulation": self._start_simulation,
            "start_compare_experiment": self._start_compare_experiment,
        }.get(name)
        if handler is None:
            return {"error": f"没有这个工具：{name}"}
        try:
            return handler(arguments or {})
        except Exception as exc:  # noqa: BLE001 —— 工具错误统一成 dict，让模型自己圆
            return {"error": f"工具执行失败：{type(exc).__name__}"}

    # ---------- 商品和平台（读本地知识库，按绑定的租户） ----------

    def _list_products(self, args: dict) -> dict:
        knowledge = load_knowledge(self.tenant_id)
        keyword = str(args.get("keyword") or "").lower()
        products = []
        for product in knowledge.products.values():
            in_name = keyword in product.name.lower()
            if keyword and not in_name and keyword not in product.product_id:
                continue
            products.append(
                {
                    "product_id": product.product_id,
                    "name": product.name,
                    "price_usd": product.search_card.price_usd,
                }
            )
        if not products:
            return {"products": [], "note": "没有找到匹配的商品"}
        return {"products": products}

    def _get_product(self, args: dict) -> dict:
        knowledge = load_knowledge(self.tenant_id)
        product_id = str(args.get("product_id") or "")
        product = knowledge.products.get(product_id)
        if product is None:
            return {"error": f"商品不存在：{product_id}。请先用 list_products 查正确的 id"}
        card = product.search_card
        return {
            "product_id": product.product_id,
            "name": product.name,
            "price_usd": card.price_usd,
            "rating": card.rating,
            "review_count": card.review_count,
            "category": product.category,
            "search_query": product.search_query,
        }

    def _list_platforms(self, args: dict) -> dict:  # noqa: ARG002 —— 无参数工具
        knowledge = load_knowledge(self.tenant_id)
        return {
            "platforms": [
                {"platform_id": platform.id, "name": platform.name}
                for platform in knowledge.platforms.values()
            ]
        }

    # ---------- 费用预估（和评估台架同一套单价表） ----------

    def _estimate_cost(self, args: dict) -> dict:
        try:
            n = int(args.get("n_personas") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return {"error": "模拟人数必须是正整数"}
        pricing = load_pricing()
        per = pricing.get("per_persona_tokens") or {}
        est_in = per.get("input", 15000) * n
        est_out = per.get("output", 1500) * n
        # 费用取决于用哪个模型：如实说明按单价表能不能算出来。
        # 免费模型是 ¥0，但限速——把耗时也估进去。
        minutes = max(1, round(n * 0.5))  # 实测 n=20 约 10 分钟，线性粗估
        result = {
            "n_personas": n,
            "estimated_input_tokens": est_in,
            "estimated_output_tokens": est_out,
            "estimated_minutes": minutes,
        }
        max_n = load_knowledge(self.tenant_id).tenant.simulation.max_personas
        if n > max_n:
            result["over_limit"] = True
            result["note"] = f"超过上限 {max_n} 人，实际发起时会被拒绝"
        return result

    # ---------- 发起模拟（HTTP 调 B3b API，立即返回） ----------

    def _start_simulation(self, args: dict) -> dict:
        knowledge = load_knowledge(self.tenant_id)
        max_n = knowledge.tenant.simulation.max_personas
        try:
            n = int(args.get("n_personas") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > max_n:
            return {
                "error": f"最多模拟 {max_n} 位买家（控制费用），你要求了 {n} 位。"
                f"可以按 {max_n} 位发起，或更少。",
                "refused": True,
            }
        if n <= 0:
            return {"error": "模拟人数必须是正整数", "refused": True}
        if args.get("overrides"):
            return {
                "error": "start_simulation 不改商品字段；要做对照实验请用 "
                "start_compare_experiment 工具",
                "refused": True,
            }
        product_id = str(args.get("product_id") or "")
        platform = str(args.get("platform") or "")
        payload = {
            "product_id": product_id,
            "platform_id": platform,
            "n_personas": n,
            "questions": [],
            "compare": None,
        }
        try:
            status, data = self._poster(f"{self.api_base}/api/runs", payload)
        except (urllib.error.URLError, OSError):
            return {
                "error": "连不上模拟服务：请确认 API 服务已启动"
                f"（{self.api_base}）。模拟没有发起。",
                "refused": True,
            }
        if status != 200:
            # API 的中文 400 是最有信息量的错误，原样转给模型。
            if isinstance(data, dict):
                detail = data.get("detail", f"状态码 {status}")
            else:
                detail = f"状态码 {status}"
            return {"error": f"发起失败：{detail}", "refused": True}
        run_id = data.get("run_id", "")
        if run_id and self._on_run_started is not None:
            self._on_run_started(run_id)
        return {
            "run_id": run_id,
            "started": True,
            "note": "模拟已在后台开始，完成后系统会自动推送报告，不用你催",
        }

    # ---------- 对照实验（A3：同一批买家看两版商品） ----------

    def _start_compare_experiment(self, args: dict) -> dict:
        from market_sim.core.experiment import validate_overrides

        knowledge = load_knowledge(self.tenant_id)
        max_n = knowledge.tenant.simulation.max_personas
        try:
            n = int(args.get("n_personas") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > max_n:
            return {
                "error": f"最多模拟 {max_n} 位买家（控制费用），你要求了 {n} 位。",
                "refused": True,
            }
        if n <= 0:
            return {"error": "模拟人数必须是正整数", "refused": True}
        overrides = args.get("overrides")
        if not isinstance(overrides, dict) or not overrides:
            return {
                "error": '对照实验必须在 overrides 里至少改一个字段，比如 {"price_usd": 29.99}',
                "refused": True,
            }
        # 白名单校验在花钱之前做；错误消息直接沿用底层的中文说明
        from market_sim.core.errors import EngineError

        try:
            validate_overrides(overrides)
        except EngineError as exc:
            return {"error": str(exc), "refused": True}
        payload = {
            "product_id": str(args.get("product_id") or ""),
            "platform_id": str(args.get("platform") or ""),
            "n_personas": n,
            "questions": [],
            "compare": {"overrides": overrides},
        }
        try:
            status, data = self._poster(f"{self.api_base}/api/runs", payload)
        except (urllib.error.URLError, OSError):
            return {
                "error": "连不上模拟服务：请确认 API 服务已启动。实验没有发起。",
                "refused": True,
            }
        if status != 200:
            detail = (
                data.get("detail", f"状态码 {status}") if isinstance(data, dict) else str(status)
            )
            return {"error": f"发起失败：{detail}", "refused": True}
        experiment_id = data.get("experiment_id", "")
        if experiment_id and self._on_experiment_started is not None:
            self._on_experiment_started(experiment_id)
        return {
            "experiment_id": experiment_id,
            "started": True,
            "note": "对照实验已在后台开始：同一批买家先看原版再看改动版，"
            "耗时约是单次模拟的两倍。完成后系统会自动推送对比结果。",
        }


def _urllib_poster(url: str, payload: dict) -> tuple[int, dict]:
    """生产传输层：urllib 真打 HTTP。返回 (状态码, 响应 JSON)。"""

    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return 200, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 —— 响应不是 JSON 就只给状态码
            return exc.code, {}


def build_tools(
    tenant_id: str, api_base: str, on_run_started=None, poster=None, on_experiment_started=None
) -> AgentTools:
    """构造绑定租户的工具集——tenant_id 在这里注入，不经过模型。"""

    return AgentTools(
        tenant_id,
        api_base,
        on_run_started=on_run_started,
        poster=poster,
        on_experiment_started=on_experiment_started,
    )
