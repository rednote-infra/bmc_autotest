# -*- coding: utf-8 -*-
"""一键日志用例的 SDK 厂商路由与显式 OEM 采集兼容辅助。

SDK 1.4.0 默认按 System.Manufacturer 识别厂商，未收录的贴牌名（例如
YLX Y742）会落到 GenericLogCollectStrategy，只查标准 CollectDiagnosticData。
RedfishClient(oem_vendor=...) 由 1.4.0 起提供，允许用例配置显式指定兼容的
OEM 策略；本模块集中处理身份匹配和该显式路径的兼容调用，不在仓库内改动 SDK。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def identity_matches(manufacturer: Any, model: Any, rule: Mapping[str, Any]) -> bool:
    """Manufacturer 精确匹配（忽略大小写/首尾空白）；配置了 Models 时还须匹配型号。"""
    if not isinstance(rule, Mapping):
        return False
    expected = _norm(rule.get("Manufacturer"))
    actual = _norm(manufacturer)
    if not expected or not actual or actual != expected:
        return False
    models = rule.get("Models")
    if isinstance(models, str):
        models = [models]
    allowed = {_norm(item) for item in (models or []) if _norm(item)}
    if allowed and _norm(model) not in allowed:
        return False
    return True


def resolve_oem_vendor(
    manufacturer: Any,
    model: Any,
    routes: Optional[Sequence[Mapping[str, Any]]],
) -> Optional[str]:
    """按身份路由表返回 SDK 厂商键；不匹配或未配置时返回 None，交给 SDK 自动识别。"""
    for route in routes or []:
        if not identity_matches(manufacturer, model, route):
            continue
        vendor = route.get("Vendor") or route.get("OemVendor")
        if isinstance(vendor, str) and vendor.strip():
            return vendor.strip().lower()
    return None


def collect_and_download_with_direct_task_polling(
    client: Any,
    output_path: str,
    *,
    diagnostic_data_type: Optional[str] = None,
    poll_interval: int = 5,
    timeout: int = 1800,
) -> str:
    """显式 OEM 策略下触发 → 按任务 URI 直接轮询 → 下载，兼容 SDK 1.4.0/1.4.1。

    1.4.0 把 Task.TaskState 改为资源级必填字段，且 ``wait_for_task(裸任务 ID)``
    会先枚举 TaskCollection；BMC 的集合成员若只有链接占位，会在开始轮询前抛
    RedfishMissingAttributeError，即使 GET 单个 Task 完全正常。这里复用 SDK 的
    公开分解接口：trigger 已返回带真实 ``@odata.id`` 的 Task，直接将该 URI 交给
    ``wait_for_task``（SDK 走单资源 GET），确认 Completed/OK 后再按显式 OEM 策略
    下载；不枚举 TaskCollection、不复用历史任务，也不修改 SDK 模型或全局状态。
    """
    task = client.collect_diagnostic_data(diagnostic_data_type=diagnostic_data_type)
    task_uri = getattr(task, "odata_id", None)
    if not task_uri:
        raise RuntimeError("OEM 日志采集已触发，但任务响应未包含 @odata.id，无法直接轮询")
    finished = client.wait_for_task(task_uri, poll_interval=poll_interval, timeout=timeout)
    state = getattr(finished, "task_state", None) or ""
    status = getattr(finished, "task_status", None) or ""
    if state != "Completed" or (status and status.upper() != "OK"):
        raise RuntimeError(
            f"OEM 日志采集任务未成功：{task_uri}，TaskState={state!r}，TaskStatus={status!r}"
        )
    return client.download_diagnostic_data(finished, output_path=output_path)
