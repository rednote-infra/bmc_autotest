#!/bin/python
"""
Author: Fengmian
Date: 2025/09/11
Usage: 公共函数
Update:
2025/06/28：新增
2026/06/08：精简未使用函数，仅保留 print_log / add_key_value_to_json / find_value_by_key
2026/10/26：新增跨平台工具（issue/9，思路源自上游 PR #6 / commit 144b591）——
  is_windows() / ping_cmd() / ipmitool_bin()：Windows 与 Linux 的 ping 参数、
  ipmitool 可执行名差异统一收敛，供所有脚本复用（原各脚本裸写
  ["ping", "-c", "1", "-W", "2", host] 在 Windows 下不可用）
"""

import json
import os
import subprocess
import sys
import time


def is_windows() -> bool:
    """当前是否为 Windows 平台"""
    return sys.platform.startswith("win")


def ping_cmd(host: str, timeout_sec: int = 2) -> list:
    """构建单次 ping 命令（跨平台）

    Windows 用 -n（次数）/-w（超时，毫秒）；Linux/macOS 用 -c（次数）/-W（超时，秒）。
    :param host:        目标 IP 或主机名
    :param timeout_sec: 单次 ping 超时秒数（Windows 内部换算为毫秒）
    :return: subprocess.run 可用的命令列表
    """
    if is_windows():
        return ["ping", "-n", "1", "-w", str(int(timeout_sec * 1000)), host]
    return ["ping", "-c", "1", "-W", str(timeout_sec), host]


def ping_once(host: str, timeout_sec: int = 2) -> bool:
    """执行单次 ping，返回是否通（跨平台）"""
    try:
        r = subprocess.run(
            ping_cmd(host, timeout_sec),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return r.returncode == 0
    except Exception:
        return False


def ipmitool_bin() -> str:
    """ipmitool 可执行名（Windows 下无原生 ipmitool，调用方应先 is_windows() 判断跳过）"""
    return "ipmitool.exe" if is_windows() else "ipmitool"


class CommonFunction:
    """通用工具函数集合

    当前保留方法：
      - print_log()          分级日志打印（ERROR/INFO/DEBUG/WARNING）
      - add_key_value_to_json()  向 JSON 结果文件写入键值对
      - find_value_by_key()  递归搜索字典中指定键的值

    模块级函数（非类方法）：
      - is_windows() / ping_cmd() / ping_once() / ipmitool_bin()  跨平台工具
    """

    def __init__(self):
        pass

    @staticmethod
    def print_log(level, content):
        """打印日志输出，分级别，加入时间戳，分流到 stdout/stderr
        :param level: ERROR → stderr；其余（INFO / DEBUG / WARNING / LOG）→ stdout
        :param content: 日志内容字符串"""
        timestamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
        if level == "ERROR":
            print(f'[{timestamp}] [{level}] {content}', file=sys.stderr, flush=True)
        else:
            print(f'[{timestamp}] [{level}] {content}', file=sys.stdout, flush=True)

    def add_key_value_to_json(self, file, path, key=None, value=None):
        """添加键值对到 JSON 文件，自动创建缺失的中间路径
        :param file:  JSON 文件路径（绝对路径）
        :param path:  点分隔的嵌套路径，如 "summary" 或 "detail.cycle"
        :param key:   键名（None 表示向列表追加 value）
        :param value: 要写入的值"""
        # 读取或初始化（结果 JSON 统一按 UTF-8 读写：bmc_runner 用 encoding='utf-8' 读取，
        # 若这里按平台默认编码（Windows 中文环境为 GBK）写入，中文检查项会变成乱码）
        if os.path.exists(file):
            try:
                with open(file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except UnicodeDecodeError:
                # 兼容历史遗留的本地编码结果文件（用例启动时会被重写为 "{}"）
                with open(file, "r") as f:
                    data = json.load(f)
        else:
            data = {}
            os.makedirs(os.path.dirname(file), exist_ok=True)

        clean_path = path.strip('.')
        parts = clean_path.split('.') if clean_path else []

        current = data
        if not parts:
            if key is None:
                if not isinstance(data, list):
                    raise TypeError("根层级需要是列表才能追加值")
                data.append(value)
            else:
                data[key] = value
        else:
            for part in parts[:-1]:
                if part not in current:
                    current[part] = {}
                elif not isinstance(current[part], dict):
                    raise TypeError(f"路径 '{part}' 不是字典类型")
                current = current[part]

            last_key = parts[-1]
            if key is None:
                if last_key not in current:
                    current[last_key] = []
                elif not isinstance(current[last_key], list):
                    raise TypeError(f"字段 '{last_key}' 不是列表类型")
                current[last_key].append(value)
            else:
                if last_key not in current:
                    current[last_key] = {}
                elif not isinstance(current[last_key], dict):
                    raise TypeError(f"字段 '{last_key}' 不是字典类型")
                current[last_key][key] = value

        with open(file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            self.print_log("DEBUG", f"数据已导入 {file} 中")

    def find_value_by_key(self, data, target_key):
        """递归搜索字典/列表中指定键的值
        :param data:       JSON 数据（dict 或 list）
        :param target_key: 目标键名，字符串
        :return: 找到的值，未找到则返回 None"""
        found_value = None
        if isinstance(data, dict):
            if target_key in data:
                value = data[target_key]
                if value is not None:
                    return value
                else:
                    found_value = None
            for value in data.values():
                result = self.find_value_by_key(value, target_key)
                if result is not None:
                    return result
        elif isinstance(data, list):
            for item in data:
                result = self.find_value_by_key(item, target_key)
                if result is not None:
                    return result
        return found_value
