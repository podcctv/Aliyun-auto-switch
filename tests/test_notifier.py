from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import io
import json
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from scripts import notifier
from scripts.models import (
    DecisionAction,
    ExecutionReport,
    InstanceConfig,
    InstanceSnapshot,
    NodeState,
    PolicyConfig,
    SecurityGroupRuleStatus,
    SwitchDecision,
)


class _StrictTelegramHTMLValidator(HTMLParser):
    """Verify Telegram HTML tags are strictly balanced and no raw unescaped '<' appears."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            raise AssertionError(f"Mismatched closing tag </{tag}>; open stack={self.stack}")
        self.stack.pop()


def _assert_balanced_telegram_html(testcase: unittest.TestCase, text: str) -> None:
    validator = _StrictTelegramHTMLValidator()
    validator.feed(text)
    validator.close()
    testcase.assertEqual(validator.stack, [], f"Unclosed HTML tags: {validator.stack}")


def _make_cfg(key: str, name: str | None = None) -> InstanceConfig:
    is_cn = key == "cn"
    return InstanceConfig(
        key=key,
        name=name or ("国内站" if is_cn else "国际站"),
        short_label="CN" if is_cn else "INTL",
        access_key_id="LTAI123456789012",
        access_key_secret="secret_key_1234567890",
        region_id="cn-hangzhou" if is_cn else "cn-hongkong",
        instance_id="i-cn-001" if is_cn else "i-intl-001",
    )


def _make_report(
    *,
    action: DecisionAction = DecisionAction.HOLD,
    cn_status: str = "Running",
    intl_status: str = "Stopped",
    cn_usage: float | None = 20.0,
    intl_usage: float | None = 30.0,
    cn_error: str = "",
    intl_error: str = "",
    dry_run: bool = False,
    force_switch: bool = False,
    tg_notify_mode: str = "always",
    tg_silent_hold: bool = False,
    success: bool = True,
    state_changed: bool = False,
    fallback_kept_active: bool = False,
    warning: str = "",
    target_on_key: str | None = "cn",
    target_off_key: str | None = "intl",
    protected_keys: tuple[str, ...] = (),
    sg_statuses: dict[str, SecurityGroupRuleStatus] | None = None,
    action_logs: list[str] | None = None,
    cn_name: str = "国内站",
    intl_name: str = "国际站",
) -> ExecutionReport:
    now = datetime(2026, 12, 14, 12, 37, 0, tzinfo=timezone(timedelta(hours=8)))
    policy = PolicyConfig(
        traffic_limit_gb=180.0,
        min_run_hours=1.0,
        max_run_hours=6.0,
        balance_threshold_gb=0.5,
        cron_jitter_minutes=10.0,
        force_switch=force_switch,
        dry_run=dry_run,
        tg_notify_mode=tg_notify_mode,
        tg_silent_hold=tg_silent_hold,
    )
    cn_state = NodeState(
        config=_make_cfg("cn", name=cn_name),
        snapshot=InstanceSnapshot(
            status=cn_status,
            instance_name="cn-ecs",
            public_ip="1.1.1.1" if cn_status == "Running" else "",
            security_group_ids=["sg-cn-1"],
        ),
        usage_gb=cn_usage,
        usage_source="cdt_api" if cn_usage is not None else "none",
        usage_error=cn_error,
        uptime_seconds=7200.0 if cn_status == "Running" else None,
        over_limit=(cn_usage is not None and cn_usage >= policy.traffic_limit_gb),
    )
    intl_state = NodeState(
        config=_make_cfg("intl", name=intl_name),
        snapshot=InstanceSnapshot(
            status=intl_status,
            instance_name="intl-ecs",
            public_ip="2.2.2.2" if intl_status == "Running" else "",
            security_group_ids=["sg-intl-1"],
        ),
        usage_gb=intl_usage,
        usage_source="cdt_api" if intl_usage is not None else "none",
        usage_error=intl_error,
        uptime_seconds=5400.0 if intl_status == "Running" else None,
        over_limit=(intl_usage is not None and intl_usage >= policy.traffic_limit_gb),
    )
    decision = SwitchDecision(
        action=action,
        target_on_key=target_on_key,
        target_off_key=target_off_key,
        protected_keys=protected_keys,
        reason="测试决策说明",
        headline_tag=action.value,
        balance_summary="CN 20.00 GB / INTL 30.00 GB",
        state_changed_expected=state_changed,
    )
    default_sgs = {
        "cn": SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="OPEN", detail="READY"),
        "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY"),
    }
    return ExecutionReport(
        now=now,
        decision=decision,
        policy=policy,
        cn_state=cn_state,
        intl_state=intl_state,
        sg_statuses=default_sgs if sg_statuses is None else sg_statuses,
        action_logs=["步骤1", "步骤2"] if action_logs is None else action_logs,
        success=success,
        state_changed=state_changed,
        fallback_kept_active=fallback_kept_active,
        warning=warning,
    )


class TestProgressBar(unittest.TestCase):
    def test_progress_bar_variants(self) -> None:
        self.assertEqual(notifier.build_progress_bar(0.0, 180.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(90.0, 180.0), "▰▰▰▰▰▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(180.0, 180.0), "▰▰▰▰▰▰▰▰▰▰")
        self.assertEqual(notifier.build_progress_bar(240.0, 180.0), "▰▰▰▰▰▰▰▰▰▰")
        self.assertEqual(notifier.build_progress_bar(-5.0, 180.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(None, 180.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(50.0, 0.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(50.0, -1.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(notifier.build_progress_bar(45.0, 180.0, width=8), "▰▰▱▱▱▱▱▱")


class TestReportFormatting(unittest.TestCase):
    def test_all_decision_actions_dry_run_and_fallback(self) -> None:
        cases = [
            ("SWITCH", _make_report(action=DecisionAction.SWITCH, cn_status="Stopped", intl_status="Running", target_on_key="intl", target_off_key="cn", state_changed=True)),
            ("HOLD", _make_report(action=DecisionAction.HOLD, cn_status="Running", intl_status="Stopped", target_on_key="cn", target_off_key="intl")),
            ("COLD_START", _make_report(action=DecisionAction.COLD_START, cn_status="Running", intl_status="Stopped", target_on_key="cn", target_off_key="intl", state_changed=True)),
            ("DUAL_RUNNING_FIX", _make_report(action=DecisionAction.DUAL_RUNNING_FIX, cn_status="Running", intl_status="Stopped", target_on_key="cn", target_off_key="intl", state_changed=True)),
            (
                "SINGLE_SURVIVOR",
                _make_report(
                    action=DecisionAction.SINGLE_SURVIVOR,
                    cn_status="Stopped",
                    intl_status="Running",
                    cn_usage=182.0,
                    intl_usage=40.0,
                    target_on_key="intl",
                    target_off_key="cn",
                    protected_keys=("cn",),
                    sg_statuses={
                        "cn": SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY"),
                        "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY"),
                    },
                    state_changed=True,
                ),
            ),
            (
                "DUAL_SHUTDOWN",
                _make_report(
                    action=DecisionAction.DUAL_SHUTDOWN,
                    cn_status="Stopped",
                    intl_status="Stopped",
                    cn_usage=180.5,
                    intl_usage=185.0,
                    target_on_key=None,
                    target_off_key=None,
                    protected_keys=("cn", "intl"),
                    sg_statuses={
                        "cn": SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY"),
                        "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="PROTECTED", detail="READY"),
                    },
                    state_changed=True,
                ),
            ),
            ("DRY_RUN", _make_report(action=DecisionAction.SWITCH, dry_run=True, state_changed=False)),
            ("FALLBACK", _make_report(action=DecisionAction.SWITCH, fallback_kept_active=True, success=False, warning="NoStock")),
        ]
        for label, report in cases:
            with self.subTest(label=label):
                msg = notifier.format_report_message(report)
                self.assertLessEqual(len(msg), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
                _assert_balanced_telegram_html(self, msg)
                self.assertIn("<blockquote expandable>", msg)
                self.assertIn("</blockquote>", msg)

    def test_dual_shutdown_hides_online_node_and_shows_sg_protection(self) -> None:
        report = _make_report(
            action=DecisionAction.DUAL_SHUTDOWN,
            cn_status="Stopped",
            intl_status="Stopped",
            cn_usage=181.0,
            intl_usage=185.0,
            target_on_key=None,
            target_off_key=None,
            protected_keys=("cn", "intl"),
            sg_statuses={
                "cn": SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY"),
                "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="PROTECTED", detail="READY"),
            },
        )
        msg = notifier.format_report_message(report)
        self.assertIn("安全组保护状态", msg)
        self.assertNotIn("在线节点", msg)
        self.assertIn("🔒 阻断", msg)
        self.assertIn("待下个计费周期清零后自动恢复", msg)

    def test_single_survivor_shows_both_online_survivor_and_protected_node(self) -> None:
        report = _make_report(
            action=DecisionAction.SINGLE_SURVIVOR,
            cn_status="Stopped",
            intl_status="Running",
            cn_usage=183.0,
            intl_usage=45.0,
            target_on_key="intl",
            target_off_key="cn",
            protected_keys=("cn",),
            sg_statuses={
                "cn": SecurityGroupRuleStatus("sg-cn-1", ready=True, mode="PROTECTED", detail="READY"),
                "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY"),
            },
        )
        msg = notifier.format_report_message(report)
        self.assertIn("在线节点 · 国际站", msg)
        self.assertIn("熔断保护 · 国内站", msg)
        self.assertIn("🔒 阻断", msg)
        self.assertIn("🟢 放行", msg)
        self.assertIn("国际站将持续在线，直至达到 180 GB 阈值", msg)

    def test_telegram_expandable_logs_filter_redundant_policy_noise(self) -> None:
        report = _make_report(
            action=DecisionAction.SINGLE_SURVIVOR,
            cn_status="Stopped",
            intl_status="Running",
            cn_usage=190.0,
            intl_usage=10.0,
            target_on_key="intl",
            target_off_key="cn",
            protected_keys=("cn",),
            action_logs=[
                "🔍 策略: 阈值 180 GB | 轮换 1~6h | dry_run=False | force_switch=False",
                "🧠 决策 [SINGLE_SURVIVOR]: 国内站超限，国际站保活",
                "⚖️ 均衡: CN 190.00 GB 已超限",
                "⚡ 动作: 保活节点 国际站 (INTL) 已开机",
                "✅ 结果: CN=Stopped | INTL=Running | state_changed=True",
            ],
        )
        tg_msg = notifier.format_report_message(report)
        self.assertNotIn("dry_run=False", tg_msg)
        self.assertNotIn("⚖️ 均衡:", tg_msg)
        self.assertIn("1. 🧠 国内站超限，国际站保活", tg_msg)
        self.assertIn("2. ⚡ 保活节点 国际站 (INTL) 已开机", tg_msg)
        # Console log and Step Summary retain full raw logs
        self.assertIn("dry_run=False", notifier.format_console_log(report))
        self.assertIn("dry_run=False", notifier.format_step_summary(report))

    def test_html_escaping_in_node_names_errors_and_logs(self) -> None:
        payload = "<script>alert('xss')</script> & >"
        report = _make_report(
            action=DecisionAction.HOLD,
            cn_name=f"CN {payload}",
            cn_usage=None,
            cn_error=f"CDT err {payload}",
            warning=f"Warn {payload}",
            sg_statuses={
                "cn": SecurityGroupRuleStatus("sg-cn-1", ready=False, mode="OPEN", detail=f"ERR {payload}"),
                "intl": SecurityGroupRuleStatus("sg-intl-1", ready=True, mode="OPEN", detail="READY"),
            },
            action_logs=[f"Log {payload}"],
        )
        msg = notifier.format_report_message(report)
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;alert('xss')&lt;/script&gt; &amp; &gt;", msg)
        _assert_balanced_telegram_html(self, msg)

        err_msg = notifier.format_error_message(report.now, f"Boom {payload}", stage=f"Stage {payload}")
        self.assertNotIn("<script>", err_msg)
        self.assertIn("&lt;script&gt;", err_msg)
        self.assertLessEqual(len(err_msg), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
        _assert_balanced_telegram_html(self, err_msg)

    def test_length_limit_4096_with_huge_logs_and_errors(self) -> None:
        huge_logs = [f"Step {i}: <tag>&" + ("X" * 300) for i in range(100)]
        huge_err = "<err>&>" + ("E" * 10000)
        report = _make_report(
            action=DecisionAction.HOLD,
            cn_usage=None,
            cn_error=huge_err,
            warning=huge_err,
            action_logs=huge_logs,
        )
        msg = notifier.format_report_message(report)
        self.assertLessEqual(len(msg), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
        _assert_balanced_telegram_html(self, msg)

        single_huge_log_report = _make_report(action_logs=["<tag>&" + ("Y" * 10000)])
        msg_single = notifier.format_report_message(single_huge_log_report)
        self.assertLessEqual(len(msg_single), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
        _assert_balanced_telegram_html(self, msg_single)

        err_msg = notifier.format_error_message(report.now, huge_err, stage="execute")
        self.assertLessEqual(len(err_msg), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
        _assert_balanced_telegram_html(self, err_msg)

        # Prefix overflow (massive node names with HTML chars + errors + warnings)
        huge_name = "<node>&" * 600
        overflow_report = _make_report(
            action=DecisionAction.HOLD,
            cn_name=huge_name,
            intl_name=huge_name,
            cn_usage=None,
            cn_error=huge_err,
            warning=huge_err,
            action_logs=huge_logs,
        )
        msg_overflow = notifier.format_report_message(overflow_report)
        self.assertLessEqual(len(msg_overflow), notifier.TELEGRAM_MAX_MESSAGE_LENGTH)
        self.assertNotIn("<node>", msg_overflow)
        _assert_balanced_telegram_html(self, msg_overflow)


class TestNotificationPolicyAndSending(unittest.TestCase):
    def test_should_send_notification_rules(self) -> None:
        # always mode
        r_hold_always = _make_report(action=DecisionAction.HOLD, tg_notify_mode="always", state_changed=False)
        self.assertEqual(notifier.should_send_notification(r_hold_always), (True, False))

        # tg_silent_hold on routine unchanged HOLD
        r_hold_silent = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="always", tg_silent_hold=True, state_changed=False
        )
        self.assertEqual(notifier.should_send_notification(r_hold_silent), (True, True))

        # changes_only skips routine unchanged HOLD
        r_hold_changes_only = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="changes_only", tg_silent_hold=True, state_changed=False
        )
        self.assertEqual(notifier.should_send_notification(r_hold_changes_only), (False, True))

        # changes_only sends SWITCH / state_changed with disable_notification=False
        r_switch = _make_report(
            action=DecisionAction.SWITCH, tg_notify_mode="changes_only", tg_silent_hold=True, state_changed=True
        )
        self.assertEqual(notifier.should_send_notification(r_switch), (True, False))

        # changes_only sends on error, warning, dry_run, force_switch
        r_err = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="changes_only", tg_silent_hold=True, success=False
        )
        self.assertEqual(notifier.should_send_notification(r_err), (True, False))

        r_warn = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="changes_only", tg_silent_hold=True, warning="CDT warn"
        )
        self.assertEqual(notifier.should_send_notification(r_warn), (True, False))

        r_dry = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="changes_only", tg_silent_hold=False, dry_run=True
        )
        self.assertEqual(notifier.should_send_notification(r_dry), (True, False))

        r_force = _make_report(
            action=DecisionAction.HOLD, tg_notify_mode="changes_only", tg_silent_hold=False, force_switch=True
        )
        self.assertEqual(notifier.should_send_notification(r_force), (True, False))

    def test_send_telegram_urllib_fallback_when_requests_none(self) -> None:
        captured: list[tuple[str, dict[str, object]]] = []

        class FakeResp:
            status = 200

            def read(self) -> bytes:
                return b'{"ok": true}'

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def fake_urlopen(req: object, timeout: float = 15.0) -> FakeResp:
            captured.append((req.full_url, json.loads(req.data.decode("utf-8"))))  # type: ignore[attr-defined]
            return FakeResp()

        with patch.object(notifier, "requests", None), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            notifier.send_telegram("bot123", "chat456", "<b>Hello</b>", disable_notification=True)

        self.assertEqual(len(captured), 1)
        url, payload = captured[0]
        self.assertEqual(url, "https://api.telegram.org/botbot123/sendMessage")
        self.assertEqual(payload["chat_id"], "chat456")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertTrue(payload["disable_web_page_preview"])
        self.assertTrue(payload["disable_notification"])

    def test_send_telegram_http_400_plain_text_fallback_retry(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_urlopen(req: object, timeout: float = 15.0) -> object:
            payload = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
            calls.append(payload)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    url=req.full_url,  # type: ignore[attr-defined]
                    code=400,
                    msg="Bad Request",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"ok": false, "description": "Bad Request: can\'t parse entities"}'),
                )

            class OkResp:
                status = 200

                def read(self) -> bytes:
                    return b'{"ok": true}'

                def __enter__(self) -> "OkResp":
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

            return OkResp()

        with patch.object(notifier, "requests", None), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            notifier.send_telegram("tok", "cid", "<b>Alert &amp; Info</b>")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", calls[1])
        self.assertEqual(calls[1]["text"], "Alert & Info")

    def test_send_telegram_http_500_and_429_retries_with_backoff(self) -> None:
        fake_requests = SimpleNamespace(
            post=MagicMock(
                side_effect=[
                    SimpleNamespace(status_code=429, text="Too Many Requests"),
                    SimpleNamespace(status_code=502, text="Bad Gateway"),
                    SimpleNamespace(status_code=200, text='{"ok": true}'),
                ]
            )
        )
        with patch.object(notifier, "requests", fake_requests), patch("time.sleep") as mock_sleep:
            notifier.send_telegram("tok", "cid", "<b>OK</b>", max_retries=3, retry_delay=1.5)

        self.assertEqual(fake_requests.post.call_count, 3)
        self.assertEqual([call.args[0] for call in mock_sleep.call_args_list], [1.5, 3.0])

        # Exhaust retries -> raises RuntimeError
        always_500 = SimpleNamespace(
            post=MagicMock(return_value=SimpleNamespace(status_code=500, text="Internal Server Error"))
        )
        with patch.object(notifier, "requests", always_500), patch("time.sleep") as mock_sleep2:
            with self.assertRaises(RuntimeError):
                notifier.send_telegram("tok", "cid", "<b>Fail</b>", max_retries=3, retry_delay=0.5)
        self.assertEqual(always_500.post.call_count, 3)
        self.assertEqual([call.args[0] for call in mock_sleep2.call_args_list], [0.5, 1.0])

    def test_format_and_write_step_summary_and_console_log(self) -> None:
        report = _make_report(
            action=DecisionAction.SWITCH,
            cn_name="国内|站",
            warning="测试告警",
            state_changed=True,
        )
        md = notifier.format_step_summary(report)
        self.assertIn("| 节点 | 地域 | 实例 ID |", md)
        self.assertIn("国内\\|站", md)
        self.assertIn("> ⚠️ **告警**：测试告警", md)
        self.assertIn("`SWITCH`", md)

        console = notifier.format_console_log(report)
        self.assertIn("[SUCCESS] (SWITCH)", console)
        self.assertIn("[WARN] 测试告警", console)

        # Unset GITHUB_STEP_SUMMARY is a safe no-op
        with patch.dict(os.environ, {}, clear=True):
            notifier.write_step_summary(report)

        with tempfile.TemporaryDirectory() as tmpdir:
            summary_file = os.path.join(tmpdir, "nested", "summary.md")
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary_file}, clear=True):
                notifier.write_step_summary(report)
            with open(summary_file, encoding="utf-8") as fh:
                written = fh.read()
            self.assertEqual(written, md)


if __name__ == "__main__":
    unittest.main()
