#!/bin/python
"""
Author: Fengmian
Date: 2026/05/11
Usage: python3 bmc/managers_016_dns_check.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/11: 新增，BMC DNS 服务配置检查，验证 HostNameConfig 和 DnsIpConfig 字段
2026/10/16: SDK 1.3.0 适配 - 改用 get_dns_service() 类型化接口，URI 由 SDK 自动发现（issue/8）
"""

import os
import sys
import time
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase

from redfish_sdk import RedfishClient, RedfishException
from redfish_sdk.exceptions import RedfishNotFoundError


class Managers016DnsCheck(BmcTestBase):
    """BMC DNS 服务配置检查

    用例编号：Redfish_Managers_016
    测试内容：
    - 优先查询 DnsService，资源不存在时检查管理 IP 所在网口的 HostName 和 NameServers
    DnsService 可用时检查：
    - HostNameConfig 字段存在且为 dict
    - DnsIpConfig 字段存在且为 dict
    - DnsIpConfig.NameServers 存在（list，可为空）
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_016_dns_check.json"),
        )
    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")

        checks = []
        dns_info = {}
        final = "FAIL"
        hostname_config = None
        dns_ip_config = None

        try:
            self.client = RedfishClient(
                host=self.BMC_IP,
                username=self.USERNAME,
                password=self.PASSWORD
            )

            # 1. GET DnsService 接口（SDK 1.3.0 类型化接口，URI 由 SDK 自动发现）
            test.print_log("INFO", "=== 步骤1: 查询 DnsService 配置 ===")
            try:
                dns_data = self.client.get_dns_service()
            except RedfishNotFoundError as exc:
                if not (exc.path or "").rstrip("/").endswith("/DnsService"):
                    raise
                test.print_log("INFO", "未找到 DnsService，查询管理网口 DNS 配置")
                interfaces = self.client.get_manager_ethernet_interfaces()
                interface = next((
                    nic for nic in interfaces
                    if any(ip.address == self.BMC_IP
                           for ip in (nic.ipv4_addresses or []) + (nic.ipv6_addresses or []))
                ), None)
                if interface is None:
                    raise ValueError(f"未找到管理 IP {self.BMC_IP} 对应的网口")
                test.print_log("INFO", f"DNS 配置来源: {interface.odata_id}")
                host_name = getattr(interface, "host_name", None)
                hostname_config = {"HostName": host_name}

                hostname_valid = isinstance(host_name, str) and bool(host_name.strip())
                if not hostname_valid:
                    test.print_log("ERROR", "管理网口 HostName 缺失、为空或类型错误")
                checks.append(("管理网口 HostName 为非空字符串", hostname_valid))
                dns_ip_config = {"NameServers": interface.name_servers}
            else:
                test.print_log("INFO", "DnsService 接口查询成功")
                checks.append(("DnsService 接口查询成功", True))
                hostname_config = getattr(dns_data, "HostNameConfig", None)
                dns_ip_config = getattr(dns_data, "DnsIpConfig", None)

            # 2. HostNameConfig 字段存在且为 dict（OEM 扩展字段，经 extra 保留可属性访问）
            hostname_ok = isinstance(hostname_config, dict)
            test.print_log("INFO", f"HostNameConfig: {'✓ 存在且为 dict' if hostname_ok else '✗ 缺失或类型不对'}")
            checks.append(("HostNameConfig 存在且为 dict", hostname_ok))

            # 3. DnsIpConfig 字段存在且为 dict（OEM 扩展字段）
            dns_ip_ok = isinstance(dns_ip_config, dict)
            test.print_log("INFO", f"DnsIpConfig: {'✓ 存在且为 dict' if dns_ip_ok else '✗ 缺失或类型不对'}")
            checks.append(("DnsIpConfig 存在且为 dict", dns_ip_ok))

            # 4. DnsIpConfig.NameServers 存在（list，可为空）
            nameservers_ok = False
            nameservers_val = None
            if isinstance(dns_ip_config, dict):
                nameservers_val = dns_ip_config.get("NameServers")
                nameservers_ok = isinstance(nameservers_val, list)
            test.print_log("INFO",
                f"DnsIpConfig.NameServers: {'✓ 存在且为 list' if nameservers_ok else '✗ 缺失或类型不对'} "
                f"（值：{nameservers_val}）")
            checks.append(("DnsIpConfig.NameServers 存在（list）", nameservers_ok))

            # 记录详细信息
            dns_info["HostNameConfig"] = hostname_config
            dns_info["DnsIpConfig"] = dns_ip_config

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

        # 结果写入
        test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                   value={"metrics": "HostNameConfig", "value": hostname_config})
        test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                   value={"metrics": "DnsIpConfig", "value": dns_ip_config})
        for label, passed in checks:
            test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                       value={"metrics": label, "value": "PASS" if passed else "FAIL"})

        self.command_check_result = final
        test.add_key_value_to_json(self.result_json_path, "summary",
                                   value={"metrics": self.TEST_NAME, "value": final})
        with open(self.result_csv_path, "a", encoding="utf-8") as f:
            f.write(f"{self.TEST_NUM},{final}\n")
        test.print_log("INFO", f"测试完成，结果：{final}")

if __name__ == '__main__':
    exit_code = 0
    test_name = None
    try:
        test_name = Managers016DnsCheck("Managers016DnsCheck")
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
