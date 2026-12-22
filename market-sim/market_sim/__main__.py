"""命令行入口。

提供知识库检查、模拟运行、租户数据删除预览/确认、过期对话清理。
所有用户输入错误统一为中文说明 + 退出码 1，不暴露 argparse 的英文 usage，
也不打印 Traceback——这个工具的使用者是业务同事，不是 Python 开发者。
"""

import argparse

from market_sim.config import ConfigError, load_knowledge, load_tenant
from market_sim.core.errors import EngineError
from market_sim.db import (
    DatabaseError,
    cleanup_expired_chat_messages,
    count_tenant_rows,
    create_db_engine,
    init_db,
    purge_tenant,
)


class ChineseArgumentParser(argparse.ArgumentParser):
    """把命令行输入错误统一转成中文说明 + 退出码 1。

    argparse 默认打印英文 usage 并用退出码 2 退出；对业务同事来说
    「usage: ...」这种输出看不出自己哪里写错了。
    """

    def error(self, message):
        print(f"命令行参数有误：{self._translate(message)}")
        print("请检查必填参数是否齐全、参数格式是否正确。")
        raise SystemExit(1)

    @staticmethod
    def _translate(message: str) -> str:
        if message.startswith("the following arguments are required:"):
            missing = message.split(":", 1)[1].strip()
            return f"缺少必填参数 {missing}"
        if "invalid int value" in message:
            return "参数应该是整数，请检查 --n 或 --seed 的值"
        if message.startswith("argument") and "invalid choice" in message:
            return message
        return message


def build_parser() -> argparse.ArgumentParser:
    parser = ChineseArgumentParser(prog="market_sim", description="跨境电商用户决策模拟工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check", help="检查租户知识库是否填写正确")
    check_parser.add_argument("--tenant", required=True, help="租户 id，例如 demo_company")

    run_parser = subparsers.add_parser("run", help="运行一次模拟（B3a 阶段只支持 fake 模型）")
    run_parser.add_argument("--tenant", required=True, help="租户 id，例如 demo_company")
    run_parser.add_argument("--product", required=True, help="商品 id，例如 pulppal-juicer")
    run_parser.add_argument("--platform", required=True, help="平台 id，例如 amazon_us")
    run_parser.add_argument("--n", type=int, default=None, help="模拟人数，默认用租户配置")
    run_parser.add_argument("--fake-llm", action="store_true", help="使用离线假模型（不花钱）")
    run_parser.add_argument(
        "--yes", action="store_true", help="确认要花真实 API 的钱（真实模式必填）"
    )
    run_parser.add_argument("--question", default="", help="本次模拟想回答的问题")
    run_parser.add_argument("--seed", type=int, default=None, help="随机种子；传入后结果可复现")

    serve_parser = subparsers.add_parser("serve", help="启动 FastAPI 接口服务（B3b，假模型模式）")
    serve_parser.add_argument("--host", default="127.0.0.1", help="监听地址，容器里用 0.0.0.0")
    serve_parser.add_argument("--port", type=int, default=8000, help="监听端口")

    chat_parser = subparsers.add_parser("chat", help="在终端里和智能体对话（A2）")
    chat_parser.add_argument("--tenant", default="demo_company", help="租户 id")
    chat_parser.add_argument(
        "--real", action="store_true", help="智能体用真实模型（默认离线规则式假智能体）"
    )
    chat_parser.add_argument("--yes", action="store_true", help="确认要花真实 API 的钱")

    feishu_parser = subparsers.add_parser("feishu", help="启动飞书机器人（长连接）")
    feishu_parser.add_argument("--tenant", default="demo_company", help="租户 id")
    feishu_parser.add_argument(
        "--real", action="store_true", help="智能体用真实模型（默认离线规则式假智能体）"
    )
    feishu_parser.add_argument("--yes", action="store_true", help="确认要花真实 API 的钱")

    compare_parser = subparsers.add_parser(
        "compare", help="跑一次对照实验（A3：同一批买家看两版商品）"
    )
    compare_parser.add_argument("--tenant", required=True, help="租户 id")
    compare_parser.add_argument("--product", required=True, help="商品 id")
    compare_parser.add_argument("--platform", required=True, help="平台 id")
    compare_parser.add_argument("--n", type=int, default=None, help="每臂模拟人数，默认用租户配置")
    compare_parser.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        help="改动的字段，形如 price_usd=29.99；可重复多次",
    )
    compare_parser.add_argument("--fake-llm", action="store_true", help="使用离线假模型（不花钱）")
    compare_parser.add_argument("--yes", action="store_true", help="确认要花真实 API 的钱")
    compare_parser.add_argument("--question", default="", help="本次实验想回答的问题")
    compare_parser.add_argument("--seed", type=int, default=None, help="随机种子；传入后结果可复现")

    purge_parser = subparsers.add_parser("purge", help="删除一个租户在数据库里的全部数据")
    purge_parser.add_argument("--tenant", required=True, help="租户 id，例如 demo_company")
    purge_parser.add_argument("--yes", action="store_true", help="确认真正删除；不加时只预览")

    cleanup_parser = subparsers.add_parser("cleanup-chat", help="清理一个租户的过期对话记录")
    cleanup_parser.add_argument("--tenant", required=True, help="租户 id，例如 demo_company")

    return parser


def run_check(tenant_id: str) -> int:
    try:
        knowledge = load_knowledge(tenant_id)
    except ConfigError as exc:
        # 配置错误是预期内的用户输入问题，打印中文说明即可，不需要 Traceback。
        print(exc)
        return 1

    print(f"租户：{knowledge.tenant.display_name}（{knowledge.tenant.tenant_id}）")
    print(f"平台：{'、'.join(knowledge.platforms)}")
    print(f"商品：{'、'.join(knowledge.products) if knowledge.products else '无'}")
    print("全部通过校验")
    return 0


def _cost_preview(args) -> str:
    """真实模式的粗预估：按「每买家 token 经验值 × 人数 × 单价」估，宁可高估。

    经验值写在 eval_pricing.yaml 里（跑过真实运行后按实测校准）；
    没配置就老实说估不出来，绝不编数字。
    """

    try:
        from market_sim.config import resolve_llm_settings
        from market_sim.core.cost import load_pricing

        n = args.n or 20
        pricing = load_pricing()
        per_persona = pricing.get("per_persona_tokens") or {}
        est_in = per_persona.get("input", 15000) * n
        est_out = per_persona.get("output", 1500) * n
        try:
            settings = resolve_llm_settings("simulate", tenant_id=args.tenant)
            model = settings.model
        except Exception:  # noqa: BLE001 —— 预估阶段配置没配好不该炸，正式运行会报
            model = None
        prices = (pricing.get("models") or {}).get(model or "", {})
        if prices:
            cost = (
                est_in / 1_000_000 * prices["input_per_million"]
                + est_out / 1_000_000 * prices["output_per_million"]
            )
            return (
                f"粗估：{n} 位买家约消耗输入 {est_in / 10000:.0f} 万 token"
                f" / 输出 {est_out / 1000:.0f} 千 token，"
                f"按 eval_pricing.yaml 里 {model} 的单价约 ¥{cost:.2f}（实际以运行后统计为准）。"
            )
        return (
            f"粗估：{n} 位买家约消耗输入 {est_in / 10000:.0f} 万 token"
            f" / 输出 {est_out / 1000:.0f} 千 token；"
            "eval_pricing.yaml 没有该模型单价，请查官方价格页后自行折算。"
        )
    except Exception:  # noqa: BLE001 —— 预估只是提示，失败不挡主流程
        return "（预估失败，不影响正式判断）"


def run_simulation_command(args) -> int:
    llm_mode = "fake" if args.fake_llm else "real"
    if llm_mode == "real" and not args.yes:
        # 防误花钱的第一道门：不加 --yes 绝不调真实模型，先把预估摆出来。
        print("真实模式会调用大模型并产生费用。")
        print(_cost_preview(args))
        print("确认要花这笔钱，请重新运行并加上 --yes；只是想试用请加 --fake-llm（免费）。")
        return 1
    # 延迟导入：check/purge 这些轻命令不需要加载引擎。
    from market_sim.core.pipeline import run_simulation

    try:
        run = run_simulation(
            args.tenant,
            args.product,
            args.platform,
            args.n,
            question=args.question,
            seed=args.seed,
            llm_mode=llm_mode,
        )
    except (ConfigError, DatabaseError, EngineError) as exc:
        print(exc)
        return 1

    valid = len(run.stats.get("valid_persona_ids", []))
    print(f"运行完成：{run.run_id}")
    print(f"购买人数：{run.stats.get('purchased', 0)}/{valid}（有效人数）")
    print(f"平均购买意愿：{run.stats.get('avg_purchase_intent', 0)}")
    print("数据库保存状态：已保存")
    print(f"报告 Markdown：outputs/{args.tenant}/{run.run_id}/report.md")
    print(f"前端 JSON：outputs/{args.tenant}/{run.run_id}/run_view.json")
    return 0


def _format_counts(counts: dict[str, int]) -> str:
    order = ["runs", "personas", "stage_results", "reports", "chat_messages"]
    parts = [f"{name}：{counts.get(name, 0)}" for name in order]
    return "、".join(parts) + f"、总数：{sum(counts.values())}"


def run_compare_command(args) -> int:
    """对照实验命令：解析 --set、防误花、跑实验、打印结论。"""

    # --set price_usd=29.99 解析：值尽量转数字，转不了按字符串（delivery_promise 等是文本）
    overrides: dict = {}
    for item in args.overrides:
        if "=" not in item:
            print(f"--set 的格式应该是 字段=值，实际是：{item}")
            return 1
        key, _, raw = item.partition("=")
        key = key.strip()
        raw = raw.strip()
        try:
            value: object = int(raw)
        except ValueError:
            try:
                value = float(raw)
            except ValueError:
                value = raw
        overrides[key] = value
    if not overrides:
        print("对照实验至少要用 --set 改一个字段，例如 --set price_usd=29.99")
        return 1

    llm_mode = "fake" if args.fake_llm else "real"
    if llm_mode == "real" and not args.yes:
        print("真实模式会调用大模型并产生费用（对照实验是双臂，token 约为单次的 1.6 倍）。")
        print(_cost_preview(args))
        print("确认要花这笔钱，请重新运行并加上 --yes；只是想试用请加 --fake-llm（免费）。")
        return 1

    from market_sim.core.errors import EngineError
    from market_sim.core.experiment import run_experiment

    try:
        experiment = run_experiment(
            args.tenant,
            args.product,
            args.platform,
            args.n,
            overrides,
            question=args.question,
            seed=args.seed,
            llm_mode=llm_mode,
        )
    except (ConfigError, DatabaseError, EngineError) as exc:
        print(exc)
        return 1

    comparison = experiment.get("comparison") or {}
    baseline = comparison.get("baseline") or {}
    variant = comparison.get("variant") or {}
    print(f"实验完成：{experiment['experiment_id']}")
    print(
        f"下单率：原版 {round((baseline.get('rate') or 0) * 100)}%"
        f"（{baseline.get('purchased')}/{baseline.get('n')}）"
        f" vs 改动版 {round((variant.get('rate') or 0) * 100)}%"
        f"（{variant.get('purchased')}/{variant.get('n')}）"
    )
    print(f"结论：{comparison.get('verdict_text', '（无）')}")
    if comparison.get("qualitative"):
        print(f"定性对比（参考）：{comparison['qualitative']}")
    print(f"基准臂报告：outputs/{args.tenant}/{experiment['baseline_run_id']}/report.md")
    print(f"变体臂报告：outputs/{args.tenant}/{experiment['variant_run_id']}/report.md")
    return 0


def run_purge(tenant_id: str, confirmed: bool) -> int:
    try:
        engine = create_db_engine()
        init_db(engine)
        if not confirmed:
            counts = count_tenant_rows(engine, tenant_id)
            print("预览（未删除任何数据）：" + _format_counts(counts))
            print("确认要删除时，请重新运行并加上 --yes")
            return 0
        counts = purge_tenant(engine, tenant_id)
        print("已删除：" + _format_counts(counts))
        return 0
    except (ConfigError, DatabaseError) as exc:
        print(exc)
        return 1


def run_cleanup_chat(tenant_id: str) -> int:
    try:
        tenant = load_tenant(tenant_id)
        engine = create_db_engine()
        init_db(engine)
        deleted = cleanup_expired_chat_messages(engine, tenant_id, tenant.chat_retention_days)
        print(f"已清理过期对话：{deleted} 条（保留 {tenant.chat_retention_days} 天）")
        return 0
    except (ConfigError, DatabaseError) as exc:
        print(exc)
        return 1


def resolve_serve_llm_mode() -> str:
    """接口服务用真模型还是假模型：默认 fake，显式设 MARKET_SIM_LLM_MODE=real 才花钱。

    为什么默认 fake：前端联调会反复触发运行，默认真实模式等于在后台悄悄烧钱。
    """

    import os

    mode = os.environ.get("MARKET_SIM_LLM_MODE", "fake").strip().lower()
    if mode not in ("fake", "real"):
        print(f"MARKET_SIM_LLM_MODE 只能是 fake 或 real，实际是 {mode!r}；已按 fake 处理")
        return "fake"
    return mode


def run_serve(host: str, port: int) -> int:
    """启动接口服务。密钥和数据库地址只从环境变量读，打印时不泄露。"""
    import os

    import uvicorn

    from market_sim.db import get_database_url, mask_database_url

    tenant = os.environ.get("MARKET_SIM_TENANT", "demo_company")
    print(f"租户：{tenant}")
    print(f"数据库：{mask_database_url(get_database_url())}")
    mode = resolve_serve_llm_mode()
    if mode == "real":
        print("模型：真实大模型（MARKET_SIM_LLM_MODE=real；每次运行都会产生费用）")
    else:
        print("模型：fake（离线假模型，不联网不花钱；设 MARKET_SIM_LLM_MODE=real 切换真实模式）")
    print(f"接口服务启动在 http://{host}:{port}")
    uvicorn.run("market_sim.api.app:create_app", host=host, port=port, factory=True)
    return 0


def _agent_client(use_real: bool, yes: bool, tenant_id: str):
    """智能体的模型客户端：默认离线规则式假智能体，--real 才接真模型。

    防误花纪律和 run 命令一致：真实模式必须显式 --yes。
    """

    if not use_real:
        from market_sim.llm.fake_agent import FakeAgentClient

        return FakeAgentClient()
    if not yes:
        print(
            "真实模式要花 API 的钱。确认后请加 --yes 重跑；"
            "离线演示直接用默认模式（不加 --real）即可。"
        )
        return None
    from market_sim.llm.real import build_real_client

    return build_real_client("agent", tenant_id)


def _api_base() -> str:
    import os

    return os.environ.get("API_BASE_URL", "http://localhost:8000")


def run_chat(args) -> int:
    from market_sim.channels.cli import run_chat_cli
    from market_sim.db import create_db_engine, init_db

    client = _agent_client(args.real, args.yes, args.tenant)
    if client is None:
        return 1
    engine = create_db_engine()
    init_db(engine)
    print(f"租户：{args.tenant}    模拟服务：{_api_base()}")
    return run_chat_cli(args.tenant, _api_base(), client, engine)


def run_feishu(args) -> int:
    from market_sim.channels.feishu import run_feishu_bot
    from market_sim.db import create_db_engine, init_db

    client = _agent_client(args.real, args.yes, args.tenant)
    if client is None:
        return 1
    engine = create_db_engine()
    init_db(engine)
    try:
        return run_feishu_bot(args.tenant, _api_base(), client, engine)
    except (ConfigError, EngineError) as exc:
        print(exc)
        return 1


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "check":
        return run_check(args.tenant)
    if args.command == "run":
        return run_simulation_command(args)
    if args.command == "serve":
        return run_serve(args.host, args.port)
    if args.command == "chat":
        return run_chat(args)
    if args.command == "feishu":
        return run_feishu(args)
    if args.command == "compare":
        return run_compare_command(args)
    if args.command == "purge":
        return run_purge(args.tenant, args.yes)
    if args.command == "cleanup-chat":
        return run_cleanup_chat(args.tenant)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
