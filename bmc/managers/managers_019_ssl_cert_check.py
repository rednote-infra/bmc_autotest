#!/bin/python
"""
Author: Fengmian
Date: 2026/05/11
Usage: python3 bmc/managers_019_ssl_cert_check.py -i <bmc_ip> -u <username> -p <password>
Update:
2026/05/11: 新增，BMC HTTPS SSL 证书检查，验证 Issuer/Subject/ValidNotAfter/PublicKeyLengthBits
2026/10/16: SDK 1.3.0 适配 - 改用 get_https_cert() 类型化接口，URI 由 SDK 自动发现（issue/8）
2026/12/23: 修复字段读取位置 - Issuer/Subject/ValidNotAfter/PublicKeyLengthBits 实际位于
            X509CertificateInformation 下（平铺 ServerCert.xxx 键），而非 HttpsCert 顶层
2026/12/28: 修复嵌套 ServerCert Pydantic snake_case 属性读取，统一覆盖嵌套模型、扁平 OEM extra
            及顶层回退；ValidNotAfter 增加非空校验；PublicKeyLengthBits 缺失按项目口径显式记 SKIP
"""

import os
import sys
import time
import traceback

sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))

from func.common_function import CommonFunction
from func.bmc_test_base import BmcTestBase

from redfish_sdk import RedfishClient, RedfishException


class Managers019SslCertCheck(BmcTestBase):
    """BMC HTTPS SSL 证书检查

    用例编号：Redfish_Managers_019
    测试内容：
    - GET HttpsCert 接口可达（经 SDK 自动发现）
    - Issuer 存在且非空
    - Subject 存在且非空
    - ValidNotAfter 存在且非空
    - PublicKeyLengthBits 存在时要求 >=2048；设备未下发该字段时显式记 SKIP
    """

    def __init__(self, case: str):
        super().__init__(
            case=case,
            config_path=os.path.join(os.getcwd(), "conf/bmc/managers/managers_019_ssl_cert_check.json"),
        )

    @staticmethod
    def _read_attr_or_key(obj, *keys):
        """从 Pydantic 模型或字典中依次读取指定属性名/键名（含 model_extra）。"""
        if obj is None:
            return None
        if isinstance(obj, dict):
            for key in keys:
                if key in obj and obj[key] is not None:
                    return obj[key]
            return None
        extra = getattr(obj, "model_extra", None)
        for key in keys:
            val = getattr(obj, key, None)
            if val is not None:
                return val
            if isinstance(extra, dict) and key in extra and extra[key] is not None:
                return extra[key]
        return None

    @classmethod
    def _get_cert_field(cls, cert_data, alias_name: str, snake_name: str):
        """兼容多种 HttpsCert 响应布局读取证书字段。

        查找顺序：
        1. 嵌套模型 ``X509CertificateInformation.ServerCert``（优先 snake_case 属性，
           因为 SDK Pydantic 模型声明字段为 snake_case，PascalCase 仅为 alias）；
        2. ``X509CertificateInformation`` 下的扁平 OEM extra 键（``ServerCert.<Alias>``
           或 ``<Alias>``）；
        3. ``HttpsCert`` 顶层属性或 extra 键（兼容顶层扁平化响应）。
        """
        x509 = cls._read_attr_or_key(
            cert_data, "x509_certificate_information", "X509CertificateInformation"
        )
        server_cert = cls._read_attr_or_key(x509, "server_cert", "ServerCert")

        # 1. 标准嵌套 ServerCert 对象
        val = cls._read_attr_or_key(server_cert, snake_name, alias_name)
        if val is not None:
            return val

        # 2. X509CertificateInformation 下的扁平 OEM extra 键
        val = cls._read_attr_or_key(x509, f"ServerCert.{alias_name}", alias_name, snake_name)
        if val is not None:
            return val

        # 3. HttpsCert 顶层回退
        return cls._read_attr_or_key(cert_data, snake_name, alias_name, f"ServerCert.{alias_name}")

    def run_test(self):
        test = CommonFunction()
        test.print_log("INFO", f"测试用例名称：{self.TEST_NAME}，编号：{self.TEST_NUM}")
        test.print_log("INFO", "测试开始")

        checks = []
        cert_info = {}
        final = "FAIL"

        try:
            self.client = RedfishClient(
                host=self.BMC_IP,
                username=self.USERNAME,
                password=self.PASSWORD
            )

            # 1. GET HttpsCert 接口（SDK 类型化接口，URI 由 SDK 自动发现）
            test.print_log("INFO", "=== 步骤1: 查询 HttpsCert 配置 ===")
            cert_data = self.client.get_https_cert()
            test.print_log("INFO", "HttpsCert 接口查询成功")
            checks.append(("HttpsCert 接口查询成功", "PASS"))

            # 2. Issuer 存在且非空
            issuer = self._get_cert_field(cert_data, "Issuer", "issuer")
            issuer_ok = isinstance(issuer, str) and len(issuer.strip()) > 0
            test.print_log("INFO",
                f"Issuer: {'✓' if issuer_ok else '✗'} {issuer!r}")
            checks.append(("Issuer 存在且非空", "PASS" if issuer_ok else "FAIL"))

            # 3. Subject 存在且非空
            subject = self._get_cert_field(cert_data, "Subject", "subject")
            subject_ok = isinstance(subject, str) and len(subject.strip()) > 0
            test.print_log("INFO",
                f"Subject: {'✓' if subject_ok else '✗'} {subject!r}")
            checks.append(("Subject 存在且非空", "PASS" if subject_ok else "FAIL"))

            # 4. ValidNotAfter 存在且非空
            valid_not_after = self._get_cert_field(cert_data, "ValidNotAfter", "valid_not_after")
            valid_not_after_ok = isinstance(valid_not_after, str) and len(valid_not_after.strip()) > 0
            test.print_log("INFO",
                f"ValidNotAfter: {'✓' if valid_not_after_ok else '✗'} {valid_not_after!r}")
            checks.append(("ValidNotAfter 存在", "PASS" if valid_not_after_ok else "FAIL"))

            # 5. PublicKeyLengthBits 存在时要求 >=2048；未下发该字段时显式记 SKIP
            pub_key_len = self._get_cert_field(
                cert_data, "PublicKeyLengthBits", "public_key_length_bits"
            )
            if pub_key_len is None:
                pub_key_status = "SKIP"
                test.print_log("INFO", "PublicKeyLengthBits: - SKIP 字段未下发（按可选能力跳过）")
            else:
                pub_key_ok = (
                    isinstance(pub_key_len, (int, float))
                    and not isinstance(pub_key_len, bool)
                    and pub_key_len >= 2048
                )
                pub_key_status = "PASS" if pub_key_ok else "FAIL"
                test.print_log("INFO",
                    f"PublicKeyLengthBits: {'✓' if pub_key_ok else '✗'} {pub_key_len!r}")
            checks.append(("PublicKeyLengthBits 存在且 >=2048", pub_key_status))

            # 记录详细信息
            cert_info["Issuer"] = issuer
            cert_info["Subject"] = subject
            cert_info["ValidNotAfter"] = valid_not_after
            cert_info["PublicKeyLengthBits"] = pub_key_len

            # SKIP 项不计入失败，存在任一 FAIL 即整体 FAIL
            final = "PASS" if checks and all(status != "FAIL" for _, status in checks) else "FAIL"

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
        for field_name, field_val in cert_info.items():
            test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                       value={"metrics": field_name, "value": field_val})
        for label, status in checks:
            test.add_key_value_to_json(self.result_json_path, "detail.cycle",
                                       value={"metrics": label, "value": status})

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
        test_name = Managers019SslCertCheck("Managers019SslCertCheck")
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
