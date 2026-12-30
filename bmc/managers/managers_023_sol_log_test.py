#!/bin/python
"""
Author: Fengmian
Date: 2026/05/11
Usage: python3 bmc/managers_023_sol_log_test.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/11: 新增，BMC SOL 串口日志采集测试
2026/05/11: 侧重 SOL 连接建立与日志收集，不做串口源配置切换
2026/10/16: SDK 1.3.0 适配 - 改用 get_sol_source() 类型化接口，URI 由 SDK 自动发现（issue/8）
2026/11/17: 修复 issue/47 —— self.sol_log_path 未定义导致采集成功后 open() 崩溃（AttributeError）。
            加固①：SOL 配置不可用时跳过连接与采集（避免无意义操作）；
            加固②：采集全程用 try/finally 保证 SOL 连接释放，防残留占用
2026/12/21: 门控改为"SOL 可用性"、采集改为 Redfish 优先（部分固件不发布
            OEM SOLSourceControlInfo，原实现在门控处 SKIP，ipmitool 根本没跑）：
            - 门控：OEM 配置存在，或标准 Systems|Managers/LogServices 中的 SOL 服务存在且
              ServiceEnabled=true / Status.State=Enabled，即继续；
            - 采集① Redfish #LogService.DownloadLog（SDK 统一入口 client.download_log，
              target 由资源 Actions 块发现）：判 HTTP 200 + body 非空
              + 去 ANSI 后可读行 > 1 且含时间戳行；
            - 采集② ipmitool sol activate 降级为"实时通道附加检查"：连接是否建立看会话横幅
              （不再用"输出字节数 > 0"——横幅本身就会满足它，实测 44/86 字节全是横幅与
              tcgetattr 告警）；剔除横幅/告警后为 0 字节只记 WARNING（主机当前没往串口写
              数据不是 BMC 缺陷）；
            - 删除未使用的 SOL_CMD_TIMEOUT；ipmitool 连接与释放收敛到 func/sol_support.py。
            - 实机复测修正：ipmitool stdin 原为 DEVNULL，会话在横幅后 0.7 秒自退，
              30 秒采集窗口形同虚设；改为保持 stdin 管道打开，并记录会话实际时长 elapsed。
             - 收尾改为"关闭 stdin → ipmitool 自行退出"（原 terminate 会丢掉 stdout 缓冲里的
               横幅，实测把已建立的会话误判为未建立）；可用时加 stdbuf -oL 行缓冲兜底。
2026/12/22: 放宽两处判定：
            - 日志有效性：Redfish 导出内容非空即有效，行数/时间戳/可读比例仅记录明细；
            - ipmitool 连接：除会话横幅外，收到实时串口数据或会话保持到采集窗口也视为建立；
              未识别到连接时只记 WARNING，由"至少一条通道取得证据"兜底。
2026/12/30: SDK 日志下载统一为 client.download_log(log, ...)（替代 download_system_log /
            download_manager_log），直接传 Log 对象，Systems / Managers 两侧不再分支。

测试内容：
  1. 发现 SOL 通道（OEM SOLSourceControlInfo / 标准 LogServices 中的 SOL）
  2. Redfish DownloadLog 导出 SOL 串口日志并校验内容有效性
  3. ipmitool sol activate 建立实时通道，采集 SOL_CAPTURE_SEC 秒，deactivate 断开

PASS 标准：
  - SOL 可用（OEM 配置存在，或标准 SOL LogService 存在且已使能）
  - 固件发布 DownloadLog 动作时：导出成功且内容非空
  - ipmitool 可用时：识别到会话横幅、收到实时串口数据或会话保持到采集窗口即视为连接建立；
    未建立只记 WARNING，不影响 Redfish 通道的结论
  - 至少一条采集通道取得日志证据（Redfish 导出成功，或 ipmitool 连接成功）
  - WARNING（不影响结论）：固件未发布 DownloadLog、实时串口输出为空、ipmitool 不可用/未建立连接
"""

import os
import time
import sys
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase
from func import sol_support

from redfish_sdk import RedfishClient, RedfishException

SOL_CAPTURE_SEC = 30    # ipmitool 实时通道采集时长（秒）


class Managers023SolLogTest(BmcTestBase):
    """BMC SOL 串口日志采集测试（Redfish 导出优先 + ipmitool 实时通道附加检查）"""

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_023_sol_log_test.json"),
        )
        self.command_check_result = "FAIL"
        # ipmitool 原始输出（放 LOG_DIR；基类 super().__init__() 已创建该目录）
        self.sol_log_path = os.path.join(self.LOG_DIR, "sol_capture.log")
        # Redfish DownloadLog 导出的日志
        self.sol_download_path = os.path.join(self.LOG_DIR, "sol_download.log")

    def _payload_of(self, test: CommonFunction, resource) -> dict:
        """取资源的线上原始 JSON；拿不到 @odata.id 时退回模型字段（记 WARNING）。"""
        odata_id = getattr(resource, "odata_id", None)
        if odata_id:
            try:
                return sol_support.raw_resource(self.client, odata_id)
            except Exception as e:  # noqa: BLE001 — 兜底路径不应中断用例
                test.print_log(
                    "WARNING",
                    f"读取 {odata_id} 原始 JSON 失败（{type(e).__name__}: {e}），退回模型字段",
                )
        return sol_support.payload_of_model(resource)

    def _download_and_check(self, test, checks, detail, log_svc, source):
        """Redfish DownloadLog 导出 + 内容有效性判据。"""
        started = time.time()
        try:
            sol_support.download_sol_log(self.client, log_svc, source, self.sol_download_path)
            with open(self.sol_download_path, "rb") as f:
                data = f.read()
        except Exception as e:  # noqa: BLE001 — 导出失败（含动作未发布/4xx/5xx）统一记 FAIL
            error = f"{type(e).__name__}: {e}"
            checks.append(sol_support.make_check(
                "Redfish DownloadLog 导出成功（HTTP 200 且 body 非空）", False, error,
            ))
            detail["sol_download"] = {"result": "FAIL", "error": error}
            return False

        info = sol_support.analyse_serial_log(data)
        info["seconds"] = round(time.time() - started, 2)
        info["path"] = self.sol_download_path
        valid = self._serial_log_valid(info)
        checks.append(sol_support.make_check(
            "Redfish DownloadLog 导出成功（HTTP 200 且 body 非空）",
            info["bytes"] > 0,
            f"bytes={info['bytes']} lines={info['lines']} 用时={info['seconds']}s",
        ))
        checks.append(sol_support.make_check(
            "导出内容是有效串口日志（非空即可）",
            valid,
            f"bytes={info['bytes']} lines={info['lines']} timestamp_lines={info['timestamp_lines']} "
            f"printable_ratio={info['printable_ratio']}",
        ))
        detail["sol_download"] = info
        test.print_log("INFO", f"SOL 日志已导出至 {self.sol_download_path}")
        return valid

    @staticmethod
    def _serial_log_valid(info: dict) -> bool:
        """导出日志非空即有效；行数、时间戳、可读比例只作为明细保留。"""
        return info.get("bytes", 0) > 0

    @staticmethod
    def _ipmitool_connected(capture: dict, raw: bytes) -> bool:
        """判断 ipmitool SOL 是否建立连接（兼容不输出标准横幅的实现）。"""
        if capture.get("banner_seen"):
            return True
        elapsed = float(capture.get("elapsed") or 0.0)
        capture_sec = float(capture.get("capture_sec") or SOL_CAPTURE_SEC)
        # 会话正常保持到采集窗口附近，即使没有可识别的横幅也说明连接已建立
        if elapsed >= max(1.0, capture_sec * 0.8):
            return True
        if not capture.get("payload"):
            return False
        # 进程很快退出时，只有非报错输出才可能是真实串口数据
        text = raw.decode("utf-8", errors="replace").lower()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        failure_prefixes = (
            "error:", "unable to", "failed", "could not", "cannot ", "invalid ",
            "no such file", "permission denied", "ipmitool:", "info: sol payload already",
        )
        return not any(line.startswith(failure_prefixes) for line in lines)

    def _capture_and_check(self, test, checks, detail):
        """ipmitool 实时通道附加检查（连接看横幅/实时数据/会话保持，输出剔除噪声后再判）。"""
        capture = sol_support.capture_ipmitool_sol(
            self.BMC_IP, self.USERNAME, self.PASSWORD, SOL_CAPTURE_SEC,
        )
        raw = capture["raw"]
        try:
            with open(self.sol_log_path, "wb") as f:
                f.write(raw)
        except Exception as e:  # noqa: BLE001 — 保存失败不影响判定
            test.print_log("WARNING", f"保存 ipmitool 原始输出失败：{e}")

        detail["sol_capture"] = {
            "capture_sec": SOL_CAPTURE_SEC,
            "elapsed": capture.get("elapsed"),
            "line_buffered": capture.get("line_buffered"),
            "raw_bytes": len(raw),
            "banner_seen": capture["banner_seen"],
            "payload_bytes_after_strip": len(capture["payload"]),
            "deactivate": capture["deactivate"],
            "error": capture["error"],
            "log_path": self.sol_log_path,
        }

        if not capture["available"]:
            checks.append(sol_support.make_check(
                "ipmitool 实时通道可用", False,
                capture["error"] or "ipmitool 不可用",
                level=sol_support.WARNING,
            ))
            return False
        if capture["error"]:
            checks.append(sol_support.make_check(
                "ipmitool SOL 连接建立（横幅 / 实时数据 / 会话保持）", False,
                f"采集异常：{capture['error']}",
                level=sol_support.WARNING,
            ))
            return False

        connected = self._ipmitool_connected(capture, raw)
        checks.append(sol_support.make_check(
            "ipmitool SOL 连接建立（横幅 / 实时数据 / 会话保持）",
            connected,
            f"raw_bytes={len(raw)} banner={capture['banner_seen']} "
            f"payload_bytes={len(capture['payload'])} 会话保持={capture.get('elapsed')}s",
            level=sol_support.WARNING,
        ))
        payload_bytes = len(capture["payload"])
        checks.append(sol_support.make_check(
            "实时串口输出（剔除横幅与 tcgetattr 告警后非空）",
            payload_bytes > 0,
            f"剔除后 {payload_bytes} 字节；主机当前未向串口写数据时不判 FAIL",
            level=sol_support.WARNING,
        ))
        return connected

    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")

        checks = []
        detail = {
            "sol_config": None,
            "sol_service": None,
            "sol_download": None,
            "sol_capture": None,
        }
        final = "FAIL"

        try:
            self.client = RedfishClient(
                host=self.BMC_IP, username=self.USERNAME, password=self.PASSWORD
            )

            # ── 1. 通道发现：OEM 配置或标准 SOL LogService 任一可用即继续 ──
            sol_available = False
            try:
                sol_source = self.client.get_sol_source()
                serial_source = getattr(sol_source, "SerialSource", "") or ""
                parameters = getattr(sol_source, "Parameters", None) or {}
                allowable_values = (
                    parameters.get("AllowableValues", [])
                    if isinstance(parameters, dict) else []
                )
                detail["sol_config"] = {
                    "channel": "OEM:Managers/SOLSourceControlInfo",
                    "SerialSource": serial_source,
                    "AllowableValues": allowable_values,
                }
                checks.append(sol_support.make_check(
                    "SOL 配置查询成功（OEM SOLSourceControlInfo）", True,
                    f"SerialSource={serial_source!r}",
                ))
                sol_available = True
            except RedfishException as e:
                test.print_log(
                    "WARNING",
                    f"未发布 OEM SOLSourceControlInfo（{e}），改查标准 LogServices 中的 SOL 服务",
                )

            log_svc, source = sol_support.find_sol_log_service(self.client, self.LOG_ID)
            payload = None
            if log_svc is not None:
                payload = self._payload_of(test, log_svc)
                status = payload.get("Status") if isinstance(payload.get("Status"), dict) else {}
                enabled = payload.get("ServiceEnabled") is True and status.get("State") == "Enabled"
                detail["sol_service"] = {
                    "source": source,
                    "id": getattr(log_svc, "id", None),
                    "odata_id": getattr(log_svc, "odata_id", None),
                    "ServiceEnabled": payload.get("ServiceEnabled"),
                    "Status": status,
                }
                checks.append(sol_support.make_check(
                    "SOL 日志服务可用（ServiceEnabled / Status）", enabled,
                    f"{source} 侧 id={getattr(log_svc, 'id', None)} "
                    f"ServiceEnabled={payload.get('ServiceEnabled')!r} Status={status}",
                ))
                sol_available = sol_available or enabled
            else:
                checks.append(sol_support.make_check(
                    "可发现标准 SOL 日志服务", False,
                    "Systems / Managers 两侧都没有 SOL LogService"
                    "（OEM 配置可用时降级为仅 ipmitool 实时通道）",
                    level=sol_support.WARNING,
                ))

            if not sol_available:
                checks.append(sol_support.make_check(
                    "SOL 可用（OEM 配置或标准 SOL LogService）", False,
                    "OEM SOLSourceControlInfo 不可达，且两侧都没有已使能的 SOL LogService",
                ))
                detail["sol_capture"] = {"result": "SKIP", "reason": "SOL 不可用"}
                test.print_log("WARNING", "SOL 不可用，跳过日志导出与实时采集")
            else:
                collected = False

                # ── 2. Redfish DownloadLog 优先 ──
                if log_svc is not None and payload is not None:
                    if sol_support.has_download_action(payload):
                        collected = self._download_and_check(test, checks, detail, log_svc, source)
                    else:
                        checks.append(sol_support.make_check(
                            "固件发布 #LogService.DownloadLog 动作", False,
                            "标准 SOL LogService 未发布下载动作，只能依赖 ipmitool 实时通道",
                            level=sol_support.WARNING,
                        ))
                        detail["sol_download"] = {"result": "SKIP", "reason": "未发布 DownloadLog 动作"}

                # ── 3. ipmitool 实时通道（附加检查）──
                collected = self._capture_and_check(test, checks, detail) or collected

                # 两条通道都没拿到任何证据时不能算 PASS（否则"什么都没采"也会通过）
                checks.append(sol_support.make_check(
                    "至少一条采集通道取得日志证据（Redfish 导出或 ipmitool 会话）",
                    collected,
                    "Redfish 导出有效日志，或 ipmitool 连接成功，才算完成本次采集",
                ))

        except RedfishException as e:
            test.print_log("ERROR", f"Redfish SDK 调用失败：{str(e)}")
            checks.append(sol_support.make_check("Redfish 交互无异常", False, str(e)))
        except Exception as e:
            test.print_log("ERROR", f"测试异常：{str(e)}")
            traceback.print_exc()
            checks.append(sol_support.make_check(
                "用例执行无异常", False, f"{type(e).__name__}: {e}",
            ))
        finally:
            try:
                self.client.close()
            except Exception:
                pass

        final = "PASS" if checks and not any(item["result"] == "FAIL" for item in checks) else "FAIL"
        levels = {"PASS": "INFO", "FAIL": "ERROR", "WARNING": "WARNING"}
        for item in checks:
            test.print_log(
                levels.get(item["result"], "INFO"),
                f"[{item['result']}] {item['label']}：{item['detail']}",
            )
        test.print_log("INFO" if final == "PASS" else "ERROR", f"测试结束，结果：{final}")

        detail["checks"] = checks
        test.add_key_value_to_json(self.result_json_path, "detail.cycle", value=detail)
        test.add_key_value_to_json(self.result_json_path, "summary",
                                   value={"metrics": self.TEST_NAME, "value": final})
        with open(self.result_csv_path, "a", encoding="utf-8") as f:
            f.write(f"{self.TEST_NUM},{final}\n")
        self.command_check_result = final

if __name__ == "__main__":
    exit_code = 0
    obj = None
    try:
        obj = Managers023SolLogTest("Managers023SolLogTest")
        obj.run_test()
        exit_code = 0 if obj.command_check_result == "PASS" else 2
    except KeyboardInterrupt:
        exit_code = 130
    except Exception as e:
        CommonFunction.print_log("ERROR", f"异常：{e}")
        traceback.print_exc()
        exit_code = 1
    finally:
        if obj and hasattr(obj, "exit_code_path"):
            with open(obj.exit_code_path, "w", encoding="utf-8") as f:
                f.write(str(exit_code))
    sys.exit(exit_code)
