"""原生工具注册中心：统一管理模型 schema、上下文注入和副作用分类。"""

from __future__ import annotations

from typing import Any

from core.tool_protocol import ToolContext, ToolSpec
from utils.logging_utils import get_logger


logger = get_logger(__name__)


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec]) -> None:
        self._by_name = {spec.name: spec for spec in specs}

    def get(self, name: str) -> ToolSpec | None:
        return self._by_name.get(name)

    def all(self) -> list[ToolSpec]:
        return list(self._by_name.values())

    def schemas(self, allowed_names: set[str] | None = None) -> list[dict[str, Any]]:
        specs = self.all()
        if allowed_names is not None:
            specs = [spec for spec in specs if spec.name in allowed_names]
        return [spec.openai_schema() for spec in specs]


def _object_schema(
    properties: dict[str, dict[str, Any]],
    *,
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or []),
        "additionalProperties": False,
    }


def _string(description: str, *, enum: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "description": description}
    if enum:
        schema["enum"] = enum
    return schema


def _number(description: str) -> dict[str, Any]:
    return {"type": "number", "description": description}


def _integer(description: str) -> dict[str, Any]:
    return {"type": "integer", "description": description}


def _boolean(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


def _load_tools() -> dict[str, Any]:
    from domain.market.analysis_service import (
        analyze_fibonacci,
        analyze_market,
        evaluate_structure,
        get_key_levels,
    )
    from domain.profile.user_profile import get_user_profile, update_user_profile
    from tools.analysis_history import (
        get_previous_analysis_snapshot,
    )
    from tools.market_data import fetch_market_data, get_contract_sentiment
    from tools.research import search_research_reports
    from tools.session_history import search_session_history
    from tools.response_guidance import get_response_guidance
    from tools.plan_tracking import cancel_plan_monitor, get_plan_monitors, start_plan_monitor
    from tools.sim_account import (
        cancel_paper_order,
        get_journal_status,
        prepare_simulated_order,
        reconcile_paper_orders,
        simulate_open_position,
    )

    return locals()


def _build_specs() -> list[ToolSpec]:
    tools = _load_tools()

    def call(name: str):
        return tools[name]

    def analyze_market_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        try:
            reconciliation = call("reconcile_paper_orders")(session_id=context.session_id)
            if reconciliation.get("status") != "success":
                logger.warning(
                    "[registry] pre-analysis paper order reconciliation failed session_id=%s message=%s",
                    context.session_id,
                    reconciliation.get("message"),
                )
        except Exception as exc:
            logger.warning(
                "[registry] pre-analysis paper order reconciliation raised session_id=%s error=%s",
                context.session_id,
                exc,
            )
        return call("analyze_market")(
            **kwargs,
            session_id=context.session_id,
            request_id=context.request_id,
        )

    def previous_snapshot_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("get_previous_analysis_snapshot")(
            **kwargs,
            session_id=context.session_id,
            request_id=context.request_id,
            exclude_request_id=context.request_id,
        )

    def prepare_order_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("prepare_simulated_order")(
            **kwargs,
            session_id=context.session_id,
            request_id=context.operation_id or context.request_id,
        )

    def create_order_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("simulate_open_position")(
            **kwargs,
            session_id=context.session_id,
            request_id=context.operation_id or context.request_id,
            scope=context.conversation_scope,
        )

    def cancel_order_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("cancel_paper_order")(
            **kwargs,
            session_id=context.session_id,
            request_id=context.operation_id or context.request_id,
        )

    def reconcile_with_context(*, context: ToolContext, **_kwargs: Any) -> Any:
        return call("reconcile_paper_orders")(session_id=context.session_id)

    def journal_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("get_journal_status")(session_id=context.session_id, **kwargs)

    def start_plan_monitor_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("start_plan_monitor")(
            session_id=context.session_id,
            request_id=context.operation_id or context.request_id,
            scope=context.conversation_scope,
            **kwargs,
        )

    def cancel_plan_monitor_with_context(*, context: ToolContext, plan_id: str) -> Any:
        return call("cancel_plan_monitor")(
            session_id=context.session_id,
            request_id=context.operation_id or context.request_id,
            plan_id=plan_id,
            user_instruction=context.user_text,
        )

    def plan_monitors_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        return call("get_plan_monitors")(session_id=context.session_id, **kwargs)

    def profile_with_context(*, context: ToolContext, **_kwargs: Any) -> Any:
        scope = context.conversation_scope
        if scope is None:
            return {"exists": False, "error": "conversation scope is not configured"}
        return call("get_user_profile")(storage_key=scope.scope_key)

    def update_profile_with_context(*, context: ToolContext, **kwargs: Any) -> Any:
        scope = context.conversation_scope
        if scope is None:
            return {"updated": False, "error": "conversation scope is not configured"}
        return call("update_user_profile")(storage_key=scope.scope_key, **kwargs)

    symbol_interval = {
        "symbol": _string("规范交易代码，例如 ETHUSDT、600519.SH、NVDA"),
        "interval": _string("K 线周期，例如 1h、4h、1d"),
    }
    order_properties = {
        "symbol": _string("规范交易代码"),
        "direction": _string("交易方向", enum=["long", "short"]),
        "entry_price": _number("入场或触发价格"),
        "stop_loss": _number("止损价格"),
        "take_profit": _number("止盈价格；退出方式为 fixed_target 时必填"),
        "exit_style": _string(
            "退出方式：trailing_stop 按下单时分析周期的 ATR 跟踪止损，fixed_target 固定止盈",
            enum=["trailing_stop", "fixed_target"],
        ),
        "position_size": _number("正数仓位数量"),
        "interval": _string("下单时的分析周期，订单类型和跟踪止损都按这个周期；不传时加密货币按 4h，其他市场按 1d", enum=["15m", "1h", "4h", "1d"]),
        "source_snapshot_id": _string("来源分析快照 ID"),
        "position_state": _string("pending 表示普通限价挂单，open 表示已成交", enum=["pending", "open"]),
        "valid_until": _string("订单有效期 ISO 时间"),
        "strategy_reason": _string("策略理由"),
    }
    prepare_properties = dict(order_properties)
    prepare_properties["asset_text"] = prepare_properties.pop("symbol")

    return [
        ToolSpec(
            name="analyze_market",
            description=(
                "统一行情分析入口，返回类型稳定的行情事实。"
                "每个 analysis 包含 channel：所请求周期 55 根通道的方向 direction、上下沿 high/low 和 22 根 ATR atr，"
                "用于判断计划是顺势还是逆势，也是突破类计划的默认位置。"
                "判断顺势或逆势只用所请求周期的通道，不要用其他周期代替；K 线不足时没有 channel，此时不要自行判断顺势或逆势。"
            ),
            parameters=_object_schema({
                **symbol_interval,
                "force_refresh": _boolean("是否强制刷新"),
                "requests": {
                    "type": "array",
                    "description": "多标的或多周期请求",
                    "items": {"type": "object"},
                },
            }),
            execute=analyze_market_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="get_contract_sentiment",
            description=(
                "查询加密货币合约情绪、杠杆与拥挤程度时使用。返回 Gate USDT 永续合约的当前/历史资金费率、"
                "未平仓量 OI、多空账户比、头部交易者多空比、主动成交比和多空清算金额。"
                "只提供数据事实，不是全市场恐慌贪婪指数；部分指标不可用时会明确标注。"
            ),
            parameters=_object_schema({
                "symbol": _string("USDT 合约代码，例如 ETHUSDT、BTC_USDT、SOLUSDT"),
                "interval": _string("合约统计周期，默认 1h", enum=["5m", "15m", "1h", "4h", "1d"]),
                "limit": _integer("各类历史记录条数，默认 12，限制在 2 到 48；资金费率按实际结算周期记录"),
            }, required=["symbol"]),
            execute=call("get_contract_sentiment"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="get_key_levels",
            description="获取标的关键支撑位和阻力位。",
            parameters=_object_schema(symbol_interval, required=["symbol"]),
            execute=call("get_key_levels"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="evaluate_structure",
            description="评估市场结构、趋势和量价关系。",
            parameters=_object_schema({
                "symbol": symbol_interval["symbol"],
                "snapshot": {"type": "object", "description": "可选分析快照"},
            }, required=["symbol"]),
            execute=call("evaluate_structure"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="analyze_fibonacci",
            description="根据行情或指定高低点计算斐波那契水平。",
            parameters=_object_schema({
                **symbol_interval,
                "swing_high": _number("摆动高点"),
                "swing_low": _number("摆动低点"),
            }, required=["symbol"]),
            execute=call("analyze_fibonacci"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="search_research_reports",
            description="搜索研报或概念板块信息。",
            parameters=_object_schema({
                "keyword": _string("搜索关键词"),
                "top_k": _integer("返回条数"),
            }, required=["keyword"]),
            execute=call("search_research_reports"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="search_session_history",
            description=(
                "检索当前私聊、当前群聊或当前 Web 可见域内的历史原始对话。"
                "用于回答最近几天、反复、一直、多少次、之前如何判断等历史事实问题；"
                "身份与检索范围由服务端注入，不能由模型指定。"
            ),
            parameters=_object_schema({
                "keyword": _string("标的、主题或原话关键词"),
                "days": _integer("回看天数，1 到 90"),
                "limit": _integer("最多返回的完整 turn 数，1 到 100"),
            }, required=["keyword"]),
            execute=call("search_session_history"),
            effect_class="pure_query",
            requires_context=True,
        ),
        ToolSpec(
            name="prepare_simulated_order",
            description="解析并校验模拟订单草稿，不写入账本。草稿不填止盈时必须传 exit_style=trailing_stop。",
            parameters=_object_schema(
                prepare_properties,
                required=["asset_text", "direction", "entry_price", "stop_loss"],
            ),
            execute=prepare_order_with_context,
            effect_class="pure_query",
            requires_context=True,
        ),
        ToolSpec(
            name="simulate_open_position",
            description=(
                "创建模拟跟踪单并写入正式账本。订单类型由程序按方向与下单时分析周期的 55 根通道方向是否一致标注（顺势、逆势或未标注），写在返回结果里；未指定分析周期时，加密货币按 4h，其他市场按 1d。"
                "退出方式未指定时：没有填止盈的顺势加密货币订单使用跟踪止损；填了止盈的订单和其他订单使用固定止盈。"
            ),
            parameters=_object_schema(
                order_properties,
                required=["symbol", "direction", "entry_price", "stop_loss"],
            ),
            execute=create_order_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="cancel_paper_order",
            description="取消当前会话中精确指定的 pending_trigger 模拟订单，保留历史记录。",
            parameters=_object_schema({
                "order_id": {**_string("精确订单 ID"), "minLength": 1},
                "reason": _string("取消原因"),
            }, required=["order_id"]),
            execute=cancel_order_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="reconcile_paper_orders",
            description="根据最新行情批量同步当前会话的全部活跃模拟订单状态。",
            parameters=_object_schema({}),
            execute=reconcile_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="get_journal_status",
            description="查询当前会话的模拟挂单、持仓、关闭订单和事件，以及按类型统计的已平仓成绩 stats_by_plan_type。",
            parameters=_object_schema(symbol_interval),
            execute=journal_with_context,
            effect_class="pure_query",
            requires_context=True,
        ),
        ToolSpec(
            name="start_plan_monitor",
            description=(
                "创建后台入场条件提醒，不创建模拟订单。计划类型由程序按方向与监控周期55根通道方向是否一致标注："
                "顺势、逆势或未标注；未传周期时默认4h，未传有效期时按类型取默认值（顺势72小时，逆势和未标注24小时），"
                "可选周期为15m、1h、4h，顺势计划还可以用1d；有效期1到72小时。"
                "触发模式默认为zone_reclaim（到达观察区后掉头）：K线最高价（做空）到达或越过观察区下沿、或最低价（做多）到达或越过观察区上沿即为到达"
                "（影线触及、整根跳空越过观察区也算），"
                "之后某根已收盘K线收盘回到区间近端边界之外，或收盘价从到达后极值回撤达到阈值（监控周期22根ATR乘以reversal_atr倍，默认0.25），"
                "任一先发生即提醒；价格曾收盘越过区间远端不作废提醒，提醒里会注明。"
                "可选zone_breakout（收盘跨越区间边界，允许从区间内部触发），只提醒首次跨界，不等待反抽/回踩；"
                "突破类计划的观察区默认取行情分析结果里本周期55根通道的边沿（channel.high/low）。"
                "触发提醒由程序附带计划类型、参考入场价、ATR止损参考价和建议名义仓位。本工具只监控入场条件，不监控失效价；计划到期且从未触发时，后台向建立监控的会话发送到期通知。"
            ),
            parameters=_object_schema({
                "symbol": _string("规范标的代码，例如 ETH_USDT"),
                "direction": {"type": "string", "enum": ["long", "short"]},
                "condition": {
                    **_string("触发模式：zone_reclaim为到达观察区后掉头；zone_breakout为收盘跨越边界", enum=["zone_reclaim", "zone_breakout"]),
                    "default": "zone_reclaim",
                },
                "reversal_atr": {
                    **_number("zone_reclaim的回撤阈值倍数：监控周期22根ATR乘以该倍数；仅zone_reclaim使用"),
                    "minimum": 0.05,
                    "maximum": 5,
                    "default": 0.25,
                },
                "entry_zone_low": _number("入场观察区下沿"),
                "entry_zone_high": _number("入场观察区上沿"),
                "interval": _string("监控K线周期；不传时默认4h", enum=["15m", "1h", "4h", "1d"]),
                "valid_hours": {**_integer("计划有效小时数；不传时按计划类型取默认值，范围1到72"), "minimum": 1, "maximum": 72},
            }, required=["symbol", "direction", "entry_zone_low", "entry_zone_high"]),
            execute=start_plan_monitor_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="cancel_plan_monitor",
            description=(
                "取消当前会话中精确 plan_id 的后台提醒。仅在用户当前消息明确要求取消时执行；"
                "用户质疑、询问、纠正或讨论计划不等于取消授权。"
            ),
            parameters=_object_schema(
                {"plan_id": {**_string("精确计划提醒 ID"), "minLength": 1}},
                required=["plan_id"],
            ),
            execute=cancel_plan_monitor_with_context,
            effect_class="idempotent_write",
            requires_context=True,
        ),
        ToolSpec(
            name="get_plan_monitors",
            description="查询当前会话最近的后台计划提醒状态。",
            parameters=_object_schema({"symbol": _string("可选标的代码")}),
            execute=plan_monitors_with_context,
            effect_class="pure_query",
            requires_context=True,
        ),
        ToolSpec(
            name="fetch_market_data",
            description="获取标的 K 线行情数据。",
            parameters=_object_schema(symbol_interval, required=["symbol"]),
            execute=call("fetch_market_data"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="get_user_profile",
            description="读取当前私聊、群聊或 Web 可见域的本地偏好画像。",
            parameters=_object_schema({}),
            execute=profile_with_context,
            effect_class="pure_query",
            requires_context=True,
        ),
        ToolSpec(
            name="update_user_profile",
            description="更新当前私聊、群聊或 Web 可见域的本地偏好画像。",
            parameters=_object_schema({
                "updates": {"type": "object", "description": "画像字段更新"},
            }, required=["updates"]),
            execute=update_profile_with_context,
            effect_class="opaque_effect",
            requires_context=True,
        ),
        ToolSpec(
            name="get_response_guidance",
            description="按需获取行情、交易计划等回答的短输出规范。",
            parameters=_object_schema({
                "guidance_type": _string(
                    "指导类型",
                    enum=["market_view", "trade_plan", "position_review", "research_view", "source_explain"],
                ),
            }, required=["guidance_type"]),
            execute=call("get_response_guidance"),
            effect_class="pure_query",
        ),
        ToolSpec(
            name="get_previous_analysis_snapshot",
            description="读取当前会话同标的同周期的上一条分析快照。",
            parameters=_object_schema({
                **symbol_interval,
                "limit": _integer("最大扫描条数"),
            }, required=["symbol", "interval"]),
            execute=previous_snapshot_with_context,
            effect_class="pure_query",
            requires_context=True,
        ),
    ]


def get_tool_registry() -> ToolRegistry:
    try:
        return ToolRegistry(_build_specs())
    except Exception as exc:
        logger.exception("[registry] tool registration failed: %s", exc)
        raise
