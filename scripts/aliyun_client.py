from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

from scripts.models import (
    InstanceConfig,
    InstanceSnapshot,
    SecurityGroupRuleStatus,
    TrafficQueryResult,
)

_SDK_MISSING_MSG = "缺少阿里云 SDK 依赖，请先运行 pip install -r requirements.txt"

try:
    from alibabacloud_ecs20140526 import models as ecs_models
    from alibabacloud_ecs20140526.client import Client as EcsClient
except ImportError:  # pragma: no cover - offline test environments without SDK
    ecs_models = None  # type: ignore[assignment]
    EcsClient = None  # type: ignore[assignment,misc]

try:
    from alibabacloud_tea_openapi import models as open_api_models
    from alibabacloud_tea_openapi.exceptions import ClientException
except ImportError:  # pragma: no cover - offline test environments without SDK
    open_api_models = None  # type: ignore[assignment]

    class ClientException(Exception):  # type: ignore[no-redef]
        """Fallback ClientException when Aliyun Tea OpenAPI SDK is not installed."""

        def __init__(
            self,
            *,
            code: str | None = None,
            message: str | None = None,
            status_code: int | None = None,
            **kwargs: Any,
        ) -> None:
            self.code = code
            self.message = message
            self.status_code = status_code
            parts = [p for p in (code, message) if p]
            super().__init__(": ".join(parts) if parts else "")


def _client_exception_text(exc: Exception) -> str:
    return f"{getattr(exc, 'code', '') or ''} {getattr(exc, 'message', '') or ''} {exc}"


try:
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest
except ImportError:  # pragma: no cover - offline test environments without SDK
    AcsClient = None  # type: ignore[assignment,misc]
    CommonRequest = None  # type: ignore[assignment,misc]


def _make_ecs_request(class_name: str, **kwargs: Any) -> Any:
    if ecs_models is not None:
        request_cls = getattr(ecs_models, class_name)
        return request_cls(**kwargs)
    return SimpleNamespace(**kwargs)


def _decode_json_response(response: bytes | bytearray | str) -> dict[str, Any]:
    if isinstance(response, (bytes, bytearray)):
        text = response.decode("utf-8")
    else:
        text = str(response)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("阿里云接口返回非 JSON 对象")
    return data


def create_ecs_client(cfg: InstanceConfig) -> Any:
    if EcsClient is None or open_api_models is None:
        raise ImportError(_SDK_MISSING_MSG)
    return EcsClient(
        open_api_models.Config(
            access_key_id=cfg.access_key_id,
            access_key_secret=cfg.access_key_secret,
            region_id=cfg.region_id,
            endpoint=f"ecs.{cfg.region_id}.aliyuncs.com",
        )
    )


def extract_instance_ip(instance: object) -> str:
    public_ip_address = getattr(instance, "public_ip_address", None)
    public_ips = getattr(public_ip_address, "ip_address", None) if public_ip_address else None
    for ip in public_ips or []:
        if ip:
            return str(ip)

    eip_address = getattr(instance, "eip_address", None)
    eip_ip = getattr(eip_address, "ip_address", "") if eip_address else ""
    if eip_ip:
        return str(eip_ip)

    network_interfaces = getattr(instance, "network_interfaces", None)
    interfaces = getattr(network_interfaces, "network_interface", []) if network_interfaces else []
    for iface in interfaces or []:
        primary_ip = getattr(iface, "primary_ip_address", "")
        if primary_ip:
            return str(primary_ip)
    return ""


def get_instance_snapshot(client: Any, cfg: InstanceConfig) -> InstanceSnapshot:
    req = _make_ecs_request(
        "DescribeInstancesRequest",
        region_id=cfg.region_id,
        instance_ids=json.dumps([cfg.instance_id]),
    )
    resp = client.describe_instances(req)
    body = getattr(resp, "body", None)
    instances_obj = getattr(body, "instances", None) if body else None
    instances = getattr(instances_obj, "instance", None) if instances_obj else None
    if not instances:
        raise RuntimeError(f"{cfg.name} 无法获取实例信息，请检查实例ID/地域配置")

    instance = instances[0]
    status = getattr(instance, "status", "") or ""
    instance_name = getattr(instance, "instance_name", "") or ""
    public_ip = extract_instance_ip(instance)
    expired_time = getattr(instance, "expired_time", "") or ""
    start_time = getattr(instance, "start_time", "") or ""

    sg_obj = getattr(instance, "security_group_ids", None)
    if isinstance(sg_obj, list):
        security_group_ids = [str(sg_id) for sg_id in sg_obj if sg_id]
    elif sg_obj is not None:
        raw_sgs = getattr(sg_obj, "security_group_id", None)
        security_group_ids = [str(sg_id) for sg_id in raw_sgs if sg_id] if raw_sgs else []
    else:
        security_group_ids = []

    return InstanceSnapshot(
        status=status,
        instance_name=instance_name,
        public_ip=public_ip,
        expired_time=expired_time,
        start_time=start_time,
        security_group_ids=security_group_ids,
    )


def get_instance_status(client: Any, cfg: InstanceConfig) -> str:
    req = _make_ecs_request(
        "DescribeInstanceStatusRequest",
        region_id=cfg.region_id,
        instance_id=[cfg.instance_id],
    )
    resp = client.describe_instance_status(req)
    body = getattr(resp, "body", None)
    statuses_obj = getattr(body, "instance_statuses", None) if body else None
    statuses = getattr(statuses_obj, "instance_status", None) if statuses_obj else None
    if not statuses:
        raise RuntimeError(f"{cfg.name} 无法获取实例状态，请检查实例ID/地域配置")
    status = getattr(statuses[0], "status", "") or ""
    if not status:
        raise RuntimeError(f"{cfg.name} 无法获取实例状态，请检查实例ID/地域配置")
    return str(status)


def wait_for_status(
    client: Any,
    cfg: InstanceConfig,
    expected_status: str,
    timeout_seconds: int = 600,
    interval_seconds: int = 10,
) -> str:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        status = get_instance_status(client, cfg)
        if status == expected_status:
            return status
        time.sleep(interval_seconds)
    final_status = get_instance_status(client, cfg)
    if final_status == expected_status:
        return final_status
    raise TimeoutError(
        f"{cfg.name} 超时未达到目标状态 {expected_status}，当前状态: {final_status}"
    )


def wait_for_stable_status(
    client: Any,
    cfg: InstanceConfig,
    current_status: str,
    timeout_seconds: int = 180,
    interval_seconds: int = 10,
) -> str:
    if current_status == "Starting":
        return wait_for_status(
            client,
            cfg,
            "Running",
            timeout_seconds=timeout_seconds,
            interval_seconds=interval_seconds,
        )
    if current_status == "Stopping":
        return wait_for_status(
            client,
            cfg,
            "Stopped",
            timeout_seconds=timeout_seconds,
            interval_seconds=interval_seconds,
        )
    return current_status


def start_instance(client: Any, cfg: InstanceConfig) -> None:
    req = _make_ecs_request("StartInstanceRequest", instance_id=cfg.instance_id)
    try:
        client.start_instance(req)
    except ClientException as exc:
        message = _client_exception_text(exc)
        if "IncorrectInstanceStatus" in message and ("Starting" in message or "Running" in message):
            return
        raise


def stop_instance(client: Any, cfg: InstanceConfig) -> None:
    req = _make_ecs_request(
        "StopInstanceRequest",
        instance_id=cfg.instance_id,
        force_stop=False,
        stopped_mode="StopCharging",
    )
    try:
        client.stop_instance(req)
    except ClientException as exc:
        # 幂等处理：实例已处于 Stopping 或 Stopped 时，重复关机会返回 IncorrectInstanceStatus。
        # 此时视为“关机流程已触发”，交给后续轮询等待最终进入 Stopped。
        message = _client_exception_text(exc)
        if "IncorrectInstanceStatus" in message and ("Stopping" in message or "Stopped" in message):
            return
        raise


def wait_for_public_ip(
    client: Any,
    cfg: InstanceConfig,
    timeout_seconds: int = 120,
    interval_seconds: int = 5,
) -> str:
    deadline = time.time() + timeout_seconds
    latest_ip = ""
    while time.time() < deadline:
        snapshot = get_instance_snapshot(client, cfg)
        latest_ip = snapshot.public_ip
        if latest_ip:
            return latest_ip
        time.sleep(interval_seconds)
    return latest_ip


def build_security_group_request(
    action_name: str,
    cfg: InstanceConfig,
    security_group_id: str,
) -> Any:
    if CommonRequest is None:
        raise ImportError(_SDK_MISSING_MSG)
    req = CommonRequest()
    req.set_domain("ecs.aliyuncs.com")
    req.set_version("2014-05-26")
    req.set_action_name(action_name)
    req.set_method("POST")
    req.add_query_param("RegionId", cfg.region_id)
    req.add_query_param("SecurityGroupId", security_group_id)
    return req


def match_rule(item: dict[str, Any], policy: str) -> bool:
    direction = item.get("Direction")
    direction_ok = direction in (None, "") or str(direction).lower() == "ingress"
    return (
        direction_ok
        and (item.get("Policy") or "").lower() == (policy or "").lower()
        and (item.get("IpProtocol") or "").lower() == "all"
        and item.get("PortRange", "") == "-1/-1"
        and item.get("SourceCidrIp", "") == "0.0.0.0/0"
    )


def set_security_group_rule(
    client: Any,
    cfg: InstanceConfig,
    security_group_id: str,
    action_name: str,
    policy: str,
) -> None:
    req = build_security_group_request(action_name, cfg, security_group_id)
    req.add_query_param("IpProtocol", "all")
    req.add_query_param("PortRange", "-1/-1")
    req.add_query_param("SourceCidrIp", "0.0.0.0/0")
    req.add_query_param("Policy", policy)
    req.add_query_param("Priority", "1")
    req.add_query_param("NicType", "internet")
    client.do_action_with_exception(req)


def ensure_security_group_access(cfg: InstanceConfig, security_group_id: str) -> SecurityGroupRuleStatus:
    """
    默认保持安全组放行所有入站访问；若之前开启过流量保护，会回收 DROP 规则。
    """
    if AcsClient is None:
        raise ImportError(_SDK_MISSING_MSG)
    client = AcsClient(cfg.access_key_id, cfg.access_key_secret, cfg.region_id)
    describe_req = build_security_group_request("DescribeSecurityGroupAttribute", cfg, security_group_id)

    try:
        response = client.do_action_with_exception(describe_req)
        data = _decode_json_response(response)
        permissions = (data.get("Permissions") or {}).get("Permission") or []
        has_open_ingress = any(match_rule(item, "accept") for item in permissions)
        has_block_ingress = any(match_rule(item, "drop") for item in permissions)

        if has_block_ingress:
            set_security_group_rule(client, cfg, security_group_id, "RevokeSecurityGroup", "drop")

        if not has_open_ingress:
            set_security_group_rule(client, cfg, security_group_id, "AuthorizeSecurityGroup", "accept")

        return SecurityGroupRuleStatus(
            security_group_id=security_group_id,
            ready=True,
            mode="OPEN",
            detail="READY",
        )
    except Exception as exc:
        return SecurityGroupRuleStatus(
            security_group_id=security_group_id,
            ready=False,
            mode="OPEN",
            detail=f"ERROR: {exc}",
        )


def ensure_security_group_protection(cfg: InstanceConfig, security_group_id: str) -> SecurityGroupRuleStatus:
    """
    流量超过阈值时启用保护：添加 DROP ALL 入站规则，并回收 ACCEPT ALL 规则。
    """
    if AcsClient is None:
        raise ImportError(_SDK_MISSING_MSG)
    client = AcsClient(cfg.access_key_id, cfg.access_key_secret, cfg.region_id)
    describe_req = build_security_group_request("DescribeSecurityGroupAttribute", cfg, security_group_id)

    try:
        response = client.do_action_with_exception(describe_req)
        data = _decode_json_response(response)
        permissions = (data.get("Permissions") or {}).get("Permission") or []
        has_open_ingress = any(match_rule(item, "accept") for item in permissions)
        has_block_ingress = any(match_rule(item, "drop") for item in permissions)

        if has_open_ingress:
            set_security_group_rule(client, cfg, security_group_id, "RevokeSecurityGroup", "accept")
        if not has_block_ingress:
            set_security_group_rule(client, cfg, security_group_id, "AuthorizeSecurityGroup", "drop")

        return SecurityGroupRuleStatus(
            security_group_id=security_group_id,
            ready=True,
            mode="PROTECTED",
            detail="READY",
        )
    except Exception as exc:
        return SecurityGroupRuleStatus(
            security_group_id=security_group_id,
            ready=False,
            mode="PROTECTED",
            detail=f"ERROR: {exc}",
        )


def get_total_traffic_gb(
    cfg: InstanceConfig,
    max_retries: int = 3,
    retry_delay: float = 2.0,
) -> TrafficQueryResult:
    """
    查询账号在 CDT 的互联网总流量（GB）。
    参考 ListCdtInternetTraffic 接口；失败时按指数退避重试，并返回显式错误结果。
    """
    if AcsClient is None or CommonRequest is None:
        raise ImportError(_SDK_MISSING_MSG)

    request = CommonRequest()
    request.set_domain("cdt.aliyuncs.com")
    request.set_version("2021-08-13")
    request.set_action_name("ListCdtInternetTraffic")
    request.set_method("POST")

    client = AcsClient(cfg.access_key_id, cfg.access_key_secret, cfg.region_id)
    total_attempts = max(1, int(max_retries))
    last_exc: Exception | None = None

    for attempt in range(total_attempts):
        try:
            response = client.do_action_with_exception(request)
            response_json = _decode_json_response(response)
            traffic_details = response_json.get("TrafficDetails") or []
            total_bytes = sum(float(item.get("Traffic", 0) or 0) for item in traffic_details)
            return TrafficQueryResult(
                usage_gb=total_bytes / (1024**3),
                error="",
                source="cdt_api",
            )
        except Exception as exc:
            last_exc = exc
            if attempt < total_attempts - 1 and retry_delay > 0:
                time.sleep(retry_delay * (2**attempt))

    error_text = str(last_exc).strip() if last_exc is not None else "未知错误"
    if not error_text and last_exc is not None:
        error_text = type(last_exc).__name__
    return TrafficQueryResult(
        usage_gb=None,
        error=error_text,
        source="none",
    )
