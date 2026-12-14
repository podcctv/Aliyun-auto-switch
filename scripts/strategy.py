from __future__ import annotations

from datetime import datetime

from scripts.models import (
    DecisionAction,
    NodeState,
    PolicyConfig,
    SwitchDecision,
    compute_uptime_seconds,
    format_duration,
)


def _parity_target_key(now: datetime, policy: PolicyConfig) -> str:
    window_hours = max(1, int(round(policy.max_run_hours)))
    window_index = now.hour // window_hours
    return "intl" if window_index % 2 == 0 else "cn"


def _resolve_uptime_seconds(state: NodeState, now: datetime) -> float | None:
    if state.uptime_seconds is not None:
        return max(0.0, state.uptime_seconds)
    if state.snapshot.start_time:
        return compute_uptime_seconds(state.snapshot.start_time, now)
    return None


def build_balance_summary(
    cn_state: NodeState,
    intl_state: NodeState,
    decision: SwitchDecision | None,
    policy: PolicyConfig,
) -> str:
    cn_u = cn_state.usage_gb
    intl_u = intl_state.usage_gb
    cn_label = cn_state.config.short_label or "CN"
    intl_label = intl_state.config.short_label or "INTL"

    if cn_u is None and intl_u is None:
        return "双节点流量数据缺失，按运行状态与时间策略兜底"

    if cn_u is None or intl_u is None:
        known = cn_state if cn_u is not None else intl_state
        missing = intl_state if cn_u is not None else cn_state
        known_label = known.config.short_label or known.config.key.upper()
        missing_label = missing.config.short_label or missing.config.key.upper()
        known_usage = known.usage_gb
        assert known_usage is not None
        return f"{missing_label} 流量未知（{known_label} 已用 {known_usage:.2f} GB / 阈值 {policy.traffic_limit_gb:g} GB）"

    cn_over = cn_u >= policy.traffic_limit_gb
    intl_over = intl_u >= policy.traffic_limit_gb

    if (decision is not None and decision.action == DecisionAction.DUAL_SHUTDOWN) or (cn_over and intl_over):
        return (
            f"{cn_label} {cn_u:.2f} GB / {intl_label} {intl_u:.2f} GB"
            f"（双节点均达阈值 {policy.traffic_limit_gb:g} GB，触发熔断保护）"
        )

    if (decision is not None and decision.action == DecisionAction.SINGLE_SURVIVOR) or (cn_over != intl_over):
        exhausted = cn_state if cn_over else intl_state
        survivor = intl_state if cn_over else cn_state
        ex_label = exhausted.config.short_label or exhausted.config.key.upper()
        surv_label = survivor.config.short_label or survivor.config.key.upper()
        return (
            f"{ex_label} {exhausted.usage_gb:.2f} GB 已超限，"
            f"{surv_label} {survivor.usage_gb:.2f} GB 单节点保活运行中"
        )

    diff = abs(cn_u - intl_u)
    if diff < 1e-9:
        return f"{cn_label} 与 {intl_label} 流量持平（各 {cn_u:.2f} GB，切换阈值 {policy.balance_threshold_gb:g} GB）"

    leader = cn_state if cn_u > intl_u else intl_state
    trailer = intl_state if cn_u > intl_u else cn_state
    leader_label = leader.config.short_label or leader.config.key.upper()
    trailer_label = trailer.config.short_label or trailer.config.key.upper()

    base = (
        f"{leader_label} 领先 {trailer_label} {diff:.2f} GB"
        f"（{cn_label} {cn_u:.2f} / {intl_label} {intl_u:.2f} GB，切换阈值 {policy.balance_threshold_gb:g} GB）"
    )
    if decision is not None:
        if decision.action == DecisionAction.HOLD and decision.target_on_key == trailer.config.key:
            return f"{base}，{trailer_label} 运行追平中"
        if decision.action == DecisionAction.SWITCH and decision.target_on_key == trailer.config.key:
            return f"{base}，切换至低流量节点 {trailer_label}"
    return base


def _finalize_decision(
    decision: SwitchDecision,
    cn_state: NodeState,
    intl_state: NodeState,
    policy: PolicyConfig,
) -> SwitchDecision:
    decision.balance_summary = build_balance_summary(cn_state, intl_state, decision, policy)
    return decision


def decide_action(
    now: datetime,
    cn_state: NodeState,
    intl_state: NodeState,
    policy: PolicyConfig,
) -> SwitchDecision:
    cn_over = cn_state.usage_gb is not None and cn_state.usage_gb >= policy.traffic_limit_gb
    intl_over = intl_state.usage_gb is not None and intl_state.usage_gb >= policy.traffic_limit_gb

    # 1-2. Both nodes exhausted -> DUAL_SHUTDOWN
    if cn_over and intl_over:
        state_changed_expected = (
            cn_state.snapshot.status != "Stopped" or intl_state.snapshot.status != "Stopped"
        )
        decision = SwitchDecision(
            action=DecisionAction.DUAL_SHUTDOWN,
            target_on_key=None,
            target_off_key=None,
            protected_keys=("cn", "intl"),
            reason=(
                f"{cn_state.config.name} ({cn_state.usage_gb:.2f} GB) 与 "
                f"{intl_state.config.name} ({intl_state.usage_gb:.2f} GB) "
                f"均已达到流量阈值 {policy.traffic_limit_gb:g} GB，触发双机熔断保护并关机"
            ),
            headline_tag="双机熔断",
            state_changed_expected=state_changed_expected,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # 3. Single node exhausted -> SINGLE_SURVIVOR (never stop survivor)
    if cn_over != intl_over:
        exhausted = cn_state if cn_over else intl_state
        survivor = intl_state if cn_over else cn_state
        state_changed_expected = (
            survivor.snapshot.status != "Running" or exhausted.snapshot.status != "Stopped"
        )
        decision = SwitchDecision(
            action=DecisionAction.SINGLE_SURVIVOR,
            target_on_key=survivor.config.key,
            target_off_key=exhausted.config.key,
            protected_keys=(exhausted.config.key,),
            reason=(
                f"{exhausted.config.name} 流量已达阈值（{exhausted.usage_gb:.2f} GB >= {policy.traffic_limit_gb:g} GB），"
                f"锁定关机并启用安全组保护；保留未超限的 {survivor.config.name} 单节点持续运行"
            ),
            headline_tag="单节点保活",
            state_changed_expected=state_changed_expected,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # 4. Both below limit
    cn_running = cn_state.snapshot.status == "Running"
    intl_running = intl_state.snapshot.status == "Running"
    nodes = {"cn": cn_state, "intl": intl_state}

    # 4a. Both stopped -> COLD_START
    if not cn_running and not intl_running:
        if (
            cn_state.usage_gb is not None
            and intl_state.usage_gb is not None
            and cn_state.usage_gb != intl_state.usage_gb
        ):
            chosen_key = "cn" if cn_state.usage_gb < intl_state.usage_gb else "intl"
            other_key = "intl" if chosen_key == "cn" else "cn"
            chosen = nodes[chosen_key]
            other = nodes[other_key]
            reason = (
                f"双机均处于停止状态，冷启动低流量节点 {chosen.config.name} "
                f"（{chosen.usage_gb:.2f} GB < {other.usage_gb:.2f} GB）"
            )
        else:
            chosen_key = _parity_target_key(now, policy)
            other_key = "intl" if chosen_key == "cn" else "cn"
            chosen = nodes[chosen_key]
            reason = (
                f"双机均处于停止状态且流量未知或持平，按时间窗口奇偶策略冷启动 {chosen.config.name}"
            )

        decision = SwitchDecision(
            action=DecisionAction.COLD_START,
            target_on_key=chosen_key,
            target_off_key=other_key,
            protected_keys=(),
            reason=reason,
            headline_tag="冷启动",
            state_changed_expected=True,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # 4b. Both running -> DUAL_RUNNING_FIX
    if cn_running and intl_running:
        cn_uptime = _resolve_uptime_seconds(cn_state, now)
        intl_uptime = _resolve_uptime_seconds(intl_state, now)

        if (
            cn_state.usage_gb is not None
            and intl_state.usage_gb is not None
            and cn_state.usage_gb != intl_state.usage_gb
        ):
            keep_key = "cn" if cn_state.usage_gb < intl_state.usage_gb else "intl"
            stop_key = "intl" if keep_key == "cn" else "cn"
            keep_node = nodes[keep_key]
            stop_node = nodes[stop_key]
            reason = (
                f"检测到双机同时运行，保留低流量节点 {keep_node.config.name}（{keep_node.usage_gb:.2f} GB），"
                f"关闭 {stop_node.config.name}（{stop_node.usage_gb:.2f} GB）"
            )
        elif cn_uptime is not None and intl_uptime is not None and cn_uptime != intl_uptime:
            keep_key = "cn" if cn_uptime < intl_uptime else "intl"
            stop_key = "intl" if keep_key == "cn" else "cn"
            keep_node = nodes[keep_key]
            stop_node = nodes[stop_key]
            reason = (
                f"检测到双机同时运行，流量未知或持平，保留运行时长更短的 {keep_node.config.name}"
                f"（{format_duration(min(cn_uptime, intl_uptime))}），关闭 {stop_node.config.name}"
            )
        else:
            keep_key = _parity_target_key(now, policy)
            stop_key = "intl" if keep_key == "cn" else "cn"
            keep_node = nodes[keep_key]
            stop_node = nodes[stop_key]
            reason = (
                f"检测到双机同时运行，按时间窗口奇偶策略保留 {keep_node.config.name}，关闭 {stop_node.config.name}"
            )

        decision = SwitchDecision(
            action=DecisionAction.DUAL_RUNNING_FIX,
            target_on_key=keep_key,
            target_off_key=stop_key,
            protected_keys=(),
            reason=reason,
            headline_tag="双开纠偏",
            state_changed_expected=True,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # 4c. Exactly ONE running
    active = cn_state if cn_running else intl_state
    standby = intl_state if cn_running else cn_state
    uptime = _resolve_uptime_seconds(active, now)

    min_jitter_sec = (
        min(policy.cron_jitter_minutes * 60.0, max(0.0, policy.min_run_hours * 3600.0 * 0.25))
        if policy.min_run_hours > 0
        else 0.0
    )
    max_jitter_sec = min(policy.cron_jitter_minutes * 60.0, max(0.0, policy.max_run_hours * 3600.0 * 0.25))
    effective_min_sec = max(0.0, policy.min_run_hours * 3600.0 - min_jitter_sec)
    effective_max_sec = max(effective_min_sec, policy.max_run_hours * 3600.0 - max_jitter_sec)

    # Rule 1: force_switch
    if policy.force_switch:
        decision = SwitchDecision(
            action=DecisionAction.SWITCH,
            target_on_key=standby.config.key,
            target_off_key=active.config.key,
            protected_keys=(),
            reason=f"已启用强制切换（force_switch），将运行节点由 {active.config.name} 切换至 {standby.config.name}",
            headline_tag="已切换",
            state_changed_expected=True,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # Rule 2: reached max_run_hours (minus cron jitter)
    if uptime is not None and uptime >= effective_max_sec:
        decision = SwitchDecision(
            action=DecisionAction.SWITCH,
            target_on_key=standby.config.key,
            target_off_key=active.config.key,
            protected_keys=(),
            reason=(
                f"{active.config.name} 已连续运行 {format_duration(uptime)}，"
                f"达到最长连续运行上限 {policy.max_run_hours:g}h（含定时容差），强制切换至 {standby.config.name}"
            ),
            headline_tag="已切换",
            state_changed_expected=True,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # Rule 3: below min_run_hours (minus cron jitter)
    if uptime is not None and uptime < effective_min_sec:
        decision = SwitchDecision(
            action=DecisionAction.HOLD,
            target_on_key=active.config.key,
            target_off_key=standby.config.key,
            protected_keys=(),
            reason=(
                f"{active.config.name} 仅运行 {format_duration(uptime)}，"
                f"未达到最小运行间隔 {policy.min_run_hours:g}h（含定时容差），保持运行"
            ),
            headline_tag="保持运行",
            state_changed_expected=False,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # Rule 4: Within [min, max) window (or uptime missing)
    if active.usage_gb is not None and standby.usage_gb is not None:
        diff = active.usage_gb - standby.usage_gb
        if diff >= policy.balance_threshold_gb:
            decision = SwitchDecision(
                action=DecisionAction.SWITCH,
                target_on_key=standby.config.key,
                target_off_key=active.config.key,
                protected_keys=(),
                reason=(
                    f"{active.config.name} 已用流量 {active.usage_gb:.2f} GB 领先 "
                    f"{standby.config.name} {standby.usage_gb:.2f} GB 达 {diff:.2f} GB"
                    f"（>= {policy.balance_threshold_gb:g} GB），切换至 {standby.config.name}"
                ),
                headline_tag="已切换",
                state_changed_expected=True,
            )
            return _finalize_decision(decision, cn_state, intl_state, policy)

        if diff < 0:
            detail_reason = (
                f"{active.config.name} 已用流量（{active.usage_gb:.2f} GB）仍落后 "
                f"{standby.config.name}（{standby.usage_gb:.2f} GB）{-diff:.2f} GB，继续运行追平流量"
            )
        else:
            detail_reason = (
                f"{active.config.name} 与 {standby.config.name} 流量差值仅 {diff:.2f} GB"
                f"（< 均衡阈值 {policy.balance_threshold_gb:g} GB），继续保持当前节点运行"
            )

        decision = SwitchDecision(
            action=DecisionAction.HOLD,
            target_on_key=active.config.key,
            target_off_key=standby.config.key,
            protected_keys=(),
            reason=detail_reason,
            headline_tag="保持运行",
            state_changed_expected=False,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # Usage missing in [min, max) or uptime missing
    if uptime is not None:
        decision = SwitchDecision(
            action=DecisionAction.HOLD,
            target_on_key=active.config.key,
            target_off_key=standby.config.key,
            protected_keys=(),
            reason=(
                f"部分节点流量数据缺失，{active.config.name} 已运行 {format_duration(uptime)}，"
                f"继续保持运行并等待达到 {policy.max_run_hours:g}h 上限"
            ),
            headline_tag="保持运行",
            state_changed_expected=False,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    # Both usage and uptime missing -> parity fallback
    parity_key = _parity_target_key(now, policy)
    if parity_key == standby.config.key:
        decision = SwitchDecision(
            action=DecisionAction.SWITCH,
            target_on_key=standby.config.key,
            target_off_key=active.config.key,
            protected_keys=(),
            reason=(
                f"流量与运行时长数据均缺失，按时间窗口奇偶兜底策略切换至 {standby.config.name}"
            ),
            headline_tag="已切换",
            state_changed_expected=True,
        )
        return _finalize_decision(decision, cn_state, intl_state, policy)

    decision = SwitchDecision(
        action=DecisionAction.HOLD,
        target_on_key=active.config.key,
        target_off_key=standby.config.key,
        protected_keys=(),
        reason=(
            f"流量与运行时长数据均缺失，按时间窗口奇偶兜底策略保持 {active.config.name} 运行"
        ),
        headline_tag="保持运行",
        state_changed_expected=False,
    )
    return _finalize_decision(decision, cn_state, intl_state, policy)
