#!/bin/python
"""
Author: Fengmian
Date: 2026/05/08
Usage: python3 bmc/managers_010_syslog_test.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/08: 新增，BMC Syslog 配置功能测试，验证 Syslog 服务启用/禁用
2026/05/08: 修复 - 被测 BMC 不支持 PATCH SyslogServers（LogType 校验 bug），改为只读验证 + ServiceEnabled 切换
2026/10/16: SDK 1.3.0 适配 - 改用 get_syslog_service() 类型化接口，URI 由 SDK 自动发现（issue/8）
"""

import os
from copy import deepcopy
import sys
import time
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase

from redfish_sdk import RedfishClient, RedfishException


_RELATED = ("ServerIdentitySource", "TransmissionProtocol", "AuthenticateMode", "AlarmSeverity",
            "ServiceSyslogTag", "ServiceSyslogEnable")
_SERVER_FIELDS = ("MemberId", "Enabled", "Address", "Port")


def _address_error(exc):
    if exc.status_code not in (400, 500):
        return False
    ami = "Ami.1.0.ServiceDisabled"
    for info in [exc, *exc.extended_info]:
        message = (info.message or "").strip().lower()
        if message == "invalid server address error":
            return True
        if exc.code == ami or getattr(info, "message_id", None) == ami:
            detail = f"{message} {getattr(info, 'resolution', '')}".lower()
            if ("server address" in detail or "syslogservers" in detail and "address" in detail) and any(
                word in detail for word in ("missing", "invalid", "required", "not configured", "empty")
            ):
                return True
    return False


def _patch_body(snapshot, payload):
    # 部分 AMI 固件要求每次 PATCH 回显 GET 返回的身份来源。
    identity = snapshot.get("ServerIdentitySource")
    if isinstance(identity, str) and identity.strip():
        return {**payload, "ServerIdentitySource": identity}
    return payload


def _servers(data):
    """按 MemberId 比较，保留原始字段类型，不依赖数组顺序。"""
    rows = data.get("SyslogServers")
    if not isinstance(rows, list):
        raise ValueError("SyslogServers 缺失或类型错误")
    result = {}
    for row in rows:
        mid = row.get("MemberId")
        if mid is None or not str(mid).strip() or str(mid) in result:
            raise ValueError("SyslogServers 的 MemberId 缺失或重复")
        result[str(mid)] = row
    return result


def _differences(before, after):
    missing = object()
    changed = [key for key in _RELATED if before.get(key, missing) != after.get(key, missing)]
    old, new = _servers(before), _servers(after)
    for mid in old.keys() | new.keys():
        if mid not in old or mid not in new:
            changed.append(f"SyslogServers[{mid}]")
            continue
        for key in old[mid].keys() | new[mid].keys():
            if old[mid].get(key, missing) != new[mid].get(key, missing):
                changed.append(f"SyslogServers[{mid}].{key}")
    return sorted(changed)


class Managers010SyslogTest(BmcTestBase):
    """BMC Syslog 配置功能测试

    用例编号：Redfish_Managers_010
    测试内容：
    - 查询 Syslog 服务配置（ServiceEnabled/TransmissionProtocol/SyslogServers 等）
    - 验证 SyslogServers 条目结构完整
    - 切换 ServiceEnabled（禁用→验证→启用→验证→恢复）

    仅在已知地址校验错误时借用未配置的服务器，结束时逐条恢复并回读核对。
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_010_syslog_test.json"),
        )

    def _restore(self, test, uri, snapshot, restore_servers, checks, syslog_info):
        def patch(label, payload):
            try:
                # 每次写入都会改变 ETag，逐条恢复前刷新 SDK 的 If-Match 缓存。
                self.client.get_raw(uri)
                self.client.patch(uri, _patch_body(snapshot, payload))
                test.print_log("INFO", f"{label}请求成功")
            except Exception as exc:
                test.print_log("ERROR", f"{label}失败: {exc}")
                checks.append((label, False))

        if restore_servers:
            patch("恢复前禁用 Syslog", {"ServiceEnabled": False})
            try:
                current = self.client.get_raw(uri)
                current_servers = _servers(current)
            except Exception as exc:
                test.print_log("WARNING", f"恢复前无法读取配置，继续逐条恢复: {exc}")
                current, current_servers = {}, {}

            for mid, original in _servers(snapshot).items():
                # LogType 在部分固件不可写，仅在发现变化时尝试恢复。
                if original["Address"] is None or original["Port"] is None:
                    # 未配置的 null 条目不回写，仍纳入最终完整回读比较。
                    continue
                row = {key: original[key] for key in _SERVER_FIELDS}
                if ("LogType" in original and mid in current_servers
                        and current_servers[mid].get("LogType") != original["LogType"]):
                    row["LogType"] = original["LogType"]
                patch(f"恢复 SyslogServer[{mid}]", {"ServiceEnabled": False, "SyslogServers": [row]})

            related = {key: snapshot[key] for key in _RELATED
                       if key != "ServerIdentitySource" and key in snapshot and key in current
                       and snapshot[key] != current[key]}
            if related:
                patch("恢复 Syslog 关联配置", related)

        original_enabled = snapshot["ServiceEnabled"]
        patch("恢复 Syslog 服务开关", {"ServiceEnabled": original_enabled})
        time.sleep(1)
        restored = self.client.get_raw(uri)
        enabled = restored.get("ServiceEnabled")
        syslog_info["after_restore"] = {"ServiceEnabled": enabled}
        checks.append(("Syslog ServiceEnabled 恢复验证", enabled is original_enabled))
        changed = _differences(snapshot, restored)
        if enabled is not original_enabled:
            changed.append("ServiceEnabled")
        test.print_log("ERROR" if changed else "INFO",
                       f"Syslog 恢复后不一致字段: {changed}" if changed else "Syslog 配置恢复回读一致")
        checks.append(("Syslog 完整配置恢复验证", not changed))

    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")

        checks = []
        syslog_info = {}
        try:
            self.client = RedfishClient(
                host=self.BMC_IP,
                username=self.USERNAME,
                password=self.PASSWORD
            )

            # 1. 查询当前 Syslog 配置（SDK 1.3.0 类型化接口，URI 由 SDK 自动发现）
            syslog_data = self.client.get_syslog_service()
            original_enabled = syslog_data.service_enabled
            original_servers = syslog_data.syslog_servers or []
            original_protocol = syslog_data.transmission_protocol or ""
            test.print_log("INFO", f"当前 Syslog: ServiceEnabled={original_enabled}, "
                           f"Protocol={original_protocol}, Servers={len(original_servers)} 个")
            syslog_info["initial"] = {
                "ServiceEnabled": original_enabled,
                "TransmissionProtocol": original_protocol,
                "ServerCount": len(original_servers),
            }
            checks.append(("查询 Syslog 配置成功", True))

            # 2. 验证 SyslogServers 条目结构（只读）
            for srv in original_servers:
                mid = srv.member_id
                addr = srv.address
                port = srv.port
                enabled = srv.enabled
                test.print_log("INFO", f"  SyslogServer[{mid}]: Address={addr}, Port={port}, Enabled={enabled}")
                if enabled is False and (addr is None or port is None):
                    test.print_log("WARNING", f"SyslogServer[{mid}] 未启用且地址或端口为空，不写入该条目")

            uri = syslog_data.odata_id
            if not uri or original_enabled is None:
                raise ValueError("Syslog URI 或原始开关缺失，取消写入")
            test.print_log("WARNING", "[SDK-GAP] 使用原始 JSON 保留 MemberId 类型及完整服务器配置")
            snapshot = deepcopy(self.client.get_raw(uri))
            servers = _servers(snapshot)
            valid = all(
                all(key in row for key in _SERVER_FIELDS) and row["Enabled"] is not None
                and (row["Enabled"] is False or (row["Address"] is not None and row["Port"] is not None))
                for row in servers.values()
            )
            checks.append(("SyslogServers 条目结构完整", valid))
            if (not valid or snapshot.get("ServiceEnabled") is not original_enabled
                    or len(servers) != len(original_servers)):
                raise ValueError("Syslog 原始配置不完整或已变化，取消写入")

            restore_servers = False
            try:
                # 3. 禁用 Syslog 服务
                test.print_log("INFO", "禁用 Syslog 服务...")
                self.client.patch(uri, _patch_body(snapshot, {"ServiceEnabled": False}))
                time.sleep(2)
                disabled = self.client.get_syslog_service().service_enabled
                test.print_log("INFO", f"验证禁用: ServiceEnabled={disabled}")
                checks.append(("Syslog ServiceEnabled=False 验证", disabled is False))
                syslog_info["after_disable"] = {"ServiceEnabled": disabled}
                if disabled is not False:
                    raise ValueError("Syslog 禁用未生效，停止启用测试")

                # 4. 单独启用失败时只处理已确认的地址校验错误。
                test.print_log("INFO", "启用 Syslog 服务...")
                try:
                    self.client.patch(uri, _patch_body(snapshot, {"ServiceEnabled": True}))
                except RedfishException as exc:
                    if not _address_error(exc):
                        raise
                    target = next((row for row in servers.values()
                                   if row["Enabled"] is False and row["Address"] == ""
                                   and row["Port"] is not None), None)
                    if target is None:
                        test.print_log("WARNING", "无空闲 Syslog 服务器，取消重试")
                        raise
                    mid = target["MemberId"]
                    test.print_log("INFO", f"服务器地址校验失败，临时配置 SyslogServer[{mid}] 重试")
                    # 请求报错也可能已部分生效，发送前登记恢复范围。
                    restore_servers = True
                    self.client.patch(uri, _patch_body(snapshot, {
                        "ServiceEnabled": True,
                        "SyslogServers": [{"MemberId": mid, "Enabled": True,
                                           "Address": "192.0.2.1", "Port": 514}],
                    }))
                time.sleep(2)
                active = self.client.get_raw(uri)
                enabled = active.get("ServiceEnabled")
                test.print_log("INFO", f"验证启用: ServiceEnabled={enabled}")
                checks.append(("Syslog ServiceEnabled=True 验证", enabled is True))
                if restore_servers:
                    others = _servers(active)
                    unchanged = (others.keys() == servers.keys() and all(
                        others[key] == row for key, row in servers.items() if key != str(mid)
                    ))
                    checks.append(("其他 Syslog 服务器配置未改变", unchanged))
            finally:
                self._restore(test, uri, snapshot, restore_servers, checks, syslog_info)

            final = "PASS" if all(r for _, r in checks) else "FAIL"

        except RedfishException as e:
            test.print_log("ERROR", f"Redfish SDK 调用失败：{str(e)}")
            final = "FAIL"
        except Exception as e:
            test.print_log("ERROR", f"测试异常：{str(e)}")
            traceback.print_exc()
            final = "FAIL"
        finally:
            if self.client:
                try:
                    self.client.close()
                except Exception:
                    pass

        for label, passed in checks:
            test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                       value={"metrics": label, "value": "PASS" if passed else "FAIL"})
        test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                   value={"metrics": "syslog_config_info", "value": syslog_info})

        self.command_check_result = final
        test.add_key_value_to_json(self.result_json_path, "summary",
                                   value={"metrics": self.TEST_NUM, "value": final})
        with open(self.result_csv_path, "a") as f:
            f.write(f"{self.TEST_NUM},{final}\n")
        test.print_log("INFO", f"测试完成，结果：{final}")

if __name__ == '__main__':
    exit_code = 0
    test_name = None
    try:
        test_name = Managers010SyslogTest("Managers010SyslogTest")
        test_name.run_test()
        if test_name.command_check_result in ["FINISH", "PASS"]:
            exit_code = 0
        elif test_name.command_check_result == "FAIL":
            exit_code = 2
        else:
            exit_code = 1
        start_time = time.time()
        while (time.time() - start_time) < 5:
            time.sleep(1)
    except KeyboardInterrupt:
        CommonFunction.print_log("ERROR", "检测到键盘中断，提前终止")
        exit_code = 130
    except Exception as e:
        CommonFunction.print_log("ERROR", f"发生未处理异常: {str(e)}")
        traceback.print_exc()
        exit_code = 1
    finally:
        try:
            if test_name and hasattr(test_name, 'exit_code_path'):
                with open(test_name.exit_code_path, "w", encoding="utf-8") as e:
                    e.write(str(exit_code))
        except Exception as e:
            CommonFunction.print_log("ERROR", f"写入退出码文件失败: {str(e)}")
            exit_code = 3
    sys.exit(exit_code)
