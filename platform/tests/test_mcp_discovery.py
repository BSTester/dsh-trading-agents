"""工具发现代理测试（规格 FR-TOOLS-003 / §10 决策 3）。

覆盖四层，逐层加严：

1. **检索真有用**：``list_tools`` 按 ``domain``（六域 + workbench）/``prefix``/``keyword``
   过滤，分页（默认 ≤20、上限 50、``next_offset``）、空结果给可执行提示、坏域报错；
   断言的是「输出能回答有没有这个能力、名字是什么、必填什么」——不是「返回了一个 dict」。
2. **转发等价**：``call_tool`` 与直连是**同一个函数对象**（``is`` 同一性）+ 同一实参下
   响应文本**逐字段相同**；必填缺失/野字段在代理层被拒（与直连 schema 层拒绝同一后果）。
3. **约束不绕过**：``v3_credentials`` 的 ``save``/``clear`` 经代理路径依然封死
   （``v3/credentials-web-only``、handler 零调用、磁盘零写入）；交易类工具不在目录里，
   代理因此不可能凭空造出交易能力。
4. **只读面 /mcp/ro**（2026-09-21 漏洞修复）：与 ``/mcp`` 同为 6 件；``call_tool`` 对写类
   （``trade_place`` / ``research_tasks_claim`` / ``v3_oms_sync`` / ``v3_strategy_run`` /
   ``admin_prune_runs`` 等）回 ``mcp/denied-by-policy`` 且 **handler 零调用**（spy 断言）；
   只读工具正常转发且与 ``/mcp`` 直连逐字段一致；凭据两条路径都仍然封死；卡片对写类标注
   「只读面不可调用」；放行集由注册表 annotations 推导（不维护第二份名单）。
5. **鉴别力（mutation）**：**真实**删掉一条 ``/api/v3/*`` 路由 → 目录与代理面必须
   同时变小、探针必须报出缺的那件；同一套探针在完整装配下必须通过。这条证明第 1/2 层
   不是恒真断言。
6. **元数据暴露**（2026-09-21 收尾）：``tools/list`` 的 ``_meta.quantwb.isConcurrencySafe``
   覆盖 ``/mcp`` 与 ``/mcp/ro`` 暴露的全部 6 件（此前只有基础面那 2 件有、``/mcp/ro`` 一件
   都没有），卡片带 ``concurrencySafe``（128 件逐件）与 ``renderable``/``formats``（14 件
   渲染件 = 基础 5 + 桥接 9）。期望值一律从注册表现推（``mcp_tools.is_concurrency_safe`` /
   ``NON_READONLY_PATHS`` / ``TOOL_RENDERERS``），并用「临时登记一个渲染器 → 卡片必须跟着
   翻」证明这些字段是推导而非誊抄。
7. **桥接面的 ``format:"text"``**（2026-09-21，``BridgeRenderTests``）：``format`` 原先只在
   基础面 ``mcp_tools._bind`` 绑定期进 schema，桥接面 ``v3_mcp._bind`` 没有——于是
   ``call_tool(name="v3_*", arguments={…,"format":"text"})`` 被判野字段。这一层把同一谓词
   扩到桥接面：卡片/签名/渲染三处同源（``TOOL_RENDERERS``），散文、空数据「无数据源·原因」、
   野字段拒绝、两面两门（direct/discovery × /mcp、/mcp/ro）逐条断言在线格式上。

只读验证：所有真实调用只打只读工具（``v3_gateway`` / ``v3_tools`` / ``v3_risk`` /
``v3_credentials?action=status``），不触发 ``trade_*``/``sim_trade_*``/``plan-execute``/
``confirm-decide``/``switch-mode``。写类工具的「拒绝」用例**只断言被挡在闸门**（spy 证明
实现零调用），从不真正执行写动作。

运行：``cd platform && ~/.dsh/trading-venv/bin/python -B -m unittest tests.test_mcp_discovery -v``
"""
import asyncio
import copy
import json
import logging
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # platform/
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from server import app as app_module  # noqa: E402
from server import mcp_discovery, mcp_tools, v3_credentials, v3_mcp  # noqa: E402

DAY = "2026-09-19"
PROTOCOL_VERSION = "2025-06-18"
#: direct 模式 = 工作台基础 77 + V3 桥接面（``/api/v3/*`` 路由条数）——**条数从桥推**，
#: 不写死（路由正在演进：v3_sdk / v3_headless / v3_alerts 并行落地）。
BASE_TOOLS = 77
#: discovery 模式 = 直连保留 4 件 + 2 个代理入口（精确集合，不放宽成 >=；与路由数无关）。
DISCOVERY_SURFACE = len(mcp_discovery.DIRECT_KEEP) + len(mcp_discovery.PROXY_NAMES)


def direct_surface(app):
    """direct 模式的精确期望条数 = 基础 77 + ``/api/v3/*`` 桥接件数（推导式）。"""
    return BASE_TOOLS + len(app.state.v3_mcp_bridge.names)


# ---------------------------------------------------------------------------
# 离线装配（与 test_mcp_parity 同一手法：真路由表 / 真 V3 接线 / 真 MCP 注册）
# ---------------------------------------------------------------------------
class _DummyScheduler:
    def start(self):
        return None

    def stop(self):
        return None


class _DummyPush:
    quote_cache = None

    async def start(self):
        return False

    async def stop(self):
        return None


def fake_raw():
    return {
        "schedule": {"ok": True, "value": {"heartbeat": {"at": DAY}, "jobs": [],
                                           "kill": False, "halt": False}},
        "risk": {"ok": True, "value": {"config": {"singlePct": 2.0}, "source": "workbench/risk",
                                       "as_of": DAY}},
        "snapshot": {"ok": True, "value": {"mode": "sim", "generated_at": DAY}},
        "sources": {"ok": True, "value": {"channels": []}},
    }


def build_offline_app(surface, home=None, raw=None):
    """装配一个**离线**的真应用（真路由表 / 真 V3 子模块 / 真 MCP 桥）。"""
    home = Path(home or tempfile.mkdtemp(prefix="v3-mcp-discovery-"))
    raw = fake_raw() if raw is None else raw

    def fake_handle(endpoint, payload=None):
        if endpoint not in raw:
            return {"ok": False, "error": {"code": "trading/unknown-endpoint",
                                           "message": endpoint}}
        return copy.deepcopy(raw[endpoint])

    patcher = unittest.mock.patch.object(app_module, "create_handler",
                                         lambda *args, **kwargs: fake_handle)
    patcher.start()
    try:
        app = app_module.create_app(home=str(home), dist=str(home), config={},
                                    scheduler=_DummyScheduler(), futu=object(),
                                    push=_DummyPush(), mcp_surface=surface)
    finally:
        patcher.stop()
    return app


def registry_names(server):
    """装配后注册面的工具名（与 tools/list 同一份 ToolManager）。"""
    return [tool.name for tool in asyncio.run(server.list_tools())]


def call(server, name, arguments=None):
    """直接调注册面（不过协议层）——返回 ``CallToolResult``。"""
    return asyncio.run(server.call_tool(name, arguments or {}))


def envelope(result):
    return json.loads(result.content[0].text)


def _normalize(value):
    """把临时目录绝对路径归一化成占位符（两个 app 各用不同 tmp home，仅此一处不可比）。

    只替换 ``/tmp/<prefix>-<随机>`` 这种临时目录前缀，不动任何业务字段；比较仍然逐字段。
    """
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"/tmp/[A-Za-z0-9._-]+", "<tmp>", value)
    return value


def _silence_loggers():
    for name in ("httpx", "httpx2", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# MCP 客户端：真协议（in-process ASGI + 真 lifespan，与 parity 测试同源）
# ---------------------------------------------------------------------------
class McpClient:
    def __init__(self, http, base="/mcp"):
        self.http = http
        self.base = base
        self.session = None
        self.seq = 0

    async def _post(self, payload):
        headers = {"Accept": "application/json, text/event-stream"}
        if self.session:
            headers["mcp-session-id"] = self.session
        response = await self.http.post(self.base, json=payload, headers=headers)
        if "mcp-session-id" in response.headers:
            self.session = response.headers["mcp-session-id"]
        response.raise_for_status()
        return response.json()

    async def initialize(self):
        out = await self._post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"protocolVersion": PROTOCOL_VERSION,
                                           "capabilities": {},
                                           "clientInfo": {"name": "discovery-test",
                                                          "version": "1"}}})
        self.seq = 1
        await self.http.post(self.base, headers={"Accept": "application/json, text/event-stream",
                                                 "mcp-session-id": self.session},
                             json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        return out["result"]

    async def _request(self, method, params):
        self.seq += 1
        out = await self._post({"jsonrpc": "2.0", "id": self.seq, "method": method,
                                "params": params})
        if "error" in out:
            raise AssertionError(f"{method} 失败：{out['error']}")
        return out["result"]

    async def list_tools(self):
        return (await self._request("tools/list", {}))["tools"]

    async def tool_result(self, name, arguments=None):
        result = await self._request("tools/call", {"name": name,
                                                    "arguments": arguments or {}})
        return result.get("isError"), json.loads(result["content"][0]["text"])

    async def raw_tool_result(self, name, arguments=None):
        """不 ``json.loads`` 的原始文本结果：``format:"text"`` 的渲染**不是** JSON。"""
        result = await self._request("tools/call", {"name": name,
                                                    "arguments": arguments or {}})
        return result.get("isError"), result["content"][0]["text"]

    async def call_tool(self, name, arguments=None):
        """走代理入口 ``call_tool``，返回（协议层 isError, 代理返回的信封）。"""
        payload = {"name": name}
        if arguments is not None:
            payload["arguments"] = arguments
        is_error, body = await self.tool_result("call_tool", payload)
        return is_error, body

    async def list_tools_entry(self, **query):
        _is_error, body = await self.tool_result("list_tools", query)
        return body


def inproc(surface, work, home=None, raw=None, base="/mcp"):
    """在真 lifespan 下跑一段异步工作（MCP session manager 必须有 lifespan）。

    ``base``：MCP 端点路径（``/mcp`` 缺省；只读面传 ``/mcp/ro``）。
    """
    app = build_offline_app(surface, home=home, raw=raw)
    try:
        async def runner():
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport,
                                             base_url="http://127.0.0.1:8397") as http:
                    client = McpClient(http, base=base)
                    await client.initialize()
                    return await work(client, app)

        return asyncio.run(runner())
    finally:
        _silence_loggers()


# ---------------------------------------------------------------------------
# 1. 表面不变式 + 检索
# ---------------------------------------------------------------------------
class SurfaceInvariantTests(unittest.TestCase):
    """discovery 模式的暴露集合**精确**等于「直连保留 4 件 + 2 个代理入口」。"""

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        _silence_loggers()

    def test_surface_is_exactly_keep_plus_proxies(self):
        names = registry_names(self.app.state.mcp)
        self.assertEqual(len(names), DISCOVERY_SURFACE)
        self.assertEqual(names, list(mcp_discovery.DIRECT_KEEP)
                         + list(mcp_discovery.PROXY_NAMES))
        self.assertEqual(len(set(names)), len(names), "工具名必须唯一")
        self.assertEqual(self.app.state.mcp_surface, mcp_discovery.DISCOVERY)

    def test_direct_keep_names_exist_in_the_registries(self):
        """4 件直连保留名必须真实存在于既有注册表（写错一个就装配期炸，不是静默少给）。"""
        catalog = self.proxy.catalog
        for name in mcp_discovery.DIRECT_KEEP:
            self.assertIn(name, catalog, name)
        self.assertEqual(len(catalog),
                         BASE_TOOLS + len(self.proxy.bridge.names),
                         "目录 = 两个既有注册表的并集（基础 77 + 全部桥接件），不重复、不遗漏")

    def test_direct_mode_is_unchanged_and_backward_compatible(self):
        app = build_offline_app(mcp_discovery.DIRECT)
        names = registry_names(app.state.mcp)
        self.assertEqual(len(names), direct_surface(app))
        self.assertIsNone(app.state.mcp_discovery)
        self.assertEqual(app.state.mcp_surface, mcp_discovery.DIRECT)
        # direct 模式不额外注册代理入口（名字面一字未变）
        for proxy_name in mcp_discovery.PROXY_NAMES:
            self.assertNotIn(proxy_name, names)

    def test_proxy_reaches_the_whole_direct_surface(self):
        """代理可达集合 ≡ direct 面（发现代理没丢能力）。"""
        direct = build_offline_app(mcp_discovery.DIRECT)
        direct_names = set(registry_names(direct.state.mcp))
        self.assertEqual(len(direct_names), direct_surface(direct))
        self.assertEqual(set(self.proxy.catalog), direct_names)

    def test_readonly_hints_on_the_six_exposed_tools(self):
        """暴露面的只读标注与**直接注册时同一份口径**（不替工具发明新元数据）。

        * ``list_tools`` 是检索：只读；``call_tool`` 能转发写类：不是只读；
        * ``v3_gateway`` / ``v3_tools`` 是桥接件：``readOnlyHint`` 与 direct 模式逐字段相同；
        * ``snapshot`` / ``admin_status`` 是基础件：基础面在 MCP 上**本来就不带 annotations**
          （``mcp_tools.register`` 不传），discovery 模式也不替它补一个——如实为 ``None``。
        """
        tools = {tool.name: tool for tool in asyncio.run(self.app.state.mcp.list_tools())}
        self.assertIs(tools["list_tools"].annotations.read_only_hint, True)
        self.assertIs(tools["call_tool"].annotations.read_only_hint, False)
        bridge = self.app.state.v3_mcp_bridge
        for name in ("v3_gateway", "v3_tools"):
            path = dict((d.name, d.endpoint) for d in bridge.definitions)[name]
            self.assertIs(tools[name].annotations.read_only_hint,
                          path not in v3_mcp.NON_READONLY_PATHS, name)
        for name in ("snapshot", "admin_status"):
            self.assertIsNone(tools[name].annotations, name)

    def test_bad_surface_value_is_rejected(self):
        """拼错的模式名**抛错**，绝不静默退回某个模式（否则「切了没生效」查不出来）。"""
        with self.assertRaises(mcp_discovery.SurfaceError):
            mcp_discovery.resolve_surface("disco")
        with self.assertRaises(mcp_discovery.SurfaceError):
            mcp_discovery.resolve_surface("Direct_")  # 下划线拼法不是合法取值
        with self.assertRaises(mcp_discovery.SurfaceError):
            mcp_discovery.resolve_surface("none")
        # 大小写与首尾空白宽容
        self.assertEqual(mcp_discovery.resolve_surface(" DIRECT "), mcp_discovery.DIRECT)
        self.assertEqual(mcp_discovery.resolve_surface(" discovery "), mcp_discovery.DISCOVERY)
        # 空值/缺省 → 规格要求的方向（discovery）
        self.assertEqual(mcp_discovery.resolve_surface(""), mcp_discovery.DEFAULT_SURFACE)
        self.assertEqual(mcp_discovery.resolve_surface(None), mcp_discovery.DEFAULT_SURFACE)
        self.assertEqual(mcp_discovery.DEFAULT_SURFACE, mcp_discovery.DISCOVERY)


class SearchTests(unittest.TestCase):
    """``list_tools`` 检索真有用：域/前缀/关键词/分页/空结果/坏域。"""

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        cls.direct_names = set(registry_names(build_offline_app(mcp_discovery.DIRECT).state.mcp))
        _silence_loggers()

    def search(self, **query):
        return self.proxy.search(**query)

    def test_card_shape_answers_name_purpose_required(self):
        page = self.search(keyword="v3_ml_backtest")
        self.assertTrue(page["ok"], page)
        self.assertEqual(page["total"], 1)
        card = page["cards"][0]
        self.assertEqual(card["name"], "v3_ml_backtest")
        self.assertTrue(card["purpose"], "卡片必须有一句话用途")
        self.assertEqual(card["required"], ["ticker"])
        self.assertIn("rebalanceDays", card["optional"])
        # 卡片**不含**完整 schema：没有 properties/inputSchema 这类键
        for forbidden in ("inputSchema", "properties", "parameters", "schema"):
            self.assertNotIn(forbidden, card)

    def test_keyword_matches_name_and_purpose(self):
        by_name = self.search(keyword="orderbook")
        self.assertIn("v3_orderbook", {card["name"] for card in by_name["cards"]})
        # 「盘口」只出现在用途（描述）里，不在任何工具名里 → 证明关键词也匹配用途
        by_purpose = self.search(keyword="盘口")
        names = {card["name"] for card in by_purpose["cards"]}
        self.assertIn("v3_orderbook", names)
        self.assertNotIn("orderbook", names)  # 名字里没有「盘口」二字
        # 多词是 AND
        both = self.search(keyword="回测 参数")
        self.assertTrue(all("回测" in card["purpose"] or "回测" in card["name"]
                            or "参数" in card["purpose"] or "参数" in card["name"]
                            for card in both["cards"]))

    def test_domain_filter_covers_six_domains_plus_workbench(self):
        for domain in ("data", "alpha", "ml", "risk", "execution", "ecosystem",
                       mcp_discovery.WORKBENCH_DOMAIN):
            page = self.search(domain=domain, limit=mcp_discovery.MAX_PAGE)
            self.assertTrue(page["ok"], domain)
            self.assertTrue(all(card["domain"] == domain for card in page["cards"]), domain)
        self.assertIn("ml", self.search(domain="ml")["domains"])
        self.assertIn("workbench", self.search(domain="workbench")["domains"])

    def test_prefix_filter(self):
        page = self.search(prefix="v3_ml")
        self.assertEqual({card["name"] for card in page["cards"]},
                         {"v3_ml_backtest", "v3_ml_models", "v3_ml_sweep"})
        admin = self.search(prefix="admin_")
        self.assertTrue(admin["cards"])
        self.assertTrue(all(card["name"].startswith("admin_") for card in admin["cards"]))
        self.assertFalse(self.search(prefix="no_such_prefix_")["cards"])

    def test_pagination_default_and_cap(self):
        first = self.search()
        self.assertEqual(first["total"], direct_surface(self.app))
        self.assertEqual(first["count"], mcp_discovery.DEFAULT_PAGE)
        self.assertEqual(len(first["cards"]), mcp_discovery.DEFAULT_PAGE)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_offset"], mcp_discovery.DEFAULT_PAGE)
        second = self.search(offset=first["next_offset"])
        self.assertFalse({card["name"] for card in first["cards"]}
                         & {card["name"] for card in second["cards"]},
                         "两页不得重叠")
        # 上限 50：给 500 也只回 50（防「换个姿势一次拉全量」）
        self.assertEqual(self.search(limit=500)["limit"], mcp_discovery.MAX_PAGE)
        self.assertEqual(len(self.search(limit=500)["cards"]), mcp_discovery.MAX_PAGE)
        # 一直翻到底：并集 ≡ direct 面（分页不漏不重；条数由注册表推）
        seen, offset = [], 0
        while True:
            page = self.search(offset=offset)
            seen.extend(card["name"] for card in page["cards"])
            if not page["has_more"]:
                break
            offset = page["next_offset"]
        self.assertEqual(len(seen), direct_surface(self.app))
        self.assertEqual(set(seen), self.direct_names)
        # offset 越界 → 空页（不是报错，也不是回退到第一页）
        tail = self.search(offset=direct_surface(self.app) + 10)
        self.assertEqual(tail["cards"], [])
        self.assertFalse(tail["has_more"])

    def test_empty_result_has_an_actionable_hint(self):
        page = self.search(keyword="绝不存在的能力zzz")
        self.assertTrue(page["ok"], "空结果是正常结果，不是错误")
        self.assertEqual(page["total"], 0)
        self.assertEqual(page["cards"], [])
        self.assertIn("hint", page)
        self.assertIn("list_tools", page["hint"])
        self.assertTrue(any(domain in page["hint"] for domain in ("data", "alpha", "ml")))

    def test_unknown_domain_is_an_explicit_error(self):
        page = self.search(domain="nope")
        self.assertFalse(page["ok"])
        self.assertEqual(page["error"]["code"], "mcp/unknown-domain")
        self.assertIn("data", page["error"]["message"])

    def test_list_tools_over_the_wire(self):
        """真协议：``list_tools`` 入口可达，返回同一份检索结果。"""
        async def work(client, app):
            return (await client.list_tools_entry(domain="ml"),
                    await client.list_tools_entry(keyword="盘口"))

        ml, orderbook = inproc(mcp_discovery.DISCOVERY, work)
        self.assertTrue(ml["ok"], ml)
        self.assertEqual({card["name"] for card in ml["cards"]},
                         {"v3_ml_backtest", "v3_ml_models", "v3_ml_sweep"})
        self.assertIn("v3_orderbook", {card["name"] for card in orderbook["cards"]})


# ---------------------------------------------------------------------------
# 2. 转发等价
# ---------------------------------------------------------------------------
class ForwardingEquivalenceTests(unittest.TestCase):
    """``call_tool`` 与直连：同一个函数对象 + 同一实参下逐字段相同。

    对照物取**同一进程里的那个函数对象**（``proxy.target(name)``）：代理若自己重写一份实现、
    或改了信封，这里的逐字段比较立刻红。跨进程比 ``is`` 没有意义（每个 app 各自 build 一次），
    所以同一性断言只比「本进程注册面 vs 代理目标」。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        _silence_loggers()

    def test_proxy_targets_are_the_same_function_objects(self):
        """``is`` 同一性：代理转发目标 = 本进程注册进 ToolManager 的同一个函数对象。"""
        manager = self.app.state.mcp._tool_manager  # noqa: SLF001
        # 桥接面：代理目标 = V3Bridge.bound（装配时注册的同一个对象）
        for name in ("v3_gateway", "v3_tools", "v3_risk", "v3_metrics"):
            self.assertIs(self.proxy.target(name), self.proxy.bridge.bound[name], name)
        # 桥接保留件同时也在注册面上 → 注册面对象与 bound 也是同一个
        for name in ("v3_gateway", "v3_tools"):
            self.assertIs(manager._tools[name].fn, self.proxy.bridge.bound[name], name)
        # 基础面：代理目标 = 本进程 BoundTool.fn；保留件同时在注册面上（同一对象）
        base_by_name = {tool.name: tool for tool in self.app.state.mcp_tools}
        for name in ("snapshot", "series", "admin_status", "trade_place"):
            self.assertIs(self.proxy.target(name), base_by_name[name].fn, name)
        for name in ("snapshot", "admin_status"):
            self.assertIs(manager._tools[name].fn, base_by_name[name].fn, name)

    def test_forwarded_results_are_field_identical(self):
        """同一实参：**同一个函数对象直调** vs 经代理，响应文本逐字段相同。

        （对照物就是代理要转发的那个对象——所以这条断言真正钉的是「代理没有第二份实现、
        没有改写信封、没有吞字段」。``refresh`` 默认语义也一起覆盖。）
        """
        cases = (
            ("v3_tools", {}),
            ("v3_risk", {}),
            ("v3_credentials", {"action": "status"}),
            ("snapshot", {}),
            ("snapshot", {"refresh": True}),
            ("v3_tools", {"domain": "risk"}),
        )
        for name, arguments in cases:
            with self.subTest(tool=name, arguments=arguments):
                target = self.proxy.target(name)
                filled = {field: mcp_tools.UNSET for field in self.proxy.catalog[name].optional}
                filled.update(arguments)
                direct_result = target(**filled)
                if hasattr(direct_result, "__await__"):
                    direct_result = asyncio.run(direct_result)
                proxy_result = call(self.app.state.mcp, "call_tool",
                                    {"name": name, "arguments": arguments})
                self.assertEqual(direct_result.is_error, proxy_result.is_error)
                self.assertEqual(envelope(direct_result), envelope(proxy_result))

    def test_forwarding_over_the_wire_matches_direct_call(self):
        """真协议：``call_tool`` 的信封与同一对象的直调相同。"""
        async def work(client, app):
            target = app.state.mcp_discovery.target("v3_tools")
            direct_result = await target()
            direct_envelope = json.loads(direct_result.content[0].text)
            _is_error, via_proxy = await client.call_tool("v3_tools", {})
            return direct_envelope, via_proxy

        direct_envelope, via_proxy = inproc(mcp_discovery.DISCOVERY, work)
        self.assertEqual(direct_envelope, via_proxy)

    def test_business_failure_keeps_iserror_false(self):
        """业务失败仍是正常工具结果（与直连口径一致）——用一个业务上失败的只读调用触发。"""
        async def runner():
            return await self.proxy.call("v3_credentials", {"action": "save"})

        result, card, target = asyncio.run(runner())
        # save 被封死：是**代理转发的业务失败**（isError=false + 错误信封），不是协议错误
        self.assertIsNotNone(card)
        self.assertIsNotNone(target)
        self.assertFalse(result.is_error)
        body = envelope(result)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], v3_mcp.CREDENTIALS_WEB_ONLY_CODE)

    def test_missing_required_argument_is_refused(self):
        async def runner():
            return await self.proxy.call("v3_ml_backtest", {})

        result, card, target = asyncio.run(runner())
        self.assertIsNone(target, "实参不合法时不得触达实现")
        body = envelope(result)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "mcp/bad-arguments")
        self.assertIn("ticker", body["error"]["message"])
        self.assertFalse(result.is_error, "业务失败不是协议错误")

    def test_unknown_argument_is_refused(self):
        async def runner():
            return await self.proxy.call("v3_gateway", {"market": "SH"})

        result, _card, target = asyncio.run(runner())
        self.assertIsNone(target)
        body = envelope(result)
        self.assertEqual(body["error"]["code"], "mcp/bad-arguments")
        self.assertIn("market", body["error"]["message"])


# ---------------------------------------------------------------------------
# 3. 约束不绕过
# ---------------------------------------------------------------------------
class ConstraintBoundaryTests(unittest.TestCase):
    """凭据封死与交易边界在代理路径下依然成立。"""

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        _silence_loggers()

    def test_credentials_save_and_clear_stay_blocked_via_proxy(self):
        from server import v3_credentials

        async def runner():
            out = {}
            with unittest.mock.patch.object(v3_credentials, "save") as save_spy, \
                    unittest.mock.patch.object(v3_credentials, "clear") as clear_spy:
                for action in ("save", "clear"):
                    result, _card, _target = await self.proxy.call(
                        "v3_credentials", {"action": action, "key": "tushare_token",
                                           "value": "should-never-be-written"})
                    out[action] = result
                out["save_calls"] = save_spy.call_count
                out["clear_calls"] = clear_spy.call_count
            return out

        out = asyncio.run(runner())
        for action in ("save", "clear"):
            result = out[action]
            self.assertFalse(result.is_error)
            body = envelope(result)
            self.assertFalse(body["ok"])
            self.assertEqual(body["error"]["code"], v3_mcp.CREDENTIALS_WEB_ONLY_CODE)
            self.assertIn("Web", body["error"]["message"])
        self.assertEqual(out["save_calls"], 0, "封死必须发生在 handler 之前")
        self.assertEqual(out["clear_calls"], 0)

    def test_no_trade_tool_is_reachable_through_the_proxy(self):
        """代理可达集合里没有任何交易写工具（``/api/v3/*`` 面本来就没有）。"""
        forbidden = ("trade_place", "trade_modify", "trade_cancel", "switch_mode",
                     "plan_execute", "confirm_decide", "sim_trade")
        for name in forbidden:
            if name in self.proxy.catalog:  # 基础面里存在的（switch_mode/plan_execute）只在目录里
                self.assertNotEqual(
                    self.proxy.catalog[name].readonly, True,
                    f"{name} 是写类工具，卡片不得标只读")
        # 桥接面里绝无券商交易写路径（本地模拟盘只读审计日志 /api/v3/paper/auto-trades 除外）
        for path in self.proxy.bridge.paths:
            lowered = path.lower()
            if lowered == "/api/v3/paper/auto-trades":
                continue
            self.assertFalse(any(token in lowered
                                 for token in ("trade", "switch-mode", "plan-execute",
                                               "confirm-decide", "sim_trade")), path)

    def test_unknown_tool_error_mentions_list_tools(self):
        async def runner():
            return await self.proxy.call("no_such_tool_zzz", {})

        result, card, target = asyncio.run(runner())
        self.assertIsNone(card)
        self.assertIsNone(target)
        self.assertFalse(result.is_error, "未知工具是业务失败（isError=false），与直连同口径")
        body = envelope(result)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "mcp/unknown-tool")
        self.assertIn("no_such_tool_zzz", body["error"]["message"])
        self.assertIn("list_tools", body["error"]["message"])

    def test_unknown_tool_over_the_wire(self):
        async def work(client, app):
            return await client.call_tool("no_such_tool_zzz", {})

        is_error, body = inproc(mcp_discovery.DISCOVERY, work)
        self.assertFalse(is_error)
        self.assertEqual(body["error"]["code"], "mcp/unknown-tool")
        self.assertIn("list_tools", body["error"]["message"])


# ---------------------------------------------------------------------------
# 3b. 只读面 /mcp/ro（2026-09-21 漏洞修复：call_tool 的服务侧硬边界）
# ---------------------------------------------------------------------------
class _CallSpy:
    """包住原函数对象的调用计数器（async 函数：原样返回协程，由调用方 await）。"""

    def __init__(self, fn):
        self.fn = fn
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return self.fn(*args, **kwargs)


class _SpyTargets:
    """把 call_tool 会转发的目标函数对象换成计数器（进 with 装上、出 with 原样还原）。

    桥接面换 ``bridge.bound[name]``（同一 dict 槽位，代理每次现读）；基础面换
    ``BoundTool.fn``（``patch.object`` 实例属性）。读数 ``calls(name)`` 即该实现的
    真实被调次数——拒绝路径必须是 0。
    """

    def __init__(self, testcase, names):
        self.testcase = testcase
        self.names = tuple(names)
        self.spies = {}
        self._restores = []

    def __enter__(self):
        for name in self.names:
            if name in self.testcase.bridge.bound:
                original = self.testcase.bridge.bound[name]
                spy = _CallSpy(original)
                self.testcase.bridge.bound[name] = spy
                self._restores.append(
                    lambda n=name, o=original: self.testcase.bridge.bound.__setitem__(n, o))
            else:
                bound = self.testcase.base_by_name[name]
                spy = _CallSpy(bound.fn)
                patcher = unittest.mock.patch.object(bound, "fn", spy)
                patcher.start()
                self._restores.append(patcher.stop)
            self.spies[name] = spy
        return self

    def __exit__(self, *exc):
        for restore in self._restores:
            restore()
        return False

    def calls(self, name):
        return self.spies[name].calls


class ReadonlySurfaceTests(unittest.TestCase):
    """/mcp/ro：同一实现、同一目录，call_tool 只放行注册表标注只读的内层工具。

    背景（platform/server/mcp_discovery.py 模块 docstring「只读面」）：缺省 discovery 面下
    写/交易工具的唯一到达路径是 ``call_tool`` 转发，而 Harness 白名单钩子按工具名匹配、
    看不到被转发的内层名字——2026-09-21T00:01Z 一次线上决策唤醒经它误领了 2 条值班任务。
    本面把这条边界下沉到**服务侧**：判据现读注册表 annotations（``readOnlyHint=True`` ∪
    ``DIRECT_KEEP``），不维护第二份名单。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_ro_discovery
        cls.bridge = cls.app.state.v3_mcp_bridge
        cls.base_by_name = {tool.name: tool for tool in cls.app.state.mcp_tools}
        _silence_loggers()

    # -- spy 装置见 _SpyTargets（模块级，本类与 mutation 用例共用语义）--------------

    def test_ro_surface_is_exactly_the_same_six_tools(self):
        """/mcp/ro 的 tools/list 与 /mcp 同为 6 件，逐名相同、顺序相同。"""
        main_names = registry_names(self.app.state.mcp)
        ro_names = registry_names(self.app.state.mcp_ro)
        self.assertEqual(ro_names, list(mcp_discovery.DIRECT_KEEP)
                         + list(mcp_discovery.PROXY_NAMES))
        self.assertEqual(ro_names, main_names)
        self.assertEqual(len(ro_names), DISCOVERY_SURFACE)

    def test_ro_surface_annotations_mirror_the_registry(self):
        """直连保留件复用同一份标注；两个代理入口的标注按本面语义如实给出。"""
        tools = {tool.name: tool for tool in asyncio.run(self.app.state.mcp_ro.list_tools())}
        self.assertIs(tools["list_tools"].annotations.read_only_hint, True)
        # 只读面的 call_tool **只会**转发只读工具（闸门在绑定里）→ 如实标 readOnlyHint=True
        self.assertIs(tools["call_tool"].annotations.read_only_hint, True)
        bridge = self.bridge
        for name in ("v3_gateway", "v3_tools"):
            self.assertIs(tools[name].annotations.read_only_hint, True, name)
        for name in ("snapshot", "admin_status"):
            self.assertIsNone(tools[name].annotations, name)
        # 直连保留件是**同一个函数对象**（不是同源代码的复制品）
        for name in ("v3_gateway", "v3_tools"):
            self.assertIs(self.proxy.target(name), bridge.bound[name], name)
        for name in ("snapshot", "admin_status"):
            self.assertIs(self.proxy.target(name), self.base_by_name[name].fn, name)

    def test_allow_set_is_derived_from_registry_annotations(self):
        """放行集 = 注册表 annotations 快照的 readOnlyHint=True ∪ DIRECT_KEEP（无第二份名单）。

        对照物必须是**快照本身**（``proxy.ro_annotations``，discovery 移出注册面之前取）——
        装配后 /mcp 注册面只剩 6 件，从现读注册表反推会得到假差集（这正是要快照的原因）。
        桥接件再与 ``NON_READONLY_PATHS`` 交叉核对（两份同源声明的方向必须一致）。
        """
        self.assertTrue(self.proxy.ro_annotations, "快照不得为空")
        self.assertEqual(self.proxy.ro_allowed,
                         mcp_discovery.readonly_allow_set(self.proxy.ro_annotations))
        # 抽查方向：只读桥接件放行；桥接写类与基础写类一律不放行
        for name in ("v3_sentiment", "v3_risk", "v3_metrics"):
            self.assertIn(name, self.proxy.ro_allowed, name)
        for name in ("v3_oms_sync", "v3_strategy_run", "v3_sdk_prompt", "v3_credentials",
                     "trade_place", "research_tasks_claim", "admin_prune_runs",
                     "switch_mode", "plan_execute"):
            self.assertNotIn(name, self.proxy.ro_allowed, name)
        # 判据确实来自 annotations，而不是目录里的 readOnly 卡片字段：
        # 基础面只读工具（series）无标注 → 也不放行（fail-closed，README 有说明）
        self.assertIsNone(self.proxy.ro_annotations.get("series"))
        self.assertNotIn("series", self.proxy.ro_allowed)
        # 桥接面交叉核对：放行 ⟺ endpoint 不在 NON_READONLY_PATHS（同源声明的两个落点）
        path_of = {d.name: d.endpoint for d in self.bridge.definitions}
        for name, endpoint in path_of.items():
            self.assertEqual(name in self.proxy.ro_allowed,
                             endpoint not in v3_mcp.NON_READONLY_PATHS, name)

    def test_write_class_tools_are_denied_with_zero_handler_calls(self):
        """写类内层工具 → ``mcp/denied-by-policy``，且 **handler 零调用**（spy 断言）。"""
        write_class = ("trade_place", "research_tasks_claim", "v3_oms_sync",
                       "v3_strategy_run", "admin_prune_runs", "switch_mode")
        async def runner():
            out = {}
            with _SpyTargets(self, write_class) as spy:
                for name in write_class:
                    result = await self.app.state.mcp_ro.call_tool(
                        "call_tool", {"name": name, "arguments": {}})
                    out[name] = result
                out["calls"] = {name: spy.calls(name) for name in write_class}
            return out

        out = asyncio.run(runner())
        for name in write_class:
            with self.subTest(tool=name):
                result = out[name]
                self.assertFalse(result.is_error, "策略拒绝是业务失败信封，不是协议错误")
                body = envelope(result)
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)
                self.assertIn(mcp_discovery.DENIED_BY_POLICY_MESSAGE, body["error"]["message"])
                self.assertIn("工作台", body["error"]["message"])
        for name, calls in out["calls"].items():
            self.assertEqual(calls, 0, f"{name} 的 handler 必须零调用（拒绝先于实现）")

    def test_denial_precedes_argument_validation(self):
        """空载荷的写调用也是策略拒绝（不是 mcp/bad-arguments）——闸门在最外层。"""
        async def runner():
            return await self.app.state.mcp_ro.call_tool("call_tool",
                                                         {"name": "trade_place",
                                                          "arguments": {}})

        result = asyncio.run(runner())
        body = envelope(result)
        self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)

    def test_unknown_tool_stays_unknown_on_ro(self):
        async def runner():
            return await self.app.state.mcp_ro.call_tool("call_tool",
                                                         {"name": "no_such_tool_zzz", "arguments": {}})

        result = asyncio.run(runner())
        body = envelope(result)
        self.assertEqual(body["error"]["code"], "mcp/unknown-tool")
        self.assertNotIn(mcp_discovery.DENIED_BY_POLICY_CODE, json.dumps(body, ensure_ascii=False))

    def test_readonly_tools_forward_identically_on_both_surfaces(self):
        """只读工具经 /mcp/ro 转发与经 /mcp 转发（以及同一函数对象直调）**逐字段一致**。

        用例取**确定性**只读工具（``v3_tools`` / ``v3_risk`` / ``snapshot``——假 handle 下
        输出恒定）。``v3_metrics``（调用计数器）与 ``v3_gateway``（``generated_at`` 微秒）
        两次调用之间必然不同，属被测工具自身的时变输出，不进逐字段对照。
        """
        readonly_cases = (("v3_tools", {}), ("v3_risk", {}), ("snapshot", {}),
                          ("snapshot", {"refresh": True}))
        async def runner():
            out = {"ro": {}, "main": {}, "direct": {}}
            for name, arguments in readonly_cases:
                out["ro"][name] = await self.app.state.mcp_ro.call_tool(
                    "call_tool", {"name": name, "arguments": arguments})
                out["main"][name] = await self.app.state.mcp.call_tool(
                    "call_tool", {"name": name, "arguments": arguments})
                target = self.proxy.target(name)
                filled = {field: mcp_tools.UNSET for field in self.proxy.catalog[name].optional}
                filled.update(arguments)
                direct = target(**filled)
                if hasattr(direct, "__await__"):
                    direct = await direct
                out["direct"][name] = direct
            return out

        out = asyncio.run(runner())
        for name, _arguments in readonly_cases:
            with self.subTest(tool=name):
                ro_body = envelope(out["ro"][name])
                self.assertTrue(ro_body["ok"], ro_body)
                self.assertEqual(ro_body, envelope(out["main"][name]), name)
                self.assertEqual(ro_body, envelope(out["direct"][name]), name)

    def test_ro_over_the_wire_denies_write_and_forwards_readonly(self):
        """真协议（/mcp/ro 端点）：写类被拒、只读放行、列表卡片带 roCallable 标注。"""
        async def work(client, app):
            out = {}
            # McpClient.call_tool(name, …) 的 name 就是**内层**名（助手自己套 call_tool 外壳）
            out["denied"] = await client.call_tool("research_tasks_claim", {})
            out["forwarded"] = await client.call_tool("v3_tools", {})
            _is_error, page = await client.tool_result("list_tools", {"keyword": "v3_oms_sync"})
            out["cards"] = page["cards"]
            _is_error, ro_page = await client.tool_result("list_tools",
                                                          {"keyword": "v3_oms_orders"})
            out["read_only_cards"] = ro_page["cards"]
            out["surface"] = page.get("surface")
            return out

        out = inproc(mcp_discovery.DISCOVERY, work, base="/mcp/ro")
        is_error, body = out["denied"]
        self.assertFalse(is_error)
        self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)
        self.assertIn(mcp_discovery.DENIED_BY_POLICY_MESSAGE, body["error"]["message"])
        is_error, forwarded = out["forwarded"]
        self.assertFalse(is_error)
        self.assertTrue(forwarded["ok"], forwarded)
        self.assertEqual(out["surface"], {"path": mcp_discovery.READONLY_SURFACE_PATH,
                                          "readOnlyOnly": True})
        self.assertEqual([card["name"] for card in out["cards"]], ["v3_oms_sync"])
        for card in out["cards"]:
            self.assertIs(card["roCallable"], False, card)
            self.assertIn(mcp_discovery.RO_NOT_CALLABLE, card["roNote"])
        # 对照：只读兄弟件（v3_oms_orders）的卡片放行且无标注
        self.assertEqual([card["name"] for card in out["read_only_cards"]], ["v3_oms_orders"])
        for card in out["read_only_cards"]:
            self.assertIs(card["roCallable"], True, card)
            self.assertNotIn("roNote", card)

    def test_ro_cards_mark_write_class_not_callable(self):
        """只读面检索页：写类卡片标注「只读面不可调用」；/mcp 面的卡片**没有**这些字段。"""
        write_names = ("trade_place", "research_tasks_claim", "v3_oms_sync",
                       "v3_strategy_run", "admin_prune_runs")
        for name in write_names:
            page = self.proxy.search(keyword=name, ro=True)
            self.assertEqual(page["total"], 1, name)
            card = page["cards"][0]
            self.assertIs(card["roCallable"], False, name)
            self.assertIn(mcp_discovery.RO_NOT_CALLABLE, card["roNote"])
            self.assertIn("工作台", card["roNote"])
        # 只读桥接件：可调用、无标注
        page = self.proxy.search(keyword="v3_sentiment", ro=True)
        card = page["cards"][0]
        self.assertIs(card["roCallable"], True)
        self.assertNotIn("roNote", card)
        # 对照：/mcp 面的检索页不加 roCallable/roNote（表面行为一字不变）
        plain = self.app.state.mcp_discovery.search(keyword="trade_place")
        self.assertNotIn("roCallable", plain["cards"][0])
        self.assertNotIn("roNote", plain["cards"][0])
        self.assertNotIn("surface", plain)
        # 「看到」不等于「能调」：只读面检索页仍覆盖全目录
        self.assertEqual(self.proxy.search(ro=True)["total"],
                         self.app.state.mcp_discovery.search()["total"])

    def test_credentials_blocked_on_both_surfaces_by_two_distinct_layers(self):
        """凭据 save/clear：/mcp/ro 被 annotations 闸门拒绝；/mcp 被桥内封死——都零 handler。"""
        from server import v3_credentials

        async def runner():
            out = {}
            with unittest.mock.patch.object(v3_credentials, "save") as save_spy, \
                    unittest.mock.patch.object(v3_credentials, "clear") as clear_spy:
                for surface_key, server in (("ro", self.app.state.mcp_ro),
                                            ("main", self.app.state.mcp)):
                    for action in ("save", "clear"):
                        result = await server.call_tool(
                            "call_tool",
                            {"name": "v3_credentials",
                             "arguments": {"action": action, "key": "tushare_token",
                                           "value": "should-never-be-written"}})
                        out[f"{surface_key}/{action}"] = envelope(result)
                out["save_calls"] = save_spy.call_count
                out["clear_calls"] = clear_spy.call_count
            return out

        out = asyncio.run(runner())
        for action in ("save", "clear"):
            # 只读面：annotations 闸门在最外层（readOnlyHint=False → 拒绝）
            body = out[f"ro/{action}"]
            self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)
            self.assertIn(mcp_discovery.DENIED_BY_POLICY_MESSAGE, body["error"]["message"])
            # /mcp 面：桥内封死分支不变（v3/credentials-web-only）
            body = out[f"main/{action}"]
            self.assertEqual(body["error"]["code"], v3_mcp.CREDENTIALS_WEB_ONLY_CODE)
            self.assertIn("Web", body["error"]["message"])
        self.assertEqual(out["save_calls"], 0, "两条路径都必须零 handler 调用")
        self.assertEqual(out["clear_calls"], 0)

    def test_research_tasks_list_is_absent_by_design(self):
        """``research_tasks_list`` 有意不在工具面（队列清单给人看）→ 只读放行不适用于它。"""
        self.assertNotIn("research_tasks_list", self.proxy.catalog)

    def test_main_surface_keeps_forwarding_write_class(self):
        """对照（边界只在 /mcp/ro）：/mcp 的 call_tool 对写类**没有**策略拒绝（现状不变）。"""
        async def runner():
            return await self.app.state.mcp.call_tool("call_tool",
                                                      {"name": "research_tasks_claim",
                                                       "arguments": {}})

        result = asyncio.run(runner())
        body = envelope(result)
        self.assertNotEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)

    def test_ro_surface_requires_auth_when_token_is_set(self):
        """token 鉴权的 ``/mcp/`` 前缀判定覆盖 /mcp/ro：无 Bearer → 401（不出现未鉴权旁路）。

        ``build_offline_app`` 传的 ``config={}`` 与中间件闭包里读的是**同一个 dict**，
        这里就地填上 token 再走一遍中间件。
        """
        app = build_offline_app(mcp_discovery.DISCOVERY)
        app.state.config["token"] = "secret"

        async def runner():
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport,
                                             base_url="http://127.0.0.1:8397") as http:
                    unauth = await http.post(
                        "/mcp/ro", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": PROTOCOL_VERSION,
                                                    "capabilities": {}}},
                        headers={"Accept": "application/json, text/event-stream"})
                    authed = await http.post(
                        "/mcp/ro", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": PROTOCOL_VERSION,
                                                    "capabilities": {}}},
                        headers={"Accept": "application/json, text/event-stream",
                                 "Authorization": "Bearer secret"})
                    return unauth.status_code, authed.status_code

        unauth_status, authed_status = asyncio.run(runner())
        self.assertEqual(unauth_status, 401)
        self.assertEqual(authed_status, 200)


# ---------------------------------------------------------------------------
# 4. 鉴别力（mutation）：真实删掉一条路由 → 断言必须红
# ---------------------------------------------------------------------------
def coverage_probe(catalog, bridge):
    """唯一事实来源探针：目录是否精确覆盖「基础注册表 ∪ 桥接定义」。

    返回 ``(ok, report)``——这是**生产装配期真用的那份判定**（``DiscoveryProxy`` 的目录
    直接来自同一对注册表）。mutation 用例把它跑在「真删一条路由」的桥上，必须报红。
    """
    expected = {definition.name for definition in mcp_tools.TOOLS} | set(bridge.names)
    actual = set(catalog)
    report = {"missing": sorted(expected - actual), "orphan": sorted(actual - expected)}
    return (not report["missing"] and not report["orphan"]), report


class MutationGuardTests(unittest.TestCase):
    """证明上面的断言不是恒真：真删一条 ``/api/v3/*`` 路由后，目录/代理面必须同时变小。"""

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        _silence_loggers()

    def test_intact_assembly_passes_the_probe(self):
        ok, report = coverage_probe(self.proxy.catalog, self.proxy.bridge)
        self.assertTrue(ok, report)
        self.assertEqual(len(self.proxy.catalog),
                         BASE_TOOLS + len(self.proxy.bridge.names))

    def test_really_removing_a_route_shrinks_the_catalog_and_the_probe_goes_red(self):
        """真删：从装配好的 app 上摘掉 ``/api/v3/risk/analytics`` 路由 → 桥接面少一件。

        两件事同时断言，才叫「真删」：
        * 新桥的**工具名集合**比原桥少了那一件（``len`` 与名字一起缩水）；
        * 拿旧目录（未删时的 118 件）与新桥做覆盖性比对 → 探针报**缺件**（方向正确）。
        """
        victim = "/api/v3/risk/analytics"
        saved = [route for route in self.app.routes if getattr(route, "path", "") == victim]
        self.assertTrue(saved, "被删的路由必须真实存在（否则这条用例自己就是恒真的）")
        for route in saved:
            self.app.routes.remove(route)
        try:
            trimmed = v3_mcp.V3Bridge(self.app)
            self.assertEqual(len(trimmed.names), len(self.proxy.bridge.names) - 1)
            self.assertNotIn(v3_mcp.tool_name(victim), trimmed.names)
            ok, report = coverage_probe(self.proxy.catalog, trimmed)
            self.assertFalse(ok, "删掉一条路由后，探针必须报红")
            # 旧目录（未删的装配）仍有那一件、新桥没有 → 差集落在 orphan 方向（目录多了一件）
            self.assertEqual(report["orphan"], [v3_mcp.tool_name(victim)])
            self.assertEqual(report["missing"], [])
            # 旧目录（未删的装配）仍然有那一件 → 差集方向正确，不是恒空
            self.assertIn(v3_mcp.tool_name(victim), self.proxy.catalog)
            # 真删也反映在「代理可达集合」上：用新桥重建目录 → 少一件、且代理找不到它
            trimmed_catalog = mcp_discovery.build_catalog(mcp_tools.TOOLS, trimmed)
            self.assertEqual(set(self.proxy.catalog) - set(trimmed_catalog),
                             {v3_mcp.tool_name(victim)})
        finally:
            self.app.routes.extend(saved)

    def test_really_removing_a_tool_from_the_catalog_is_detected(self):
        """真删：目录里去掉一件 → 可达集合不再等于 direct 面；同一份代理也真找不到它。"""
        direct_names = set(registry_names(build_offline_app(mcp_discovery.DIRECT).state.mcp))
        trimmed = dict(self.proxy.catalog)
        victim = "v3_risk"
        self.assertIn(victim, trimmed)
        trimmed.pop(victim)
        self.assertNotEqual(set(trimmed), direct_names)
        self.assertEqual(direct_names - set(trimmed), {victim})
        # 代理确认真找不到它了（不是只在集合运算里少了一件）
        proxy = mcp_discovery.DiscoveryProxy(list(self.proxy.base_tools.values()),
                                            self.proxy.bridge)
        proxy.catalog = trimmed

        async def runner():
            return await proxy.call(victim, {})

        result, card, target = asyncio.run(runner())
        self.assertIsNone(card)
        self.assertIsNone(target)
        self.assertEqual(envelope(result)["error"]["code"], "mcp/unknown-tool")


class MetadataExposureTests(unittest.TestCase):
    """第 6 层：``_meta``（并发安全）与卡片字段（``concurrencySafe`` / ``renderable`` / ``formats``）。

    核实的是「**暴露**」而不是「计算」：这些判定在 ``mcp_tools`` 里本来就有，缺的是它们有没有
    经 ``tools/list`` 的 ``_meta`` 与 ``list_tools`` 卡片**到达调用方**。两处都断言在**线格式**
    上（真 MCP 协议 / ``card.as_dict()``），并且期望值一律**从注册表现推**——不抄一份常量，
    所以注册表一变，这里的断言会跟着变，不会变成恒真的第二条清单。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        cls.bridge = cls.app.state.v3_mcp_bridge
        cls.bridge_paths = {d.name: d.endpoint for d in cls.bridge.definitions}
        _silence_loggers()

    def expected_safe(self, name):
        """名字 → 期望的并发安全判定（与装配时的推导同一口径：桥接看写类，基础看判定表）。

        ``call_tool`` 按**本面自己的标注**（``/mcp`` 能转发写类 → false；``/mcp/ro`` 的闸门
        保证到不了写类 → true，见下面的用例单独覆盖），不去查基础面那张表。
        """
        if name in self.bridge_paths:
            return self.bridge_paths[name] not in v3_mcp.NON_READONLY_PATHS
        if name == mcp_discovery.LIST_TOOL:
            return True
        if name == mcp_discovery.CALL_TOOL:
            return False
        return mcp_tools.is_concurrency_safe(name)

    def wire_meta(self, base):
        """真协议取一次 ``tools/list`` → ``{name: _meta}``（只读，不调用任何业务工具）。"""
        async def work(client, _app):
            tools = await client.list_tools()
            return {tool["name"]: tool.get("_meta") for tool in tools}

        return inproc(mcp_discovery.DISCOVERY, work, base=base)

    def test_main_surface_publishes_the_concurrency_meta_for_all_six(self):
        """``/mcp`` 的 6 件每件都带 ``quantwb.isConcurrencySafe``（此前只有基础面那 2 件有）。

        期望值从注册表现推：``v3_gateway`` / ``v3_tools`` 是桥接只读件 → true；
        ``snapshot`` true（它在基础面判定表里）／``admin_status`` false（同一张表）；
        ``list_tools`` true、``call_tool`` false（本面能转发写类内层工具）。
        """
        metas = self.wire_meta("/mcp")
        self.assertEqual(sorted(metas), sorted(mcp_discovery.DIRECT_KEEP
                                              + mcp_discovery.PROXY_NAMES))
        for name, meta in metas.items():
            self.assertIsNotNone(meta, f"{name} 缺 _meta（tools/list 的元数据是半截的）")
            self.assertEqual(meta[mcp_tools.CONCURRENCY_META_KEY],
                             self.expected_safe(name), name)
        self.assertIs(metas["call_tool"][mcp_tools.CONCURRENCY_META_KEY], False)

    def test_readonly_surface_publishes_the_concurrency_meta_for_all_six(self):
        """``/mcp/ro`` 的 6 件同样每件都带；与 ``/mcp`` 的差异只有 ``call_tool``。

        ``/mcp/ro`` 的 ``call_tool`` 只转发只读件（闸门在绑定里）→ 并发安全 true，与它自己的
        ``readOnlyHint=true`` 同一口径；基础件（无 annotations）走判定表 → 与 ``/mcp`` 上
        ``mcp_tools.register`` 发的那份**逐值相同**（同一条判据，两个落点不会各说各话）。
        """
        ro_metas = self.wire_meta("/mcp/ro")
        main_metas = self.wire_meta("/mcp")
        for name, meta in ro_metas.items():
            self.assertIsNotNone(meta, name)
            expected = self.expected_safe(name)
            if name == mcp_discovery.CALL_TOOL:
                expected = True  # 只读面的转发闸门保证到不了写类
            self.assertEqual(meta[mcp_tools.CONCURRENCY_META_KEY], expected, name)
        for name in mcp_discovery.DIRECT_KEEP:
            self.assertEqual(ro_metas[name], main_metas[name], name)

    def test_direct_mode_base_surface_keeps_its_meta(self):
        """``direct`` 模式下基础面 77 件照旧每件都带（discovery 的改动没有动它）。"""
        app = build_offline_app(mcp_discovery.DIRECT)
        tools = asyncio.run(app.state.mcp.list_tools())
        base = [tool for tool in tools if not tool.name.startswith("v3_")]
        self.assertEqual(len(base), BASE_TOOLS)
        for tool in base:
            self.assertIsNotNone(tool.meta, tool.name)
            self.assertEqual(tool.meta[mcp_tools.CONCURRENCY_META_KEY],
                             mcp_tools.is_concurrency_safe(tool.name), tool.name)

    def test_cards_carry_concurrency_safe_for_every_tool(self):
        """128 件卡片每件都带 ``concurrencySafe``，且与注册面同源（不是第二份判定）。"""
        for name, card in self.proxy.catalog.items():
            wire = card.as_dict()
            self.assertIsInstance(wire["concurrencySafe"], bool, name)
            self.assertEqual(wire["concurrencySafe"], self.expected_safe(name), name)
        # 方向抽查（三条不同来路）：桥接只读 true / 桥接写类 false / 基础写类 false
        self.assertIs(self.proxy.catalog["v3_sentiment"].as_dict()["concurrencySafe"], True)
        self.assertIs(self.proxy.catalog["v3_strategy_run"].as_dict()["concurrencySafe"], False)
        self.assertIs(self.proxy.catalog["trade_place"].as_dict()["concurrencySafe"], False)

    def test_cards_expose_renderable_and_formats_only_when_supported(self):
        """``renderable``/``formats`` 与注册表 ``TOOL_RENDERERS`` 逐件同真同假（缺键 = 不支持）。"""
        renderable_names = {name for name in self.proxy.catalog
                            if mcp_tools.is_renderable(name)}
        self.assertTrue(renderable_names, "渲染器注册表不该为空（否则这条用例恒真）")
        for name, card in self.proxy.catalog.items():
            wire = card.as_dict()
            if name in renderable_names:
                self.assertIs(wire.get("renderable"), True, name)
                self.assertEqual(wire.get("formats"), [mcp_tools.FORMAT_JSON,
                                                       mcp_tools.FORMAT_TEXT], name)
            else:
                self.assertNotIn("renderable", wire, name)
                self.assertNotIn("formats", wire, name)
        # 抽查：snapshot（基础面可渲染）在卡片上说得清；桥接面的 renderable 集合
        # **逐名等于** ``TOOL_RENDERERS ∩ v3 工具名``（不抄第二份清单）
        self.assertEqual(self.proxy.catalog["snapshot"].as_dict()["formats"], ["json", "text"])
        self.assertEqual({name for name in renderable_names if name in self.bridge_paths},
                         {name for name in self.bridge_paths
                          if mcp_tools.is_renderable(name)})

    def test_card_facts_are_derived_not_hardcoded(self):
        """鉴别力：临时给一件桥接工具登记渲染器 → 卡片必须跟着翻（证明字段是**推导**的）。"""
        victim = "v3_plates"  # 必须是**当前没有**渲染器的桥接件（有渲染器的件见 BridgeRenderTests）
        self.assertNotIn("renderable", self.proxy.catalog[victim].as_dict())
        self.assertFalse(mcp_tools.is_renderable(victim))
        mcp_tools.TOOL_RENDERERS[victim] = lambda args, value: "临时渲染器"
        try:
            rebuilt = mcp_discovery.build_catalog(mcp_tools.TOOLS, self.bridge)
            self.assertIs(rebuilt[victim].as_dict()["renderable"], True)
            self.assertEqual(rebuilt[victim].as_dict()["formats"], ["json", "text"])
            # 同一份推导也作用于并发安全：把某件基础名临时判成不安全 → 卡片必须变 false
            self.assertIs(rebuilt["series"].as_dict()["concurrencySafe"], True)
            with unittest.mock.patch.object(mcp_tools, "is_concurrency_safe",
                                            lambda name: str(name) != "series"):
                flipped = mcp_discovery.build_catalog(mcp_tools.TOOLS, self.bridge)
            self.assertIs(flipped["series"].as_dict()["concurrencySafe"], False)
        finally:
            mcp_tools.TOOL_RENDERERS.pop(victim, None)

    def test_renderable_card_travels_over_the_wire_with_a_yes_no_answer(self):
        """线格式：``list_tools`` 的卡片直接回答「能不能 text 渲染」，且与真 schema 一致。

        与 ``/mcp`` 直连工具的 ``inputSchema`` 交叉核对：卡片说 renderable 的件，签名里必须
        真有 ``format`` 字段（同一个谓词的两个落点）。
        """
        def work(_client, app):
            async def inner():
                page = app.state.mcp_discovery.search(keyword="snapshot")
                # 关键词同时匹配名字与用途（``market_snapshot`` 也命中）→ 按名字取那一张
                card = [item for item in page["cards"] if item["name"] == "snapshot"][0]
                tools = {tool.name: tool for tool in await app.state.mcp.list_tools()}
                return card, sorted((tools["snapshot"].input_schema or {})
                                    .get("properties", {}))

            return inner()

        card, snapshot_props = inproc(mcp_discovery.DISCOVERY, work)
        self.assertIn(mcp_tools.FORMAT_FIELD, snapshot_props, "snapshot 签名里应有 format")
        self.assertIs(card["renderable"], True)
        self.assertEqual(card["formats"], [mcp_tools.FORMAT_JSON, mcp_tools.FORMAT_TEXT])
        self.assertEqual(card["concurrencySafe"], True)


    def test_renderable_card_lists_the_format_field_like_the_schema_does(self):
        """卡片 ``required ∪ optional`` 与直连 schema 的 ``properties`` **同集合**（128 件逐件）。

        这条会抓到一类真缺陷：``format`` 是 ``mcp_tools._bind`` 在**绑定期**追加到 schema 的，
        而卡片参数名来自 ``definition.params``——不补这一项，代理的实参白名单就比 schema 更窄，
        ``call_tool(arguments={"format":"text"})`` 会被判野字段（2026-09-21 实测并修复）。
        """
        direct = build_offline_app(mcp_discovery.DIRECT)
        schema = {tool.name: set((tool.input_schema or {}).get("properties", {}))
                  for tool in asyncio.run(direct.state.mcp.list_tools())}
        checked = 0
        for name, card in self.proxy.catalog.items():
            if name not in schema:  # pragma: no cover —— 目录与直连面同源，走不到
                continue
            checked += 1
            self.assertEqual(set(card.required) | set(card.optional), schema[name], name)
        self.assertEqual(checked, len(self.proxy.catalog))
        for name in mcp_tools.TOOL_RENDERERS:
            self.assertIn(mcp_tools.FORMAT_FIELD, self.proxy.catalog[name].optional, name)

    def test_format_text_works_through_the_proxy(self):
        """``call_tool(arguments={"format":"text"})`` 真出人类渲染；非 renderable 件仍拒。

        直连面一直支持 ``format``（签名里有这个字段），但**代理面此前被白名单拒**——同一次
        调用的两种形态（JSON / 散文）都在这里钉死，且断言的是**线格式**。
        """
        raw = {"series": {"ok": True, "value": {
            "ticker": "US.NVDA", "period": "1d", "count": 2,
            "source": "futu/quote_history_kline", "as_of": "2026-09-19",
            "bars": [{"t": "2026-09-18", "c": 178.2}, {"t": "2026-09-19", "c": 180.4}]}}}

        async def work(client, _app):
            is_error, text = await client.raw_tool_result(
                "call_tool", {"name": "series",
                              "arguments": {"ticker": "US.NVDA", "period": "1d",
                                            "format": mcp_tools.FORMAT_TEXT}})
            _, plain = await client.raw_tool_result(
                "call_tool", {"name": "series",
                              "arguments": {"ticker": "US.NVDA", "period": "1d"}})
            _, refused = await client.raw_tool_result(
                "call_tool", {"name": "positions",
                              "arguments": {"format": mcp_tools.FORMAT_TEXT}})
            return is_error, text, plain, refused

        is_error, text, plain, refused = inproc(mcp_discovery.DISCOVERY, work, raw=raw)
        self.assertFalse(is_error, "人类渲染是正常工具结果，不是 isError=true")
        self.assertIn("US.NVDA 1d K 线：共 2 根", text)
        self.assertIn("来源 futu/quote_history_kline", text)
        # 同一实参不带 format → 仍是规范 JSON 信封（机器读的那一份没被动过）
        self.assertTrue(json.loads(plain)["ok"])
        self.assertIn("bars", json.loads(plain)["value"])
        # 非 renderable 件没有这个字段 → 按未知参数拒绝（与直连 schema 同一后果）
        refusal = json.loads(refused)
        self.assertEqual(refusal["error"]["code"], "mcp/bad-arguments")
        self.assertIn(mcp_tools.FORMAT_FIELD, refusal["error"]["message"])


# ---------------------------------------------------------------------------
# 7. 桥接面的 format:"text"（2026-09-21）：schema ⇄ 卡片 ⇄ 渲染三处同源
# ---------------------------------------------------------------------------
#: 桥接面渲染用例的信封：**真实形状**（键名/单位/嵌套取自 8397 实测响应，只裁剪长度）。
#: 渲染器读的是**扁平** v3 信封（``{ok:true, …}``），与基础面 ``{ok, value}`` 形态不同。
V3_RENDER_FIXTURES = {
    "v3_market": (
        {"ticker": "SH.600519", "period": "1d"},
        {"ok": True, "data": {"ticker": "SH.600519", "period": "1d", "count": 2,
                              "source": "futu/quote_history_kline", "as_of": "2026-09-19",
                              "bars": [{"t": "2026-09-18", "o": 1180.0, "h": 1190.0,
                                        "l": 1176.0, "c": 1185.49, "v": 3960779},
                                       {"t": "2026-09-19", "o": 1185.49, "h": 1195.67,
                                        "l": 1180.0, "c": 1190.1, "v": 4100000}]}},
        ("SH.600519 1d K 线：共 2 根", "来源 futu/quote_history_kline", "as_of 2026-09-19",
         "窗口累计涨跌")),
    "v3_orderbook": (
        {"ticker": "HK.00700"},
        {"ok": True, "ticker": "HK.00700",
         "data": [{"books": [{"bid_list": [{"price": 430.0, "volume": 43700,
                                            "order_count": 8}],
                              "ask_list": [{"price": 430.2, "volume": 14400,
                                            "order_count": 15}]}],
                   "code": "HK.00700", "sc_name": "腾讯控股"}]},
        ("HK.00700 腾讯控股 盘口", "来源 futu/rt_order_book", "买盘", "卖盘", "×")),
    "v3_sentiment": (
        {"symbol": "600519", "days": 14},
        {"ok": True, "symbol": "600519", "market": "SH",
         "as_of": "2026-09-21T11:47:25+00:00", "source": "akshare/stock_news_em", "days": 14,
         "documents": 9, "scored": 7, "score": -0.171057, "coverage": 0.777778,
         "positive": 2, "negative": 4, "neutral": 1, "half_life_hours": 48.0,
         "latest_at": "2026-09-21T15:56:17+08:00",
         "top_terms": [{"term": "被执行", "polarity": -0.7, "count": 3}],
         "events": [{"type": "lawsuit", "label": "诉讼", "count": 1,
                     "latest_at": "2026-09-16T21:17:00+08:00"}],
         "event_method": "rule-v1", "event_version": 1, "notes": ["窗口 = 近 14 天"]},
        ("600519 资讯情绪（近 14 天：9 篇", "score=-0.1711", "正 2 / 负 4 / 中性 1",
         "来源 akshare/stock_news_em", "诉讼 1 条")),
    "v3_factors_matrix": (
        {"market": "SH"},
        {"ok": True, "market": "SH", "asOf": "2026-09-21",
         "matrix": {"as_of": "2026-09-21", "source": "workbench/factors(z)",
                    "tickers": ["SH.600000", "SH.600009"], "factors": ["mom_20", "peg"],
                    "matrix": [[0.5, None], [-0.25, None]], "failures": {}},
         "factors": [{"key": "peg", "class": "value", "classLabel": "价值", "covered": 0,
                      "total": 2, "coveragePct": 0.0, "missingTickers": ["SH.600000"]}],
         "factorsMissing": [], "sources": {"kline": "futu/quote_history_kline"},
         "ic": {"ok": True, "factor": "mom_20", "forwardDays": 5, "observations": 36,
                "meanIc": -0.0958, "ir": -0.178, "latestIc": 0.1578,
                "source": "workbench/ic"}},
        ("横截面因子矩阵（market=SH", "标的 2 只：SH.600000, SH.600009",
         "非空格 2/4", "IC（factor=mom_20", "meanIc=-0.0958", "覆盖不足：peg")),
    "v3_risk_analytics": (
        {"market": "SH"},
        {"ok": True, "market": "SH", "portfolioSource": "工作台 frozen 计划 PLN-1",
         "benchmarkTicker": "SH.000300", "benchmarkSource": "futu/quote_history_kline",
         "nav": 998743.29,
         "analytics": {"confidence": 0.95, "observations": 246,
                       "window": {"from": "2025-09-10", "to": "2026-09-21"},
                       "varDailyPct": 3.418, "cvarDailyPct": 4.713, "varAmount": 34133.27,
                       "cvarAmount": 47066.33, "annVolPct": 36.11, "annReturnPct": 1.12,
                       "maxDrawdownPct": -43.3, "beta": 0.593, "alphaAnnPct": -1.11,
                       "ir": -0.075, "benchmarkAnnReturnPct": 3.76,
                       "kupiec": {"lr": 0.1497, "pValue": 0.6988, "breaches": 11,
                                  "observations": 246, "pass": True},
                       "equityCurve": [{"t": "2025-09-10", "v": None}]},
         "sources": {"kline": "futu/quote_history_kline", "errors": []},
         "risk_detail": {"leverage": {"source": "futu/sim_trade_cash_info",
                                      "as_of": "2026-09-21T11:47:35Z",
                                      "leverage_ratio_pct": 93.3616,
                                      "buying_power_ratio_pct": 6.6384,
                                      "margin_debt_pct": None}}},
        ("组合风险量（confidence=0.95，观察 246 个交易日", "组合：工作台 frozen 计划 PLN-1",
         "基准：SH.000300", "VaR(日)=3.42%", "Beta=0.593", "Kupiec POF：突破 11/246",
         "杠杆率：持仓市值/总资产=93.36%")),
    "v3_risk_industry": (
        {"market": "SH"},
        {"ok": True, "as_of": "2026-09-21T11:47:37+00:00", "market": "SH", "limitPct": 20.0,
         "breach": True,
         "exposures": [{"industry": "基础建设", "weightPct": 25.0, "tickers": ["SH.600039"],
                        "value": 249685.82}],
         "top": {"industry": "基础建设", "weightPct": 25.0},
         "sources": {"plate": "futu/info_owner_plate", "weights": "platform/portfolio"},
         "missing": [{"ticker": "US.NVDA", "reason": "富途未返回所属板块"}],
         "notes": ["value = 权重 × equity.current"]},
        ("行业暴露（as_of=2026-09-21T11:47:37+00:00，market=SH，红线 20.0% → **超限**",
         "最大暴露：基础建设 25.00%", "未取到行业 1 只：US.NVDA")),
    "v3_strategy": (
        {"market": "US"},
        {"ok": True, "run": {"asOf": "2026-09-20T06:48:52.933Z", "market": "US",
                             "universe": ["US.NVDA", "US.MSTR"],
                             "universe_source": "futu/sim_trade_position_list#US",
                             "proposals": [{"ticker": "US.MSTR", "action": "增持",
                                            "targetWeightPct": 2.0, "riskLevel": "低",
                                            "basis": "综合动量 z=0.7071"}],
                             "stages": {"PDAT": {"bars": 240, "errors": []},
                                        "PET": {"proposals": 1}}}},
        ("研究流水线最近一轮（asOf=2026-09-20T06:48:52.933Z", "增持 US.MSTR → 目标 2.00%",
         "PDAT bars=240", "执行走工作台受约束入口")),
    "v3_research": (
        {"market": "SH"},
        {"ok": True, "mode": "sim", "generated_at": "2026-09-21T11:47:35.706Z",
         "source": "workbench/snapshot",
         "runs": [{"ticker": "SH.600000", "status": "completed",
                   "started_at": "2026-09-19T02:33:26.105Z"}],
         "reports": [{"ticker": "SH.600000", "rating_label": "持有",
                      "report": "# 【字段验收种子】SH.600000 数据核对记录\n\n正文…",
                      "published_at": "2026-09-19T02:33:26.126Z"}],
         "previews": [{"at": "2026-09-19T02:31:47.489Z", "kind": "signal",
                       "value": {"ticker": "US.NVDA", "signal_label": "观望",
                                 "date": "2026-09-18"}}],
         "activity": [{"kind": "research_published", "ticker": "SH.600000",
                       "at": "2026-09-19T02:33:26.126Z"}]},
        ("研究工作台视图（mode=sim", "研究 run 1 条 · 研报 1 条",
         "《【字段验收种子】SH.600000 数据核对记录》", "评级 持有", "US.NVDA 观望")),
    "v3_ops_alerts": (
        {"state": "firing"},
        {"ok": True, "as_of": "2026-09-21T11:47:35+00:00", "model_stale": False,
         "rules_file": "/x/deploy/monitoring/alerts.yml",
         "rules_file_policy": "与 Prometheus 读的是同一份文件",
         "summary": {"firing": 1, "pending": 0, "no-data": 1, "unsupported": 0, "ok": 1,
                     "total": 3},
         "alerts": [{"rule": "RiskIndustryConcentrationBreached", "severity": "critical",
                     "domain": "risk", "state": "firing", "metric": "quantwb_risk_industry_pct",
                     "operator": ">", "threshold": 20.0, "value": 50.0, "for": "5m",
                     "since": "2026-09-21T11:45:42+00:00"},
                    {"rule": "QuantWorkbenchDown", "severity": "critical", "domain": "platform",
                     "state": "no-data", "for": "2m", "since": "2026-09-21T11:40:39+00:00"}],
         "evaluator": {"history_seconds": 7200.0, "series": 105, "points": 3036,
                       "sample_seconds": 15.0}},
        ("平台内告警三态（as_of=2026-09-21T11:47:35+00:00，模型 stale=False）：共 3 条规则",
         "firing 1 / pending 0 / ok 1 / no-data 1 / unsupported 0",
         "RiskIndustryConcentrationBreached", "实测 50.0000",
         "规则源：/x/deploy/monitoring/alerts.yml")),
}

#: 每件的「空数据」信封（``ok=false`` 或空列表）——渲染必须是「无数据源·原因」，不是空串。
V3_EMPTY_FIXTURES = {
    "v3_market": {"ok": True, "data": {"ticker": "SH.600519", "period": "1d",
                                       "source": "futu/quote_history_kline",
                                       "as_of": "2026-09-19", "count": 0, "bars": []}},
    "v3_orderbook": {"ok": False, "error": {"code": "market/orderbook-unavailable",
                                            "message": "realtime quote permission required"}},
    "v3_sentiment": {"ok": True, "symbol": "600519", "days": 7, "documents": 0, "scored": 0,
                     "score": None, "source": "akshare/stock_news_em",
                     "as_of": "2026-09-21T00:00:00+00:00", "notes": ["该标的近 7 天无资讯"]},
    "v3_factors_matrix": {"ok": True, "market": "SH",
                          "matrix": {"tickers": [], "factors": [], "matrix": []}},
    "v3_risk_analytics": {"ok": False, "error": {"code": "risk/insufficient",
                                                 "message": "对齐后不足 40 个交易日"}},
    "v3_risk_industry": {"ok": True, "as_of": "2026-09-21", "exposures": [],
                         "missing": [{"ticker": "US.NVDA", "reason": "富途未返回所属板块"}]},
    "v3_strategy": {"ok": True, "run": None, "note": "尚未运行研究流水线"},
    "v3_research": {"ok": True, "mode": "sim", "generated_at": "2026-09-19",
                    "runs": [], "reports": [], "previews": [], "activity": []},
    "v3_ops_alerts": {"ok": True, "as_of": "2026-09-21T00:00:00+00:00", "alerts": [],
                      "summary": {"total": 0}},
}

#: 桥接面**必须**有渲染器的高频件（按真名核对：``v3_mcp`` 路由表里逐件存在）。
V3_RENDER_REQUIRED = ("v3_sentiment", "v3_factors_matrix", "v3_risk_analytics",
                      "v3_risk_industry", "v3_strategy", "v3_market", "v3_orderbook",
                      "v3_research", "v3_ops_alerts")


class BridgeRenderTests(unittest.TestCase):
    """第 7 层：``v3_*`` 的 ``format:"text"``（卡片 / schema / 渲染三处同一谓词）。

    只读：真实调用只打只读 v3 件（``v3_market`` / ``v3_orderbook`` / ``v3_strategy`` /
    ``v3_research``），且都在**离线装配**（假 handle）里跑——不碰线上 8397、不碰写端点。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = build_offline_app(mcp_discovery.DISCOVERY)
        cls.proxy = cls.app.state.mcp_discovery
        cls.bridge = cls.app.state.v3_mcp_bridge
        cls.bridge_names = set(cls.bridge.names)
        _silence_loggers()

    def test_every_renderable_bridge_tool_advertises_format_on_its_card(self):
        """卡片：renderable 集合 **≡** ``TOOL_RENDERERS ∩ v3 工具名``，且逐件列出 ``format``。"""
        expected = {name for name in self.bridge_names if mcp_tools.is_renderable(name)}
        self.assertTrue(set(V3_RENDER_REQUIRED) <= expected,
                        f"这些高频件的 renderer 不见了：{sorted(set(V3_RENDER_REQUIRED) - expected)}")
        self.assertGreaterEqual(len(expected), 8)
        cards = {name for name, card in self.proxy.catalog.items()
                 if card.as_dict().get("renderable") and name in self.bridge_names}
        self.assertEqual(cards, expected, "卡片上的 renderable 集合必须等于注册表现推的集合")
        for name in sorted(expected):
            card = self.proxy.catalog[name].as_dict()
            self.assertEqual(card["formats"], [mcp_tools.FORMAT_JSON, mcp_tools.FORMAT_TEXT], name)
            self.assertIn(mcp_tools.FORMAT_FIELD, card["optional"], name)
        # 方向抽查：非 renderable 的桥接件不带这两个键，也不列 format
        self.assertNotIn("renderable", self.proxy.catalog["v3_plates"].as_dict())
        self.assertNotIn(mcp_tools.FORMAT_FIELD, self.proxy.catalog["v3_plates"].optional)

    def test_direct_schema_carries_format_exactly_for_renderable_bridge_tools(self):
        """direct 面：``format`` 在 schema 里出现 ⇔ ``is_renderable``（同一个谓词的两个落点）。"""
        direct = build_offline_app(mcp_discovery.DIRECT)
        tools = {tool.name: tool for tool in asyncio.run(direct.state.mcp.list_tools())}
        for name in self.bridge_names:
            props = set((tools[name].input_schema or {}).get("properties", {}))
            if mcp_tools.is_renderable(name):
                self.assertIn(mcp_tools.FORMAT_FIELD, props, name)
            else:
                self.assertNotIn(mcp_tools.FORMAT_FIELD, props, name)
        self.assertIn(mcp_tools.FORMAT_FIELD,
                      (tools["v3_market"].input_schema or {})["properties"])
        self.assertNotIn(mcp_tools.FORMAT_FIELD,
                         (tools["v3_plates"].input_schema or {})["properties"])

    def test_call_tool_renders_prose_for_renderable_bridge_tools(self):
        """线格式：``call_tool(name=v3_*, arguments={…,format:text})`` 真出散文（不是 JSON）。"""
        raw = dict(fake_raw())
        raw["series"] = {"ok": True, "value": {
            "ticker": "SH.600519", "period": "1d", "count": 2,
            "source": "futu/quote_history_kline", "as_of": "2026-09-19",
            "bars": [{"t": "2026-09-18", "o": 1180.0, "h": 1190.0, "l": 1176.0, "c": 1185.49,
                      "v": 3960779},
                     {"t": "2026-09-19", "o": 1185.49, "h": 1195.67, "l": 1180.0, "c": 1190.1,
                      "v": 4100000}]}}
        raw["rt_order_book"] = {"ok": True, "value": [
            {"books": [{"bid_list": [{"price": 430.0, "volume": 43700, "order_count": 8}],
                        "ask_list": [{"price": 430.2, "volume": 14400, "order_count": 15}]}],
             "code": "HK.00700", "sc_name": "腾讯控股"}]}

        async def work(client, _app):
            out = {}
            out["market_text"] = await client.raw_tool_result(
                "call_tool", {"name": "v3_market",
                              "arguments": {"ticker": "SH.600519", "period": "1d",
                                            "format": mcp_tools.FORMAT_TEXT}})
            out["market_json"] = await client.raw_tool_result(
                "call_tool", {"name": "v3_market",
                              "arguments": {"ticker": "SH.600519", "period": "1d"}})
            out["book_text"] = await client.raw_tool_result(
                "call_tool", {"name": "v3_orderbook",
                              "arguments": {"ticker": "HK.00700",
                                            "format": mcp_tools.FORMAT_TEXT}})
            return out

        out = inproc(mcp_discovery.DISCOVERY, work, raw=raw)
        is_error, text = out["market_text"]
        self.assertFalse(is_error, "人类渲染是正常工具结果，不是 isError=true")
        self.assertIn("SH.600519 1d K 线：共 2 根", text)
        self.assertIn("来源 futu/quote_history_kline", text)
        self.assertIn("as_of 2026-09-19", text)
        self.assertNotIn('"bars"', text, "text 形态不该把 JSON 原样吐回来")
        # 同一实参不带 format → 仍是规范 JSON 信封（机器读的那一份没被动过，逐字段可解析）
        plain = json.loads(out["market_json"][1])
        self.assertTrue(plain["ok"])
        self.assertEqual(len(plain["data"]["bars"]), 2)
        self.assertIn("HK.00700 腾讯控股 盘口", out["book_text"][1])
        self.assertIn("买盘", out["book_text"][1])

    def test_call_tool_renders_no_data_source_for_empty_bridge_data(self):
        """空数据：经代理转发也必须出「无数据源·原因」，不是空串、不是裸 JSON。"""
        async def work(client, _app):
            return {"strategy": await client.raw_tool_result(
                        "call_tool", {"name": "v3_strategy",
                                      "arguments": {"format": mcp_tools.FORMAT_TEXT}}),
                    "research": await client.raw_tool_result(
                        "call_tool", {"name": "v3_research",
                                      "arguments": {"format": mcp_tools.FORMAT_TEXT}})}

        out = inproc(mcp_discovery.DISCOVERY, work)
        # 离线 home 里从没跑过研究流水线 / 快照里没有记录 → 两条都是空数据
        self.assertTrue(out["strategy"][1].startswith("无数据源·"), out["strategy"][1])
        self.assertIn("尚未运行研究流水线", out["strategy"][1])
        self.assertTrue(out["research"][1].startswith("无数据源·"), out["research"][1])
        for _is_error, text in out.values():
            self.assertTrue(text.strip(), "空数据绝不能渲染成空串")

    def test_non_renderable_bridge_tool_still_refuses_format(self):
        """非 renderable 的 v3 件传 ``format`` 仍按野字段拒（与直连 schema 层同一后果）。"""
        async def work(client, _app):
            return await client.raw_tool_result(
                "call_tool", {"name": "v3_plates",
                              "arguments": {"market": "SH",
                                            "format": mcp_tools.FORMAT_TEXT}})

        _is_error, text = inproc(mcp_discovery.DISCOVERY, work)
        refusal = json.loads(text)
        self.assertEqual(refusal["error"]["code"], "mcp/bad-arguments")
        self.assertIn(mcp_tools.FORMAT_FIELD, refusal["error"]["message"])

    def test_readonly_plane_renders_the_same_way(self):
        """``/mcp/ro`` 的 ``call_tool``（只读闸门内）转发 renderable 件同样出散文。"""
        raw = dict(fake_raw())
        raw["series"] = {"ok": True, "value": {
            "ticker": "SH.600519", "period": "1d", "count": 1,
            "source": "futu/quote_history_kline", "as_of": "2026-09-19",
            "bars": [{"t": "2026-09-19", "o": 1185.49, "h": 1195.67, "l": 1180.0,
                      "c": 1190.1, "v": 4100000}]}}

        async def work(client, _app):
            return await client.raw_tool_result(
                "call_tool", {"name": "v3_market",
                              "arguments": {"ticker": "SH.600519", "period": "1d",
                                            "format": mcp_tools.FORMAT_TEXT}})

        is_error, text = inproc(mcp_discovery.DISCOVERY, work, raw=raw, base="/mcp/ro")
        self.assertFalse(is_error)
        self.assertIn("SH.600519 1d K 线：共 1 根", text)

    def test_every_registered_bridge_renderer_is_pure_and_complete(self):
        """九件渲染器：纯函数（同输入同输出）+ 空串零容忍 + 数值/单位/来源/as_of 要点齐全。"""
        for name, (args, envelope, tokens) in V3_RENDER_FIXTURES.items():
            self.assertTrue(mcp_tools.is_renderable(name), name)
            first = mcp_tools.render_value(name, args, envelope)
            second = mcp_tools.render_value(name, args, copy.deepcopy(envelope))
            self.assertEqual(first, second, f"{name} 的渲染不是纯函数")
            self.assertTrue(str(first or "").strip(), f"{name} 渲染出空串")
            for token in tokens:
                self.assertIn(token, first, f"{name} 缺要点：{token}")

    def test_empty_envelopes_render_no_data_source_for_every_bridge_renderer(self):
        """九件的空数据口径统一：``无数据源·原因``（既不是空串，也不是裸 JSON）。"""
        self.assertEqual(set(V3_EMPTY_FIXTURES), set(V3_RENDER_REQUIRED))
        for name, envelope in V3_EMPTY_FIXTURES.items():
            text = mcp_tools.render_value(name, {}, envelope)
            self.assertTrue(str(text).startswith("无数据源·"), (name, text))
            self.assertGreater(len(text), len("无数据源·"), (name, text))

    def test_renderer_registry_is_the_only_switch(self):
        """鉴别力：临时摘掉一个桥接 renderer → 卡片与**绑定签名**同时失去 ``format``。

        同一份断言在完整装配下必须通过（上面各条）——所以这不是恒真断言，而是真的由
        ``TOOL_RENDERERS`` 驱动。第三点尤其重要：摘掉渲染器后 ``format:"text"`` **不会**
        返回空串，而是回退规范 JSON（``render_tool_result`` 的兜底）。
        """
        victim = "v3_market"
        definition = next(d for d in self.bridge.definitions if d.name == victim)
        before = v3_mcp._bind(definition, self.bridge)  # noqa: SLF001 —— 断言的就是这个绑定期谓词
        self.assertIn(mcp_tools.FORMAT_FIELD, before.__signature__.parameters)
        saved = mcp_tools.TOOL_RENDERERS.pop(victim)
        try:
            self.assertFalse(mcp_tools.is_renderable(victim))
            after = v3_mcp._bind(definition, self.bridge)  # noqa: SLF001
            self.assertNotIn(mcp_tools.FORMAT_FIELD, after.__signature__.parameters)
            rebuilt = mcp_discovery.build_catalog(mcp_tools.TOOLS, self.bridge)
            self.assertNotIn("renderable", rebuilt[victim].as_dict())
            self.assertNotIn(mcp_tools.FORMAT_FIELD, rebuilt[victim].optional)
            # 装配期造好的那份绑定对象仍收得下 format（签名是装配时定的）；渲染器缺席 →
            # ``render_tool_result`` 回退规范 JSON，**绝不**返回空串。
            bound = self.bridge.bound[victim]
            result = asyncio.run(bound(ticker="SH.600519", period="1d",
                                       format=mcp_tools.FORMAT_TEXT))
            body = json.loads(result.content[0].text)
            self.assertIn("ok", body)
            self.assertTrue(result.content[0].text.strip())
        finally:
            mcp_tools.TOOL_RENDERERS[victim] = saved
        self.assertTrue(mcp_tools.is_renderable(victim))
        # 还原之后同一份信封又回到散文（同一装配、同一谓词，变的只有注册表）
        restored = mcp_tools.render_value(victim, {"ticker": "SH.600519"},
                                          {"ok": True, "data": {"ticker": "SH.600519",
                                                                "period": "1d", "count": 0,
                                                                "bars": [], "source": "s"}})
        self.assertIn("无数据源·", restored)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
