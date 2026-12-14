from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from scripts import aliyun_client
from scripts.models import InstanceConfig


def _cfg(key: str = "cn") -> InstanceConfig:
    return InstanceConfig(
        key=key,
        name="国内站" if key == "cn" else "国际站",
        short_label="CN" if key == "cn" else "INTL",
        access_key_id="LTAI123456789012",
        access_key_secret="secret_key_1234567890",
        region_id="cn-hangzhou" if key == "cn" else "cn-hongkong",
        instance_id="i-cn-001" if key == "cn" else "i-intl-001",
    )


class _FakeCommonRequest:
    def __init__(self) -> None:
        self.domain = ""
        self.version = ""
        self.action_name = ""
        self.method = ""
        self.query_params: dict[str, str] = {}

    def set_domain(self, val: str) -> None:
        self.domain = val

    def set_version(self, val: str) -> None:
        self.version = val

    def set_action_name(self, val: str) -> None:
        self.action_name = val

    def set_method(self, val: str) -> None:
        self.method = val

    def add_query_param(self, k: str, v: str) -> None:
        self.query_params[k] = v


class TestAliyunClient(unittest.TestCase):
    def test_extract_instance_ip_fallbacks(self) -> None:
        inst_pub = SimpleNamespace(
            public_ip_address=SimpleNamespace(ip_address=["1.2.3.4"]),
            eip_address=SimpleNamespace(ip_address="5.6.7.8"),
            network_interfaces=SimpleNamespace(network_interface=[SimpleNamespace(primary_ip_address="10.0.0.1")]),
        )
        self.assertEqual(aliyun_client.extract_instance_ip(inst_pub), "1.2.3.4")

        inst_eip = SimpleNamespace(
            public_ip_address=SimpleNamespace(ip_address=[]),
            eip_address=SimpleNamespace(ip_address="5.6.7.8"),
            network_interfaces=None,
        )
        self.assertEqual(aliyun_client.extract_instance_ip(inst_eip), "5.6.7.8")

        inst_eni = SimpleNamespace(
            public_ip_address=None,
            eip_address=None,
            network_interfaces=SimpleNamespace(network_interface=[SimpleNamespace(primary_ip_address="10.0.0.2")]),
        )
        self.assertEqual(aliyun_client.extract_instance_ip(inst_eni), "10.0.0.2")
        self.assertEqual(aliyun_client.extract_instance_ip(SimpleNamespace()), "")

    def test_get_instance_snapshot_and_empty_error(self) -> None:
        client = MagicMock()
        instance = SimpleNamespace(
            status="Running",
            instance_name="cn-node",
            public_ip_address=SimpleNamespace(ip_address=["47.1.2.3"]),
            expired_time="2027-01-01T00:00Z",
            start_time="2026-12-14T01:38Z",
            security_group_ids=SimpleNamespace(security_group_id=["sg-1", "sg-2"]),
        )
        client.describe_instances.return_value = SimpleNamespace(
            body=SimpleNamespace(instances=SimpleNamespace(instance=[instance]))
        )
        snap = aliyun_client.get_instance_snapshot(client, _cfg())
        self.assertEqual(snap.status, "Running")
        self.assertEqual(snap.instance_name, "cn-node")
        self.assertEqual(snap.public_ip, "47.1.2.3")
        self.assertEqual(snap.start_time, "2026-12-14T01:38Z")
        self.assertEqual(snap.security_group_ids, ["sg-1", "sg-2"])

        client.describe_instances.return_value = SimpleNamespace(
            body=SimpleNamespace(instances=SimpleNamespace(instance=[]))
        )
        with self.assertRaises(RuntimeError):
            aliyun_client.get_instance_snapshot(client, _cfg())

    def test_start_and_stop_instance_idempotency(self) -> None:
        client = MagicMock()
        client.start_instance.side_effect = aliyun_client.ClientException(
            code="IncorrectInstanceStatus",
            message="instance is Starting",
        )
        aliyun_client.start_instance(client, _cfg())  # Should not raise

        client.start_instance.side_effect = aliyun_client.ClientException(
            code="OperationDenied.NoStock",
            message="NoStock",
        )
        with self.assertRaises(aliyun_client.ClientException):
            aliyun_client.start_instance(client, _cfg())

        client.stop_instance.side_effect = aliyun_client.ClientException(
            code="IncorrectInstanceStatus",
            message="instance is Stopping",
        )
        aliyun_client.stop_instance(client, _cfg())  # Should not raise

        client.stop_instance.side_effect = aliyun_client.ClientException(
            code="IncorrectInstanceStatus",
            message="instance is Stopped",
        )
        aliyun_client.stop_instance(client, _cfg())  # Should not raise

    def test_wait_for_stable_status(self) -> None:
        client = MagicMock()
        statuses = ["Starting", "Running"]
        with (
            patch.object(aliyun_client, "get_instance_status", side_effect=lambda *a: statuses.pop(0)),
            patch("time.sleep"),
        ):
            res = aliyun_client.wait_for_stable_status(client, _cfg(), "Starting", timeout_seconds=30, interval_seconds=1)
        self.assertEqual(res, "Running")

        statuses_stop = ["Stopping", "Stopped"]
        with (
            patch.object(aliyun_client, "get_instance_status", side_effect=lambda *a: statuses_stop.pop(0)),
            patch("time.sleep"),
        ):
            res2 = aliyun_client.wait_for_stable_status(client, _cfg(), "Stopping", timeout_seconds=30, interval_seconds=1)
        self.assertEqual(res2, "Stopped")

        self.assertEqual(aliyun_client.wait_for_stable_status(client, _cfg(), "Running"), "Running")

    def test_security_group_access_and_protection_preserve_params(self) -> None:
        sent_requests: list[_FakeCommonRequest] = []

        class FakeAcsClient:
            def __init__(self, ak: str, sk: str, region: str) -> None:
                self.region = region

            def do_action_with_exception(self, req: _FakeCommonRequest) -> bytes:
                sent_requests.append(req)
                if req.action_name == "DescribeSecurityGroupAttribute":
                    if getattr(FakeAcsClient, "mode", "has_drop") == "has_drop":
                        return json.dumps(
                            {
                                "Permissions": {
                                    "Permission": [
                                        {
                                            "Direction": "ingress",
                                            "Policy": "Drop",
                                            "IpProtocol": "ALL",
                                            "PortRange": "-1/-1",
                                            "SourceCidrIp": "0.0.0.0/0",
                                        }
                                    ]
                                }
                            }
                        ).encode("utf-8")
                    return json.dumps(
                        {
                            "Permissions": {
                                "Permission": [
                                    {
                                        "Direction": "ingress",
                                        "Policy": "Accept",
                                        "IpProtocol": "ALL",
                                        "PortRange": "-1/-1",
                                        "SourceCidrIp": "0.0.0.0/0",
                                    }
                                ]
                            }
                        }
                    ).encode("utf-8")
                return b"{}"

        FakeAcsClient.mode = "has_drop"  # type: ignore[attr-defined]
        with (
            patch.object(aliyun_client, "AcsClient", FakeAcsClient),
            patch.object(aliyun_client, "CommonRequest", _FakeCommonRequest),
        ):
            res_open = aliyun_client.ensure_security_group_access(_cfg(), "sg-test-1")

        self.assertTrue(res_open.ready)
        self.assertEqual(res_open.mode, "OPEN")
        actions = [(r.action_name, r.query_params.get("Policy"), r.query_params.get("NicType")) for r in sent_requests]
        self.assertEqual(
            actions,
            [
                ("DescribeSecurityGroupAttribute", None, None),
                ("RevokeSecurityGroup", "drop", "internet"),
                ("AuthorizeSecurityGroup", "accept", "internet"),
            ],
        )
        self.assertTrue(all(r.domain == "ecs.aliyuncs.com" for r in sent_requests))

        sent_requests.clear()
        FakeAcsClient.mode = "has_accept"  # type: ignore[attr-defined]
        with (
            patch.object(aliyun_client, "AcsClient", FakeAcsClient),
            patch.object(aliyun_client, "CommonRequest", _FakeCommonRequest),
        ):
            res_prot = aliyun_client.ensure_security_group_protection(_cfg(), "sg-test-1")

        self.assertTrue(res_prot.ready)
        self.assertEqual(res_prot.mode, "PROTECTED")
        actions_prot = [(r.action_name, r.query_params.get("Policy"), r.query_params.get("NicType")) for r in sent_requests]
        self.assertEqual(
            actions_prot,
            [
                ("DescribeSecurityGroupAttribute", None, None),
                ("RevokeSecurityGroup", "accept", "internet"),
                ("AuthorizeSecurityGroup", "drop", "internet"),
            ],
        )

    def test_get_total_traffic_gb_sums_bytes_retries_and_reports_errors(self) -> None:
        attempts = 0
        captured_reqs: list[_FakeCommonRequest] = []

        class FlakyAcsClient:
            def __init__(self, ak: str, sk: str, region: str) -> None:
                pass

            def do_action_with_exception(self, req: _FakeCommonRequest) -> bytes:
                nonlocal attempts
                attempts += 1
                captured_reqs.append(req)
                if attempts == 1:
                    raise RuntimeError("temporary network timeout")
                return json.dumps(
                    {
                        "TrafficDetails": [
                            {"Traffic": 5 * (1024**3)},
                            {"Traffic": int(2.5 * (1024**3))},
                        ]
                    }
                ).encode("utf-8")

        with (
            patch.object(aliyun_client, "AcsClient", FlakyAcsClient),
            patch.object(aliyun_client, "CommonRequest", _FakeCommonRequest),
            patch("time.sleep") as mock_sleep,
        ):
            res = aliyun_client.get_total_traffic_gb(_cfg(), max_retries=3, retry_delay=1.5)

        self.assertEqual(attempts, 2)
        self.assertAlmostEqual(res.usage_gb, 7.5, places=6)
        self.assertEqual(res.source, "cdt_api")
        self.assertEqual(res.error, "")
        mock_sleep.assert_called_once_with(1.5)
        self.assertEqual(captured_reqs[0].domain, "cdt.aliyuncs.com")
        self.assertEqual(captured_reqs[0].action_name, "ListCdtInternetTraffic")

        class AlwaysFailAcsClient:
            def __init__(self, ak: str, sk: str, region: str) -> None:
                pass

            def do_action_with_exception(self, req: _FakeCommonRequest) -> bytes:
                raise RuntimeError("Forbidden.RAM")

        with (
            patch.object(aliyun_client, "AcsClient", AlwaysFailAcsClient),
            patch.object(aliyun_client, "CommonRequest", _FakeCommonRequest),
            patch("time.sleep") as mock_sleep2,
        ):
            res_fail = aliyun_client.get_total_traffic_gb(_cfg(), max_retries=3, retry_delay=0.5)

        self.assertIsNone(res_fail.usage_gb)
        self.assertEqual(res_fail.source, "none")
        self.assertIn("Forbidden.RAM", res_fail.error)
        self.assertEqual([c.args[0] for c in mock_sleep2.call_args_list], [0.5, 1.0])


if __name__ == "__main__":
    unittest.main()
