#!/bin/python
"""
Author: Fengmian
Date: 2026/05/11
Usage: python3 bmc/managers/managers_021_sol_check.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/11: 新增，BMC SOL 串口源配置检查，验证 SerialSource 和 Parameters.AllowableValues
2026/10/16: SDK 1.3.0 适配 - 改用 get_sol_source() 类型化接口，URI 由 SDK 自动发现（issue/8）
2026/12/21: 双通道发现 + 原始 JSON 分层审计（部分固件只提供标准
            LogServices/SOL，OEM SOLSourceControlInfo 404，原实现因此直接 FAIL）：
            - 通道① OEM Managers/{id}/SOLSourceControlInfo：保留原有三项判据（兼容原平台）；
            - 通道② 标准 Systems|Managers/{id}/LogServices 中 Id/Name 含 SOL 的服务；
            - 字段审计基于线上原始 JSON——SDK 模型的 model_dump(exclude_none=False) 会把模型里
              未出现的字段补成 None，会把"字段缺失"误报成"字段存在"；
            - 判据分层：标准合规项 / 厂商扩展项不通过判 FAIL；动作参数声明与 schema 版本只记 WARNING。

测试内容：
  1. 发现 SOL 配置通道（OEM SOLSourceControlInfo 优先，其次标准 LogServices 中的 SOL）
  2. 通道①：SerialSource 非空、Parameters 为 dict、Parameters.AllowableValues 为非空 list
     通道②：标准 LogService 合规项（Id/Name、LogEntryType、OverWritePolicy、MaxNumberOfRecords、
             Entries、ServiceEnabled/Status、DownloadLog 动作）+ 扩展项（Oem 块里的串口源配置）
  3. 任一检查项 FAIL → FAIL；WARNING 只记录，不影响结论
"""

import os
import sys
import time
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase
from func import sol_support

from redfish_sdk import RedfishClient, RedfishException


class Managers021SolCheck(BmcTestBase):
    """BMC SOL 串口源配置检查

    用例编号：Redfish_Managers_021
    通道①：GET /redfish/v1/Managers/{id}/SOLSourceControlInfo（OEM 扩展）
    通道②：GET /redfish/v1/{Systems|Managers}/{id}/LogServices/{SOL}（标准 LogService）
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_021_sol_check.json"),
        )

    def _payload_of(self, test: CommonFunction, resource) -> dict:
        """取资源的线上原始 JSON；拿不到 @odata.id 时退回模型字段（记 WARNING）。"""
        odata_id = getattr(resource, "odata_id", None)
        if odata_id:
            try:
                return sol_support.raw_resource(self.client, odata_id)
            except Exception as e:  # noqa: BLE001 — 兜底路径不应中断用例
                test.print_log(
                    "WARNING",
                    f"读取 {odata_id} 原始 JSON 失败（{type(e).__name__}: {e}），退回模型字段审计",
                )
        return sol_support.payload_of_model(resource)

    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")

        checks = []
        detail = {"channel": None}
        final = "FAIL"

        try:
            self.client = RedfishClient(
                host=self.BMC_IP,
                username=self.USERNAME,
                password=self.PASSWORD
            )

            # ── 通道①：OEM SOLSourceControlInfo（原有判据，保持兼容）──
            sol_source = None
            try:
                sol_source = self.client.get_sol_source()
            except RedfishException as e:
                test.print_log(
                    "WARNING",
                    f"未发布 OEM SOLSourceControlInfo（{e}），改查标准 LogServices 中的 SOL 服务",
                )

            if sol_source is not None:
                detail["channel"] = "OEM:Managers/SOLSourceControlInfo"
                payload = self._payload_of(test, sol_source)
                detail["payload_keys"] = sorted(payload.keys())
                checks.append(sol_support.make_check(
                    "SOLSourceControlInfo 接口查询成功", True,
                    f"@odata.id={getattr(sol_source, 'odata_id', None)}",
                ))
                checks.extend(sol_support.audit_sol_source_payload(payload))
            else:
                # ── 通道②：标准 LogServices 中 Id/Name 含 SOL 的服务 ──
                log_svc, source = sol_support.find_sol_log_service(self.client, self.LOG_ID)
                if log_svc is None:
                    checks.append(sol_support.make_check(
                        "可发现 SOL 配置通道（OEM SOLSourceControlInfo 或 LogServices/SOL）",
                        False,
                        "OEM 资源不可达，且 Systems / Managers 两侧都没有 SOL LogService",
                    ))
                else:
                    detail["channel"] = f"{source}:LogServices/{getattr(log_svc, 'id', None)}"
                    payload = self._payload_of(test, log_svc)
                    detail["payload_keys"] = sorted(payload.keys())
                    detail["odata_type"] = payload.get("@odata.type")
                    checks.append(sol_support.make_check(
                        "可发现 SOL 日志服务（LogServices）", True,
                        f"{source} 侧 id={getattr(log_svc, 'id', None)} "
                        f"@odata.id={getattr(log_svc, 'odata_id', None)}",
                    ))
                    checks.extend(sol_support.audit_sol_log_service(self.client, payload))

            final = "FAIL" if any(item["result"] == "FAIL" for item in checks) else "PASS"

        except RedfishException as e:
            test.print_log("ERROR", f"Redfish SDK 调用失败：{str(e)}")
            checks.append(sol_support.make_check("Redfish 交互无异常", False, str(e)))
            final = "FAIL"
        except Exception as e:
            test.print_log("ERROR", f"测试异常：{str(e)}")
            traceback.print_exc()
            checks.append(sol_support.make_check(
                "用例执行无异常", False, f"{type(e).__name__}: {e}",
            ))
            final = "FAIL"
        finally:
            if self.client:
                try:
                    self.client.close()
                except Exception:
                    pass

        # 结果写入
        levels = {"PASS": "INFO", "FAIL": "ERROR", "WARNING": "WARNING"}
        for item in checks:
            test.print_log(
                levels.get(item["result"], "INFO"),
                f"[{item['result']}] {item['label']}：{item['detail']}",
            )
        test.add_key_value_to_json(
            self.result_json_path, "detail.cycle",
            value={"metrics": "channel", "value": detail["channel"]},
        )
        for item in checks:
            test.add_key_value_to_json(
                self.result_json_path, "detail.cycle",
                value={"metrics": item["label"], "value": item["result"], "detail": item["detail"]},
            )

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
        test_name = Managers021SolCheck("Managers021SolCheck")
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
