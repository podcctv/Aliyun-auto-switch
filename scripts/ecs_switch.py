"""Aliyun ECS 流量均衡交替开关机主控脚本与 CLI 入口。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts import aliyun_client, notifier  # noqa: E402
from scripts.models import (  # noqa: E402
    DecisionAction,
    ExecutionReport,
    InstanceConfig,
    InstanceSnapshot,
    NodeState,
    PolicyConfig,
    RuntimeConfig,
    SecurityGroupRuleStatus,
    SwitchDecision,
    compute_uptime_seconds,
    format_usage_gb,
    parse_args,
    parse_usage_gb,
    pick_value,
    validate_access_key,
    validate_policy_config,
)
from scripts.notifier import (  # noqa: E402
    build_progress_bar,
    format_error_message,
    format_report_message,
    send_telegram,
)
from scripts.strategy import build_balance_summary, decide_action  # noqa: E402

__all__ = [
    "DecisionAction",
    "ExecutionReport",
    "InstanceConfig",
    "InstanceSnapshot",
    "NodeState",
    "PolicyConfig",
    "ReportedExecutionError",
    "RuntimeConfig",
    "SecurityGroupRuleStatus",
    "SwitchDecision",
    "build_balance_summary",
    "build_progress_bar",
    "compute_uptime_seconds",
    "decide_action",
    "format_error_message",
    "format_report_message",
    "format_usage_gb",
    "main",
    "parse_args",
    "parse_usage_gb",
    "send_telegram",
    "validate_access_key",
    "validate_policy_config",
]


class ReportedExecutionError(RuntimeError):
    """表示执行异常已完成日志打印、Step Summary 写入及 Telegram 报告推送。"""


def _build_node_state(
    cfg: InstanceConfig,
    snapshot: InstanceSnapshot,
    usage_gb: float | None,
    usage_source: str,
    usage_error: str,
    now: datetime,
    traffic_limit_gb: float,
) -> NodeState:
    uptime_seconds = (
        compute_uptime_seconds(snapshot.start_time, now)
        if snapshot.status == "Running"
        else None
    )
    over_limit = usage_gb is not None and usage_gb >= traffic_limit_gb
    return NodeState(
        config=cfg,
        snapshot=snapshot,
        usage_gb=usage_gb,
        usage_source=usage_source,
        usage_error=usage_error,
        uptime_seconds=uptime_seconds,
        over_limit=over_limit,
    )


def _normalize_sg_status(
    raw_status: object,
    sg_id: str,
    expected_mode: str,
) -> SecurityGroupRuleStatus:
    if isinstance(raw_status, SecurityGroupRuleStatus):
        return raw_status
    raw_id = getattr(raw_status, "security_group_id", None)
    raw_ready = getattr(raw_status, "ready", True)
    raw_mode = getattr(raw_status, "mode", None)
    raw_detail = getattr(raw_status, "detail", None)
    return SecurityGroupRuleStatus(
        security_group_id=raw_id if isinstance(raw_id, str) and raw_id else sg_id,
        ready=raw_ready if isinstance(raw_ready, bool) else True,
        mode=raw_mode if isinstance(raw_mode, str) and raw_mode else expected_mode,
        detail=raw_detail if isinstance(raw_detail, str) else "READY",
    )


def _ensure_sg(
    key: str,
    cfg: InstanceConfig,
    snapshot: InstanceSnapshot,
    expected_mode: str,
    sg_statuses: dict[str, SecurityGroupRuleStatus],
    action_logs: list[str],
    warnings: list[str],
) -> None:
    if not snapshot.security_group_ids:
        action_logs.append(f"ℹ️ 安全组: {cfg.name} ({cfg.short_label}) 未绑定安全组，跳过规则检查")
        return

    fn = (
        aliyun_client.ensure_security_group_access
        if expected_mode == "OPEN"
        else aliyun_client.ensure_security_group_protection
    )
    last_status: SecurityGroupRuleStatus | None = None
    failed_status: SecurityGroupRuleStatus | None = None

    for sg_id in snapshot.security_group_ids:
        status_obj = _normalize_sg_status(fn(cfg, sg_id), sg_id, expected_mode)
        last_status = status_obj
        if status_obj.ready:
            label = "已放行访问" if expected_mode == "OPEN" else "已启用超额保护"
            action_logs.append(
                f"🛡️ 安全组: {cfg.name} ({status_obj.security_group_id}) {label} [{status_obj.mode}]"
            )
        else:
            failed_status = status_obj
            label = "放行失败" if expected_mode == "OPEN" else "超额保护失败"
            detail = status_obj.detail or "未知错误"
            action_logs.append(
                f"⚠️ 安全组: {cfg.name} ({status_obj.security_group_id}) {label} [{detail}]"
            )
            warnings.append(f"{cfg.name} 安全组 {status_obj.security_group_id} {label}: {detail}")

    if failed_status is not None:
        sg_statuses[key] = failed_status
    elif last_status is not None:
        sg_statuses[key] = last_status


def _log_dry_run_plan(
    decision: SwitchDecision,
    cfgs: dict[str, InstanceConfig],
    snapshots: dict[str, InstanceSnapshot],
    sg_statuses: dict[str, SecurityGroupRuleStatus],
    action_logs: list[str],
) -> None:
    for key in ("cn", "intl"):
        sg_ids = snapshots[key].security_group_ids
        if sg_ids:
            sg_statuses[key] = SecurityGroupRuleStatus(
                sg_ids[0],
                ready=True,
                mode="DRY_RUN",
                detail="SKIPPED",
            )

    if decision.action == DecisionAction.DUAL_SHUTDOWN:
        action_logs.append("🧪 [演练] 计划双机熔断：保护安全组并关闭国内站与国际站，跳过真实 API 调用")
    elif decision.action == DecisionAction.SINGLE_SURVIVOR:
        on_name = cfgs[decision.target_on_key].name if decision.target_on_key else "-"
        off_name = cfgs[decision.target_off_key].name if decision.target_off_key else "-"
        action_logs.append(
            f"🧪 [演练] 计划单节点保活：保持/启动并放行 {on_name}，保护并关闭 {off_name}，跳过真实 API 调用"
        )
    elif decision.action == DecisionAction.SWITCH:
        on_name = cfgs[decision.target_on_key].name if decision.target_on_key else "-"
        off_name = cfgs[decision.target_off_key].name if decision.target_off_key else "-"
        action_logs.append(
            f"🧪 [演练] 计划切换：先启动并放行 {on_name}，再关闭 {off_name}，跳过真实 API 调用"
        )
    elif decision.action == DecisionAction.COLD_START:
        on_name = cfgs[decision.target_on_key].name if decision.target_on_key else "-"
        action_logs.append(
            f"🧪 [演练] 计划冷启动：启动并放行 {on_name}，跳过真实 API 调用"
        )
    elif decision.action == DecisionAction.DUAL_RUNNING_FIX:
        on_name = cfgs[decision.target_on_key].name if decision.target_on_key else "-"
        off_name = cfgs[decision.target_off_key].name if decision.target_off_key else "-"
        action_logs.append(
            f"🧪 [演练] 计划双开纠偏：放行并保留 {on_name}，关闭 {off_name}，跳过真实 API 调用"
        )
    else:
        on_name = cfgs[decision.target_on_key].name if decision.target_on_key else "-"
        action_logs.append(
            f"🧪 [演练] 计划保持运行：继续保持 {on_name} 在线并检查安全组放行，跳过真实 API 调用"
        )


def main(argv: list[str] | None = None) -> ExecutionReport:
    runtime = parse_args(argv)
    cn_cfg, intl_cfg = runtime.cn, runtime.intl

    validate_access_key(cn_cfg)
    validate_access_key(intl_cfg)
    validate_policy_config(runtime.policy)

    cn_client = aliyun_client.create_ecs_client(cn_cfg)
    intl_client = aliyun_client.create_ecs_client(intl_cfg)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))

    cfgs = {"cn": cn_cfg, "intl": intl_cfg}
    clients = {"cn": cn_client, "intl": intl_client}

    cn_snapshot = aliyun_client.get_instance_snapshot(cn_client, cn_cfg)
    intl_snapshot = aliyun_client.get_instance_snapshot(intl_client, intl_cfg)
    snapshots = {"cn": cn_snapshot, "intl": intl_snapshot}
    initial_statuses = {"cn": cn_snapshot.status, "intl": intl_snapshot.status}

    action_logs: list[str] = []

    if not runtime.policy.dry_run:
        for key in ("cn", "intl"):
            snap = snapshots[key]
            if snap.status in {"Starting", "Stopping"}:
                action_logs.append(
                    f"⏳ 等待 {cfgs[key].name} ({cfgs[key].short_label}) 过渡状态 {snap.status} 稳定..."
                )
                stabilized = aliyun_client.wait_for_stable_status(clients[key], cfgs[key], snap.status)
                refreshed = aliyun_client.get_instance_snapshot(clients[key], cfgs[key])
                if not refreshed.status:
                    refreshed.status = stabilized
                snapshots[key] = refreshed
                action_logs.append(
                    f"✅ {cfgs[key].name} ({cfgs[key].short_label}) 状态已稳定为 {snapshots[key].status}"
                )

    fallback_raw_map = {
        "cn": runtime.cn_traffic_usage,
        "intl": runtime.intl_traffic_usage,
    }
    usage_data: dict[str, tuple[float | None, str, str]] = {}
    warnings: list[str] = []
    for key in ("cn", "intl"):
        cfg = cfgs[key]
        res = aliyun_client.get_total_traffic_gb(cfg)
        if res.usage_gb is not None:
            usage_data[key] = (res.usage_gb, res.source or "cdt_api", "")
        else:
            err_msg = (res.error or "").strip() or "未知错误"
            fallback_gb = parse_usage_gb(fallback_raw_map[key])
            if fallback_gb is not None:
                action_logs.append(
                    f"⚠️ {cfg.name} ({cfg.short_label}) CDT 流量查询失败: {err_msg}；"
                    f"已回退环境变量值 {format_usage_gb(fallback_gb, runtime.policy.traffic_limit_gb)}"
                )
                usage_data[key] = (fallback_gb, "env_fallback", err_msg)
            else:
                action_logs.append(
                    f"⚠️ {cfg.name} ({cfg.short_label}) CDT 流量查询失败: {err_msg}；且无可用环境变量回退值"
                )
                warnings.append(f"{cfg.name} CDT 流量查询失败: {err_msg}")
                usage_data[key] = (None, "none", err_msg)

    cn_state = _build_node_state(
        cn_cfg,
        snapshots["cn"],
        *usage_data["cn"],
        now,
        runtime.policy.traffic_limit_gb,
    )
    intl_state = _build_node_state(
        intl_cfg,
        snapshots["intl"],
        *usage_data["intl"],
        now,
        runtime.policy.traffic_limit_gb,
    )

    decision = decide_action(now, cn_state, intl_state, runtime.policy)

    policy = runtime.policy
    action_logs.append(
        f"🔍 策略: 阈值 {policy.traffic_limit_gb:g} GB | 轮换 {policy.min_run_hours:g}~{policy.max_run_hours:g}h | "
        f"均衡差值 {policy.balance_threshold_gb:g} GB | dry_run={policy.dry_run} | force_switch={policy.force_switch}"
    )
    action_logs.append(f"🧠 决策 [{decision.action.value}]: {decision.reason}")
    if decision.balance_summary:
        action_logs.append(f"⚖️ 均衡: {decision.balance_summary}")

    sg_statuses: dict[str, SecurityGroupRuleStatus] = {}
    execution_failed = False
    fallback_kept_active = False

    if policy.dry_run:
        _log_dry_run_plan(decision, cfgs, snapshots, sg_statuses, action_logs)
    elif decision.action == DecisionAction.DUAL_SHUTDOWN:
        for key in ("cn", "intl"):
            cfg = cfgs[key]
            client = clients[key]
            snap = snapshots[key]
            try:
                if snap.security_group_ids:
                    _ensure_sg(key, cfg, snap, "PROTECTED", sg_statuses, action_logs, warnings)
                if snap.status != "Stopped":
                    action_logs.append(f"⚡ 动作: {cfg.name} ({cfg.short_label}) 触发超限保护关机...")
                    aliyun_client.stop_instance(client, cfg)
                    aliyun_client.wait_for_status(client, cfg, "Stopped")
                    action_logs.append(f"✅ 动作: {cfg.name} ({cfg.short_label}) 已关机进入 Stopped")
                else:
                    action_logs.append(f"ℹ️ 动作: {cfg.name} ({cfg.short_label}) 已处于 Stopped 状态")
            except Exception as exc:
                execution_failed = True
                warn_msg = f"双机熔断处理 {cfg.name} 失败: {exc}"
                warnings.append(warn_msg)
                action_logs.append(f"❌ 告警: {warn_msg}")
    elif decision.action == DecisionAction.SINGLE_SURVIVOR:
        on_key = decision.target_on_key
        off_key = decision.target_off_key
        if on_key is None or off_key is None:
            raise RuntimeError(f"决策 {decision.action.value} 缺少目标节点键")
        on_cfg, on_client, on_snap = cfgs[on_key], clients[on_key], snapshots[on_key]
        off_cfg, off_client, off_snap = cfgs[off_key], clients[off_key], snapshots[off_key]

        try:
            if on_snap.status != "Running":
                action_logs.append(f"⚡ 动作: 保活节点 {on_cfg.name} ({on_cfg.short_label}) 未运行 -> 执行开机...")
                aliyun_client.start_instance(on_client, on_cfg)
                aliyun_client.wait_for_status(on_client, on_cfg, "Running")
                action_logs.append(f"✅ 动作: 保活节点 {on_cfg.name} ({on_cfg.short_label}) 已开机进入 Running")
            else:
                action_logs.append(f"ℹ️ 动作: 保活节点 {on_cfg.name} ({on_cfg.short_label}) 已保持 Running")
            _ensure_sg(on_key, on_cfg, on_snap, "OPEN", sg_statuses, action_logs, warnings)
        except Exception as exc:
            execution_failed = True
            warn_msg = f"保活节点 {on_cfg.name} 处理失败: {exc}"
            warnings.append(warn_msg)
            action_logs.append(f"❌ 告警: {warn_msg}")

        try:
            if off_snap.security_group_ids:
                _ensure_sg(off_key, off_cfg, off_snap, "PROTECTED", sg_statuses, action_logs, warnings)
            if off_snap.status != "Stopped":
                action_logs.append(f"⚡ 动作: 超限节点 {off_cfg.name} ({off_cfg.short_label}) 执行保护关机...")
                aliyun_client.stop_instance(off_client, off_cfg)
                aliyun_client.wait_for_status(off_client, off_cfg, "Stopped")
                action_logs.append(f"✅ 动作: 超限节点 {off_cfg.name} ({off_cfg.short_label}) 已关机进入 Stopped")
            else:
                action_logs.append(f"ℹ️ 动作: 超限节点 {off_cfg.name} ({off_cfg.short_label}) 已处于 Stopped 状态")
        except Exception as exc:
            execution_failed = True
            warn_msg = f"超限节点 {off_cfg.name} 保护关机失败: {exc}"
            warnings.append(warn_msg)
            action_logs.append(f"❌ 告警: {warn_msg}")
    elif decision.action == DecisionAction.SWITCH:
        on_key = decision.target_on_key
        off_key = decision.target_off_key
        if on_key is None or off_key is None:
            raise RuntimeError(f"决策 {decision.action.value} 缺少目标节点键")
        on_cfg, on_client, on_snap = cfgs[on_key], clients[on_key], snapshots[on_key]
        off_cfg, off_client, off_snap = cfgs[off_key], clients[off_key], snapshots[off_key]

        start_ok = False
        try:
            if on_snap.status != "Running":
                action_logs.append(f"⚡ 动作: {on_cfg.name} ({on_cfg.short_label}) 未运行 -> 执行开机...")
                aliyun_client.start_instance(on_client, on_cfg)
                aliyun_client.wait_for_status(on_client, on_cfg, "Running")
                action_logs.append(f"✅ 动作: {on_cfg.name} ({on_cfg.short_label}) 已开机进入 Running")
            else:
                action_logs.append(f"ℹ️ 动作: {on_cfg.name} ({on_cfg.short_label}) 已处于 Running 状态")
            start_ok = True
        except Exception as exc:
            fallback_kept_active = True
            execution_failed = True
            warn_msg = f"目标节点 {on_cfg.name} 开机失败（{exc}），已保留 {off_cfg.name} 继续运行避免断服"
            warnings.append(warn_msg)
            action_logs.append(f"⚠️ 告警: {warn_msg}")
            if off_snap.security_group_ids:
                try:
                    _ensure_sg(off_key, off_cfg, off_snap, "OPEN", sg_statuses, action_logs, warnings)
                except Exception as sg_exc:
                    sg_warn = f"保留节点 {off_cfg.name} 安全组放行检查失败: {sg_exc}"
                    warnings.append(sg_warn)
                    action_logs.append(f"⚠️ 告警: {sg_warn}")

        if start_ok:
            sg_open_ok = True
            try:
                _ensure_sg(on_key, on_cfg, on_snap, "OPEN", sg_statuses, action_logs, warnings)
                if on_key in sg_statuses and not sg_statuses[on_key].ready:
                    sg_open_ok = False
            except Exception as exc:
                sg_open_ok = False
                execution_failed = True
                warn_msg = f"新在线节点 {on_cfg.name} 安全组放行失败: {exc}"
                warnings.append(warn_msg)
                action_logs.append(f"❌ 告警: {warn_msg}")

            if not sg_open_ok:
                fallback_kept_active = True
                execution_failed = True
                warn_msg = f"目标节点 {on_cfg.name} 安全组放行未就绪，已保留 {off_cfg.name} 继续运行避免断网"
                warnings.append(warn_msg)
                action_logs.append(f"⚠️ 告警: {warn_msg}")
            else:
                try:
                    if off_snap.status != "Stopped":
                        action_logs.append(f"⚡ 动作: {off_cfg.name} ({off_cfg.short_label}) 运行中 -> 执行关机...")
                        aliyun_client.stop_instance(off_client, off_cfg)
                        aliyun_client.wait_for_status(off_client, off_cfg, "Stopped")
                        action_logs.append(f"✅ 动作: {off_cfg.name} ({off_cfg.short_label}) 已关机进入 Stopped")
                    else:
                        action_logs.append(f"ℹ️ 动作: {off_cfg.name} ({off_cfg.short_label}) 已处于 Stopped 状态")
                except Exception as exc:
                    execution_failed = True
                    warn_msg = f"关闭原节点 {off_cfg.name} 失败: {exc}"
                    warnings.append(warn_msg)
                    action_logs.append(f"❌ 告警: {warn_msg}")
    elif decision.action == DecisionAction.COLD_START:
        on_key = decision.target_on_key
        if on_key is None:
            raise RuntimeError(f"决策 {decision.action.value} 缺少目标节点键")
        on_cfg, on_client, on_snap = cfgs[on_key], clients[on_key], snapshots[on_key]
        try:
            if on_snap.status != "Running":
                action_logs.append(f"🚀 动作: 冷启动 {on_cfg.name} ({on_cfg.short_label})...")
                aliyun_client.start_instance(on_client, on_cfg)
                aliyun_client.wait_for_status(on_client, on_cfg, "Running")
                action_logs.append(f"✅ 动作: {on_cfg.name} ({on_cfg.short_label}) 冷启动成功进入 Running")
            _ensure_sg(on_key, on_cfg, on_snap, "OPEN", sg_statuses, action_logs, warnings)
        except Exception as exc:
            execution_failed = True
            warn_msg = f"冷启动节点 {on_cfg.name} 失败: {exc}"
            warnings.append(warn_msg)
            action_logs.append(f"❌ 告警: {warn_msg}")
    elif decision.action == DecisionAction.DUAL_RUNNING_FIX:
        on_key = decision.target_on_key
        off_key = decision.target_off_key
        if on_key is None or off_key is None:
            raise RuntimeError(f"决策 {decision.action.value} 缺少目标节点键")
        on_cfg, on_snap = cfgs[on_key], snapshots[on_key]
        off_cfg, off_client, off_snap = cfgs[off_key], clients[off_key], snapshots[off_key]
        try:
            _ensure_sg(on_key, on_cfg, on_snap, "OPEN", sg_statuses, action_logs, warnings)
            if off_snap.status != "Stopped":
                action_logs.append(f"🛠️ 动作: 双开纠偏关闭 {off_cfg.name} ({off_cfg.short_label})...")
                aliyun_client.stop_instance(off_client, off_cfg)
                aliyun_client.wait_for_status(off_client, off_cfg, "Stopped")
                action_logs.append(f"✅ 动作: {off_cfg.name} ({off_cfg.short_label}) 已关机进入 Stopped")
        except Exception as exc:
            execution_failed = True
            warn_msg = f"双开纠偏失败: {exc}"
            warnings.append(warn_msg)
            action_logs.append(f"❌ 告警: {warn_msg}")
    else:  # DecisionAction.HOLD
        on_key = decision.target_on_key
        if on_key is None:
            raise RuntimeError(f"决策 {decision.action.value} 缺少目标节点键")
        on_cfg, on_snap = cfgs[on_key], snapshots[on_key]
        try:
            action_logs.append(f"✅ 动作: 保持 {on_cfg.name} ({on_cfg.short_label}) 继续运行")
            if on_snap.security_group_ids:
                _ensure_sg(on_key, on_cfg, on_snap, "OPEN", sg_statuses, action_logs, warnings)
        except Exception as exc:
            execution_failed = True
            warn_msg = f"保持节点 {on_cfg.name} 安全组检查失败: {exc}"
            warnings.append(warn_msg)
            action_logs.append(f"❌ 告警: {warn_msg}")

    final_snapshots: dict[str, InstanceSnapshot] = {}
    for key in ("cn", "intl"):
        try:
            final_snapshots[key] = aliyun_client.get_instance_snapshot(clients[key], cfgs[key])
        except Exception as exc:
            final_snapshots[key] = snapshots[key]
            action_logs.append(
                f"⚠️ 读取 {cfgs[key].name} ({cfgs[key].short_label}) 最终快照失败，沿用前序快照: {exc}"
            )

    if not policy.dry_run:
        ip_check_keys: list[str] = []
        if fallback_kept_active and decision.target_off_key:
            ip_check_keys.append(decision.target_off_key)
        elif decision.target_on_key:
            ip_check_keys.append(decision.target_on_key)

        for key in ip_check_keys:
            snap = final_snapshots[key]
            if snap.status == "Running" and not snap.public_ip:
                try:
                    ip = aliyun_client.wait_for_public_ip(clients[key], cfgs[key])
                except Exception as exc:
                    ip = ""
                    action_logs.append(f"⚠️ {cfgs[key].name} 等待公网 IP 异常: {exc}")
                if ip:
                    snap.public_ip = ip
                    action_logs.append(f"🌐 {cfgs[key].name} 公网 IP 获取成功: {ip}")
                else:
                    action_logs.append(f"⏳ {cfgs[key].name} 公网 IP 仍未分配")

    final_cn = _build_node_state(
        cn_cfg,
        final_snapshots["cn"],
        *usage_data["cn"],
        now,
        policy.traffic_limit_gb,
    )
    final_intl = _build_node_state(
        intl_cfg,
        final_snapshots["intl"],
        *usage_data["intl"],
        now,
        policy.traffic_limit_gb,
    )
    final_states = {"cn": final_cn, "intl": final_intl}

    state_changed = (
        final_cn.snapshot.status != initial_statuses["cn"]
        or final_intl.snapshot.status != initial_statuses["intl"]
    )

    if policy.dry_run:
        success = not execution_failed
    elif decision.action == DecisionAction.DUAL_SHUTDOWN:
        success = (
            final_cn.snapshot.status == "Stopped"
            and final_intl.snapshot.status == "Stopped"
            and not execution_failed
        )
    else:
        assert decision.target_on_key is not None and decision.target_off_key is not None
        on_final = final_states[decision.target_on_key]
        off_final = final_states[decision.target_off_key]
        success = (
            on_final.snapshot.status == "Running"
            and off_final.snapshot.status == "Stopped"
            and not execution_failed
            and not fallback_kept_active
        )

    action_logs.append(
        f"{'✅' if success else '❌'} 结果: "
        f"CN={final_cn.snapshot.status or 'Unknown'} | "
        f"INTL={final_intl.snapshot.status or 'Unknown'} | "
        f"state_changed={state_changed}"
    )

    warning_text = "；".join(dict.fromkeys(w for w in warnings if w))
    report = ExecutionReport(
        now=now,
        decision=decision,
        policy=policy,
        cn_state=final_cn,
        intl_state=final_intl,
        sg_statuses=sg_statuses,
        action_logs=action_logs,
        success=success,
        state_changed=state_changed,
        fallback_kept_active=fallback_kept_active,
        warning=warning_text,
    )

    print(notifier.format_console_log(report))
    notifier.write_step_summary(report)

    should_send, disable_notification = notifier.should_send_notification(report)
    if should_send:
        message = notifier.format_report_message(report)
        notifier.send_telegram(
            runtime.tg_bot_token,
            runtime.tg_chat_id,
            message,
            disable_notification=disable_notification,
        )

    if not success:
        raise ReportedExecutionError(warning_text or "最终状态不符合预期")

    return report


def _send_best_effort_error_alert(error_text: str, stage: str) -> None:
    tg_token = pick_value(None, "TG_BOT_TOKEN")
    tg_chat_id = pick_value(None, "TG_CHAT_ID")
    if not tg_token or not tg_chat_id:
        return
    try:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        message = notifier.format_error_message(now, error_text, stage=stage)
        notifier.send_telegram(tg_token, tg_chat_id, message)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except ReportedExecutionError as exc:
        raise RuntimeError(str(exc)) from exc
    except aliyun_client.ClientException as exc:
        message = f"{getattr(exc, 'code', '') or ''} {getattr(exc, 'message', '') or ''} {exc}"
        if "InvalidCredentials" in message:
            error_text = (
                "ECS 自动轮换失败: AccessKey 无效。请检查 CN_* / INTL_* 的 AK/SK 是否为真实值，"
                "并确认没有包含额外空格、换行或引号。"
            )
        else:
            error_text = f"ECS 自动轮换失败: {exc}"
        _send_best_effort_error_alert(error_text, stage="Aliyun API")
        raise RuntimeError(error_text) from exc
    except Exception as exc:
        error_text = f"ECS 自动轮换失败: {exc}"
        _send_best_effort_error_alert(error_text, stage="运行时异常")
        raise RuntimeError(error_text) from exc
