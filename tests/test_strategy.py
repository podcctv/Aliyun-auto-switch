from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import unittest

from scripts.models import (
    DecisionAction,
    InstanceConfig,
    InstanceSnapshot,
    NodeState,
    PolicyConfig,
    parse_bool,
    parse_iso_utc,
    parse_usage_gb,
    compute_uptime_seconds,
    format_duration,
    validate_access_key,
    validate_policy_config,
)
from scripts.strategy import build_balance_summary, decide_action


def _make_cfg(key: str) -> InstanceConfig:
    is_cn = key == "cn"
    return InstanceConfig(
        key=key,
        name="国内站" if is_cn else "国际站",
        short_label="CN" if is_cn else "INTL",
        access_key_id="LTAI123456789012",
        access_key_secret="secret_key_1234567890",
        region_id="cn-hangzhou" if is_cn else "cn-hongkong",
        instance_id="i-cn-001" if is_cn else "i-intl-001",
    )


def _make_node(
    key: str,
    *,
    status: str = "Running",
    usage_gb: float | None = 0.0,
    uptime_seconds: float | None = None,
    start_time: str = "",
    over_limit: bool = False,
) -> NodeState:
    return NodeState(
        config=_make_cfg(key),
        snapshot=InstanceSnapshot(
            status=status,
            instance_name=f"{key}-ecs",
            public_ip="1.2.3.4" if status == "Running" else "",
            start_time=start_time,
            security_group_ids=[f"sg-{key}-001"],
        ),
        usage_gb=usage_gb,
        usage_source="cdt_api" if usage_gb is not None else "none",
        uptime_seconds=uptime_seconds,
        over_limit=over_limit,
    )


class TestModelsParsingAndValidation(unittest.TestCase):
    def test_parse_usage_gb_units_and_invalid(self) -> None:
        self.assertAlmostEqual(parse_usage_gb("12.3GB / 180GB"), 12.3, places=6)
        self.assertAlmostEqual(parse_usage_gb("180 G"), 180.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("1.5GiB"), 1.5, places=6)
        self.assertAlmostEqual(parse_usage_gb("1024MB / 180GB"), 1.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("512 M"), 0.5, places=6)
        self.assertAlmostEqual(parse_usage_gb("256MiB"), 0.25, places=6)
        self.assertAlmostEqual(parse_usage_gb("1TB"), 1024.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("2.5 T"), 2560.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("1.5TiB"), 1536.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("1048576KB"), 1.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("1073741824B"), 1.0, places=6)
        self.assertAlmostEqual(parse_usage_gb("42.5"), 42.5, places=6)
        self.assertAlmostEqual(parse_usage_gb("0gb"), 0.0, places=6)

        self.assertIsNone(parse_usage_gb("100XYZ"))
        self.assertIsNone(parse_usage_gb("100.5XYZ"))
        self.assertIsNone(parse_usage_gb(""))
        self.assertIsNone(parse_usage_gb("   "))
        self.assertIsNone(parse_usage_gb("N/A"))
        self.assertIsNone(parse_usage_gb("GB"))

    def test_parse_iso_utc_formats(self) -> None:
        dt_z_no_sec = parse_iso_utc("2026-12-14T01:38Z")
        self.assertEqual(dt_z_no_sec, datetime(2026, 12, 14, 1, 38, tzinfo=timezone.utc))

        dt_z_sec = parse_iso_utc("2026-12-14T01:38:45Z")
        self.assertEqual(dt_z_sec, datetime(2026, 12, 14, 1, 38, 45, tzinfo=timezone.utc))

        dt_offset = parse_iso_utc("2026-12-14T09:38:45+08:00")
        self.assertEqual(dt_offset, datetime(2026, 12, 14, 1, 38, 45, tzinfo=timezone.utc))

        dt_utc_plus = parse_iso_utc("2026-12-14T01:38:45+00:00")
        self.assertEqual(dt_utc_plus, datetime(2026, 12, 14, 1, 38, 45, tzinfo=timezone.utc))

        dt_naive = parse_iso_utc("2026-12-14T01:38:45")
        self.assertEqual(dt_naive, datetime(2026, 12, 14, 1, 38, 45, tzinfo=timezone.utc))

        self.assertIsNone(parse_iso_utc(""))
        self.assertIsNone(parse_iso_utc(None))
        self.assertIsNone(parse_iso_utc("not-a-timestamp"))

    def test_compute_uptime_seconds_positive_and_clock_skew_clamp(self) -> None:
        now_cst = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone(timedelta(hours=8)))
        # 10:00+08:00 == 02:00Z, started at 00:30Z -> 5400s
        self.assertEqual(compute_uptime_seconds("2026-12-14T00:30:00Z", now_cst), 5400.0)

        # Future start time (clock skew) clamped to >= 0.0
        self.assertEqual(compute_uptime_seconds("2026-12-14T02:05:00Z", now_cst), 0.0)

        # Invalid start time returns None
        self.assertIsNone(compute_uptime_seconds("bad-time", now_cst))
        self.assertIsNone(compute_uptime_seconds("", now_cst))

    def test_validate_policy_config_valid_and_invalid_cases(self) -> None:
        validate_policy_config(PolicyConfig())
        validate_policy_config(PolicyConfig(min_run_hours=0.0, max_run_hours=1.0, tg_notify_mode="changes_only"))

        invalid_cases = [
            PolicyConfig(min_run_hours=7.0, max_run_hours=6.0),
            PolicyConfig(traffic_limit_gb=0.0),
            PolicyConfig(traffic_limit_gb=-10.0),
            PolicyConfig(min_run_hours=-0.5),
            PolicyConfig(max_run_hours=0.0),
            PolicyConfig(balance_threshold_gb=-0.1),
            PolicyConfig(cron_jitter_minutes=-1.0),
            PolicyConfig(tg_notify_mode="silent"),
            PolicyConfig(traffic_limit_gb=math.nan),
            PolicyConfig(max_run_hours=math.inf),
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_policy_config(bad)

    def test_parse_bool_and_format_duration_and_validate_access_key(self) -> None:
        self.assertTrue(parse_bool("true"))
        self.assertTrue(parse_bool("1"))
        self.assertTrue(parse_bool("YES"))
        self.assertTrue(parse_bool("on"))
        self.assertFalse(parse_bool("false"))
        self.assertFalse(parse_bool("0"))
        self.assertFalse(parse_bool("no"))
        self.assertFalse(parse_bool("OFF"))
        self.assertTrue(parse_bool("", default=True))
        with self.assertRaises(ValueError):
            parse_bool("maybe")

        self.assertEqual(format_duration(None), "未知")
        self.assertEqual(format_duration(-5), "未知")
        self.assertEqual(format_duration(30), "<1m")
        self.assertEqual(format_duration(2700), "45m")
        self.assertEqual(format_duration(7200), "2h")
        self.assertEqual(format_duration(8100), "2h 15m")

        validate_access_key(_make_cfg("cn"))
        bad_prefix = InstanceConfig("cn", "国内站", "CN", "AKIA123456789012", "secret_key_1234567890", "cn-hangzhou", "i-1")
        with self.assertRaises(ValueError):
            validate_access_key(bad_prefix)


class TestOverLimitAndBugRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 14, 12, 37, 0, tzinfo=timezone(timedelta(hours=8)))
        self.policy = PolicyConfig()

    def test_cn_over_limit_while_intl_running_keeps_intl_and_protects_cn(self) -> None:
        # Exact user bug regression: CN >= 180G while INTL is Running -> keep INTL Running, stop/protect CN
        for cn_status, expected_change in (("Running", True), ("Stopped", False)):
            with self.subTest(cn_status=cn_status):
                cn = _make_node("cn", status=cn_status, usage_gb=182.5, uptime_seconds=3600)
                intl = _make_node("intl", status="Running", usage_gb=45.0, uptime_seconds=7200)
                decision = decide_action(self.now, cn, intl, self.policy)

                self.assertEqual(decision.action, DecisionAction.SINGLE_SURVIVOR)
                self.assertEqual(decision.target_on_key, "intl")
                self.assertEqual(decision.target_off_key, "cn")
                self.assertEqual(decision.protected_keys, ("cn",))
                self.assertEqual(decision.state_changed_expected, expected_change)

    def test_cn_over_limit_while_both_stopped_starts_intl_and_protects_cn(self) -> None:
        cn = _make_node("cn", status="Stopped", usage_gb=180.0)
        intl = _make_node("intl", status="Stopped", usage_gb=30.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.SINGLE_SURVIVOR)
        self.assertEqual(decision.target_on_key, "intl")
        self.assertEqual(decision.target_off_key, "cn")
        self.assertEqual(decision.protected_keys, ("cn",))
        self.assertTrue(decision.state_changed_expected)

    def test_intl_over_limit_keeps_or_starts_cn_and_protects_intl(self) -> None:
        cn = _make_node("cn", status="Stopped", usage_gb=80.0)
        intl = _make_node("intl", status="Running", usage_gb=190.0, uptime_seconds=1800)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.SINGLE_SURVIVOR)
        self.assertEqual(decision.target_on_key, "cn")
        self.assertEqual(decision.target_off_key, "intl")
        self.assertEqual(decision.protected_keys, ("intl",))
        self.assertTrue(decision.state_changed_expected)

    def test_both_over_limit_triggers_dual_shutdown(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=180.0, uptime_seconds=1800)
        intl = _make_node("intl", status="Stopped", usage_gb=185.2)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.DUAL_SHUTDOWN)
        self.assertIsNone(decision.target_on_key)
        self.assertIsNone(decision.target_off_key)
        self.assertEqual(decision.protected_keys, ("cn", "intl"))
        self.assertTrue(decision.state_changed_expected)

        # Already both stopped -> still DUAL_SHUTDOWN, state_changed_expected=False
        cn_stopped = _make_node("cn", status="Stopped", usage_gb=180.0)
        decision_idle = decide_action(self.now, cn_stopped, intl, self.policy)
        self.assertEqual(decision_idle.action, DecisionAction.DUAL_SHUTDOWN)
        self.assertFalse(decision_idle.state_changed_expected)

    def test_monthly_reset_back_to_zero_when_both_stopped_cold_starts(self) -> None:
        cn = _make_node("cn", status="Stopped", usage_gb=0.0)
        intl = _make_node("intl", status="Stopped", usage_gb=0.0)
        # now.hour == 12, window_hours == 6 -> 12 // 6 == 2 (even -> "intl")
        decision = decide_action(self.now, cn, intl, self.policy)
        self.assertEqual(decision.action, DecisionAction.COLD_START)
        self.assertEqual(decision.target_on_key, "intl")
        self.assertEqual(decision.target_off_key, "cn")
        self.assertEqual(decision.protected_keys, ())
        self.assertTrue(decision.state_changed_expected)

        # Next 6h window: hour 18 -> 18 // 6 == 3 (odd -> "cn")
        later = self.now.replace(hour=18)
        decision_later = decide_action(later, cn, intl, self.policy)
        self.assertEqual(decision_later.action, DecisionAction.COLD_START)
        self.assertEqual(decision_later.target_on_key, "cn")

        # Unequal usage when both stopped -> picks lower usage node regardless of hour
        cn_low = _make_node("cn", status="Stopped", usage_gb=5.0)
        intl_high = _make_node("intl", status="Stopped", usage_gb=12.0)
        decision_unequal = decide_action(self.now, cn_low, intl_high, self.policy)
        self.assertEqual(decision_unequal.action, DecisionAction.COLD_START)
        self.assertEqual(decision_unequal.target_on_key, "cn")
        self.assertEqual(decision_unequal.target_off_key, "intl")


class TestBalancingWindowAndEdgeCases(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 14, 12, 37, 0, tzinfo=timezone(timedelta(hours=8)))
        self.policy = PolicyConfig(
            traffic_limit_gb=180.0,
            min_run_hours=1.0,
            max_run_hours=6.0,
            balance_threshold_gb=0.5,
            cron_jitter_minutes=10.0,
        )

    def test_uptime_below_min_run_hours_holds_even_if_active_exceeds_standby(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=60.0, uptime_seconds=30 * 60)
        intl = _make_node("intl", status="Stopped", usage_gb=50.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.HOLD)
        self.assertEqual(decision.target_on_key, "cn")
        self.assertFalse(decision.state_changed_expected)

    def test_cron_jitter_allows_switch_at_52m_when_active_ahead_by_threshold(self) -> None:
        # min_run_hours=1h, jitter=10m -> effective_min = 50m
        cn = _make_node("cn", status="Running", usage_gb=50.5, uptime_seconds=52 * 60)
        intl = _make_node("intl", status="Stopped", usage_gb=50.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.SWITCH)
        self.assertEqual(decision.target_on_key, "intl")
        self.assertEqual(decision.target_off_key, "cn")
        self.assertTrue(decision.state_changed_expected)

        # At 49m (< effective_min 50m) -> HOLD
        cn_early = _make_node("cn", status="Running", usage_gb=55.0, uptime_seconds=49 * 60)
        self.assertEqual(decide_action(self.now, cn_early, intl, self.policy).action, DecisionAction.HOLD)

    def test_active_lagging_holds_during_window(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=30.0, uptime_seconds=2 * 3600)
        intl = _make_node("intl", status="Stopped", usage_gb=50.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.HOLD)
        self.assertEqual(decision.target_on_key, "cn")
        self.assertFalse(decision.state_changed_expected)
        self.assertIn("落后", decision.reason)

    def test_active_catches_up_and_leads_by_threshold_switches(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=51.0, uptime_seconds=3 * 3600)
        intl = _make_node("intl", status="Stopped", usage_gb=50.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.SWITCH)
        self.assertEqual(decision.target_on_key, "intl")
        self.assertEqual(decision.target_off_key, "cn")
        self.assertTrue(decision.state_changed_expected)

        # Within threshold (0.49 < 0.5) -> HOLD
        cn_close = _make_node("cn", status="Running", usage_gb=50.49, uptime_seconds=3 * 3600)
        self.assertEqual(decide_action(self.now, cn_close, intl, self.policy).action, DecisionAction.HOLD)

    def test_idle_overnight_equal_usage_holds_without_thrashing(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=10.0, uptime_seconds=3 * 3600)
        intl = _make_node("intl", status="Stopped", usage_gb=10.0)
        decision = decide_action(self.now, cn, intl, self.policy)

        self.assertEqual(decision.action, DecisionAction.HOLD)
        self.assertEqual(decision.target_on_key, "cn")
        self.assertFalse(decision.state_changed_expected)

    def test_max_run_hours_reached_forces_rotation_even_when_lagging(self) -> None:
        intl = _make_node("intl", status="Stopped", usage_gb=50.0)

        # Exact 6h
        cn_6h = _make_node("cn", status="Running", usage_gb=35.0, uptime_seconds=6 * 3600)
        decision_6h = decide_action(self.now, cn_6h, intl, self.policy)
        self.assertEqual(decision_6h.action, DecisionAction.SWITCH)
        self.assertEqual(decision_6h.target_on_key, "intl")
        self.assertEqual(decision_6h.target_off_key, "cn")

        # 5h52m with 10m jitter -> effective_max = 5h50m -> SWITCH
        cn_jitter = _make_node("cn", status="Running", usage_gb=35.0, uptime_seconds=5 * 3600 + 52 * 60)
        decision_jitter = decide_action(self.now, cn_jitter, intl, self.policy)
        self.assertEqual(decision_jitter.action, DecisionAction.SWITCH)

        # 5h49m -> still below effective_max -> HOLD because lagging
        cn_before = _make_node("cn", status="Running", usage_gb=35.0, uptime_seconds=5 * 3600 + 49 * 60)
        self.assertEqual(decide_action(self.now, cn_before, intl, self.policy).action, DecisionAction.HOLD)

    def test_missing_cdt_traffic_with_and_without_uptime(self) -> None:
        # 1 node None, within [1h, 6h) -> HOLD waiting for max_run_hours
        cn_missing = _make_node("cn", status="Running", usage_gb=None, uptime_seconds=3 * 3600)
        intl_known = _make_node("intl", status="Stopped", usage_gb=40.0)
        self.assertEqual(decide_action(self.now, cn_missing, intl_known, self.policy).action, DecisionAction.HOLD)

        # Both None, within [1h, 6h) -> HOLD
        intl_missing = _make_node("intl", status="Stopped", usage_gb=None)
        self.assertEqual(decide_action(self.now, cn_missing, intl_missing, self.policy).action, DecisionAction.HOLD)

        # Both None, uptime >= effective_max -> SWITCH
        cn_max = _make_node("cn", status="Running", usage_gb=None, uptime_seconds=6 * 3600)
        self.assertEqual(decide_action(self.now, cn_max, intl_missing, self.policy).action, DecisionAction.SWITCH)

        # Missing usage AND missing uptime -> parity fallback
        cn_no_meta = _make_node("cn", status="Running", usage_gb=None, uptime_seconds=None)
        # hour=12 -> window_index=2 -> parity target is "intl" (standby) -> SWITCH
        decision_even = decide_action(self.now, cn_no_meta, intl_missing, self.policy)
        self.assertEqual(decision_even.action, DecisionAction.SWITCH)
        self.assertEqual(decision_even.target_on_key, "intl")

        # hour=18 -> window_index=3 -> parity target is "cn" (active) -> HOLD
        decision_odd = decide_action(self.now.replace(hour=18), cn_no_meta, intl_missing, self.policy)
        self.assertEqual(decision_odd.action, DecisionAction.HOLD)
        self.assertEqual(decision_odd.target_on_key, "cn")

        # 1 node over limit while other node usage is None -> still SINGLE_SURVIVOR
        cn_over = _make_node("cn", status="Running", usage_gb=181.0, uptime_seconds=600)
        decision_surv = decide_action(self.now, cn_over, intl_missing, self.policy)
        self.assertEqual(decision_surv.action, DecisionAction.SINGLE_SURVIVOR)
        self.assertEqual(decision_surv.target_on_key, "intl")
        self.assertEqual(decision_surv.target_off_key, "cn")

    def test_dual_running_fix_priority(self) -> None:
        # 1. Unequal usage -> keep lower usage
        cn = _make_node("cn", status="Running", usage_gb=45.0, uptime_seconds=7200)
        intl = _make_node("intl", status="Running", usage_gb=25.0, uptime_seconds=10800)
        d1 = decide_action(self.now, cn, intl, self.policy)
        self.assertEqual(d1.action, DecisionAction.DUAL_RUNNING_FIX)
        self.assertEqual(d1.target_on_key, "intl")
        self.assertEqual(d1.target_off_key, "cn")
        self.assertTrue(d1.state_changed_expected)

        # 2. Equal usage, unequal uptime -> keep shorter uptime
        cn_eq = _make_node("cn", status="Running", usage_gb=25.0, uptime_seconds=1200)
        intl_eq = _make_node("intl", status="Running", usage_gb=25.0, uptime_seconds=7200)
        d2 = decide_action(self.now, cn_eq, intl_eq, self.policy)
        self.assertEqual(d2.action, DecisionAction.DUAL_RUNNING_FIX)
        self.assertEqual(d2.target_on_key, "cn")
        self.assertEqual(d2.target_off_key, "intl")

        # 3. Missing usage and equal/missing uptime -> parity fallback
        cn_none = _make_node("cn", status="Running", usage_gb=None, uptime_seconds=None)
        intl_none = _make_node("intl", status="Running", usage_gb=None, uptime_seconds=None)
        d3 = decide_action(self.now, cn_none, intl_none, self.policy)  # hour=12 -> intl
        self.assertEqual(d3.action, DecisionAction.DUAL_RUNNING_FIX)
        self.assertEqual(d3.target_on_key, "intl")
        self.assertEqual(d3.target_off_key, "cn")

    def test_force_switch_forces_normal_nodes_but_respects_over_limit_guards(self) -> None:
        forced_policy = PolicyConfig(force_switch=True)

        # Normal nodes even below min_run_hours and lagging -> SWITCH
        cn = _make_node("cn", status="Running", usage_gb=10.0, uptime_seconds=300)
        intl = _make_node("intl", status="Stopped", usage_gb=90.0)
        d_normal = decide_action(self.now, cn, intl, forced_policy)
        self.assertEqual(d_normal.action, DecisionAction.SWITCH)
        self.assertEqual(d_normal.target_on_key, "intl")
        self.assertEqual(d_normal.target_off_key, "cn")

        # Single node over limit -> SINGLE_SURVIVOR overrides force_switch
        intl_over = _make_node("intl", status="Stopped", usage_gb=180.0)
        d_single = decide_action(self.now, cn, intl_over, forced_policy)
        self.assertEqual(d_single.action, DecisionAction.SINGLE_SURVIVOR)
        self.assertEqual(d_single.target_on_key, "cn")
        self.assertEqual(d_single.target_off_key, "intl")
        self.assertEqual(d_single.protected_keys, ("intl",))

        # Both over limit -> DUAL_SHUTDOWN overrides force_switch
        cn_over = _make_node("cn", status="Running", usage_gb=185.0, uptime_seconds=300)
        d_dual = decide_action(self.now, cn_over, intl_over, forced_policy)
        self.assertEqual(d_dual.action, DecisionAction.DUAL_SHUTDOWN)
        self.assertEqual(d_dual.protected_keys, ("cn", "intl"))

    def test_build_balance_summary_formats(self) -> None:
        cn = _make_node("cn", status="Running", usage_gb=50.0, uptime_seconds=3600)
        intl = _make_node("intl", status="Stopped", usage_gb=30.0)
        summary = build_balance_summary(cn, intl, None, self.policy)
        self.assertIn("CN", summary)
        self.assertIn("INTL", summary)
        self.assertIn("20.00 GB", summary)


if __name__ == "__main__":
    unittest.main()
