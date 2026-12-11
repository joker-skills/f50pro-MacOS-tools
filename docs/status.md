# F50 Pro 只读状态工具（f50pro）

面向 macOS 的只读状态采样：从 F50 Pro 的 goform 管理接口（80 端口）读取网络制式、
运营商、信号、频段与设备侧月流量，输出稳定的 JSON 契约。
**不写设备状态、不需要 Root 或 ADB。**

命令行入口是 `bin/f50state.py`，库入口是 `f50pro` 包。

## 快速开始

```
# 人读
python3 bin/f50state.py

# 机器读（稳定契约，供其它工具集成）
python3 bin/f50state.py --json

# 每 5 秒刷新
python3 bin/f50state.py --watch 5

# 限定自动发现的 USB 网卡
python3 bin/f50state.py --iface en13

# 手动指定管理地址
python3 bin/f50state.py --host http://192.168.0.1
```

退出码：人读模式在线为 `0`、离线为 `2`；`--json` 模式恒为 `0`（JSON 里带 `online`）。

## JSON 契约

```json
{
  "schema": 1,
  "online": true,
  "error": null,
  "interface": {
    "name": "en13", "ip": "192.168.86.100", "gateway": "192.168.86.1",
    "management_url": "http://192.168.86.1"
  },
  "device": {"hardware": "F50ProHW1.0", "firmware": "F50ProV1.0.0B25"},
  "network": {
    "type": "5G", "provider": "中国移动", "signalbar": 5,
    "rsrp": -86, "rsrq": -6, "snr": 25, "snr_kind": "SNR",
    "bands": "n41", "pci": "846", "cell_id": "...", "tac": "...",
    "plmn": "46000", "ppp_status": "ipv4_ipv6_connected"
  },
  "traffic": {
    "monthly_rx": 1258291200, "monthly_tx": 536870912, "monthly_total": 1795162112,
    "reset_day": 1, "days_until_reset": 8,
    "realtime_rx_thrpt": 0, "realtime_tx_thrpt": 0, "day_rx": 0, "day_tx": 0
  },
  "clients": 3
}
```

接口不可用时 `online` 为 `false`，`error` 给出原因，设备状态为空。
`interface.name`、`interface.ip` 和 `interface.gateway` 保留当轮可确认的信息。自动采样成功时，
`interface.management_url` 提供当轮核验并访问成功的 HTTP 基地址。离线、手动 `--host`
或调用方传入客户端时，该字段为 `null`。每次采样都可能换接口或地址，集成方应使用最新一条状态。

## 字段来源

| 契约字段 | 设备键（goform cmd） | 说明 |
|---|---|---|
| `network.type` | `network_type` | 如 `5G`；部分固件回数字（20/19/10/11） |
| `network.provider` | `network_provider` | 运营商名 |
| `network.signalbar` | `signalbar` / `network_signalbar` | 0-5 信号格（不用 `rssi`：它是 dBm，量纲不同） |
| `network.rsrp` / `rsrq` / `snr` | `nr_rsrp` / `nr_rsrq` / `Nr_snr`（来自 `network_information` dump） | NR 优先，缺失回退 LTE 键 |
| `network.bands` | `Nr_bands` / `nr5g_action_band` / `lte_band` / `wan_active_band` | 归一为 `B3 + n78` 形式 |
| `network.pci` / `cell_id` / `tac` | `Nr_pci` / `Nr_cell_id` / `nr_tac` | 小区标识 |
| `traffic.monthly_rx` / `monthly_tx` | `monthly_rx_bytes` / `monthly_tx_bytes`（回退 `flux_monthly_*`） | 设备侧本月计数 |
| `traffic.reset_day` | `flux_clear_date` 等 | 账单/清零日 |
| `traffic.days_until_reset` | 本地计算 | 距下次清零天数 |
| `clients` | `wifi_access_sta_num` | 已连接 Wi-Fi 客户端数 |

## 设计要点

- 管理接口在 80 端口，请求带 `Referer` 即可匿名读取，无需登录；本包只发 GET。
- **`network_information` 必须并入同一个 `multi_data` 请求**：该固件会把直接显式请求的
  `nr_rsrp` / `nr_rsrq` / `Nr_snr` 清零，只有随整包 dump 返回时才是真实值。
- 月流量用设备侧计数与账单日，不用主机侧 `netstat` 差分；这样与套餐口径一致。
- 每轮（含 `--watch` 唤醒后的首轮）从 macOS 硬件端口发现唯一的 F50 USB 网卡。网卡当前 IPv4
  和掩码须与有效 DHCP 租约一致，且网关须经该接口直达。`--iface` 同样经过这些检查。
- 自动访问使用 Darwin `IP_BOUND_IF` 和该 USB 网卡的 IPv4 源地址，仅连接已核验网关的
  TCP 80 端口。USB 断开、租约失效或选口含糊时跳过请求。自动访问忽略系统代理，并拒绝跨端点重定向。
  库调用方需要自动读取管理页时，可逐次用 `find_nic()` 获取网卡，再通过
  `f50pro.ufi.usb_opener(nic)` 打开同一端点。`--host` 使用手动指定的 URL。

## 测试

```
python3 -m unittest discover -s tests -t .
```

兼容 Python 3.9+（只用标准库）。

## 隐私

本工具不输出 IMEI / IMSI / MAC / 主机名；单元测试夹具为实机录制后脱敏的字段子集。

## 范围

当前只做只读状态。ADB 硬件指标（CPU / 内存 / 温度 / QCI）与管理页参数读写属于后续工作。
