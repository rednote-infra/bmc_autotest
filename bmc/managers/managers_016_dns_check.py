#!/bin/python
"""
Author: Fengmian
Date: 2026/05/11
Usage: python3 bmc/managers_016_dns_check.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/11: 新增，BMC DNS 服务配置检查，验证 HostNameConfig 和 DnsIpConfig 字段
2026/10/16: SDK 1.3.0 适配 - 改用 get_dns_service() 类型化接口，URI 由 SDK 自动发现（issue/8）
2026/12/28: 修复 - OEM DnsService 不可用（404）时，回退标准 Managers/1/EthernetInterfaces 的
           HostName / NameServers / StaticNameServers 检查；原 DnsService 路径仍优先
"""

import os
import sys
import time
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase

from redfish_sdk import RedfishClient, RedfishException


class Managers016DnsCheck(BmcTestBase):
    """BMC DNS 服务配置检查

    用例编号：Redfish_Managers_016
    测试内容：
    - GET /redfish/v1/Managers/1/DnsService 接口可达
    - HostNameConfig 字段存在且为 dict
    - DnsIpConfig 字段存在且为 dict
    - DnsIpConfig.NameServers 存在（list，可为空）
  兜底（OEM DnsService 不可用时，改用标准 EthernetInterfaces）：
    - 集合可达（接口数量 > 0）
    - HostName 存在
    - NameServers 存在（list）
    - StaticNameServers 存在（list）
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_016_dns_check.json"),
        )
    def _check_ethernet_interfaces(self, test, checks: list, dns_info: dict) -> None:
        """OEM DnsService 不可用时的兜底：读标准 EthernetInterfaces 上的 DNS 配置"""
        dns_info["source"] = "EthernetInterfaces"
        eth_list = self.client.get_manager_ethernet_interfaces()
        eth_ok = bool(eth_list)
        test.print_log("INFO" if eth_ok else "ERROR",
                       f"标准 EthernetInterfaces：{'✓ 获取到 %d 个接口' % len(eth_list) if eth_ok else '✗ 集合为空'}")
        checks.append(("标准 EthernetInterfaces 查询成功", eth_ok))

        def _first(attr, extra_key=None):
            for eth in eth_list:
                val = getattr(eth, attr, None)
                if not val and extra_key:
                    val = (getattr(eth, "model_extra", None) or {}).get(extra_key)
                if val:
                    return val
            return None

        # StaticNameServers 不在 SDK EthernetInterface 模型字段里，走 extra 读取
        host_name = _first("host_name")
        name_servers = _first("name_servers")
        static_name_servers = _first("static_name_servers", "StaticNameServers")

        host_ok = bool(host_name)
        ns_ok = isinstance(name_servers, list)
        sns_ok = isinstance(static_name_servers, list)
        test.print_log("INFO", f"EthernetInterface.HostName: {'✓ ' + repr(host_name) if host_ok else '✗ 缺失'}")
        test.print_log("INFO", f"EthernetInterface.NameServers: {'✓ ' + repr(name_servers) if ns_ok else '✗ 缺失或类型不对'}")
        test.print_log("INFO", f"EthernetInterface.StaticNameServers: {'✓ ' + repr(static_name_servers) if sns_ok else '✗ 缺失或类型不对'}")
        checks.append(("EthernetInterface.HostName 存在", host_ok))
        checks.append(("EthernetInterface.NameServers 存在（list）", ns_ok))
        checks.append(("EthernetInterface.StaticNameServers 存在（list）", sns_ok))
        dns_info["HostName"] = host_name
        dns_info["NameServers"] = name_servers
        dns_info["StaticNameServers"] = static_name_servers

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
            dns_data = None
            try:
                dns_data = self.client.get_dns_service()
            except RedfishException as e:
                # 部分 BMC 没有 OEM DnsService（404），DNS 配置改在标准 EthernetInterfaces 上
                test.print_log("INFO", f"OEM DnsService 不可用：{str(e)[:80]}，改用标准 EthernetInterfaces ")

            if dns_data is None:
                self._check_ethernet_interfaces(test, checks, dns_info)
            else:
                dns_info["source"] = "DnsService"
                test.print_log("INFO", "DnsService 接口查询成功")
                checks.append(("DnsService 接口查询成功", True))

                # 2. HostNameConfig 字段存在且为 dict（OEM 扩展字段，经 extra 保留可属性访问）
                hostname_config = getattr(dns_data, "HostNameConfig", None)
                hostname_ok = isinstance(hostname_config, dict)
                test.print_log("INFO", f"HostNameConfig: {'✓ 存在且为 dict' if hostname_ok else '✗ 缺失或类型不对'}")
                checks.append(("HostNameConfig 存在且为 dict", hostname_ok))

                # 3. DnsIpConfig 字段存在且为 dict（OEM 扩展字段）
                dns_ip_config = getattr(dns_data, "DnsIpConfig", None)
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
