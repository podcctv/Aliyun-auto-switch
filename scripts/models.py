from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import math
import os
import re


class DecisionAction(str, Enum):
    SWITCH = "SWITCH"
    HOLD = "HOLD"
    SINGLE_SURVIVOR = "SINGLE_SURVIVOR"
    DUAL_SHUTDOWN = "DUAL_SHUTDOWN"
    COLD_START = "COLD_START"
    DUAL_RUNNING_FIX = "DUAL_RUNNING_FIX"


@dataclass
class InstanceConfig:
    key: str
    name: str
    short_label: str
    access_key_id: str
    access_key_secret: str
    region_id: str
    instance_id: str


@dataclass
class PolicyConfig:
    traffic_limit_gb: float = 180.0
    min_run_hours: float = 1.0
    max_run_hours: float = 6.0
    balance_threshold_gb: float = 0.5
    cron_jitter_minutes: float = 10.0
    force_switch: bool = False
    dry_run: bool = False
    tg_notify_mode: str = "always"
    tg_silent_hold: bool = False


@dataclass
class TrafficCardConfig:
    cdt_name: str = ""
    progress_bar: str = ""
    progress_percent: str = ""
    usage: str = ""
    region_name: str = ""
    expires_at: str = ""
    security_group_status: str = ""


@dataclass
class RuntimeConfig:
    tg_bot_token: str
    tg_chat_id: str
    cn: InstanceConfig
    intl: InstanceConfig
    policy: PolicyConfig
    traffic_card: TrafficCardConfig
    cn_traffic_usage: str = ""
    intl_traffic_usage: str = ""

    @property
    def traffic_limit_gb(self) -> float:
        return self.policy.traffic_limit_gb


@dataclass
class InstanceSnapshot:
    status: str = ""
    instance_name: str = ""
    public_ip: str = ""
    expired_time: str = ""
    start_time: str = ""
    security_group_ids: list[str] = field(default_factory=list)


@dataclass
class SecurityGroupRuleStatus:
    security_group_id: str
    ready: bool
    mode: str = "UNKNOWN"
    detail: str = ""


@dataclass
class TrafficQueryResult:
    usage_gb: float | None
    error: str = ""
    source: str = "none"


@dataclass
class NodeState:
    config: InstanceConfig
    snapshot: InstanceSnapshot
    usage_gb: float | None
    usage_source: str = "none"
    usage_error: str = ""
    uptime_seconds: float | None = None
    over_limit: bool = False


@dataclass
class SwitchDecision:
    action: DecisionAction
    target_on_key: str | None
    target_off_key: str | None
    protected_keys: tuple[str, ...] = ()
    reason: str = ""
    headline_tag: str = ""
    balance_summary: str = ""
    state_changed_expected: bool = False


@dataclass
class ExecutionReport:
    now: datetime
    decision: SwitchDecision
    policy: PolicyConfig
    cn_state: NodeState
    intl_state: NodeState
    sg_statuses: dict[str, SecurityGroupRuleStatus]
    action_logs: list[str]
    success: bool
    state_changed: bool
    fallback_kept_active: bool = False
    warning: str = ""


_USAGE_PATTERN = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])(?:\s*(TiB|TB|T|GiB|GB|G|MiB|MB|M|KiB|KB|K|B)(?![A-Za-z])|(?!\s*[A-Za-z]))",
    re.IGNORECASE,
)

_UNIT_FACTORS: dict[str, float] = {
    "TIB": 1024.0,
    "TB": 1024.0,
    "T": 1024.0,
    "GIB": 1.0,
    "GB": 1.0,
    "G": 1.0,
    "MIB": 1.0 / 1024.0,
    "MB": 1.0 / 1024.0,
    "M": 1.0 / 1024.0,
    "KIB": 1.0 / (1024.0**2),
    "KB": 1.0 / (1024.0**2),
    "K": 1.0 / (1024.0**2),
    "B": 1.0 / (1024.0**3),
}


def normalize_value(raw: str | None) -> str:
    if raw is None:
        return ""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    return value


def pick_value(cli_value: str | None, *env_keys: str) -> str:
    cli_normalized = normalize_value(cli_value)
    if cli_normalized:
        return cli_normalized

    for key in env_keys:
        value = normalize_value(os.getenv(key))
        if value:
            return value
    return ""


def parse_bool(raw: str | None, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    value = normalize_value(raw).lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"无效布尔值: {raw!r}，支持 true/false/1/0/yes/no/on/off")


def ensure_required(value: str, field_name: str, env_names: list[str]) -> str:
    if value:
        return value
    env_hint = " / ".join(env_names)
    raise ValueError(
        f"缺少必填参数: {field_name}。请通过命令行参数或环境变量设置（{env_hint}）。"
        "\n如果在 GitHub Actions 使用 Environment secrets，请确认 job 已绑定对应 environment，"
        "否则 secrets 会是空字符串。"
    )


def _parse_float(raw: str, field_name: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"参数 {field_name} 必须是有效数字，当前值: {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"参数 {field_name} 必须是有限数字，当前值: {raw!r}")
    return value


def parse_args(argv: list[str] | None = None) -> RuntimeConfig:
    parser = argparse.ArgumentParser(description="Aliyun ECS 流量均衡交替开关机")

    parser.add_argument("--tg-bot-token")
    parser.add_argument("--tg-chat-id")

    parser.add_argument("--cn-access-key-id")
    parser.add_argument("--cn-access-key-secret")
    parser.add_argument("--cn-instance-id")
    parser.add_argument("--cn-region-id")
    parser.add_argument("--cn-node-name")

    parser.add_argument("--intl-access-key-id")
    parser.add_argument("--intl-access-key-secret")
    parser.add_argument("--intl-instance-id")
    parser.add_argument("--intl-region-id")
    parser.add_argument("--intl-node-name")

    parser.add_argument("--cdt-name")
    parser.add_argument("--cdt-progress-bar")
    parser.add_argument("--cdt-progress-percent")
    parser.add_argument("--cdt-usage")
    parser.add_argument("--cdt-region-name")
    parser.add_argument("--cdt-expires-at")
    parser.add_argument("--cdt-security-group-status")
    parser.add_argument("--cn-traffic-usage")
    parser.add_argument("--intl-traffic-usage")
    parser.add_argument("--traffic-limit-gb")

    parser.add_argument("--min-run-hours")
    parser.add_argument("--max-run-hours")
    parser.add_argument("--balance-threshold-gb")
    parser.add_argument("--cron-jitter-minutes")
    parser.add_argument("--tg-notify-mode")
    parser.add_argument("--tg-silent-hold", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--force-switch", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None)

    args = parser.parse_args(argv)

    tg_bot_token = ensure_required(pick_value(args.tg_bot_token, "TG_BOT_TOKEN"), "--tg-bot-token", ["TG_BOT_TOKEN"])
    tg_chat_id = ensure_required(pick_value(args.tg_chat_id, "TG_CHAT_ID"), "--tg-chat-id", ["TG_CHAT_ID"])

    cn = InstanceConfig(
        key="cn",
        name=pick_value(args.cn_node_name, "CN_NODE_NAME") or "国内站",
        short_label="CN",
        access_key_id=ensure_required(
            pick_value(args.cn_access_key_id, "CN_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_ID"),
            "--cn-access-key-id",
            ["CN_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_ID"],
        ),
        access_key_secret=ensure_required(
            pick_value(args.cn_access_key_secret, "CN_ACCESS_KEY_SECRET", "ALIBABA_CLOUD_ACCESS_KEY_SECRET"),
            "--cn-access-key-secret",
            ["CN_ACCESS_KEY_SECRET", "ALIBABA_CLOUD_ACCESS_KEY_SECRET"],
        ),
        region_id=ensure_required(pick_value(args.cn_region_id, "CN_REGION_ID"), "--cn-region-id", ["CN_REGION_ID"]),
        instance_id=ensure_required(
            pick_value(args.cn_instance_id, "CN_INSTANCE_ID"),
            "--cn-instance-id",
            ["CN_INSTANCE_ID"],
        ),
    )
    intl = InstanceConfig(
        key="intl",
        name=pick_value(args.intl_node_name, "INTL_NODE_NAME") or "国际站",
        short_label="INTL",
        access_key_id=ensure_required(
            pick_value(args.intl_access_key_id, "INTL_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_ID"),
            "--intl-access-key-id",
            ["INTL_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_ID"],
        ),
        access_key_secret=ensure_required(
            pick_value(args.intl_access_key_secret, "INTL_ACCESS_KEY_SECRET", "ALIBABA_CLOUD_ACCESS_KEY_SECRET"),
            "--intl-access-key-secret",
            ["INTL_ACCESS_KEY_SECRET", "ALIBABA_CLOUD_ACCESS_KEY_SECRET"],
        ),
        region_id=ensure_required(
            pick_value(args.intl_region_id, "INTL_REGION_ID"),
            "--intl-region-id",
            ["INTL_REGION_ID"],
        ),
        instance_id=ensure_required(
            pick_value(args.intl_instance_id, "INTL_INSTANCE_ID"),
            "--intl-instance-id",
            ["INTL_INSTANCE_ID"],
        ),
    )

    traffic_limit_gb = _parse_float(
        pick_value(args.traffic_limit_gb, "TRAFFIC_LIMIT_GB") or "180.0",
        "--traffic-limit-gb",
    )
    min_run_hours = _parse_float(
        pick_value(args.min_run_hours, "MIN_RUN_HOURS") or "1.0",
        "--min-run-hours",
    )
    max_run_hours = _parse_float(
        pick_value(args.max_run_hours, "MAX_RUN_HOURS") or "6.0",
        "--max-run-hours",
    )
    balance_threshold_gb = _parse_float(
        pick_value(args.balance_threshold_gb, "BALANCE_THRESHOLD_GB") or "0.5",
        "--balance-threshold-gb",
    )
    cron_jitter_minutes = _parse_float(
        pick_value(args.cron_jitter_minutes, "CRON_JITTER_MINUTES") or "10.0",
        "--cron-jitter-minutes",
    )
    tg_notify_mode = (pick_value(args.tg_notify_mode, "TG_NOTIFY_MODE") or "always").lower()
    tg_silent_hold = (
        args.tg_silent_hold
        if args.tg_silent_hold is not None
        else parse_bool(os.getenv("TG_SILENT_HOLD"), default=False)
    )
    force_switch = (
        args.force_switch
        if args.force_switch is not None
        else parse_bool(os.getenv("FORCE_SWITCH"), default=False)
    )
    dry_run = (
        args.dry_run
        if args.dry_run is not None
        else parse_bool(os.getenv("DRY_RUN"), default=False)
    )

    policy = PolicyConfig(
        traffic_limit_gb=traffic_limit_gb,
        min_run_hours=min_run_hours,
        max_run_hours=max_run_hours,
        balance_threshold_gb=balance_threshold_gb,
        cron_jitter_minutes=cron_jitter_minutes,
        force_switch=force_switch,
        dry_run=dry_run,
        tg_notify_mode=tg_notify_mode,
        tg_silent_hold=tg_silent_hold,
    )
    validate_policy_config(policy)

    return RuntimeConfig(
        tg_bot_token=tg_bot_token,
        tg_chat_id=tg_chat_id,
        cn=cn,
        intl=intl,
        policy=policy,
        traffic_card=TrafficCardConfig(
            cdt_name=pick_value(args.cdt_name, "ALIYUN_CDT_NAME"),
            progress_bar=pick_value(args.cdt_progress_bar, "ALIYUN_CDT_PROGRESS_BAR"),
            progress_percent=pick_value(args.cdt_progress_percent, "ALIYUN_CDT_PROGRESS_PERCENT"),
            usage=pick_value(args.cdt_usage, "ALIYUN_CDT_USAGE"),
            region_name=pick_value(args.cdt_region_name, "ALIYUN_CDT_REGION_NAME"),
            expires_at=pick_value(args.cdt_expires_at, "ALIYUN_CDT_EXPIRES_AT"),
            security_group_status=pick_value(args.cdt_security_group_status, "ALIYUN_CDT_SECURITY_GROUP_STATUS"),
        ),
        cn_traffic_usage=pick_value(args.cn_traffic_usage, "CN_TRAFFIC_USAGE"),
        intl_traffic_usage=pick_value(args.intl_traffic_usage, "INTL_TRAFFIC_USAGE"),
    )


def validate_access_key(cfg: InstanceConfig) -> None:
    placeholders = {"your_access_key_id", "your_access_key_secret", "replace_me", "changeme", "***", "null", "none"}
    ak_lower = cfg.access_key_id.lower()
    sk_lower = cfg.access_key_secret.lower()

    if ak_lower in placeholders or sk_lower in placeholders:
        raise ValueError(
            f"{cfg.name} AccessKey 看起来仍是占位符，请检查 secrets 是否已填入真实值。"
        )

    if len(cfg.access_key_id) < 12 or len(cfg.access_key_secret) < 16:
        raise ValueError(
            f"{cfg.name} AccessKey 长度异常，请确认没有多余引号、换行或被截断。"
        )

    if not cfg.access_key_id.startswith("LTAI"):
        raise ValueError(
            f"{cfg.name} AccessKeyId 格式异常。当前值应以 LTAI 开头，请确认 secrets 是否填写了 AccessKeyId。"
        )


def validate_policy_config(policy: PolicyConfig) -> None:
    numeric_fields = (
        ("traffic_limit_gb", policy.traffic_limit_gb),
        ("min_run_hours", policy.min_run_hours),
        ("max_run_hours", policy.max_run_hours),
        ("balance_threshold_gb", policy.balance_threshold_gb),
        ("cron_jitter_minutes", policy.cron_jitter_minutes),
    )
    for field_name, value in numeric_fields:
        if not math.isfinite(value):
            raise ValueError(f"策略参数 {field_name} 必须是有限数字，当前值: {value!r}")

    if policy.traffic_limit_gb <= 0:
        raise ValueError(f"traffic_limit_gb 必须大于 0，当前值: {policy.traffic_limit_gb}")
    if policy.min_run_hours < 0:
        raise ValueError(f"min_run_hours 不能小于 0，当前值: {policy.min_run_hours}")
    if policy.max_run_hours <= 0:
        raise ValueError(f"max_run_hours 必须大于 0，当前值: {policy.max_run_hours}")
    if policy.min_run_hours > policy.max_run_hours:
        raise ValueError(
            f"min_run_hours ({policy.min_run_hours}) 不能大于 max_run_hours ({policy.max_run_hours})"
        )
    if policy.balance_threshold_gb < 0:
        raise ValueError(f"balance_threshold_gb 不能小于 0，当前值: {policy.balance_threshold_gb}")
    if policy.cron_jitter_minutes < 0:
        raise ValueError(f"cron_jitter_minutes 不能小于 0，当前值: {policy.cron_jitter_minutes}")
    if policy.tg_notify_mode not in {"always", "changes_only"}:
        raise ValueError(
            f"tg_notify_mode 仅支持 'always' 或 'changes_only'，当前值: {policy.tg_notify_mode!r}"
        )


def parse_usage_gb(usage_text: str) -> float | None:
    """
    从流量字符串提取已使用流量（GB）。
    示例:
    - "12.3GB / 180GB" -> 12.3
    - "180 G" -> 180.0
    - "102400MB / 180GB" -> 100.0
    """
    text = (usage_text or "").strip()
    if not text:
        return None

    match = _USAGE_PATTERN.search(text)
    if not match:
        return None

    value = float(match.group(1))
    unit = (match.group(2) or "GB").upper()
    return value * _UNIT_FACTORS.get(unit, 1.0)


def format_usage_gb(usage_gb: float, limit_gb: float) -> str:
    return f"{usage_gb:.2f}GB / {limit_gb:g}GB"


def parse_iso_utc(raw: str | None) -> datetime | None:
    text = normalize_value(raw)
    if not text:
        return None

    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M%z"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_uptime_seconds(start_time: str, now: datetime) -> float | None:
    started_at = parse_iso_utc(start_time)
    if started_at is None:
        return None

    now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return max(0.0, (now_utc - started_at).total_seconds())


def format_duration(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "未知"

    total_minutes = int(seconds // 60)
    if total_minutes < 1:
        return "<1m"

    hours, minutes = divmod(total_minutes, 60)
    if hours == 0:
        return f"{minutes}m"
    if minutes == 0:
        return f"{hours}h"
    return f"{hours}h {minutes}m"
