"""
BMC 管理网口（Manager EthernetInterfaces）公共工具函数。

背景：BMC 通常有 1~2 个管理网口——
  - 专用管理口（Detect）：承载 BMC 管理 IP，须启用并配置静态 IP；
  - Sharelink(NCSI) 口：与业务网口共用链路，我方规范要求默认关闭。

问题：Redfish 标准与 SDK 均未提供"网口角色"字段。部分厂商用 OEM 扩展
  `Oem.Public.NCSIModeSelect` 标识 Sharelink 口，但并非所有厂商都实现，
  仅靠该字段判断会导致 Sharelink 口被误判为专用口。

定位规则（2026/12/30 修订；原约定见 issue/21）：
  1. 先过滤虚拟/USB 网口（bond* / usb* / lo*：AMI 等 BMC 会把 Linux bond、
     BMC USB 网卡一并暴露在 EthernetInterfaces 里，且没有 MAC/IP/Status）；
  2. 传入 bmc_ip 时按事实定位：IPv4Addresses 含该地址的网口 = 专用口
     （Detect），其余真实网口 = Sharelink 口；
  3. 未传 bmc_ip 或未匹配到（兼容老机型）→ 回退原约定：
     序号最小的网口 = 专用口，其余 = Sharelink 口。

本模块按此规则定位网口角色，供 managers_003 / managers_026 共用，
避免脚本层级互相引用。

Usage:
    from func.bmc_network_function import classify_eth_roles, ROLE_DETECT, ROLE_SHARELINK
    for iface, role in classify_eth_roles(client.get_manager_ethernet_interfaces(), bmc_ip):
        ...
"""

import re

# 网口角色常量
ROLE_DETECT    = "Detect"       # 专用管理口
ROLE_SHARELINK = "Sharelink"    # Sharelink(NCSI) 口

# 虚拟 / USB 网口前缀（Linux bond 绑定口、BMC USB 网卡、loopback 等），不参与角色判定
_VIRTUAL_IFACE_PREFIXES = ("bond", "usb", "lo")

# 从 Id / Name 末尾提取序号（"eth0"→0, "eth1"→1, "1"→1）
_IFACE_INDEX_RE = re.compile(r"(\d+)\s*$")


def _iface_index(iface, fallback: int) -> int:
    """提取网口序号：优先 Id，其次 Name；均无数字时回落到列表位置。

    兼容 SDK 模型对象（属性访问）与原始 dict（键访问）。
    """
    for attr in ("id", "name"):
        val = getattr(iface, attr, None)
        if val is None and isinstance(iface, dict):
            val = iface.get(attr) or iface.get(attr.capitalize())
        if val:
            m = _IFACE_INDEX_RE.search(str(val))
            if m:
                return int(m.group(1))
    return fallback


def _iface_field(iface, attr: str):
    """读取网口属性：兼容 SDK 模型（属性访问）与原始 dict（键访问）。"""
    val = getattr(iface, attr, None)
    if val is None and isinstance(iface, dict):
        val = iface.get(attr) or iface.get(attr.capitalize())
    return val


def _is_virtual_iface(iface) -> bool:
    """是否虚拟 / USB 网口（Id 或 Name 以 bond / usb / lo 开头）。"""
    for attr in ("id", "name"):
        val = _iface_field(iface, attr)
        if val and str(val).strip().lower().startswith(_VIRTUAL_IFACE_PREFIXES):
            return True
    return False


def _iface_ipv4_addresses(iface) -> list:
    """取网口的 IPv4 地址字符串列表（兼容 SDK 模型与原始 dict）。"""
    addrs = _iface_field(iface, "ipv4_addresses")
    if addrs is None and isinstance(iface, dict):
        addrs = iface.get("IPv4Addresses")
    result = []
    for item in addrs or []:
        val = getattr(item, "address", None)
        if val is None and isinstance(item, dict):
            val = item.get("Address") or item.get("address")
        if val:
            result.append(str(val).strip())
    return result


def _find_iface_by_ip(interfaces, bmc_ip) -> object:
    """返回 IPv4Addresses 中包含 bmc_ip 的网口；找不到返回 None。"""
    target = str(bmc_ip or "").strip()
    if not target:
        return None
    for iface in interfaces:
        if target in _iface_ipv4_addresses(iface):
            return iface
    return None


def classify_eth_roles(interfaces, bmc_ip: str = None) -> list:
    """按规则判定各管理网口的角色。

    规则：
      1. 过滤虚拟 / USB 网口（bond* / usb* / lo*）；
      2. 传入 bmc_ip 时按事实定位：IPv4Addresses 含该地址的网口 = 专用口（Detect），
         其余真实网口 = Sharelink；
      3. 未传 bmc_ip 或未匹配到（兼容老机型）→ 回退原约定：
         序号最小的网口 = Detect，其余 = Sharelink。

    :param interfaces: get_manager_ethernet_interfaces() 返回的网口列表
    :param bmc_ip: 当前测试连接的 BMC IP（可选；传入时优先按它定位专用口）
    :return: list[tuple[iface, role]]，按序号升序排列
    """
    if not interfaces:
        return []

    real = [iface for iface in interfaces if not _is_virtual_iface(iface)]
    if not real:
        # 全部被识别为虚拟口（极少见）→ 不做过滤，按原规则处理，避免角色列表为空
        real = list(interfaces)

    indexed = [(_iface_index(iface, idx), idx, iface)
               for idx, iface in enumerate(real)]
    indexed.sort(key=lambda t: (t[0], t[1]))

    detect = _find_iface_by_ip(real, bmc_ip)
    result = []
    for pos, (_, _, iface) in enumerate(indexed):
        is_detect = (iface is detect) if detect is not None else (pos == 0)
        result.append((iface, ROLE_DETECT if is_detect else ROLE_SHARELINK))
    return result


def find_sharelink_ifaces(interfaces, bmc_ip: str = None) -> list:
    """返回被判定为 Sharelink(NCSI) 口的网口列表（可能为空，如单网口机型）。"""
    return [iface for iface, role in classify_eth_roles(interfaces, bmc_ip)
            if role == ROLE_SHARELINK]


def find_detect_ifaces(interfaces, bmc_ip: str = None) -> list:
    """返回被判定为专用管理口（Detect）的网口列表。"""
    return [iface for iface, role in classify_eth_roles(interfaces, bmc_ip)
            if role == ROLE_DETECT]
