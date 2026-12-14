from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import aliyun_client, notifier
from scripts.models import (
    DecisionAction,
    InstanceSnapshot,
    SecurityGroupRuleStatus,
    TrafficQueryResult,
    parse_args,
)


def _base_env(**extra: str) -> dict[str, str]:
    env = {
        "TG_BOT_TOKEN": "123456:tg_dummy_token",
        "TG_CHAT_ID": "987654321",
        "CN_ACCESS_KEY_ID": "LTAI123456789012",
        "CN_ACCESS_KEY_SECRET": "cn_secret_1234567890",
        "CN_REGION_ID": "cn-hangzhou",
        "CN_INSTANCE_ID": "i-cn-001",
        "INTL_ACCESS_KEY_ID": "LTAI999999999999",
        "INTL_ACCESS_KEY_SECRET": "intl_secret_12345678",
        "INTL_REGION_ID": "cn-hongkong",
        "INTL_INSTANCE_ID": "i-intl-001",
    }
    env.update(extra)
    return env


def _iso_hours_ago(hours: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _snap(
    status: str,
    *,
    ip: str = "",
    start_time: str = "",
    sg_id: str = "sg-default",
    name: str = "ecs-node",
) -> InstanceSnapshot:
    return InstanceSnapshot(
        status=status,
        instance_name=name,
        public_ip=ip,
        expired_time="2027-01-01T00:00Z",
        start_time=start_time,
        security_group_ids=[sg_id] if sg_id else [],
    )


class TestParseArgsAndCli(unittest.TestCase):
    def test_cli_flags_override_env_vars(self) -> None:
        env = _base_env(
            MIN_RUN_HOURS="1.0",
            MAX_RUN_HOURS="6.0",
            BALANCE_THRESHOLD_GB="0.5",
            CRON_JITTER_MINUTES="10.0",
            TRAFFIC_LIMIT_GB="180.0",
            TG_NOTIFY_MODE="always",
            TG_SILENT_HOLD="false",
            FORCE_SWITCH="false",
            DRY_RUN="false",
            CN_NODE_NAME="默认国内",
            INTL_NODE_NAME="默认国际",
        )
        with patch.dict(os.environ, env, clear=True):
            cfg = parse_args(
                [
                    "--min-run-hours",
                    "2.5",
                    "--max-run-hours",
                    "8.0",
                    "--balance-threshold-gb",
                    "1.25",
                    "--cron-jitter-minutes",
                    "5",
                    "--traffic-limit-gb",
                    "200",
                    "--tg-notify-mode",
                    "changes_only",
                    "--tg-silent-hold",
                    "--force-switch",
                    "--dry-run",
                    "--cn-node-name",
                    "杭州",
                    "--intl-node-name",
                    "香港",
                ]
            )
        self.assertEqual(cfg.policy.min_run_hours, 2.5)
        self.assertEqual(cfg.policy.max_run_hours, 8.0)
        self.assertEqual(cfg.policy.balance_threshold_gb, 1.25)
        self.assertEqual(cfg.policy.cron_jitter_minutes, 5.0)
        self.assertEqual(cfg.policy.traffic_limit_gb, 200.0)
        self.assertEqual(cfg.policy.tg_notify_mode, "changes_only")
        self.assertTrue(cfg.policy.tg_silent_hold)
        self.assertTrue(cfg.policy.force_switch)
        self.assertTrue(cfg.policy.dry_run)
        self.assertEqual(cfg.cn.name, "杭州")
        self.assertEqual(cfg.intl.name, "香港")

        # --no-dry-run / --no-force-switch override true env vars
        with patch.dict(os.environ, _base_env(DRY_RUN="true", FORCE_SWITCH="true", TG_SILENT_HOLD="true"), clear=True):
            cfg_no = parse_args(["--no-dry-run", "--no-force-switch", "--no-tg-silent-hold"])
        self.assertFalse(cfg_no.policy.dry_run)
        self.assertFalse(cfg_no.policy.force_switch)
        self.assertFalse(cfg_no.policy.tg_silent_hold)

    def test_cli_help_exits_zero_from_any_cwd(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(repo_root, "scripts", "ecs_switch.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            proc = subprocess.run(
                [sys.executable, script_path, "--help"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--min-run-hours", proc.stdout)
        self.assertIn("--max-run-hours", proc.stdout)
        self.assertIn("--balance-threshold-gb", proc.stdout)
        self.assertIn("--dry-run", proc.stdout)
        self.assertIn("--force-switch", proc.stdout)


def _get_arg(call: object, index: int, kw_name: str) -> object:
    args = getattr(call, "args", ())
    if len(args) > index:
        return args[index]
    return getattr(call, "kwargs", {})[kw_name]


class TestEcsSwitchOrchestrator(unittest.TestCase):
    def test_normal_switch_starts_target_on_before_stopping_target_off_opens_sg_refreshes_ip_and_reports(
        self,
    ) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")
        call_order: list[tuple[str, str]] = []

        # Initial snapshots: CN Running for 3h, INTL Stopped.
        # Final snapshots: CN Stopped, INTL Running with blank IP until wait_for_public_ip returns 8.8.8.8.
        cn_snapshots = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1"),
            _snap("Stopped", ip="", sg_id="sg-cn-1"),
        ]
        intl_snapshots = [
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
            _snap("Running", ip="", start_time=_iso_hours_ago(0.01), sg_id="sg-intl-1"),
        ]

        def fake_get_snapshot(client: object, cfg: object) -> InstanceSnapshot:
            return cn_snapshots.pop(0) if cfg.key == "cn" else intl_snapshots.pop(0)  # type: ignore[attr-defined]

        def fake_start(client: object, cfg: object) -> None:
            call_order.append(("start", cfg.key))  # type: ignore[attr-defined]

        def fake_stop(client: object, cfg: object) -> None:
            call_order.append(("stop", cfg.key))  # type: ignore[attr-defined]

        def fake_wait_status(client: object, cfg: object, expected: str, **kwargs: object) -> str:
            call_order.append((f"wait:{expected}", cfg.key))  # type: ignore[attr-defined]
            return expected

        def fake_sg_access(cfg: object, sg_id: str) -> SecurityGroupRuleStatus:
            call_order.append(("sg_open", cfg.key))  # type: ignore[attr-defined]
            return SecurityGroupRuleStatus(sg_id, ready=True, mode="OPEN", detail="READY")

        def fake_traffic(cfg: object, **kwargs: object) -> TrafficQueryResult:
            if cfg.key == "cn":  # type: ignore[attr-defined]
                return TrafficQueryResult(usage_gb=60.0, source="cdt_api")
            return TrafficQueryResult(usage_gb=20.0, source="cdt_api")

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=fake_get_snapshot),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=fake_traffic),
            patch("scripts.aliyun_client.start_instance", side_effect=fake_start),
            patch("scripts.aliyun_client.stop_instance", side_effect=fake_stop),
            patch("scripts.aliyun_client.wait_for_status", side_effect=fake_wait_status),
            patch("scripts.aliyun_client.ensure_security_group_access", side_effect=fake_sg_access),
            patch("scripts.aliyun_client.wait_for_public_ip", return_value="8.8.8.8") as mock_wait_ip,
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            report = ecs_switch.main([])

        self.assertEqual(report.decision.action, DecisionAction.SWITCH)
        self.assertTrue(report.success)
        self.assertTrue(report.state_changed)
        self.assertEqual(report.intl_state.snapshot.public_ip, "8.8.8.8")
        mock_wait_ip.assert_called_once()
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()

        # Verify INTL started & waited & SG opened BEFORE CN stopped
        self.assertLess(call_order.index(("start", "intl")), call_order.index(("stop", "cn")))
        self.assertLess(call_order.index(("wait:Running", "intl")), call_order.index(("stop", "cn")))
        self.assertIn(("sg_open", "intl"), call_order)

    def test_start_failure_safety_never_stops_active_node_and_alerts(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")

        cn_snapshots = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1"),
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1"),
        ]
        intl_snapshots = [
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
        ]

        def fake_get_snapshot(client: object, cfg: object) -> InstanceSnapshot:
            return cn_snapshots.pop(0) if cfg.key == "cn" else intl_snapshots.pop(0)  # type: ignore[attr-defined]

        def fake_traffic(cfg: object, **kwargs: object) -> TrafficQueryResult:
            return TrafficQueryResult(usage_gb=60.0 if cfg.key == "cn" else 20.0, source="cdt_api")  # type: ignore[attr-defined]

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=fake_get_snapshot),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=fake_traffic),
            patch("scripts.aliyun_client.start_instance", side_effect=RuntimeError("OperationDenied.NoStock")),
            patch("scripts.aliyun_client.stop_instance") as mock_stop,
            patch(
                "scripts.aliyun_client.ensure_security_group_access",
                return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY"),
            ) as mock_sg_open,
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                ecs_switch.main([])

        mock_stop.assert_not_called()
        mock_sg_open.assert_called_once()
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()
        tg_message = str(_get_arg(mock_tg.call_args, 2, "message"))
        self.assertIn("OperationDenied.NoStock", tg_message)
        self.assertIn("告警", tg_message)
        self.assertIn("OperationDenied.NoStock", str(ctx.exception))

    def test_single_survivor_protects_and_stops_exhausted_even_if_survivor_start_fails(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")

        # Subcase A: CN >= 180G (Running), INTL Stopped -> INTL starts, CN SG-protected & stopped
        cn_snaps_ok = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(2.0), sg_id="sg-cn-1"),
            _snap("Stopped", ip="", sg_id="sg-cn-1"),
        ]
        intl_snaps_ok = [
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
            _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(0.01), sg_id="sg-intl-1"),
        ]

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps_ok.pop(0) if cfg.key == "cn" else intl_snaps_ok.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=185.0 if cfg.key == "cn" else 30.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start,
            patch("scripts.aliyun_client.stop_instance") as mock_stop,
            patch("scripts.aliyun_client.wait_for_status", side_effect=lambda cl, cfg, st, **kw: st),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY")) as mock_open,
            patch("scripts.aliyun_client.ensure_security_group_protection", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY")) as mock_prot,
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            report = ecs_switch.main([])

        self.assertEqual(report.decision.action, DecisionAction.SINGLE_SURVIVOR)
        self.assertTrue(report.success)
        mock_start.assert_called_once()
        mock_open.assert_called_once()
        mock_prot.assert_called_once()
        mock_stop.assert_called_once()
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()

        # Subcase B: start_instance(INTL) fails -> CN STILL SG-protected & stopped!
        cn_snaps_fail = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(2.0), sg_id="sg-cn-1"),
            _snap("Stopped", ip="", sg_id="sg-cn-1"),
        ]
        intl_snaps_fail = [
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
        ]

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps_fail.pop(0) if cfg.key == "cn" else intl_snaps_fail.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=185.0 if cfg.key == "cn" else 30.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance", side_effect=RuntimeError("INTL NoStock")),
            patch("scripts.aliyun_client.stop_instance") as mock_stop_b,
            patch("scripts.aliyun_client.wait_for_status", side_effect=lambda cl, cfg, st, **kw: st),
            patch("scripts.aliyun_client.ensure_security_group_protection", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY")) as mock_prot_b,
            patch("scripts.notifier.send_telegram") as mock_tg_b,
            patch("scripts.notifier.write_step_summary") as mock_summary_b,
        ):
            with self.assertRaises(RuntimeError):
                ecs_switch.main([])

        mock_prot_b.assert_called_once()
        self.assertEqual(_get_arg(mock_prot_b.call_args, 0, "cfg").key, "cn")  # type: ignore[attr-defined]
        mock_stop_b.assert_called_once()
        self.assertEqual(_get_arg(mock_stop_b.call_args, 1, "cfg").key, "cn")  # type: ignore[attr-defined]
        mock_tg_b.assert_called_once()
        mock_summary_b.assert_called_once()
        self.assertIn("INTL NoStock", str(_get_arg(mock_tg_b.call_args, 2, "message")))

        # Subcase C: CN >= 180G (Stopped), INTL already Running -> keeps INTL Running untouched, ensures CN protected
        cn_snaps_idle = [
            _snap("Stopped", ip="", sg_id="sg-cn-1"),
            _snap("Stopped", ip="", sg_id="sg-cn-1"),
        ]
        intl_snaps_running = [
            _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(8.0), sg_id="sg-intl-1"),
            _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(8.0), sg_id="sg-intl-1"),
        ]
        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps_idle.pop(0) if cfg.key == "cn" else intl_snaps_running.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=182.0 if cfg.key == "cn" else 50.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start_c,
            patch("scripts.aliyun_client.stop_instance") as mock_stop_c,
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.aliyun_client.ensure_security_group_protection", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY")) as mock_prot_c,
            patch("scripts.notifier.send_telegram") as mock_tg_c,
            patch("scripts.notifier.write_step_summary"),
        ):
            report_c = ecs_switch.main([])

        self.assertTrue(report_c.success)
        self.assertFalse(report_c.state_changed)
        mock_start_c.assert_not_called()
        mock_stop_c.assert_not_called()
        mock_prot_c.assert_called_once()
        mock_tg_c.assert_called_once()

    def test_dual_shutdown_fault_isolation_stops_and_protects_intl_even_if_cn_stop_raises(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")

        cn_snaps = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(1.0), sg_id="sg-cn-1"),
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(1.0), sg_id="sg-cn-1"),
        ]
        intl_snaps = [
            _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(2.0), sg_id="sg-intl-1"),
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
        ]

        protected_keys: list[str] = []
        stopped_keys: list[str] = []

        def fake_protect(cfg: object, sg_id: str) -> SecurityGroupRuleStatus:
            protected_keys.append(cfg.key)  # type: ignore[attr-defined]
            return SecurityGroupRuleStatus(sg_id, ready=True, mode="PROTECTED", detail="READY")

        def fake_stop(client: object, cfg: object) -> None:
            stopped_keys.append(cfg.key)  # type: ignore[attr-defined]
            if cfg.key == "cn":  # type: ignore[attr-defined]
                raise RuntimeError("CN StopInstance API failure")

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps.pop(0) if cfg.key == "cn" else intl_snaps.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", return_value=TrafficQueryResult(usage_gb=182.0, source="cdt_api")),
            patch("scripts.aliyun_client.ensure_security_group_protection", side_effect=fake_protect),
            patch("scripts.aliyun_client.stop_instance", side_effect=fake_stop),
            patch("scripts.aliyun_client.wait_for_status", side_effect=lambda cl, cfg, st, **kw: st),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            with self.assertRaises(RuntimeError):
                ecs_switch.main([])

        self.assertEqual(protected_keys, ["cn", "intl"])
        self.assertEqual(stopped_keys, ["cn", "intl"])
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()
        self.assertIn("CN StopInstance API failure", str(_get_arg(mock_tg.call_args, 2, "message")))

    def test_dry_run_makes_zero_mutations_and_sends_telegram_report(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")
        cn_snap = _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1")
        intl_snap = _snap("Stopped", ip="", sg_id="sg-intl-1")

        with (
            patch.dict(os.environ, _base_env(DRY_RUN="true", TG_NOTIFY_MODE="changes_only"), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snap if cfg.key == "cn" else intl_snap),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=60.0 if cfg.key == "cn" else 10.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start,
            patch("scripts.aliyun_client.stop_instance") as mock_stop,
            patch("scripts.aliyun_client.ensure_security_group_access") as mock_open,
            patch("scripts.aliyun_client.ensure_security_group_protection") as mock_prot,
            patch("scripts.aliyun_client.wait_for_stable_status") as mock_stable,
            patch("scripts.aliyun_client.wait_for_status") as mock_wait,
            patch("scripts.aliyun_client.wait_for_public_ip") as mock_ip,
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            report = ecs_switch.main([])

        self.assertTrue(report.success)
        self.assertFalse(report.state_changed)
        mock_start.assert_not_called()
        mock_stop.assert_not_called()
        mock_open.assert_not_called()
        mock_prot.assert_not_called()
        mock_stable.assert_not_called()
        mock_wait.assert_not_called()
        mock_ip.assert_not_called()
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()
        self.assertIn("演练模式", str(_get_arg(mock_tg.call_args, 2, "message")))

    def test_transitional_status_wait_and_cdt_api_fallback_logs_exact_error(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")

        # CN starts in "Starting", wait_for_stable_status brings it to "Running",
        # refreshed snapshot has start_time 20m ago (< 1h -> HOLD).
        # CDT API fails for CN -> falls back to CN_TRAFFIC_USAGE="45.5GB / 180GB" and logs exact error.
        cn_snaps = [
            _snap("Starting", ip="", sg_id="sg-cn-1"),
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(0.3), sg_id="sg-cn-1"),
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(0.3), sg_id="sg-cn-1"),
        ]
        intl_snap = _snap("Stopped", ip="", sg_id="sg-intl-1")

        def fake_traffic(cfg: object, **kwargs: object) -> TrafficQueryResult:
            if cfg.key == "cn":  # type: ignore[attr-defined]
                return TrafficQueryResult(usage_gb=None, error="Throttling: Rate exceeded", source="none")
            return TrafficQueryResult(usage_gb=10.0, source="cdt_api")

        env = _base_env(CN_TRAFFIC_USAGE="45.5GB / 180GB")
        with (
            patch.dict(os.environ, env, clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps.pop(0) if cfg.key == "cn" else intl_snap),
            patch("scripts.aliyun_client.wait_for_stable_status", return_value="Running") as mock_stable,
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=fake_traffic),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary") as mock_summary,
        ):
            report = ecs_switch.main([])

        mock_stable.assert_called_once()
        self.assertEqual(_get_arg(mock_stable.call_args, 2, "current_status"), "Starting")
        self.assertEqual(report.decision.action, DecisionAction.HOLD)
        self.assertAlmostEqual(report.cn_state.usage_gb, 45.5, places=4)
        self.assertEqual(report.cn_state.usage_source, "env_fallback")
        self.assertTrue(any("Throttling: Rate exceeded" in log for log in report.action_logs))
        mock_tg.assert_called_once()
        mock_summary.assert_called_once()

    def test_cold_start_dual_running_fix_and_changes_only_hold_suppression(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")

        # 1. COLD_START when both Stopped (CN=5G < INTL=15G -> starts CN)
        cn_cold = [_snap("Stopped", ip="", sg_id="sg-cn-1"), _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(0.01), sg_id="sg-cn-1")]
        intl_cold = [_snap("Stopped", ip="", sg_id="sg-intl-1"), _snap("Stopped", ip="", sg_id="sg-intl-1")]
        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_cold.pop(0) if cfg.key == "cn" else intl_cold.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=5.0 if cfg.key == "cn" else 15.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start,
            patch("scripts.aliyun_client.stop_instance") as mock_stop,
            patch("scripts.aliyun_client.wait_for_status", return_value="Running"),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary"),
        ):
            r_cold = ecs_switch.main([])
        self.assertEqual(r_cold.decision.action, DecisionAction.COLD_START)
        self.assertTrue(r_cold.success)
        mock_start.assert_called_once()
        mock_stop.assert_not_called()
        mock_tg.assert_called_once()

        # 2. DUAL_RUNNING_FIX when both Running (CN=40G, INTL=20G -> keeps INTL, stops CN)
        cn_dual = [_snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(2.0), sg_id="sg-cn-1"), _snap("Stopped", ip="", sg_id="sg-cn-1")]
        intl_dual = [_snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(3.0), sg_id="sg-intl-1"), _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(3.0), sg_id="sg-intl-1")]
        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_dual.pop(0) if cfg.key == "cn" else intl_dual.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=40.0 if cfg.key == "cn" else 20.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start2,
            patch("scripts.aliyun_client.stop_instance") as mock_stop2,
            patch("scripts.aliyun_client.wait_for_status", return_value="Stopped"),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg2,
            patch("scripts.notifier.write_step_summary"),
        ):
            r_dual = ecs_switch.main([])
        self.assertEqual(r_dual.decision.action, DecisionAction.DUAL_RUNNING_FIX)
        self.assertTrue(r_dual.success)
        mock_start2.assert_not_called()
        mock_stop2.assert_called_once()
        mock_tg2.assert_called_once()

        # 3. changes_only skips Telegram on routine HOLD while still writing Step Summary
        cn_hold = _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(2.0), sg_id="sg-cn-1")
        intl_hold = _snap("Stopped", ip="", sg_id="sg-intl-1")
        with (
            patch.dict(os.environ, _base_env(TG_NOTIFY_MODE="changes_only"), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_hold if cfg.key == "cn" else intl_hold),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=20.0 if cfg.key == "cn" else 30.0, source="cdt_api")),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg3,
            patch("scripts.notifier.write_step_summary") as mock_summary3,
        ):
            r_hold = ecs_switch.main([])
        self.assertEqual(r_hold.decision.action, DecisionAction.HOLD)
        self.assertTrue(r_hold.success)
        self.assertFalse(r_hold.state_changed)
        mock_tg3.assert_not_called()
        mock_summary3.assert_called_once()

    def test_sg_open_failure_in_switch_aborts_stopping_active_node(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")
        cn_snaps = [
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1"),
            _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1"),
        ]
        intl_snaps = [
            _snap("Stopped", ip="", sg_id="sg-intl-1"),
            _snap("Running", ip="2.2.2.2", start_time=_iso_hours_ago(0.01), sg_id="sg-intl-1"),
        ]

        with (
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snaps.pop(0) if cfg.key == "cn" else intl_snaps.pop(0)),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=60.0 if cfg.key == "cn" else 20.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance") as mock_start,
            patch("scripts.aliyun_client.stop_instance") as mock_stop,
            patch("scripts.aliyun_client.wait_for_status", side_effect=lambda cl, cfg, st, **kw: st),
            patch(
                "scripts.aliyun_client.ensure_security_group_access",
                return_value=SecurityGroupRuleStatus("sg-intl-1", ready=False, mode="OPEN", detail="ERROR: RAM denied"),
            ),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                ecs_switch.main([])

        mock_start.assert_called_once()
        mock_stop.assert_not_called()
        mock_tg.assert_called_once()
        self.assertIn("安全组放行未就绪", str(ctx.exception))

    def test_cdt_failure_without_fallback_alerts_even_under_changes_only(self) -> None:
        from scripts import ecs_switch

        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")
        cn_hold = _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(2.0), sg_id="sg-cn-1")
        intl_hold = _snap("Stopped", ip="", sg_id="sg-intl-1")

        with (
            patch.dict(os.environ, _base_env(TG_NOTIFY_MODE="changes_only"), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_hold if cfg.key == "cn" else intl_hold),
            patch("scripts.aliyun_client.get_total_traffic_gb", return_value=TrafficQueryResult(usage_gb=None, error="Forbidden.CDT", source="none")),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary"),
        ):
            report = ecs_switch.main([])

        self.assertTrue(report.success)
        self.assertEqual(report.decision.action, DecisionAction.HOLD)
        self.assertIn("Forbidden.CDT", report.warning)
        mock_tg.assert_called_once()


class TestMainEntrypoint(unittest.TestCase):
    def test_dunder_main_no_duplicate_telegram_on_reported_error_and_alerts_on_unhandled_crash(self) -> None:
        import runpy

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(repo_root, "scripts", "ecs_switch.py")

        # 1. ReportedExecutionError raised by main() path -> sends report once, __main__ does NOT send duplicate error alert
        cn_client = MagicMock(name="cn_client")
        intl_client = MagicMock(name="intl_client")
        cn_snap = _snap("Running", ip="1.1.1.1", start_time=_iso_hours_ago(3.0), sg_id="sg-cn-1")
        intl_snap = _snap("Stopped", ip="", sg_id="sg-intl-1")

        with (
            patch.object(sys, "argv", [script_path]),
            patch.dict(os.environ, _base_env(), clear=True),
            patch("scripts.aliyun_client.create_ecs_client", side_effect=lambda c: cn_client if c.key == "cn" else intl_client),
            patch("scripts.aliyun_client.get_instance_snapshot", side_effect=lambda cl, cfg: cn_snap if cfg.key == "cn" else intl_snap),
            patch("scripts.aliyun_client.get_total_traffic_gb", side_effect=lambda cfg, **kw: TrafficQueryResult(usage_gb=60.0 if cfg.key == "cn" else 10.0, source="cdt_api")),
            patch("scripts.aliyun_client.start_instance", side_effect=RuntimeError("NoStock")),
            patch("scripts.aliyun_client.stop_instance"),
            patch("scripts.aliyun_client.ensure_security_group_access", return_value=SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY")),
            patch("scripts.notifier.send_telegram") as mock_tg,
            patch("scripts.notifier.write_step_summary"),
        ):
            with self.assertRaises(RuntimeError):
                runpy.run_path(script_path, run_name="__main__")
        self.assertEqual(mock_tg.call_count, 1)

        # 2. Unhandled ClientException("InvalidCredentials") before report stage -> best-effort error alert sent
        with (
            patch.object(sys, "argv", [script_path]),
            patch.dict(os.environ, _base_env(), clear=True),
            patch(
                "scripts.aliyun_client.create_ecs_client",
                side_effect=aliyun_client.ClientException(code="InvalidCredentials", message="bad key"),
            ),
            patch("scripts.notifier.send_telegram") as mock_tg_err,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                runpy.run_path(script_path, run_name="__main__")
        self.assertIn("AccessKey 无效", str(ctx.exception))
        self.assertEqual(mock_tg_err.call_count, 1)
        self.assertIn("AccessKey 无效", str(_get_arg(mock_tg_err.call_args, 2, "message")))


if __name__ == "__main__":
    unittest.main()
