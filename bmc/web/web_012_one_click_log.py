#!/bin/python
"""
BMC Web一键日志收集（Web_012）
2026/10/16: SDK 1.3.0 适配 - 硬编码 URI 改为 SDK/ServiceRoot 动态发现（issue/8）
2026/10/26: 修复误判通过风险（思路源自上游 PR #11 / commit af26104）——
            原实现仅 POST 触发采集接口并以 HTTP 200/202/204 判 PASS，存在两类误测：
            1. "触发成功"≠"采集完成"——日志打包是长耗时任务，202 只代表任务受理，
               采集失败/超时原实现完全感知不到；
            2. "接口通"≠"功能可用"——未下载文件、未校验文件存在且非空，
               BMC 返回空包/损坏包时原实现照样 PASS。
            改用 SDK collect_and_download_diagnostic_data() 一站式完成：
            触发采集 → 轮询任务 → 下载文件，并校验下载文件存在且非空后才判 PASS。
            reuse_existing=False 确保每次触发新采集（验证完整链路而非复用旧包）。
RDSV_BMC_131 - 验证一键日志收集与下载功能（不验证浏览器页面交互）
2026/12/17: SDK 1.4.0 起支持 oem_vendor；按配置的 OemVendorRoutes 为未识别的
            OEM 贴牌机显式选择已验证的厂商策略（YLX Y742 -> smoothcompute）。
            显式 OEM 路径走基于任务 URI 的直接轮询，绕开 SDK 1.4.0 枚举
            TaskCollection 时对仅含链接的成员做 TaskState 强校验的回归。

Usage: python3 bmc/web/web_012_one_click_log.py -i <bmc_ip> -u <user> -p <pass>
"""
import os, sys, time, traceback
sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))
from func.common_function import CommonFunction
from func.bmc_web_test_base import BmcWebTestBase
from func.oem_log_support import (
    collect_and_download_with_direct_task_polling,
    resolve_oem_vendor,
)
from redfish_sdk import RedfishClient


class WebOneClickLog(BmcWebTestBase):
    CASE        = 'WebOneClickLog'
    CONFIG_FILE = 'web_012_one_click_log.json'

    def _load_extra_config(self, conf: dict) -> None:
        self.conf = conf
        self.OEM_VENDOR_ROUTES = conf.get('OemVendorRoutes') or []

    def _resolve_oem_vendor(self):
        """只读探测 System 身份；命中配置路由才显式指定 SDK OEM 策略。"""
        if not self.OEM_VENDOR_ROUTES:
            return None
        with RedfishClient(self.BMC_IP, self.USERNAME, self.PASSWORD,
                          read_timeout=self.TIMEOUT) as probe:
            system = probe.get_system()
            manufacturer = (system.manufacturer or '').strip()
            model = (system.model or '').strip()
        vendor = resolve_oem_vendor(manufacturer, model, self.OEM_VENDOR_ROUTES)
        CommonFunction.print_log('INFO',
            f'设备身份 Manufacturer={manufacturer!r} Model={model!r}，'
            f'SDK 显式 OEM 策略={vendor or "未指定（使用 SDK 自动识别）"}')
        return vendor

    def run(self):
        test = CommonFunction()
        steps = [];  all_pass = True
        try:
            # 显式路由处理贴牌机；未配置路由的机型仍由 SDK 自动识别。每次触发新采集。
            oem_vendor = self._resolve_oem_vendor()
            output_path = os.path.join(self.LOG_DIR, 'diagnostic_bundle.tar')
            client_kwargs = {'oem_vendor': oem_vendor} if oem_vendor else {}
            with RedfishClient(self.BMC_IP, self.USERNAME, self.PASSWORD,
                               read_timeout=self.TIMEOUT, **client_kwargs) as client:
                if oem_vendor:
                    # SDK 1.4.0/1.4.1 均兼容：trigger 后用任务 URI 直接轮询再下载。
                    saved_path = collect_and_download_with_direct_task_polling(
                        client, output_path)
                else:
                    saved_path = client.collect_and_download_diagnostic_data(
                        output_path=output_path,
                        reuse_existing=False,
                    )
                if not os.path.isfile(saved_path) or os.path.getsize(saved_path) == 0:
                    raise RuntimeError(f'下载的日志文件不存在或为空：{saved_path}')
                file_size = os.path.getsize(saved_path)
            all_pass = self._rec(steps, all_pass, 'one_click_log_sdk', True,
                f'采集下载成功，文件={saved_path}，大小={file_size} bytes')
        except Exception as e:
            all_pass = self._rec(steps, all_pass, 'one_click_log_sdk', False,
                f'{type(e).__name__}: {e}')

        self.command_check_result = 'PASS' if all_pass else 'FAIL'
        self._save(test, steps)

if __name__ == '__main__':
    obj = None
    exit_code = 1
    try:
        obj = WebOneClickLog();  obj.run()
        exit_code = 0 if obj.command_check_result == 'PASS' else 2
        time.sleep(5)
    except KeyboardInterrupt:
        exit_code = 130
    except Exception as e:
        CommonFunction.print_log('ERROR', str(e));  traceback.print_exc();  exit_code = 1
    finally:
        if obj:
            try: open(obj.ec_path, 'w').write(str(exit_code))
            except: pass
    sys.exit(exit_code)
