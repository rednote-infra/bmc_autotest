#!/bin/python
"""
Author: Fengmian
Date: 2026/04/22
Usage: python3 bmc/systems_011_log_download_test.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/04/22: 新增
2026/10/16: SDK 1.3.0 适配 - 标准接口改用 collect_and_download_diagnostic_data()
  （SDK 1.3.0 已封装），URI 由 SDK 自动发现；OEM 定制接口仍走 conf 配置（issue/8）
2026/10/26: 修复误判通过风险（思路源自上游 PR #10 / commit 84f4b2e）——
  1. 补传 output_path：SDK 下载的日志包留存到 log 目录（原落在临时目录用完即弃，
     测试无证据留存）；
  2. 下载后校验文件存在且非空（原"调用不抛异常"即 PASS，BMC 返回空包/损坏包
     时误判通过，与 web_012 同源问题）；
  3. DiagnosticDataType 默认值由硬编码 "Manager" 改为 None（SDK 对 None 使用
    厂商默认值：OEM 可用时用 OEM，否则 Manager），避免部分厂商不接受
     "Manager" 类型导致标准接口被误判失败。
2026/12/17: 修复 YLX 等贴牌机错配他厂兜底及 SDK 1.4.0 任务枚举回归——
  1. 配置按 Manufacturer + 可选 Models 精确匹配；未命中时禁用定制兜底，
     不再静默沿用默认 ZTE 配置。
  2. 命中带 Custom.OemVendor 的厂商配置时，Step 1 显式用 generic 仅探测
     标准接口；Step 2 用 SDK 显式 OEM 策略完成触发、按任务 URI 直接轮询、
     下载并校验非空。直接轮询复用 SDK 公开分解接口，兼容 1.4.0/1.4.1。

校验策略：

  【标准接口】（SDK collect_and_download_diagnostic_data）
  SDK 自动发现 LogService 与 CollectDiagnosticData target；配置了
  Custom.OemVendor 的机型强制走标准 generic 策略，不把 OEM 成功误记为标准通过
    2xx → PASS
    失败 → 标准接口 FAIL，尝试定制接口

  【定制接口兜底】（配置在 conf/bmc/systems/systems_011_log_download_test.json）
  Custom.Enabled=true 时：
    - 配置了 Custom.OemVendor：使用该厂商的 SDK OEM 策略执行完整采集、
      轮询、下载并校验文件非空 → WARNING（非标准）+ PASS
    - 否则按旧方式 POST Custom.Url（Body=Custom.Body）→ 2xx 为 PASS
    定制兜底失败 → FAIL；未启用、身份不匹配或缺少接口配置 → FAIL

  PASS 条件：标准接口成功，或厂商定制接口成功（附 WARNING）
  FAIL 条件：标准失败且无定制配置，或标准+定制均失败

  注：此策略适用于所有 SDK 未封装且厂商 OEM 定制的 Redfish 资源测试，
      新厂商适配只需修改配置文件，代码不变。
"""

import os
import time
import sys
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase
from func.info_check_function import load_config
from func.oem_log_support import (
    collect_and_download_with_direct_task_polling,
    identity_matches,
)

from redfish_sdk import RedfishClient, RedfishException


def _load_full_config(config_path: str) -> dict:
    """加载完整配置文件（用于厂商动态匹配）。"""
    return load_config(config_path)

class LogDownloadTest(BmcTestBase):
    """Systems 一键日志下载测试

    用例编号：Redfish_Systems_011
    检查项：验证 BMC 一键日志接口可调通（标准接口优先，定制接口兜底）
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/systems/systems_011_log_download_test.json"),
        )

    def _load_extra_config(self, conf_section: dict) -> None:
        """读取 System 身份，按 Manufacturer/Models 匹配厂商配置；未命中不借用他厂配置。"""
        conf = _load_full_config(self.CONFIG_PATH)
        bmc_ip   = self.BMC_IP   or conf_section.get("BMC_IP", "")
        username = self.USERNAME or conf_section.get("UserName", "")
        password = self.PASSWORD or conf_section.get("PassWord", "")
        manufacturer, model = self._get_system_identity(bmc_ip, username, password)
        matched_case = None
        matched_conf = None
        if manufacturer:
            for case_name, case_conf in conf.items():
                if not isinstance(case_conf, dict):
                    continue
                if identity_matches(manufacturer, model, case_conf.get("Custom", {})):
                    matched_case, matched_conf = case_name, case_conf
                    CommonFunction.print_log("INFO",
                        f"根据 Manufacturer='{manufacturer}' Model='{model}' 匹配到配置 case：{case_name}")
                    self.case = case_name
                    conf_section = case_conf
                    # 更新公共字段
                    self.TEST_NAME     = conf_section["TestName"]
                    self.TEST_NUM      = conf_section["TestNum"]
                    self.LOG_BASE_NAME = conf_section["LogBasename"]
                    break
        if matched_conf is None:
            CommonFunction.print_log("WARNING",
                f"未找到 Manufacturer='{manufacturer}' Model='{model}' 对应的厂商配置，"
                "禁用定制接口兜底，避免向错误厂商的 URL 发请求")
        # 标准接口：SDK collect_and_download_diagnostic_data()（URI 由 SDK 自动发现）
        self.STANDARD_BODY = conf_section.get("StandardBody", {})
        # 定制接口配置（厂商 OEM）
        custom = (matched_conf or {}).get("Custom", {})
        self.CUSTOM_ENABLED = custom.get("Enabled", False)
        self.CUSTOM_URL     = custom.get("Url", "")
        self.CUSTOM_BODY    = custom.get("Body", {})
        self.CUSTOM_COMMENT = custom.get("Comment", "")
        oem_vendor = custom.get("OemVendor") or ""
        self.CUSTOM_OEM_VENDOR = oem_vendor.strip().lower() if isinstance(oem_vendor, str) else ""

    def _get_system_identity(self, bmc_ip, username, password):
        """只读连接 BMC，返回 (System.Manufacturer, System.Model)。"""
        try:
            with RedfishClient(bmc_ip, username, password) as tmp_client:
                system = tmp_client.get_system()
                manufacturer = (system.manufacturer or "").strip()
                model = (system.model or "").strip()
            CommonFunction.print_log("INFO",
                f"BMC {bmc_ip} Manufacturer：{manufacturer!r}，Model：{model!r}")
            return manufacturer, model
        except Exception as e:
            CommonFunction.print_log("WARNING",
                f"获取 System 身份失败：{type(e).__name__}: {e}；禁用厂商定制接口兜底")
            return "", ""

    def close_sdk_client(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass

    # ── 核心方法 ──────────────────────────────────────────────────────────────

    def _init_client(self, oem_vendor=None):
        kwargs = {"oem_vendor": oem_vendor} if oem_vendor else {}
        if oem_vendor:
            CommonFunction.print_log("INFO", f"连接 BMC：{self.BMC_IP}（SDK 显式策略 oem_vendor={oem_vendor}）")
        else:
            CommonFunction.print_log("INFO", f"连接 BMC：{self.BMC_IP}")
        self.client = RedfishClient(self.BMC_IP, self.USERNAME, self.PASSWORD,
                                    read_timeout=300, **kwargs)

    def _try_post(self, url, body, label):
        """POST 指定接口，返回 (success: bool, http_code_hint: str)"""
        CommonFunction.print_log("INFO", f"[{label}] POST {url}，Body={body}")
        try:
            self.client.post(url, body)
            CommonFunction.print_log("INFO", f"[{label}] 调用成功（2xx）")
            return True
        except RedfishException as e:
            CommonFunction.print_log("INFO", f"[{label}] 调用失败：{str(e)[:200]}")
            return False
        except Exception as e:
            CommonFunction.print_log("ERROR", f"[{label}] 未预期异常：{type(e).__name__}: {str(e)[:200]}")
            return False

    # ── 测试主体 ───────────────────────────────────────────────────────────────

    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，测试用例编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")
        test.print_log("INFO",
            "注：Step 1 校验标准 CollectDiagnosticData（显式 OEM 路由机型强制 generic），"
            "Step 2 按匹配的厂商配置走 SDK OEM 或旧 POST 兜底；定制成功=PASS+WARNING，均失败=FAIL。")

        # 已配置显式 OEM 路由时，Step 1 固定用 generic，避免 SDK OEM 成功被误记为“标准接口 PASS”。
        self._init_client(oem_vendor="generic" if self.CUSTOM_OEM_VENDOR else None)

        # ── Step 1：标准接口（SDK 类型化接口）─────────────────────────────────
        # 修复说明（issue/9，思路源自上游 PR #10 / commit 84f4b2e）：
        # 1. 原调用未传 output_path——SDK 下载的日志包落在临时目录，用完即弃，
        #    测试无法留存证据，且"下载成功"无从核验；
        # 2. 原调用未校验下载文件存在且非空——BMC 返回空包/损坏包时照样 PASS
        #    （与 web_012 同源的误判通过风险）；
        # 3. DiagnosticDataType 由硬编码 "Manager" 改为 None——SDK 对 None 使用
        #    厂商默认值（OEM 可用时用 OEM，否则 Manager），避免部分厂商 BMC
        #    不接受 "Manager" 类型导致标准接口被误判失败。
        CommonFunction.print_log("INFO", "Step 1：尝试标准 Redfish 一键日志接口（SDK collect_and_download_diagnostic_data）")
        standard_ok = False
        try:
            downloaded_path = self.client.collect_and_download_diagnostic_data(
                output_path=os.path.join(self.LOG_DIR, "diagnostic_bundle.tar"),
                diagnostic_data_type=self.STANDARD_BODY.get("DiagnosticDataType"),
            )
            if not os.path.isfile(downloaded_path) or os.path.getsize(downloaded_path) == 0:
                raise RuntimeError(f"下载的日志文件不存在或为空：{downloaded_path}")
            CommonFunction.print_log("INFO",
                f"[标准接口] 采集下载成功，文件={downloaded_path}，大小={os.path.getsize(downloaded_path)} bytes")
            standard_ok = True
        except RedfishException as e:
            CommonFunction.print_log("INFO", f"[标准接口] SDK 调用失败：{str(e)[:200]}")
        except Exception as e:
            CommonFunction.print_log("ERROR", f"[标准接口] 未预期异常：{type(e).__name__}: {str(e)[:200]}")

        if standard_ok:
            overall = "PASS"
            CommonFunction.print_log("INFO", "标准接口调用成功，BMC 一键日志功能合规")
            test.add_key_value_to_json(
                self.result_json_path, "detail.cycle",
                value={"metrics": "standard_interface", "value": "PASS"}
            )
            with open(self.result_csv_path, "a", encoding="utf-8") as f:
                f.write("standard_interface,PASS\n")

        else:
            CommonFunction.print_log(
                "ERROR",
                "标准接口调用失败（collect_and_download_diagnostic_data），该 BMC 不符合 Redfish 标准一键日志规范"
            )
            test.add_key_value_to_json(
                self.result_json_path, "detail.cycle",
                value={"metrics": "standard_interface", "value": "FAIL"}
            )
            with open(self.result_csv_path, "a", encoding="utf-8") as f:
                f.write("standard_interface,FAIL\n")

            # ── Step 2：定制接口兜底 ────────────────────────────────────────
            if not self.CUSTOM_ENABLED or not (self.CUSTOM_OEM_VENDOR or self.CUSTOM_URL):
                CommonFunction.print_log(
                    "ERROR",
                    "未启用或无匹配的厂商定制接口配置（检查 Manufacturer/Models、Custom.Enabled、OemVendor/Url），无法兜底，测试 FAIL"
                )
                overall = "FAIL"

            else:
                if self.CUSTOM_OEM_VENDOR:
                    CommonFunction.print_log(
                        "INFO",
                        f"Step 2：尝试厂商定制接口（{self.CUSTOM_COMMENT or self.CUSTOM_OEM_VENDOR}），"
                        f"SDK 显式 oem_vendor={self.CUSTOM_OEM_VENDOR}，按任务 URI 直接轮询"
                    )
                    custom_ok = False
                    try:
                        # 标准客户端用 generic；OEM 完整采集需另建显式厂商客户端。
                        self.close_sdk_client()
                        self._init_client(oem_vendor=self.CUSTOM_OEM_VENDOR)
                        downloaded_path = collect_and_download_with_direct_task_polling(
                            self.client,
                            os.path.join(self.LOG_DIR, "diagnostic_bundle_oem.tar"),
                            diagnostic_data_type=self.STANDARD_BODY.get("DiagnosticDataType"),
                        )
                        if not os.path.isfile(downloaded_path) or os.path.getsize(downloaded_path) == 0:
                            raise RuntimeError(f"下载的日志文件不存在或为空：{downloaded_path}")
                        CommonFunction.print_log("INFO",
                            f"[定制接口] SDK OEM 采集下载成功，文件={downloaded_path}，"
                            f"大小={os.path.getsize(downloaded_path)} bytes")
                        custom_ok = True
                    except RedfishException as e:
                        CommonFunction.print_log("INFO", f"[定制接口] SDK OEM 调用失败：{type(e).__name__}: {str(e)[:300]}")
                    except Exception as e:
                        CommonFunction.print_log("ERROR", f"[定制接口] SDK OEM 未预期异常：{type(e).__name__}: {str(e)[:300]}")
                else:
                    CommonFunction.print_log(
                        "INFO",
                        f"Step 2：尝试厂商定制接口（{self.CUSTOM_COMMENT or self.CUSTOM_URL}）"
                    )
                    CommonFunction.print_log(
                        "WARNING",
                        f"redfish_python_sdk 暂未适配此厂商定制接口，当前绕过 SDK 直接调用，请推动 SDK 业务方跟进适配"
                    )
                    custom_ok = self._try_post(self.CUSTOM_URL, self.CUSTOM_BODY, "定制接口")

                if custom_ok:
                    if self.CUSTOM_OEM_VENDOR:
                        CommonFunction.print_log(
                            "WARNING",
                            "厂商定制接口采集/下载成功，但未通过标准 Redfish 一键日志接口校验，不符合规范，"
                            "请推动厂商实现标准接口（LogService.CollectDiagnosticData）"
                        )
                    else:
                        CommonFunction.print_log(
                            "WARNING",
                            "定制接口调用成功，但该 BMC 不支持标准 Redfish 一键日志接口，不符合规范，"
                            "请推动厂商实现标准接口（LogService.CollectDiagnosticData）"
                        )
                    overall = "PASS"
                    test.add_key_value_to_json(
                        self.result_json_path, "detail.cycle",
                        value={"metrics": "custom_interface", "value": "PASS"}
                    )
                    with open(self.result_csv_path, "a", encoding="utf-8") as f:
                        f.write("custom_interface,PASS\n")
                else:
                    CommonFunction.print_log(
                        "ERROR",
                        "定制接口调用也失败，BMC 一键日志功能无法验证，测试 FAIL"
                    )
                    overall = "FAIL"
                    test.add_key_value_to_json(
                        self.result_json_path, "detail.cycle",
                        value={"metrics": "custom_interface", "value": "FAIL"}
                    )
                    with open(self.result_csv_path, "a", encoding="utf-8") as f:
                        f.write("custom_interface,FAIL\n")

        # ── 写汇总结果 ──────────────────────────────────────────────────────
        self.command_check_result = overall
        with open(self.result_csv_path, "a", encoding="utf-8") as f:
            f.write(f"test_result,{overall}\n")
        test.add_key_value_to_json(
            self.result_json_path, "summary",
            value={"metrics": self.TEST_NAME, "value": overall}
        )
        test.print_log("INFO", f"{self.TEST_NAME}测试完成，结果：{overall}")

# ── 主程序 ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    exit_code = 1
    checker = None
    try:
        checker = LogDownloadTest("LogDownloadTest")
        checker.run_test()
        if checker.command_check_result == "PASS":
            exit_code = 0
        elif checker.command_check_result == "FAIL":
            exit_code = 2
        else:
            exit_code = 1
        start_time = time.time()
        while (time.time() - start_time) < 5:
            time.sleep(1)
    except KeyboardInterrupt:
        CommonFunction.print_log("ERROR", "检测到键盘中断(Ctrl+C)，提前终止程序")
        exit_code = 130
    except Exception as e:
        CommonFunction.print_log("ERROR", f"发生未处理异常: {str(e)}")
        traceback.print_exc()
        exit_code = 1
    finally:
        if checker:
            try:
                checker.close_sdk_client()
            except Exception:
                pass
            try:
                with open(checker.exit_code_path, "w", encoding="utf-8") as f:
                    f.write(str(exit_code))
            except Exception as e:
                CommonFunction.print_log("ERROR", f"写入退出码文件失败: {str(e)}")
    sys.exit(exit_code)
