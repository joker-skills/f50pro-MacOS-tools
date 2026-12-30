# macOS USB CDC-NCM 假死自动恢复看门狗

中兴 F50 Pro 通过 USB 直连 macOS 时使用 `19d2:1354`（USB CDC-NCM）。高流量长时间运行后，macOS `AppleUSBHost` 可能出现 `endpoint 0x82: status 0xe00002ed (transaction error)`，表现为：

- F50 Pro 设备本体、5G 蜂窝与内置 Tailscale 正常在线；
- macOS 侧 `enX` 网卡仍保留 IPv4 与 DHCP 网关，但 `Ipkts` 彻底冻结、`Oerrs` 持续上升、ARP/ICMP 到网关失败；
- 物理拔插或对 `19d2:1354` 执行一次 `libusb_reset_device` 可在约 2 秒内恢复，不影响 Wi-Fi。

## 检测与防误触机制

`bin/f50-usb-watchdog.py` 由 LaunchAgent 每 20 秒执行一次 `--once`：

1. **仅限正常网卡模式**：通过 `/usr/sbin/ioreg -p IOUSB -l -w 0` 检查，只有存在 `19d2:1354`（`GADGET_NCM`）时才巡检；拔线（`ABSENT`）、刷机下载模式（`1782:4d00`）、RNDIS 或过渡态均静默跳过。
2. **绕开代理与本地网络隐私限制**：通过 `/sbin/ping -c 1 -W 1000 -b <iface> <gateway>` 绑定 F50 网卡探测网关，不经 Wi-Fi 或 Clash/TUN，也不受 `/usr/bin/python3` 的 macOS Local Network Privacy (`Errno 65`) 阻断。
3. **双条件确认假死**：连续 2 次（默认 `--threshold 2`，且两次失败间隔 `<= 120s`）探测失败，且 `netstat -I <iface> -b` Link 行的 `Ipkts` 在两次失败间及探针期间完全冻结，才触发 `libusb_reset_device(0x19d2, 0x1354)`；重置前会再次确认 USB 状态仍为 `GADGET_NCM`。
4. **节流与并发互斥**：默认冷却 120 秒、滑动 1 小时上限 6 次，使用排他 `flock` 防止重入；健康与未连接时零输出、零写盘。

## 安装与卸载（macOS LaunchAgent）

前置依赖：`brew install libusb`（默认自动查找 `/opt/homebrew/lib/libusb-1.0.dylib` 或 `/usr/local/lib/libusb-1.0.dylib`，也可用 `F50_LIBUSB_PATH` 指定）。

```bash
REPO_ROOT="$(pwd)"
mkdir -p "$HOME/.local/state/joker-f50-usb-watchdog" "$HOME/Library/LaunchAgents"
chmod 700 "$HOME/.local/state/joker-f50-usb-watchdog"
sed -e "s|__REPO_ROOT__|$REPO_ROOT|g" -e "s|__HOME__|$HOME|g" \
  "$REPO_ROOT/bin/com.joker.f50-usb-watchdog.plist" \
  > "$HOME/Library/LaunchAgents/com.joker.f50-usb-watchdog.plist"

launchctl bootout "gui/$(id -u)/com.joker.f50-usb-watchdog" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.joker.f50-usb-watchdog.plist"
```

常用排查命令：

```bash
/usr/bin/python3 bin/f50-usb-watchdog.py --status
/usr/bin/python3 bin/f50-usb-watchdog.py --once --dry-run --verbose
/usr/bin/python3 bin/f50-usb-watchdog.py --reset-now
launchctl print "gui/$(id -u)/com.joker.f50-usb-watchdog"
```

卸载：

```bash
launchctl bootout "gui/$(id -u)/com.joker.f50-usb-watchdog" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.joker.f50-usb-watchdog.plist"
```
