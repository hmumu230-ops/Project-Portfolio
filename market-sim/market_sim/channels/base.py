"""通道基座：CLI 和飞书共用的后台处理。

设计：通道只负责「消息怎么进、怎么出」（飞书长连接 / 终端输入输出），
智能体分发、模拟完成后的主动推送全部在这里——两种入口的行为因此一致，
而且都能离线测。
"""

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from market_sim.agent.loop import run_agent_turn
from market_sim.agent.tools import build_tools
from market_sim.channels.feishu_card import build_result_card
from market_sim.config import load_knowledge

POLL_INTERVAL_SECONDS = 15
WATCH_TIMEOUT_SECONDS = 30 * 60


def api_get(api_base: str, path: str, timeout: float = 15) -> dict:
    """GET B3b API 并解析 JSON；失败抛异常由调用方决定怎么办。"""

    with urllib.request.urlopen(f"{api_base}{path}", timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class RunWatcher:
    """盯一次后台模拟：完成后把卡片和报告推给用户。

    为什么独立于智能体循环存在：模拟要跑十分钟，智能体早就回完话了；
    「完成后主动推送」是系统行为，不是模型的行为——这正是提示词里
    「报告不由你来发」的实现侧。
    """

    def __init__(
        self,
        api_base: str,
        on_card: Callable[[str, dict, str], None],
        getter=None,
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ):
        self.api_base = api_base.rstrip("/")
        # on_card(chat_id, card, fallback_text)：通道负责把卡片发出去
        self._on_card = on_card
        # getter/poll_interval 可注入：生产用 urllib 真打、15 秒一轮；
        # 测试喂 TestClient 的 get、零点几秒一轮——否则一个验收测试要等 15 秒。
        self._getter = getter
        self._poll_interval = poll_interval
        self._watches: list[dict] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _api_get(self, path: str) -> dict:
        if self._getter is not None:
            return self._getter(path)
        return api_get(self.api_base, path)

    def watch(self, run_id: str, chat_id: str) -> None:
        with self._lock:
            self._watches.append(
                {"run_id": run_id, "chat_id": chat_id, "started_at": time.time(), "kind": "run"}
            )
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()

    def watch_experiment(self, experiment_id: str, chat_id: str) -> None:
        """盯一个对照实验：状态词和 run 不同（running_baseline 等），
        但 completed/failed 语义一致——复用同一套轮询骨架。"""

        with self._lock:
            self._watches.append(
                {
                    "run_id": experiment_id,
                    "chat_id": chat_id,
                    "started_at": time.time(),
                    "kind": "experiment",
                }
            )
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="run-watcher")
                self._thread.start()

    def _pop_finished(self) -> list[dict]:
        with self._lock:
            remaining = []
            finished = []
            for watch in self._watches:
                if watch.pop("done", False):
                    finished.append(watch)
                else:
                    remaining.append(watch)
            self._watches = remaining
            return finished

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self._watches:
                    return  # 没东西可盯就退出，下次 watch 再启动
                batch = list(self._watches)
            for watch in batch:
                try:
                    self._check(watch)
                except Exception:
                    # 单次异常（如报告形状和卡片模板对不上）不能杀掉整个 watcher 线程——
                    # 否则其他正在盯的运行永远收不到推送。降级成纯文本通知并标记完成。
                    try:
                        self._on_card(
                            watch["chat_id"],
                            {},
                            "模拟已完成，但结果卡片渲染异常，请打开网页版查看报告。",
                        )
                    except Exception:
                        pass
                    watch["done"] = True
                self._pop_finished()
            time.sleep(self._poll_interval)

    def _check(self, watch: dict) -> None:
        if watch.get("kind") == "experiment":
            self._check_experiment(watch)
            return
        run_id = watch["run_id"]
        try:
            status = self._api_get(f"/api/runs/{run_id}/status")
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return  # 网络抖动不算死，下轮再看
        state = status.get("status")
        if state == "completed":
            self._deliver(watch)
            watch["done"] = True
        elif state == "failed":
            self._on_card(watch["chat_id"], {}, "这次模拟失败了，请查看服务日志或重试。")
            watch["done"] = True
        elif time.time() - watch["started_at"] > WATCH_TIMEOUT_SECONDS:
            self._on_card(
                watch["chat_id"], {}, "模拟超时了（超过 30 分钟），请检查服务状态后重试。"
            )
            watch["done"] = True

    def _deliver(self, watch: dict) -> None:
        run_id = watch["run_id"]
        try:
            report = self._api_get(f"/api/runs/{run_id}")
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            self._on_card(watch["chat_id"], {}, f"模拟完成了，但取报告失败。运行 ID：{run_id}")
            return
        # 报告 URL 给卡片按钮用；费用由报告的用量记账折算（免费模型是 0）。
        usage = report.get("usage") or {}
        cost = usage.get("cost_cny")
        card = {}
        try:
            card = build_result_card(report, report_url=f"/runs/{run_id}", cost_cny=cost)
        except (ValueError, KeyError):
            pass  # 卡片构不出来就降级成纯文字，不能让用户什么都收不到
        fallback = (
            f"模拟完成：{report.get('purchased', '?')}/{report.get('n_personas', '?')} 位买家下单。"
            f"完整报告：/runs/{run_id}"
        )
        self._on_card(watch["chat_id"], card, fallback)

    def _check_experiment(self, watch: dict) -> None:
        """盯实验：单端点拿全部（status + comparison），完成推对比卡片。"""

        experiment_id = watch["run_id"]
        try:
            detail = self._api_get(f"/api/experiments/{experiment_id}")
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return  # 网络抖动下轮再看
        state = detail.get("status")
        if state == "completed":
            self._deliver_experiment(watch, detail)
            watch["done"] = True
        elif state == "failed":
            error = detail.get("error") or "请查看服务日志或重试"
            self._on_card(watch["chat_id"], {}, f"这次对照实验失败了：{error}")
            watch["done"] = True
        elif time.time() - watch["started_at"] > WATCH_TIMEOUT_SECONDS:
            self._on_card(watch["chat_id"], {}, "对照实验超时了，请检查服务状态后重试。")
            watch["done"] = True

    def _deliver_experiment(self, watch: dict, detail: dict) -> None:
        from market_sim.channels.feishu_card import build_compare_card

        experiment_id = watch["run_id"]
        comparison = detail.get("comparison") or {}
        usage = detail.get("usage") or {}
        cost = usage.get("cost_cny")
        card = {}
        try:
            card = build_compare_card(
                comparison, detail.get("product_id", "商品"), experiment_id, cost
            )
        except (ValueError, KeyError):
            pass
        baseline = comparison.get("baseline") or {}
        variant = comparison.get("variant") or {}
        fallback = (
            f"对照实验完成：原版 {round((baseline.get('rate') or 0) * 100)}%"
            f" vs 改动版 {round((variant.get('rate') or 0) * 100)}%。"
            f"{comparison.get('verdict_text', '')}"
        )
        self._on_card(watch["chat_id"], card, fallback)


class AgentBackend:
    """通道无关的智能体分发器：消息进 → 智能体 → 回复出 + 模拟 watcher。"""

    def __init__(
        self,
        tenant_id: str,
        api_base: str,
        llm_client,
        engine,
        on_card: Callable[[str, dict, str], None],
    ):
        self.tenant_id = tenant_id
        self.api_base = api_base.rstrip("/")
        self.llm_client = llm_client
        self.engine = engine
        self.watcher = RunWatcher(self.api_base, on_card)

    def handle_message(self, chat_id: str, user_id: str, text: str) -> str:
        """处理一条消息，返回智能体的文字回复。模拟启动由 watcher 接管后续。"""

        knowledge = load_knowledge(self.tenant_id)

        def register_watch(run_id: str) -> None:
            self.watcher.watch(run_id, chat_id)

        def register_experiment_watch(experiment_id: str) -> None:
            self.watcher.watch_experiment(experiment_id, chat_id)

        tools = build_tools(
            self.tenant_id,
            self.api_base,
            on_run_started=register_watch,
            on_experiment_started=register_experiment_watch,
        )
        return run_agent_turn(
            self.tenant_id,
            chat_id,
            user_id,
            text,
            tenant=knowledge.tenant,
            llm_client=self.llm_client,
            tools=tools,
            engine=self.engine,
        )
