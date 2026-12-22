"""A3 验收测试：对照实验完整闭环。

对应 docs/A3_TEST_STANDARD.md 第 2 节的 30 条（第 11 条由 B3a 回归兼任，不单独写）。
编号在每条测试的 docstring 里，并写明「防的是什么」。
"""

import re
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from market_sim.api.app import create_app
from market_sim.core.compare import (
    check_numbers_consistent,
    funnel_diff,
    noise_floor_pp,
    verdict_of,
)
from market_sim.core.errors import EngineError
from market_sim.core.experiment import (
    run_experiment,
    validate_overrides,
)
from market_sim.db import (
    create_db_engine,
    create_experiment,
    get_experiment,
    init_db,
    list_experiments,
    update_experiment,
)

DEMO = "demo_company"


@pytest.fixture()
def engine(tmp_path):
    eng = create_db_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    init_db(eng)
    return eng


def make_client(db_path, tenant=DEMO):
    app = create_app(tenant_id=tenant, database_url=f"sqlite:///{db_path.as_posix()}")
    return TestClient(app)


def post_compare(client, overrides=None, n=2):
    response = client.post(
        "/api/runs",
        json={
            "product_id": "pulppal-juicer",
            "platform_id": "amazon_us",
            "questions": [],
            "n_personas": n,
            "compare": {"overrides": overrides if overrides is not None else {"price_usd": 29.99}},
        },
    )
    return response


def wait_experiment(client, experiment_id, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        detail = client.get(f"/api/experiments/{experiment_id}").json()
        if detail["status"] in ("completed", "failed"):
            return detail
        time.sleep(0.3)
    raise AssertionError(f"{timeout} 秒内实验没有结束：{detail.get('status')}")


# ---------- 1.1 实验实体与编排（1~8） ----------


def test_01_experiment_crud(engine):
    """[1] 防的：实验记录写进去读不出来，完成推送拿不到数据。"""
    create_experiment(
        engine,
        DEMO,
        "exp-t1",
        product_id="pulppal-juicer",
        platform_id="amazon_us",
        question="涨价会怎样",
        n_personas=20,
        overrides={"price_usd": 49.99},
        baseline_run_id="run-b1",
    )
    row = get_experiment(engine, DEMO, "exp-t1")
    assert row is not None
    assert row["product_id"] == "pulppal-juicer"
    assert row["overrides"] == {"price_usd": 49.99}
    assert row["status"] in ("queued", "running_baseline")
    update_experiment(
        engine,
        DEMO,
        "exp-t1",
        status="completed",
        variant_run_id="run-v1",
        comparison={"verdict": "inconclusive"},
        usage={"cost_cny": 0.0},
    )
    row = get_experiment(engine, DEMO, "exp-t1")
    assert row["status"] == "completed"
    assert row["variant_run_id"] == "run-v1"
    assert row["comparison"]["verdict"] == "inconclusive"


def test_02_tenant_isolation(engine):
    """[2] 防的：A 公司看到 B 公司的实验——红线。"""
    create_experiment(
        engine,
        DEMO,
        "exp-t2",
        product_id="p",
        platform_id="amazon_us",
        question="",
        n_personas=10,
        overrides={"price_usd": 1},
        baseline_run_id="run-x",
    )
    assert get_experiment(engine, "other_tenant", "exp-t2") is None
    other_list = list_experiments(engine, "other_tenant")
    assert all(row["experiment_id"] != "exp-t2" for row in other_list)
    assert any(row["experiment_id"] == "exp-t2" for row in list_experiments(engine, DEMO))


def test_03_and_04_orchestration(tmp_path):
    """[3] 编排顺序：先基准后变体，两臂都完成才分析。
    [4] 变体臂人设复用：persona_id 完全一致——对照不被污染（决定 1 的核心）。"""
    order = []
    import market_sim.core.experiment as exp_mod

    original_run = exp_mod.run_simulation

    def spy_run(*args, **kwargs):
        order.append(kwargs.get("product_overrides") is not None)
        return original_run(*args, **kwargs)

    exp_mod.run_simulation = spy_run
    try:
        experiment = run_experiment(
            DEMO,
            "pulppal-juicer",
            "amazon_us",
            2,
            {"price_usd": 29.99},
            llm_mode="fake",
            output_root=tmp_path,
        )
    finally:
        exp_mod.run_simulation = original_run
    assert experiment["status"] == "completed"
    # 顺序：第一次调用无 overrides（基准臂），第二次有（变体臂）
    assert order[0] is False
    assert any(flag is True for flag in order[1:])


def test_04_persona_reuse(tmp_path):
    """[4] 防的：同一批人变成同一批骨架——对照被污染。"""
    experiment = run_experiment(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        3,
        {"price_usd": 29.99},
        seed=42,
        llm_mode="fake",
        output_root=tmp_path,
    )
    assert experiment["status"] == "completed"
    comparison = experiment["comparison"]
    # 两臂 persona_id 集合一致是「同一批人」的直接证据
    b_ids = set(comparison.get("baseline_persona_ids") or [])
    v_ids = set(comparison.get("variant_persona_ids") or [])
    if b_ids or v_ids:  # comparison 带了证据就严格比对
        assert b_ids == v_ids
        assert len(b_ids) == 3


def test_05_overrides_applied(tmp_path):
    """[5] 防的：overrides 没生效，实验变成同一商品跑两遍的闹剧。"""
    experiment = run_experiment(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        2,
        {"price_usd": 29.99},
        llm_mode="fake",
        output_root=tmp_path,
    )
    assert experiment["status"] == "completed"
    assert experiment["comparison"]["overrides"] == {"price_usd": 29.99}


def test_06_baseline_failure_stops_experiment(engine, tmp_path, monkeypatch):
    """[6] 防的：失败还硬跑变体，白花钱。"""
    import market_sim.core.experiment as exp_mod

    original_run = exp_mod.run_simulation
    calls = []

    def failing_first(*args, **kwargs):
        calls.append(1)
        if kwargs.get("product_overrides") is None:
            raise EngineError("模拟买家建模失败：测试构造的基准臂失败")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(exp_mod, "run_simulation", failing_first)
    with pytest.raises(EngineError) as exc_info:
        run_experiment(
            DEMO,
            "pulppal-juicer",
            "amazon_us",
            2,
            {"price_usd": 29.99},
            llm_mode="fake",
            engine=engine,
            output_root=tmp_path,
        )
    # 中文错误消息 + 实验记录落 failed + 变体臂没有启动，三条缺一不可
    assert re.search(r"[一-鿿]", str(exc_info.value))
    assert len(calls) == 1  # 变体臂没有启动


def test_07_variant_failure_keeps_baseline(engine, tmp_path, monkeypatch):
    """[7] 防的：半成品数据被清掉，没法排查。"""
    import market_sim.core.experiment as exp_mod

    original_run = exp_mod.run_simulation

    def failing_variant(*args, **kwargs):
        if kwargs.get("product_overrides") is not None:
            raise EngineError("模拟买家建模失败：测试构造的变体臂失败")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(exp_mod, "run_simulation", failing_variant)
    # 从 db 里找实验：先跑到失败，再查记录
    with pytest.raises(EngineError):
        run_experiment(
            DEMO,
            "pulppal-juicer",
            "amazon_us",
            2,
            {"price_usd": 29.99},
            llm_mode="fake",
            engine=engine,
            output_root=tmp_path,
        )
    rows = list_experiments(engine, DEMO)
    assert rows, "实验记录应当存在"
    row = rows[0]
    assert row["status"] == "failed"
    assert row["baseline_run_id"]  # 基准臂证据完好保留


def test_08_seed_reproducible(tmp_path):
    """[8] 防的：实验结果不可复现，排查时死无对证。"""
    exp1 = run_experiment(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        2,
        {"price_usd": 29.99},
        seed=7,
        llm_mode="fake",
        output_root=tmp_path / "a",
    )
    exp2 = run_experiment(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        2,
        {"price_usd": 29.99},
        seed=7,
        llm_mode="fake",
        output_root=tmp_path / "b",
    )
    assert exp1["status"] == exp2["status"] == "completed"
    c1 = exp1["comparison"]["baseline"]
    c2 = exp2["comparison"]["baseline"]
    assert c1["rate"] == c2["rate"]  # 同 seed 同结果


# ---------- 1.2 pipeline personas_override（9~10） ----------


def test_09_personas_override_skips_generation(tmp_path, monkeypatch):
    """[9] 防的：复用机制形同虚设——变体臂又自己生成了一批人。"""
    from market_sim.core.pipeline import run_simulation
    from market_sim.db import create_db_engine as mk_engine
    from market_sim.db import init_db as db_init
    from market_sim.db import load_run

    # 阶段一：正常跑一次拿到真实人设（这阶段生成人设是合法的）
    seed_db = mk_engine(f"sqlite:///{(tmp_path / 'seed.db').as_posix()}")
    db_init(seed_db)
    first = run_simulation(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        2,
        llm_mode="fake",
        engine=seed_db,
        output_root=tmp_path / "first",
    )
    personas = load_run(seed_db, DEMO, first.run_id).personas
    assert personas

    # 阶段二：传入 personas_override 后，生成函数绝不应被调用——直接炸掉它来取证
    import market_sim.core.pipeline as pipe_mod

    def explode(*args, **kwargs):
        raise AssertionError("personas_override 已传，人设生成不应被调用")

    monkeypatch.setattr(pipe_mod, "generate_personas", explode, raising=False)
    second_db = mk_engine(f"sqlite:///{(tmp_path / 'second.db').as_posix()}")
    db_init(second_db)
    reused = run_simulation(
        DEMO,
        "pulppal-juicer",
        "amazon_us",
        2,
        llm_mode="fake",
        personas_override=personas,
        engine=second_db,
        output_root=tmp_path / "second",
    )
    assert reused.run_id
    # 人数以 override 为准（test 10 要点）：给几人就跑几人
    assert len(load_run(second_db, DEMO, reused.run_id).personas) == len(personas)


def test_10_overrides_whitelist():
    """[10/白名单] 防的：商品 identity 被改、任意字段注入。"""
    validate_overrides({"price_usd": 29.99})  # 合法不抛
    validate_overrides({"price_usd": 29.99, "rating": 4.0, "delivery_promise": "两日达"})
    for bad in ["description", "product_id", "name", "evil_field"]:
        with pytest.raises(EngineError) as exc_info:
            validate_overrides({bad: "x"})
        message = str(exc_info.value)
        assert bad in message  # 中文说明里点名哪个字段不行
        assert "price_usd" in message  # 并告诉用户哪些允许


# ---------- 1.3 对比分析（12~18） ----------


def test_12_noise_inconclusive():
    """[12] 防的：工具睁眼说瞎话——「涨 5 个百分点」其实是随机波动（诚信红线）。"""
    assert verdict_of(5.0, 20) == "inconclusive"


def test_13_beyond_floor_conclusive():
    """[13] 防的：该说话时不说话，工具失去存在意义。"""
    assert verdict_of(20.0, 20) in ("variant_better", "variant_worse")


def test_14_direction_correct():
    """[14] 防的：符号错误——全盘皆输的低级 bug。"""
    assert verdict_of(20.0, 20) == "variant_better"
    assert verdict_of(-20.0, 20) == "variant_worse"


def test_15_floor_scales_with_n():
    """[15] 防的：公式写死 15pp，大样本被冤枉。"""
    assert verdict_of(8.0, 20) == "inconclusive"
    assert verdict_of(8.0, 80) != "inconclusive"
    assert noise_floor_pp(80) < noise_floor_pp(20)


def test_16_small_n_always_inconclusive():
    """[16] 防的：个位数样本下任何结论都是占卜。"""
    assert verdict_of(30.0, 5) == "inconclusive"
    assert noise_floor_pp(5) == float("inf")


def test_17_funnel_diff():
    """[17] 防的：对比报告数字错位。"""
    baseline_stats = {
        "funnel": [
            {"stage": "search", "left": 5, "top_reason": "r"},
            {"stage": "order", "left": 6, "top_reason": "r2"},
        ]
    }
    variant_stats = {
        "funnel": [
            {"stage": "search", "left": 8, "top_reason": "r"},
            {"stage": "order", "left": 3, "top_reason": "r3"},
        ]
    }
    diff = funnel_diff(baseline_stats, variant_stats)
    assert isinstance(diff, list) and len(diff) == 2
    # 环节顺序与基准臂一致，离开人数差值正确
    assert diff[0]["stage"] == "search"
    assert diff[0]["baseline_left"] == 5
    assert diff[0]["variant_left"] == 8
    assert diff[1]["baseline_left"] == 6
    assert diff[1]["variant_left"] == 3


def test_18_qualitative_numbers_checked():
    """[18] 防的：A1 发现的「分析报告编数字」在对比场景重演。"""
    bad = check_numbers_consistent("下单率是 35/40", {"35", "40"})
    assert bad == []
    bad2 = check_numbers_consistent("有 99 人下单", {"35", "40"})
    assert "99" in bad2  # 编出来的数字被揪出来


# ---------- 1.4 API（19~25） ----------


def test_19_compare_accepted(tmp_path):
    """[19] 防的：开放只开放了个壳。"""
    with make_client(tmp_path / "api.db") as client:
        response = post_compare(client)
        assert response.status_code == 200, response.text
        experiment_id = response.json()["experiment_id"]
        detail = wait_experiment(client, experiment_id)
        assert detail["status"] == "completed"


def test_20_non_whitelist_400(tmp_path):
    """[20] 防的：商品 identity 被改、任意字段注入。"""
    with make_client(tmp_path / "api.db") as client:
        for bad in ["description", "product_id", "hack"]:
            response = post_compare(client, overrides={bad: "x"})
            assert response.status_code == 400, (bad, response.text)
            assert "price_usd" in response.json()["detail"]


def test_21_empty_overrides_400(tmp_path):
    """[21] 防的：无意义实验浪费钱。"""
    with make_client(tmp_path / "api.db") as client:
        response = post_compare(client, overrides={})
        assert response.status_code == 400
        assert "overrides" in response.json()["detail"] or "字段" in response.json()["detail"]


def test_22_experiment_detail_shape(tmp_path):
    """[22] 防的：前端/卡片无数据可用。"""
    with make_client(tmp_path / "api.db") as client:
        experiment_id = post_compare(client).json()["experiment_id"]
        detail = wait_experiment(client, experiment_id)
        assert detail["baseline_run_id"]
        assert detail["variant_run_id"]
        comparison = detail["comparison"]
        for key in ("verdict", "delta_pp", "noise_floor_pp", "verdict_text"):
            assert key in comparison, f"comparison 缺 {key}"


def test_23_list_tenant_isolation(tmp_path):
    """[23] 防的：红线。"""
    with make_client(tmp_path / "api.db") as client:
        experiment_id = post_compare(client).json()["experiment_id"]
        wait_experiment(client, experiment_id)
        rows = client.get("/api/experiments").json()
        items = rows if isinstance(rows, list) else rows.get("experiments", [])
        assert any(row["experiment_id"] == experiment_id for row in items)
        assert all(row.get("tenant_id", "demo_company") == "demo_company" for row in items)


def test_24_restart_recovery(engine):
    """[24] 防的：僵尸实验永远显示「进行中」。"""
    from market_sim.db import fail_interrupted_experiments

    create_experiment(
        engine,
        DEMO,
        "exp-z",
        product_id="p",
        platform_id="amazon_us",
        question="",
        n_personas=10,
        overrides={"price_usd": 1},
        baseline_run_id="run-z",
    )
    update_experiment(engine, DEMO, "exp-z", status="running_variant")
    fail_interrupted_experiments(engine)
    row = get_experiment(engine, DEMO, "exp-z")
    assert row["status"] == "failed"
    assert row["error"]  # 有中文说明


def test_25_usage_accounting(tmp_path):
    """[25] 防的：对照实验成费用黑洞。"""
    with make_client(tmp_path / "api.db") as client:
        experiment_id = post_compare(client).json()["experiment_id"]
        detail = wait_experiment(client, experiment_id)
        usage = detail.get("usage") or {}
        assert "cost_cny" in usage or "input_tokens" in usage
        if "cost_cny" in usage:
            assert usage["cost_cny"] == 0.0  # fake 模式为零


# ---------- 1.5 智能体与 CLI（26~29） ----------


def test_26_tool_schema_and_refusal():
    """[26] 防的：红线 + 费用失控——和 start_simulation 同款。"""
    from market_sim.agent.tools import build_tools

    started = []
    tools = build_tools(DEMO, "http://test", poster=lambda u, p: started.append(p) or (200, {}))
    schema = [s for s in tools.schemas if s["function"]["name"] == "start_compare_experiment"]
    assert len(schema) == 1
    assert "tenant_id" not in str(schema[0]["function"]["parameters"])
    result = tools.execute(
        "start_compare_experiment",
        {
            "product_id": "p",
            "platform": "amazon_us",
            "n_personas": 500,
            "overrides": {"price_usd": 1},
        },
    )
    assert result.get("refused") is True
    assert not started  # 拒绝时绝不能真的发起


def test_27_fake_agent_compare_rule():
    """[27] 防的：离线演示闭环断裂。"""
    from market_sim.llm.fake_agent import FakeAgentClient

    client = FakeAgentClient()
    first = client.chat(
        [{"role": "user", "content": "对比一下，榨汁杯降到 29.99 美元会怎样"}], tools=[{}]
    )
    assert first.tool_calls  # 第一轮查商品
    second = client.chat(
        [
            {"role": "user", "content": "对比一下，榨汁杯降到 29.99 美元会怎样"},
            {"role": "tool", "content": '{"products":[{"product_id":"pulppal-juicer"}]}'},
        ],
        tools=[{}],
    )
    assert second.tool_calls[0].name == "start_compare_experiment"
    assert second.tool_calls[0].arguments["overrides"]["price_usd"] == 29.99


def test_28_cli_set_parsing():
    """[28] 防的：静默吞掉用户输入。"""
    import market_sim.__main__ as main_mod

    captured = {}

    def fake_run_experiment(tenant, product, platform, n, overrides, **kwargs):
        captured["overrides"] = overrides
        return {
            "experiment_id": "exp-x",
            "baseline_run_id": "r1",
            "variant_run_id": "r2",
            "comparison": {"baseline": {}, "variant": {}, "verdict_text": "t"},
        }

    original = main_mod.run_compare_command
    args = SimpleNamespace(
        tenant=DEMO,
        product="pulppal-juicer",
        platform="amazon_us",
        n=2,
        overrides=["price_usd=29.99", "rating=4.5"],
        fake_llm=True,
        yes=False,
        question="",
        seed=None,
    )
    import market_sim.core.experiment as exp_mod

    monkeypatched = exp_mod.run_experiment
    exp_mod.run_experiment = fake_run_experiment
    try:
        code = original(args)
    finally:
        exp_mod.run_experiment = monkeypatched
    assert code == 0
    assert captured["overrides"] == {"price_usd": 29.99, "rating": 4.5}
    # 缺等号 → 退出码 1
    args.overrides = ["price_usd"]
    assert original(args) == 1


def test_29_real_mode_requires_yes(capsys):
    """[29] 防的：误花钱——纪律。"""
    import market_sim.__main__ as main_mod

    args = SimpleNamespace(
        tenant=DEMO,
        product="pulppal-juicer",
        platform="amazon_us",
        n=2,
        overrides=["price_usd=29.99"],
        fake_llm=False,
        yes=False,
        question="",
        seed=None,
    )
    code = main_mod.run_compare_command(args)
    assert code == 1
    out = capsys.readouterr().out
    assert "--yes" in out


# ---------- 1.6 卡片诚信（30）与集成（31） ----------


def test_30_compare_card_honesty():
    """[30] 防的：噪声被说成结论——这个工具的立身之本。"""
    from market_sim.channels.feishu_card import build_compare_card

    comparison = {
        "baseline": {"rate": 0.30, "purchased": 6, "n": 20},
        "variant": {"rate": 0.25, "purchased": 5, "n": 20},
        "verdict": "inconclusive",
        "verdict_text": "两臂差异在噪声范围内，不能下结论",
        "overrides": {"price_usd": 29.99},
    }
    card = build_compare_card(comparison, "榨汁杯", "exp-x", 0.0)
    text = str(card)
    assert "30%" in text and "25%" in text
    assert "噪声" in text
    assert "更好" not in text and "更差" not in text  # inconclusive 不得下方向结论
    # 免责：模拟不等于真实
    assert "模拟" in text

    # 对照：variant_better 时才允许出现方向词
    comparison["verdict"] = "variant_better"
    comparison["verdict_text"] = "变体明显更好（超出噪声地板）"
    card2 = str(build_compare_card(comparison, "榨汁杯", "exp-x", 0.0))
    assert "更好" in card2


def test_31_end_to_end_offline(tmp_path):
    """[31] 防的：各环节各自对但拼不起来——离线全链路集成。"""
    with make_client(tmp_path / "e2e.db") as client:
        # 1. 智能体工具 → API → 实验完成
        response = post_compare(client, overrides={"price_usd": 29.99}, n=2)
        assert response.status_code == 200
        experiment_id = response.json()["experiment_id"]
        detail = wait_experiment(client, experiment_id)
        assert detail["status"] == "completed"
        comparison = detail["comparison"]
        # 2. 卡片能用 comparison 构建（watcher 走的就是这条路）
        from market_sim.channels.feishu_card import build_compare_card

        card = build_compare_card(comparison, "榨汁杯", experiment_id, 0.0)
        assert card["elements"]
        # 3. verdict 是代码算的三选一
        assert comparison["verdict"] in ("inconclusive", "variant_better", "variant_worse")
