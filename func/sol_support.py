#!/bin/python
"""
SOL（Serial Over LAN）用例公共逻辑：LogService 发现、原始 JSON 审计、ipmitool 实时通道采集。

背景（2026-12-21 实机验证）：
  1. managers_021 / managers_023 原实现把 OEM 资源 ``Managers/{id}/SOLSourceControlInfo``
     当作唯一入口；该固件不发布它（404），两条用例直接 FAIL，023 甚至没有执行 ipmitool；
  2. 固件实际提供标准 ``Systems/{id}/LogServices/SOL``（200），其 ``#LogService.DownloadLog``
      空请求体可直接导出 SOL 串口日志；
  3. ``ipmitool sol activate`` 成功时 stdout 只有横幅 ``[SOL Session operational...]``
     （非 TTY 下 stderr 另有 ``tcgetattr`` 告警），"输出字节数 > 0" 会被横幅满足 → 假 PASS。
  4. 实时通道有两个失真陷阱（均已实测）：stdin 用 DEVNULL 时 EOF 被当成"用户结束会话"，
     会话在横幅后 0.7 秒自退；stdout 非 TTY 时是全缓冲，强杀会丢掉缓冲里的横幅，
     把"会话已建立"误判成"未建立"。处理方式见 ``capture_ipmitool_sol()``。

因此本模块提供：
  - ``find_sol_log_service()``  跨 Systems / Managers 两侧按 SOL 特征定位 LogService；
  - ``raw_resource()``          取线上原始 JSON（字段审计必须基于原始 JSON——SDK 模型的
                                ``model_dump(exclude_none=False)`` 会把模型里未出现的字段
                                补成 None，会把"字段缺失"误报成"字段存在"）；
  - ``audit_sol_log_service()`` 标准合规项 + 厂商扩展项分层判据（FAIL / WARNING）；
  - ``audit_sol_source_payload()`` OEM SOLSourceControlInfo 通道的原有三项判据；
  - ``strip_ipmitool_noise()`` / ``capture_ipmitool_sol()`` 剔除横幅与告警后再判实时输出。

本模块不 import redfish_sdk，便于离线单元测试（tests/test_sol_support.py）。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from func.common_function import CommonFunction

SOL_ID = "SOL"
# 其他厂商命名（小写关键字，作为独立大写词 SOL 的补充）。
SOL_NAME_HINTS = ("serial over lan", "serialoverlan")

DOWNLOAD_ACTION = "#LogService.DownloadLog"
# DMTF LogService v1_0_0–v1_5_0：OverWritePolicy 是不可空枚举。
OVERWRITE_POLICY_VALUES = ("Unknown", "WrapsWhenFull", "NeverOverWrites")
# DMTF LogService LogEntryType 枚举（含后续版本新增的 CXL）。
LOG_ENTRY_TYPE_VALUES = ("Event", "SEL", "Multiple", "OEM", "CXL")
JSONSCHEMAS_URI = "/redfish/v1/JsonSchemas"

PASS = "PASS"
FAIL = "FAIL"
WARNING = "WARNING"

# 严格匹配：SOL 必须是独立大写词（避免 "console" / "solution" 之类子串误命中）。
_SOL_WORD_RE = re.compile(r"\bSOL\b")
_ODATA_TYPE_RE = re.compile(r"#LogService\.(v\d+_\d+_\d+)\.LogService")
_BANNER_RE = re.compile(rb"\[SOL Session operational[^\]]*\]")
_TCGETATTR_RE = re.compile(rb"tcgetattr:[^\r\n]*")
_ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TIMESTAMP_RE = re.compile(r"20\d\d[-/]\d\d[-/]\d\d[ T]\d\d:\d\d")


def _check(label: str, ok: bool, detail: str = "", level: str = FAIL) -> Dict[str, str]:
    """构造一条检查记录；不通过时按 ``level`` 记 FAIL 或 WARNING。"""
    return {"label": label, "result": PASS if ok else level, "detail": detail}


def make_check(label: str, ok: bool, detail: str = "", level: str = FAIL) -> Dict[str, str]:
    """构造一条检查记录（公开给用例脚本使用，语义同 :func:`_check`）。"""
    return _check(label, ok, detail, level)


# ---------------------------------------------------------------------------
# LogService 发现
# ---------------------------------------------------------------------------


def _match_log_id(svc: Any, log_id: str) -> bool:
    """按 Id 或 @odata.id 末尾段精确匹配（大小写敏感，与 BMC 保持一致）。"""
    if (getattr(svc, "id", None) or "") == log_id:
        return True
    return (getattr(svc, "odata_id", None) or "").rstrip("/").endswith(f"/{log_id}")


def _is_sol_log_service(svc: Any) -> bool:
    """按 Id / Name 判断是否为 SOL 日志服务。"""
    svc_id = getattr(svc, "id", None) or ""
    name = getattr(svc, "name", None) or ""
    if svc_id.upper() == SOL_ID:
        return True
    if _SOL_WORD_RE.search(name) or _SOL_WORD_RE.search(svc_id):
        return True
    low = f"{name} {svc_id}".lower()
    return any(hint in low for hint in SOL_NAME_HINTS)


def find_sol_log_service(client: Any, log_id: Optional[str] = None) -> Tuple[Any, Optional[str]]:
    """跨 Systems / Managers 两侧查找 SOL LogService。

    返回 ``(Log 对象, source)``，``source`` 为 ``"Systems"`` 或 ``"Managers"``；
    两侧都没有匹配到时返回 ``(None, None)``——**不做"取第一个"的兜底**，
    因为把别的日志服务当成 SOL 会让判据整体失真。

    Args:
        client: 已初始化的 redfish_sdk.RedfishClient。
        log_id: 可选，显式指定 LogService Id（精确匹配优先于关键字）。
    """
    candidates = (
        ("Systems", client.get_system_log_services),
        ("Managers", client.get_manager_log_services),
    )
    for source, getter in candidates:
        try:
            services = getter()
        except Exception as e:  # noqa: BLE001 — 单侧不可用不应中断整体查找
            CommonFunction.print_log("WARNING", f"{source} 侧 LogServices 不可用：{e}")
            continue
        if not services:
            CommonFunction.print_log("INFO", f"{source} 侧未发现 LogService")
            continue

        available = [getattr(svc, "id", None) or getattr(svc, "odata_id", None) for svc in services]
        CommonFunction.print_log("INFO", f"{source} 侧 Log Services: {available}")

        if log_id:
            for svc in services:
                if _match_log_id(svc, log_id):
                    return svc, source

        for svc in services:
            if _is_sol_log_service(svc):
                return svc, source

    CommonFunction.print_log("ERROR", "Systems 和 Managers 两侧均未找到 SOL LogService")
    return None, None


# ---------------------------------------------------------------------------
# 原始 JSON 访问
# ---------------------------------------------------------------------------


def raw_resource(client: Any, odata_id: str) -> Dict[str, Any]:
    """取线上原始 JSON（字段审计必须基于原始 JSON，不能用模型 dump）。"""
    data = client.get_raw(odata_id)
    if not isinstance(data, dict):
        raise ValueError(f"{odata_id} 响应不是 JSON 对象（实际 {type(data).__name__}）")
    return data


def payload_of_model(model: Any) -> Dict[str, Any]:
    """把 SDK 模型还原成字段字典（仅在拿不到 @odata.id、无法再 GET 原始 JSON 时兜底）。"""
    data: Dict[str, Any] = {}
    try:
        dumped = model.model_dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            data.update(dumped)
    except Exception:  # noqa: BLE001 — 兜底路径不应因模型差异中断
        pass
    extra = getattr(model, "model_extra", None) or {}
    if isinstance(extra, dict):
        data.update(extra)
    return data


def download_sol_log(client: Any, svc: Any, source: str, output_path: Optional[str]):
    """按 LogService 所在侧调用 SDK 的下载动作封装。

    传 ``@odata.id``（而不是 Id）以避免同 Id 多服务时 SDK 判为歧义；没有
    ``@odata.id`` 时退回 Id。动作 target 由 SDK 从资源 ``Actions`` 块发现，
    不做 URL 拼接。
    """
    log_ref = getattr(svc, "odata_id", None) or getattr(svc, "id", None)
    if source == "Managers":
        return client.download_manager_log(log_ref, output_path=output_path)
    return client.download_system_log(log_ref, output_path=output_path)


# ---------------------------------------------------------------------------
# 字段审计
# ---------------------------------------------------------------------------


def _find_action_descriptor(actions: Any, name: str) -> Optional[Dict[str, Any]]:
    """在原始 ``Actions`` 块里找动作描述符（标准位 / Oem 直接子项 / Oem.<vendor> 子项）。"""
    if not isinstance(actions, dict):
        return None
    candidate = actions.get(name)
    if isinstance(candidate, dict):
        return candidate
    oem = actions.get("Oem")
    if isinstance(oem, dict):
        candidate = oem.get(name)
        if isinstance(candidate, dict):
            return candidate
        for inner in oem.values():
            if isinstance(inner, dict):
                candidate = inner.get(name)
                if isinstance(candidate, dict):
                    return candidate
    return None


def has_download_action(payload: Dict[str, Any]) -> bool:
    """原始 JSON 的 ``Actions`` 块里是否发布了 ``#LogService.DownloadLog``（含 OEM 布局）。"""
    actions = payload.get("Actions") if isinstance(payload, dict) else None
    return _find_action_descriptor(actions, DOWNLOAD_ACTION) is not None


def oem_serial_source_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """收集 ``Oem`` 块里的 SerialSource / Parameters / AllowableValues（返回 路径→值）。"""
    found: Dict[str, Any] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("SerialSource", "Parameters", "AllowableValues"):
                    found[f"{path}/{key}"] = value
                walk(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    oem = payload.get("Oem")
    if isinstance(oem, dict):
        walk(oem, "Oem")
    return found


def _last_segment_value(fields: Dict[str, Any], key: str) -> Any:
    for path, value in fields.items():
        if path.rsplit("/", 1)[-1] == key:
            return value
    return None


def _check_schema_version(client: Any, payload: Dict[str, Any]) -> Dict[str, str]:
    """声明的 @odata.type 版本能否在固件自己发布的 JsonSchemas 里解析到（只记 WARNING）。"""
    label = "声明的 @odata.type 版本可在 JsonSchemas 中解析"
    match = _ODATA_TYPE_RE.search(str(payload.get("@odata.type") or ""))
    declared = match.group(1) if match else ""
    try:
        schemas = client.get_raw(JSONSCHEMAS_URI)
    except Exception as e:  # noqa: BLE001 — 元数据不可读不应把用例判 FAIL
        return _check(
            label, False,
            f"JsonSchemas 不可读：{type(e).__name__}: {e}（declared={declared or '（未声明）'}）",
            level=WARNING,
        )
    members: List[str] = []
    if isinstance(schemas, dict):
        members = [
            str(member.get("@odata.id", ""))
            for member in (schemas.get("Members") or [])
            if isinstance(member, dict)
        ]
    log_members = [member for member in members if "LogService" in member]
    ok = bool(declared) and any(declared in member for member in log_members)
    return _check(
        label, ok,
        f"declared={declared or '（未声明）'} JsonSchemas 中的 LogService={log_members}",
        level=WARNING,
    )


def audit_sol_log_service(client: Any, payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """审计标准 SOL LogService 的原始 JSON，返回检查记录列表。

    分层：标准合规项不通过判 FAIL；动作参数声明与 schema 版本只记 WARNING；
    厂商扩展项（串口源配置）缺失判 FAIL——本用例的立意就是"串口源配置可查"。
    """
    checks: List[Dict[str, str]] = []

    odata_type = str(payload.get("@odata.type") or "")
    checks.append(_check(
        "SOL 资源声明 LogService 类型",
        odata_type.startswith("#LogService.v1_"),
        f"@odata.type={odata_type!r}",
    ))

    checks.append(_check(
        "Id / Name 非空",
        bool(payload.get("Id")) and bool(payload.get("Name")),
        f"Id={payload.get('Id')!r} Name={payload.get('Name')!r}",
    ))

    log_entry_type = payload.get("LogEntryType")
    checks.append(_check(
        "LogEntryType 取值合法",
        log_entry_type in LOG_ENTRY_TYPE_VALUES,
        f"LogEntryType={log_entry_type!r} 合法集合={list(LOG_ENTRY_TYPE_VALUES)}",
    ))

    overwrite_policy = payload.get("OverWritePolicy")
    checks.append(_check(
        "OverWritePolicy 为合法枚举值（非 null）",
        overwrite_policy in OVERWRITE_POLICY_VALUES,
        f"OverWritePolicy={overwrite_policy!r} 合法集合={list(OVERWRITE_POLICY_VALUES)}",
    ))

    max_records = payload.get("MaxNumberOfRecords")
    checks.append(_check(
        "MaxNumberOfRecords 存在且为正整数",
        isinstance(max_records, int) and not isinstance(max_records, bool) and max_records > 0,
        f"MaxNumberOfRecords={max_records!r}",
    ))

    entries = payload.get("Entries")
    entries_uri = entries.get("@odata.id") if isinstance(entries, dict) else None
    if entries_uri:
        try:
            collection = client.get_raw(entries_uri)
            count = collection.get("Members@odata.count") if isinstance(collection, dict) else None
            checks.append(_check("Entries 集合可访问", True, f"{entries_uri} count={count}"))
        except Exception as e:  # noqa: BLE001 — 记录原因即可
            checks.append(_check(
                "Entries 集合可访问", False,
                f"{entries_uri} -> {type(e).__name__}: {e}",
            ))
    else:
        checks.append(_check(
            "Entries 集合链接存在", False,
            "响应里没有 Entries 字段（SOL 日志只能靠 DownloadLog 动作导出）",
        ))

    status = payload.get("Status") if isinstance(payload.get("Status"), dict) else {}
    checks.append(_check(
        "ServiceEnabled=true 且 Status.State=Enabled",
        payload.get("ServiceEnabled") is True and status.get("State") == "Enabled",
        f"ServiceEnabled={payload.get('ServiceEnabled')!r} Status={status}",
    ))

    actions = payload.get("Actions") if isinstance(payload.get("Actions"), dict) else {}
    descriptor = _find_action_descriptor(actions, DOWNLOAD_ACTION)
    target = descriptor.get("target") if isinstance(descriptor, dict) else None
    checks.append(_check(
        "DownloadLog 动作存在且 target 合法",
        isinstance(target, str) and "/Actions/" in target,
        f"target={target!r} actions={sorted(actions.keys())}",
    ))

    declared_params = None
    if isinstance(descriptor, dict):
        declared_params = descriptor.get("Parameters") or descriptor.get("@Redfish.ActionInfo")
    checks.append(_check(
        "DownloadLog 动作声明了参数（Parameters / @Redfish.ActionInfo）",
        bool(declared_params),
        f"声明={declared_params!r}；厂商文档 3.3.40 定义了 Content / Type 两个请求字段",
        level=WARNING,
    ))

    checks.append(_check_schema_version(client, payload))

    fields = oem_serial_source_fields(payload)
    serial_source = _last_segment_value(fields, "SerialSource")
    checks.append(_check(
        "SerialSource 存在且非空",
        isinstance(serial_source, str) and bool(serial_source.strip()),
        f"Oem 命中字段={list(fields)} SerialSource={serial_source!r}；"
        "固件需在 LogService 的 Oem 块或 Managers/{id}/SOLSourceControlInfo 发布串口源配置",
    ))

    allowable_values = _last_segment_value(fields, "AllowableValues")
    checks.append(_check(
        "Parameters.AllowableValues 存在且为非空 list",
        isinstance(allowable_values, list) and len(allowable_values) > 0,
        f"AllowableValues={allowable_values!r} Oem 命中字段={list(fields)}",
    ))

    return checks


def audit_sol_source_payload(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """OEM ``SOLSourceControlInfo`` 通道的原有三项判据（保持与原用例一致）。"""
    serial_source = payload.get("SerialSource")
    parameters = payload.get("Parameters")
    allowable_values = parameters.get("AllowableValues") if isinstance(parameters, dict) else None
    return [
        _check(
            "SerialSource 存在且非空",
            isinstance(serial_source, str) and bool(serial_source.strip()),
            f"SerialSource={serial_source!r}",
        ),
        _check("Parameters 存在", isinstance(parameters, dict), f"Parameters={parameters!r}"),
        _check(
            "Parameters.AllowableValues 存在且为非空 list",
            isinstance(allowable_values, list) and len(allowable_values) > 0,
            f"AllowableValues={allowable_values!r}",
        ),
    ]


# ---------------------------------------------------------------------------
# ipmitool 实时通道
# ---------------------------------------------------------------------------


def strip_ipmitool_noise(raw: bytes) -> Tuple[bool, bytes]:
    """剔除 ipmitool 自身输出，返回 ``(是否识别到会话横幅, 剩余的串口数据)``。

    成功建立会话时 stdout 只有横幅 ``[SOL Session operational...]``，非 TTY 下
    stderr 还有 ``tcgetattr`` 告警；不剔除就会把"连接成功但没有任何串口数据"
    误判成"采集到日志"（假 PASS）。
    """
    banner_seen = bool(_BANNER_RE.search(raw))
    payload = _BANNER_RE.sub(b"", raw)
    payload = _TCGETATTR_RE.sub(b"", payload)
    payload = _ANSI_RE.sub(b"", payload)
    return banner_seen, payload.strip()


def analyse_serial_log(data: bytes) -> Dict[str, Any]:
    """统计导出日志的字节数 / 行数 / 含时间戳的行数 / 去 ANSI 后的可读比例。"""
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    timestamp_lines = sum(1 for line in lines if _TIMESTAMP_RE.search(line))
    clean = _ANSI_RE.sub(b"", data)
    printable = sum(1 for byte in clean if 32 <= byte < 127 or byte in (9, 10, 13))
    return {
        "bytes": len(data),
        "lines": len(lines),
        "timestamp_lines": timestamp_lines,
        "printable_ratio": round(printable / max(1, len(clean)), 4),
    }


def _close_quietly(stream: Any) -> None:
    """关闭管道端；重复关闭 / BrokenPipe 等收尾异常一律忽略。"""
    if stream is None:
        return
    try:
        stream.close()
    except Exception:  # noqa: BLE001
        pass


def _drain(stream: Any, sink: List[bytes]) -> None:
    """在后台线程里把管道读空（read1 读到有数据就返回，避免阻塞主循环）。"""
    try:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                break
            sink.append(chunk)
    except Exception:  # noqa: BLE001 — 管道关闭/进程被杀都属正常收尾
        pass


def _deactivate_sol(cmd: List[str]) -> Dict[str, Any]:
    """断开 SOL 会话（best-effort，失败不影响结果）。"""
    try:
        completed = subprocess.run(
            cmd + ["sol", "deactivate"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        )
        output = (completed.stdout or b"") + (completed.stderr or b"")
        return {
            "returncode": completed.returncode,
            "output": output.decode("utf-8", errors="replace").strip()[:200],
        }
    except Exception as e:  # noqa: BLE001
        return {"returncode": None, "output": f"{type(e).__name__}: {e}"}


def capture_ipmitool_sol(
    ip: str,
    user: str,
    password: str,
    capture_sec: int = 30,
) -> Dict[str, Any]:
    """建立 ipmitool SOL 会话并采集 ``capture_sec`` 秒输出。

    返回字典：``available``（ipmitool 是否可用）、``error``、``raw``（原始字节）、
    ``banner_seen``（是否识别到会话横幅）、``payload``（剔除横幅/告警/ANSI 后的
    串口数据）、``elapsed``（会话实际保持的秒数）、``deactivate``（断开结果）。
    会话释放放在 ``finally``，防残留占用。

    ``stdin`` 必须是**保持打开的管道**：ipmitool 把 stdin 的 EOF 当成用户结束会话，
    用 ``DEVNULL`` 时会话在横幅后 0.7 秒内就自行退出（部分固件的实测现象），采集窗口
    形同虚设、永远等不到实时串口数据。本函数全程不向 stdin 写任何字节。

    收尾顺序：先关闭 stdin（EOF）让 ipmitool 自行结束会话并 flush 缓冲后退出，仍不退出
    才 terminate/kill；stdout 非 TTY 时是全缓冲，强杀会丢掉缓冲里的横幅与串口数据，
    因此有 ``stdbuf`` 时额外用 ``stdbuf -oL`` 按行刷出兜底（``line_buffered`` 字段）。

    判据提示：``banner_seen`` 是连接建立的明确信号之一，也可结合实时串口数据或
    会话保持时长判断；实时输出为空只说明主机当前没往串口写数据，不应判 BMC FAIL。
    """
    cmd = ["ipmitool", "-I", "lanplus", "-H", ip, "-U", user, "-P", password]
    # stdout 非 TTY → 全缓冲；stdbuf -oL 让每行立即刷出，强杀兜底也不丢数据。
    stdbuf = shutil.which("stdbuf")
    activate_cmd = ([stdbuf, "-oL"] if stdbuf else []) + cmd + ["sol", "activate"]
    result: Dict[str, Any] = {
        "available": True,
        "error": None,
        "raw": b"",
        "banner_seen": False,
        "payload": b"",
        "capture_sec": capture_sec,
        "elapsed": 0.0,
        "line_buffered": bool(stdbuf),
        "deactivate": None,
    }

    # 先清理可能残留的会话，避免 "SOL payload already active" 直接失败
    _deactivate_sol(cmd)

    proc = None
    chunks: List[bytes] = []
    started = time.time()
    try:
        proc = subprocess.Popen(
            activate_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,  # 必须保持打开：见 docstring
        )
        reader = threading.Thread(target=_drain, args=(proc.stdout, chunks), daemon=True)
        reader.start()
        deadline = started + max(0.0, float(capture_sec))
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.2)
        if proc.poll() is None:
            # 正常收尾：关闭 stdin（EOF）→ ipmitool 自行结束会话并 flush 缓冲。
            # 直接 terminate/kill 会丢掉 libc 缓冲里的横幅与串口数据（只剩极少量字节，
            # 只剩 stderr 的 tcgetattr 告警，会把已建立的会话误判成未建立）。
            _close_quietly(getattr(proc, "stdin", None))
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    proc.kill()
        reader.join(timeout=5)
    except FileNotFoundError:
        result["available"] = False
        result["error"] = "ipmitool 未安装或不在 PATH 中"
        return result
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {e}"
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        _close_quietly(getattr(proc, "stdin", None) if proc is not None else None)
        result["elapsed"] = round(time.time() - started, 2)
        result["deactivate"] = _deactivate_sol(cmd)

    raw = b"".join(chunks)
    banner_seen, payload = strip_ipmitool_noise(raw)
    result["raw"] = raw
    result["banner_seen"] = banner_seen
    result["payload"] = payload
    return result
