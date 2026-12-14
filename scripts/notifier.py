"""Telegram HTML 通知、GitHub Actions Step Summary 与控制台日志格式化模块。"""

from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
import time
import urllib.error
import urllib.request

try:
    import requests
except ImportError:
    requests = None

from scripts.models import (
    DecisionAction,
    ExecutionReport,
    NodeState,
    PolicyConfig,
    SecurityGroupRuleStatus,
    format_duration,
)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096

_ACTION_HEADERS: dict[DecisionAction, tuple[str, str]] = {
    DecisionAction.SWITCH: ("🔄", "ECS 流量均衡切换"),
    DecisionAction.HOLD: ("✅", "ECS 巡检 · 保持运行"),
    DecisionAction.COLD_START: ("🚀", "ECS 节点冷启动"),
    DecisionAction.DUAL_RUNNING_FIX: ("🛠️", "ECS 双开纠偏"),
    DecisionAction.SINGLE_SURVIVOR: ("⚠️", "ECS 单节点超额保活"),
    DecisionAction.DUAL_SHUTDOWN: ("🚨", "ECS 双机超限 · 全部关机"),
}


def _esc(val: object) -> str:
    """转义 Telegram HTML 动态文本，防止 `<` / `>` / `&` 破坏格式。"""
    return html.escape(str(val), quote=False)


def _truncate_raw(text: str, max_chars: int) -> str:
    """在 HTML 转义前安全截断原始文本，避免破坏实体或标签。"""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return f"{text[: max_chars - 1]}…"


def build_progress_bar(usage_gb: float | None, limit_gb: float, width: int = 10) -> str:
    """构建 Unicode 流量进度条（▰ 已用 / ▱ 剩余）。"""
    if width <= 0:
        return ""
    if usage_gb is None or limit_gb <= 0:
        return "▱" * width
    ratio = max(0.0, min(1.0, float(usage_gb) / float(limit_gb)))
    filled = min(width, max(0, int(ratio * width)))
    return "▰" * filled + "▱" * (width - filled)


def _is_node_over_limit(node: NodeState, policy: PolicyConfig) -> bool:
    if node.over_limit:
        return True
    if node.usage_gb is not None and policy.traffic_limit_gb > 0:
        return node.usage_gb >= policy.traffic_limit_gb
    return False


def _resolve_sg_status(
    node: NodeState,
    sg_statuses: dict[str, SecurityGroupRuleStatus],
) -> tuple[str, SecurityGroupRuleStatus | None]:
    sg_status = sg_statuses.get(node.config.key)
    if sg_status is None:
        for sg_id in node.snapshot.security_group_ids:
            if sg_id in sg_statuses:
                sg_status = sg_statuses[sg_id]
                break

    if sg_status is not None and sg_status.security_group_id:
        sg_id = sg_status.security_group_id
    elif node.snapshot.security_group_ids:
        sg_id = node.snapshot.security_group_ids[0]
    else:
        sg_id = "未配置"
    return sg_id, sg_status


def _format_sg_badge_html(sg_status: SecurityGroupRuleStatus | None) -> str:
    if sg_status is None:
        return "⚪ 未检查"
    if not sg_status.ready:
        detail = sg_status.detail.strip()
        if detail:
            return f"⚠️ 异常 ({_esc(_truncate_raw(detail, 48))})"
        return "⚠️ 异常"
    mode = (sg_status.mode or "").strip().upper()
    if mode == "PROTECTED":
        return "🔒 阻断"
    if mode == "OPEN":
        return "🟢 放行"
    return f"ℹ️ {_esc(sg_status.mode or 'UNKNOWN')}"


def _format_sg_badge_plain(sg_status: SecurityGroupRuleStatus | None) -> str:
    if sg_status is None:
        return "⚪ 未检查"
    if not sg_status.ready:
        detail = sg_status.detail.strip()
        if detail:
            return f"⚠️ 异常 ({_truncate_raw(detail, 48)})"
        return "⚠️ 异常"
    mode = (sg_status.mode or "").strip().upper()
    if mode == "PROTECTED":
        return "🔒 阻断"
    if mode == "OPEN":
        return "🟢 放行"
    return f"ℹ️ {sg_status.mode or 'UNKNOWN'}"


def _format_header_parts(report: ExecutionReport) -> tuple[str, str]:
    if not report.success:
        return "❌", "ECS 自动轮换异常"
    return _ACTION_HEADERS.get(report.decision.action, ("ℹ️", "ECS 状态报告"))


def _format_node_status_text(node: NodeState, is_over: bool) -> str:
    status = (node.snapshot.status or "").strip()
    if status == "Running":
        return "运行中"
    if status == "Stopped":
        return "超限停机" if is_over else "已关机"
    if status == "Starting":
        return "开机中"
    if status == "Stopping":
        return "关机中"
    if status:
        return _esc(status)
    return "未知"


def _format_node_html_lines(
    node: NodeState,
    policy: PolicyConfig,
    action: DecisionAction,
) -> list[str]:
    status = (node.snapshot.status or "").strip()
    is_over = _is_node_over_limit(node, policy)
    if status == "Running":
        icon = "🟢"
    elif is_over:
        icon = "🔴"
    else:
        icon = "⚫"

    status_text = _format_node_status_text(node, is_over)
    uptime_badge = ""
    if status == "Running":
        uptime_str = _esc(format_duration(node.uptime_seconds))
        if action == DecisionAction.SINGLE_SURVIVOR:
            uptime_badge = f" <i>(保活 · {uptime_str})</i>"
        else:
            uptime_badge = f" <i>(已运行 {uptime_str} / {policy.max_run_hours:g}h)</i>"

    line1 = f"{icon} <b>{_esc(node.config.name)}</b> · {status_text}{uptime_badge}"

    if node.usage_gb is None:
        bar = build_progress_bar(None, policy.traffic_limit_gb)
        err = node.usage_error.strip()
        error_hint = f"：{_esc(_truncate_raw(err, 90))}" if err else ""
        line2 = f"{bar}  <b>N/A</b>"
        line3 = f"查询失败{error_hint}"
    else:
        bar = build_progress_bar(node.usage_gb, policy.traffic_limit_gb)
        pct = (node.usage_gb / policy.traffic_limit_gb * 100.0) if policy.traffic_limit_gb > 0 else 0.0
        usage_str = f"{node.usage_gb:.2f}"
        if node.usage_gb < policy.traffic_limit_gb:
            remain_or_over_str = f"剩余 {policy.traffic_limit_gb - node.usage_gb:.2f} GB"
        else:
            over_gb = node.usage_gb - policy.traffic_limit_gb
            remain_or_over_str = f"超限 +{over_gb:.2f} GB" if over_gb > 0 else "已达阈值"
        line2 = f"{bar}  <b>{pct:.1f}%</b>"
        line3 = f"已用 <b>{usage_str}</b> / {policy.traffic_limit_gb:g} GB · {remain_or_over_str}"

    return [line1, line2, line3]


def _resolve_balance_summary(report: ExecutionReport) -> str:
    summary = report.decision.balance_summary.strip()
    if summary:
        return summary
    cn_usage = report.cn_state.usage_gb
    intl_usage = report.intl_state.usage_gb
    if cn_usage is not None and intl_usage is not None:
        diff = cn_usage - intl_usage
        if abs(diff) < 1e-6:
            return "双节点流量基本持平"
        if diff > 0:
            return f"{report.cn_state.config.name}比{report.intl_state.config.name}多 {diff:.2f} GB"
        return f"{report.intl_state.config.name}比{report.cn_state.config.name}多 {abs(diff):.2f} GB"
    return report.decision.reason.strip()


def _resolve_traffic_note_html(report: ExecutionReport) -> str:
    policy = report.policy
    action = report.decision.action
    nodes_by_key = {
        report.cn_state.config.key: report.cn_state,
        report.intl_state.config.key: report.intl_state,
    }

    if action == DecisionAction.DUAL_SHUTDOWN:
        return f"🛑 双机均已达 {policy.traffic_limit_gb:g} GB 阈值，待下个计费周期清零后自动恢复"

    if action == DecisionAction.SINGLE_SURVIVOR:
        survivor = nodes_by_key.get(report.decision.target_on_key or "")
        if survivor is not None:
            return f"💡 {_esc(survivor.config.name)}将持续在线，直至达到 {policy.traffic_limit_gb:g} GB 阈值"

    cn_usage = report.cn_state.usage_gb
    intl_usage = report.intl_state.usage_gb
    if cn_usage is not None and intl_usage is not None:
        diff = abs(cn_usage - intl_usage)
        if diff < 1e-6:
            return f"⚖️ 双节点流量持平（各 {cn_usage:.2f} GB）"
        leader = report.cn_state if cn_usage > intl_usage else report.intl_state
        trailer = report.intl_state if cn_usage > intl_usage else report.cn_state
        if action == DecisionAction.SWITCH and report.decision.target_on_key == trailer.config.key:
            return f"⚖️ {_esc(leader.config.name)}领先 {diff:.2f} GB，已切至{_esc(trailer.config.name)}"
        if action == DecisionAction.HOLD and report.decision.target_on_key == trailer.config.key:
            return f"⚖️ {_esc(trailer.config.name)}落后 {diff:.2f} GB，继续运行追平"
        return f"⚖️ 差值 {diff:.2f} GB（{_esc(leader.config.name)}领先 · 阈值 {policy.balance_threshold_gb:g} GB）"

    summary = _resolve_balance_summary(report)
    return f"⚖️ {_esc(_truncate_raw(summary, 140))}" if summary else ""


def _prepare_telegram_logs(action_logs: list[str], fallback_reason: str) -> list[str]:
    """提炼供 Telegram 折叠区展示的精简日志（过滤策略参数噪音与冗长前缀）。"""
    raw_logs = [str(item).strip() for item in action_logs if str(item).strip()]
    if not raw_logs:
        return [fallback_reason.strip() or "无执行记录"]

    cleaned: list[str] = []
    for line in raw_logs:
        if line.startswith("🔍 策略:") or line.startswith("⚖️ 均衡:"):
            continue
        formatted = re.sub(r"^🧠\s*决策\s*\[[^\]]+\]:\s*", "🧠 ", line)
        formatted = re.sub(r"^(⚡|✅|ℹ️)\s*动作:\s*", r"\1 ", formatted)
        formatted = re.sub(r"^🛡️\s*安全组:\s*", "🛡️ ", formatted)
        cleaned.append(formatted)

    return cleaned if cleaned else raw_logs


def _fit_escaped_single_line(prefix_num: str, raw_line: str, max_len: int) -> str:
    """在保证 HTML 转义合法的前提下，二分截断单条日志使其不超过 max_len。"""
    full = f"{prefix_num}{_esc(raw_line)}"
    if len(full) <= max_len:
        return full
    if max_len <= len(prefix_num):
        return ""
    budget = max_len - len(prefix_num)
    if budget <= 1:
        return f"{prefix_num}…"[0:max_len]

    lo, hi = 0, len(raw_line)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate_raw = _truncate_raw(raw_line, mid) if mid < len(raw_line) else raw_line
        escaped = _esc(candidate_raw)
        if len(escaped) <= budget:
            best = escaped
            lo = mid + 1
        else:
            hi = mid - 1
    return f"{prefix_num}{best}"


def _build_expandable_logs_block(
    action_logs: list[str],
    fallback_reason: str,
    max_len: int,
) -> str:
    raw_logs = _prepare_telegram_logs(action_logs, fallback_reason)

    open_tag = "<blockquote expandable>📝 <b>执行记录</b>\n"
    close_tag = "\n</blockquote>"
    overhead = len(open_tag) + len(close_tag)

    if max_len <= overhead:
        return ""

    escaped_lines = [f"{idx}. {_esc(line)}" for idx, line in enumerate(raw_logs, start=1)]
    full_body = "\n".join(escaped_lines)
    if overhead + len(full_body) <= max_len:
        return f"{open_tag}{full_body}{close_tag}"

    content_budget = max_len - overhead
    if content_budget < 24:
        short_notice = _truncate_raw("… (日志过长已省略)", content_budget)
        return f"{open_tag}{_esc(short_notice)}{close_tag}"

    # 优先保留前部记录与最后一条终态记录
    total = len(raw_logs)
    if total == 1:
        single = _fit_escaped_single_line("1. ", raw_logs[0], content_budget)
        return f"{open_tag}{single}{close_tag}"

    last_idx = total
    last_line_full = escaped_lines[-1]
    max_tail_budget = max(20, content_budget // 2)
    tail_line = (
        last_line_full
        if len(last_line_full) <= max_tail_budget
        else _fit_escaped_single_line(f"{last_idx}. ", raw_logs[-1], max_tail_budget)
    )

    kept_head: list[str] = []
    for idx in range(total - 1):
        candidate = escaped_lines[idx]
        omitted_count = (total - 1) - (idx + 1)
        marker = f"… (已省略 {omitted_count} 条记录)" if omitted_count > 0 else ""
        projected_lines = kept_head + [candidate]
        if marker:
            projected_lines.append(marker)
        if tail_line:
            projected_lines.append(tail_line)
        projected_len = sum(len(x) for x in projected_lines) + (len(projected_lines) - 1)
        if projected_len <= content_budget:
            kept_head.append(candidate)
        else:
            break

    if not kept_head:
        omitted_count = total - 1
        marker = f"… (已省略 {omitted_count} 条前序记录)"
        if tail_line and len(marker) + 1 + len(tail_line) <= content_budget:
            body_lines = [marker, tail_line]
        elif tail_line and len(tail_line) <= content_budget:
            body_lines = [tail_line]
        else:
            body_lines = [_fit_escaped_single_line("1. ", raw_logs[0], content_budget)]
    else:
        omitted_count = (total - 1) - len(kept_head)
        body_lines = list(kept_head)
        if omitted_count > 0:
            body_lines.append(f"… (已省略 {omitted_count} 条记录)")
        if tail_line:
            body_lines.append(tail_line)

    body_text = "\n".join(body_lines)
    return f"{open_tag}{body_text}{close_tag}"


def format_report_message(report: ExecutionReport) -> str:
    """构建移动端友好的 Telegram HTML 执行报告。"""
    policy = report.policy
    icon, title = _format_header_parts(report)
    if policy.dry_run:
        header = f"🧪 <b>演练模式 · {icon} {_esc(title)}</b>"
    else:
        header = f"{icon} <b>{_esc(title)}</b>"

    meta_parts = [
        f"{report.now:%Y-%m-%d %H:%M} CST",
        f"阈值 {policy.traffic_limit_gb:g} GB",
        f"轮换 {policy.min_run_hours:g}~{policy.max_run_hours:g}h",
    ]
    if policy.force_switch:
        meta_parts.append("⚡ 强制切换")
    meta_line = f"🕒 <i>{' · '.join(meta_parts)}</i>"

    sections: list[str] = [f"{header}\n{meta_line}"]

    if report.warning or report.fallback_kept_active:
        warning_text = report.warning.strip() or "目标节点开机失败，已自动保留原运行节点继续服务"
        sections.append(f"⚠️ <b>告警：</b>{_esc(_truncate_raw(warning_text, 250))}")

    traffic_blocks = [
        "\n".join(_format_node_html_lines(report.cn_state, policy, report.decision.action)),
        "\n".join(_format_node_html_lines(report.intl_state, policy, report.decision.action)),
    ]
    traffic_section_lines = ["📊 <b>流量监控</b>", "\n\n".join(traffic_blocks)]
    traffic_note = _resolve_traffic_note_html(report)
    if traffic_note:
        traffic_section_lines.append(traffic_note)
    sections.append("\n".join(traffic_section_lines))

    nodes = [report.cn_state, report.intl_state]
    running_nodes = [n for n in nodes if (n.snapshot.status or "").strip() == "Running"]

    if report.decision.action == DecisionAction.DUAL_SHUTDOWN or not running_nodes:
        sg_blocks: list[str] = []
        for node in nodes:
            sg_id, sg_status = _resolve_sg_status(node, report.sg_statuses)
            badge = _format_sg_badge_html(sg_status)
            sg_blocks.append(
                "\n".join(
                    [
                        f"▸ <b>{_esc(node.config.name)}</b>  <i>{_esc(node.config.region_id)}</i>",
                        f"  • 实例 ID：<code>{_esc(node.config.instance_id)}</code>",
                        f"  • 安全组：<code>{_esc(sg_id)}</code>（{badge}）",
                    ]
                )
            )
        sections.append("🔒 <b>安全组保护状态</b>\n\n" + "\n\n".join(sg_blocks))
    else:
        if report.decision.target_on_key:
            running_nodes.sort(key=lambda n: n.config.key != report.decision.target_on_key)
        detail_blocks: list[str] = []
        for active in running_nodes:
            sg_id, sg_status = _resolve_sg_status(active, report.sg_statuses)
            badge = _format_sg_badge_html(sg_status)
            ip_text = active.snapshot.public_ip.strip() if active.snapshot.public_ip else ""
            detail_blocks.append(
                "\n".join(
                    [
                        f"🖥️ <b>在线节点 · {_esc(active.config.name)}</b>  <i>{_esc(active.config.region_id)}</i>",
                        f"• 公网 IP：<code>{_esc(ip_text or '待分配')}</code>",
                        f"• 实例 ID：<code>{_esc(active.config.instance_id)}</code>",
                        f"• 安全组：<code>{_esc(sg_id)}</code>（{badge}）",
                    ]
                )
            )

        node_by_key = {n.config.key: n for n in nodes}
        for key in report.decision.protected_keys:
            off_node = node_by_key.get(key)
            if off_node is None:
                continue
            off_sg, off_sg_status = _resolve_sg_status(off_node, report.sg_statuses)
            off_badge = _format_sg_badge_html(off_sg_status)
            detail_blocks.append(
                "\n".join(
                    [
                        f"🛡️ <b>熔断保护 · {_esc(off_node.config.name)}</b>  <i>{_esc(off_node.config.region_id)}</i>",
                        f"• 实例 ID：<code>{_esc(off_node.config.instance_id)}</code>",
                        f"• 安全组：<code>{_esc(off_sg)}</code>（{off_badge}）",
                    ]
                )
            )

        sections.append("\n\n".join(detail_blocks))

    prefix = "\n\n".join(sections)
    if len(prefix) > TELEGRAM_MAX_MESSAGE_LENGTH:
        plain_prefix = _strip_html_tags(prefix)
        lo, hi = 0, len(plain_prefix)
        best = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _truncate_raw(plain_prefix, mid) if mid < len(plain_prefix) else plain_prefix
            escaped = _esc(candidate)
            if len(escaped) <= TELEGRAM_MAX_MESSAGE_LENGTH:
                best = escaped
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    remaining_budget = TELEGRAM_MAX_MESSAGE_LENGTH - len(prefix) - 2
    logs_block = _build_expandable_logs_block(
        report.action_logs,
        report.decision.reason,
        remaining_budget,
    )
    if logs_block:
        return f"{prefix}\n\n{logs_block}"
    return prefix


def format_error_message(now: datetime, error_text: str, stage: str = "") -> str:
    """构建简洁的 Telegram HTML 异常告警消息。"""
    lines = [
        "❌ <b>Aliyun ECS 自动轮换执行异常</b>",
        f"🕒 <code>{now:%Y-%m-%d %H:%M:%S} CST</code>",
    ]
    stage_clean = stage.strip()
    if stage_clean:
        lines.append(f"📍 <b>异常阶段：</b><code>{_esc(_truncate_raw(stage_clean, 120))}</code>")

    raw_error = error_text.strip() or "未知异常"
    prefix = "\n".join(lines) + "\n\n💥 <b>错误信息：</b>\n<pre>"
    suffix = "</pre>"
    max_raw_budget = max(64, TELEGRAM_MAX_MESSAGE_LENGTH - len(prefix) - len(suffix))

    # 二分确保转义后的异常文本严格落在 Telegram 4096 限制内
    lo, hi = 0, len(raw_error)
    best_escaped = _esc(_truncate_raw(raw_error, min(len(raw_error), max_raw_budget)))
    if len(best_escaped) > max_raw_budget:
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _truncate_raw(raw_error, mid) if mid < len(raw_error) else raw_error
            escaped = _esc(candidate)
            if len(escaped) <= max_raw_budget:
                best_escaped = escaped
                lo = mid + 1
            else:
                hi = mid - 1

    return f"{prefix}{best_escaped}{suffix}"


def should_send_notification(report: ExecutionReport) -> tuple[bool, bool]:
    """返回 `(should_send, disable_notification)`。"""
    if (
        not report.success
        or bool(report.warning)
        or report.policy.dry_run
        or report.policy.force_switch
    ):
        should_send = True
    elif (report.policy.tg_notify_mode or "always").strip().lower() == "changes_only":
        should_send = bool(report.state_changed)
    else:
        should_send = True

    disable_notification = bool(
        report.policy.tg_silent_hold
        and report.success
        and not report.state_changed
        and not report.warning
    )
    return should_send, disable_notification


def _extract_status_from_exception(exc: Exception) -> int | None:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
    return None


def _post_telegram_payload(
    url: str,
    payload: dict[str, object],
    timeout: float = 15.0,
) -> tuple[int, str]:
    if requests is not None:
        try:
            resp = requests.post(url, json=payload, timeout=timeout)
        except Exception as exc:
            status = _extract_status_from_exception(exc)
            if status is not None:
                return status, str(exc)
            raise

        status_code = getattr(resp, "status_code", None)
        body = getattr(resp, "text", "")
        if isinstance(status_code, int):
            if 200 <= status_code < 300:
                raise_for_status = getattr(resp, "raise_for_status", None)
                if callable(raise_for_status):
                    try:
                        raise_for_status()
                    except Exception as exc:
                        exc_status = _extract_status_from_exception(exc)
                        if exc_status is not None:
                            return exc_status, str(exc)
                        raise
            return status_code, str(body)

        raise_for_status = getattr(resp, "raise_for_status", None)
        if callable(raise_for_status):
            try:
                raise_for_status()
            except Exception as exc:
                exc_status = _extract_status_from_exception(exc)
                if exc_status is not None:
                    return exc_status, str(exc)
                raise
        return 200, str(body)

    encoded = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            raw_body = resp.read()
            if isinstance(raw_body, (bytes, bytearray)):
                body = raw_body.decode("utf-8", errors="replace")
            else:
                body = str(raw_body)
            return (status if isinstance(status, int) else 200), body
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            raw_err = exc.read()
            if isinstance(raw_err, (bytes, bytearray)):
                body = raw_err.decode("utf-8", errors="replace")
            else:
                body = str(raw_err)
        except Exception:
            body = str(exc)
        return int(exc.code), body


def _check_telegram_body_ok(status: int, body: str) -> tuple[int, str]:
    if not (200 <= status < 300) or not body:
        return status, body
    stripped = body.strip()
    if not stripped.startswith("{"):
        return status, body
    try:
        data = json.loads(stripped)
    except Exception:
        return status, body
    if isinstance(data, dict) and data.get("ok") is False:
        err_code = data.get("error_code")
        desc = str(data.get("description") or body)
        return (int(err_code) if isinstance(err_code, int) else 400), desc
    return status, body


def _strip_html_tags(message: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", message))


def send_telegram(
    tg_bot_token: str,
    tg_chat_id: str,
    message: str,
    disable_notification: bool = False,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> None:
    """发送 Telegram HTML 消息，支持 urllib 降级、400 纯文本降级与网络/429/5xx 退避重试。"""
    url = f"https://api.telegram.org/bot{tg_bot_token}/sendMessage"
    attempts = max(1, int(max_retries))
    current_payload: dict[str, object] = {
        "chat_id": tg_chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": disable_notification,
    }
    plain_fallback_used = False
    last_error: Exception | None = None

    for attempt in range(attempts):
        try:
            status, body = _post_telegram_payload(url, current_payload)
            status, body = _check_telegram_body_ok(status, body)
        except Exception as exc:
            last_error = exc
            if attempt < attempts - 1:
                delay = retry_delay * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise RuntimeError(f"Telegram 推送失败: {exc}") from exc

        if 200 <= status < 300:
            return

        if status == 400 and not plain_fallback_used:
            plain_fallback_used = True
            current_payload = {
                "chat_id": tg_chat_id,
                "text": _strip_html_tags(message),
                "disable_web_page_preview": True,
                "disable_notification": disable_notification,
            }
            try:
                fb_status, fb_body = _post_telegram_payload(url, current_payload)
                fb_status, fb_body = _check_telegram_body_ok(fb_status, fb_body)
            except Exception as exc:
                last_error = exc
                if attempt < attempts - 1:
                    delay = retry_delay * (2**attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise RuntimeError(f"Telegram 纯文本降级推送失败: {exc}") from exc

            if 200 <= fb_status < 300:
                return
            if fb_status == 429 or fb_status >= 500:
                last_error = RuntimeError(f"Telegram API 错误 (HTTP {fb_status}): {fb_body}")
                if attempt < attempts - 1:
                    delay = retry_delay * (2**attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise last_error
            raise RuntimeError(f"Telegram API 错误 (HTTP {fb_status}): {fb_body}")

        if status == 429 or status >= 500:
            last_error = RuntimeError(f"Telegram API 错误 (HTTP {status}): {body}")
            if attempt < attempts - 1:
                delay = retry_delay * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise last_error

        raise RuntimeError(f"Telegram API 错误 (HTTP {status}): {body}")

    if last_error is not None:
        raise RuntimeError(f"Telegram 推送失败: {last_error}") from last_error


def _md_cell(val: object) -> str:
    return str(val).replace("|", "\\|").replace("\n", " ").strip()


def format_step_summary(report: ExecutionReport) -> str:
    """生成 GitHub Actions Step Summary Markdown。"""
    policy = report.policy
    icon, title = _format_header_parts(report)
    prefix = "[演练模式] " if policy.dry_run else ""
    outcome = "成功" if report.success else "失败"

    lines = [
        f"## {icon} {prefix}{title}",
        "",
        (
            f"- **时间**: `{report.now:%Y-%m-%d %H:%M:%S} CST` | "
            f"**动作**: `{report.decision.action.value}` | "
            f"**结果**: {outcome} | "
            f"**状态变更**: `{'是' if report.state_changed else '否'}`"
        ),
        (
            f"- **策略参数**: 阈值 `{policy.traffic_limit_gb:g} GB` | "
            f"轮换 `{policy.min_run_hours:g}~{policy.max_run_hours:g}h` | "
            f"均衡差值 `{policy.balance_threshold_gb:g} GB` | "
            f"演练 `{policy.dry_run}` | 强制 `{policy.force_switch}`"
        ),
    ]

    if report.decision.reason:
        lines.append(f"- **决策原因**: {report.decision.reason}")

    balance_summary = _resolve_balance_summary(report)
    if balance_summary:
        lines.append(f"- **流量均衡**: {balance_summary}")

    if report.warning or report.fallback_kept_active:
        warning_text = report.warning.strip() or "目标节点开机失败，已自动保留原运行节点继续服务"
        lines.extend(["", f"> ⚠️ **告警**：{warning_text}"])

    lines.extend(
        [
            "",
            "| 节点 | 地域 | 实例 ID | 状态 | 运行时长 | 已用流量 | 进度 | 公网 IP | 安全组 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )

    for node in (report.cn_state, report.intl_state):
        status = (node.snapshot.status or "").strip() or "Unknown"
        uptime = format_duration(node.uptime_seconds) if status == "Running" else "-"
        bar = build_progress_bar(node.usage_gb, policy.traffic_limit_gb)
        if node.usage_gb is None:
            err = f" ({node.usage_error.strip()})" if node.usage_error and node.usage_error.strip() else ""
            usage_cell = f"N/A{err}"
        else:
            pct = (node.usage_gb / policy.traffic_limit_gb * 100.0) if policy.traffic_limit_gb > 0 else 0.0
            usage_cell = f"{node.usage_gb:.2f} / {policy.traffic_limit_gb:g} GB ({pct:.1f}%)"
        ip_cell = node.snapshot.public_ip.strip() if node.snapshot.public_ip else "-"
        sg_id, sg_status = _resolve_sg_status(node, report.sg_statuses)
        sg_badge = _format_sg_badge_plain(sg_status)
        sg_cell = f"`{_md_cell(sg_id)}` ({_md_cell(sg_badge)})"

        lines.append(
            f"| {_md_cell(node.config.name)} | `{_md_cell(node.config.region_id)}` | "
            f"`{_md_cell(node.config.instance_id)}` | `{_md_cell(status)}` | "
            f"{_md_cell(uptime)} | {_md_cell(usage_cell)} | `{bar}` | "
            f"`{_md_cell(ip_cell)}` | {sg_cell} |"
        )

    lines.extend(["", "### 📝 决策与执行记录", ""])
    logs = [str(item) for item in report.action_logs if str(item).strip()]
    if not logs:
        logs = [report.decision.reason.strip() or "无执行记录"]
    for idx, entry in enumerate(logs, start=1):
        lines.append(f"{idx}. {entry}")

    return "\n".join(lines) + "\n"


def write_step_summary(report: ExecutionReport) -> None:
    """若设置了 GITHUB_STEP_SUMMARY，则将执行摘要追加写入该文件。"""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    parent = os.path.dirname(summary_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    content = format_step_summary(report)
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(content)


def format_console_log(report: ExecutionReport) -> str:
    """生成适合终端 / GitHub Actions 日志输出的可读纯文本摘要。"""
    policy = report.policy
    _, title = _format_header_parts(report)
    status_tag = "SUCCESS" if report.success else "FAILED"
    dry_tag = "[演练] " if policy.dry_run else ""

    lines = [
        f"=== {dry_tag}{title} [{status_tag}] ({report.decision.action.value}) ===",
        (
            f"时间: {report.now:%Y-%m-%d %H:%M:%S} CST | "
            f"阈值: {policy.traffic_limit_gb:g} GB | "
            f"轮换: {policy.min_run_hours:g}~{policy.max_run_hours:g}h | "
            f"状态变更: {report.state_changed}"
        ),
    ]

    if report.warning or report.fallback_kept_active:
        warning_text = report.warning.strip() or "目标节点开机失败，已自动保留原运行节点继续服务"
        lines.append(f"[WARN] {warning_text}")

    for node in (report.cn_state, report.intl_state):
        status = (node.snapshot.status or "").strip() or "Unknown"
        uptime = format_duration(node.uptime_seconds) if status == "Running" else "-"
        bar = build_progress_bar(node.usage_gb, policy.traffic_limit_gb)
        if node.usage_gb is None:
            err = f" ({node.usage_error.strip()})" if node.usage_error and node.usage_error.strip() else ""
            usage_str = f"N/A{err}"
        else:
            pct = (node.usage_gb / policy.traffic_limit_gb * 100.0) if policy.traffic_limit_gb > 0 else 0.0
            usage_str = f"{node.usage_gb:.2f}/{policy.traffic_limit_gb:g}GB ({pct:.1f}%)"
        ip_str = node.snapshot.public_ip.strip() if node.snapshot.public_ip else "待分配"
        sg_id, sg_status = _resolve_sg_status(node, report.sg_statuses)
        sg_badge = _format_sg_badge_plain(sg_status)
        lines.append(
            f"[{node.config.short_label}] {node.config.name} ({node.config.region_id}, {node.config.instance_id}): "
            f"status={status}, uptime={uptime}, usage=[{bar}] {usage_str}, ip={ip_str}, sg={sg_id} ({sg_badge})"
        )

    balance_summary = _resolve_balance_summary(report)
    if balance_summary:
        lines.append(f"均衡: {balance_summary}")
    if report.decision.reason:
        lines.append(f"决策: {report.decision.reason}")

    lines.append("执行记录:")
    logs = [str(item) for item in report.action_logs if str(item).strip()]
    if not logs:
        logs = [report.decision.reason.strip() or "无执行记录"]
    for idx, entry in enumerate(logs, start=1):
        lines.append(f"  {idx}. {entry}")

    return "\n".join(lines)
