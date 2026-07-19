#!/bin/bash
# hddmon 安装脚本：加载 drivetemp、注册后端 systemd 服务、（可选）配置桌面自启。
# 用法：sudo ./install.sh [--no-kiosk]
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_KIOSK=1
[ "${1:-}" = "--no-kiosk" ] && WITH_KIOSK=0

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo $0" >&2; exit 1
fi

echo "==> 安装目录: $INSTALL_DIR"

# 1) drivetemp：让硬盘温度通过 hwmon 暴露（任何用户免 sudo 可读，且不唤醒盘）
echo "==> 启用 drivetemp 内核模块"
modprobe drivetemp 2>/dev/null || echo "   (modprobe drivetemp 失败：内核可能已内置或不支持，可忽略)"
echo drivetemp > /etc/modules-load.d/drivetemp.conf

# 2) 依赖检查
command -v smartctl >/dev/null || echo "   ⚠ 未找到 smartctl，请安装 smartmontools（否则没有健康信息）"
command -v zpool    >/dev/null || echo "   (未找到 zpool：无 ZFS 池功能，温度/SMART 不受影响)"

# 3) 后端 systemd 服务（以 root 运行，SMART/zpool 需要）
echo "==> 注册 systemd 服务 hddmon"
sed "s#__INSTALL_DIR__#$INSTALL_DIR#g" "$INSTALL_DIR/packaging/hddmon.service" \
  > /etc/systemd/system/hddmon.service
systemctl daemon-reload
systemctl enable --now hddmon.service

# 4) 桌面自启（在本机屏幕上全屏打开仪表盘）
if [ "$WITH_KIOSK" = "1" ]; then
  DESKTOP_USER="${SUDO_USER:-}"
  if [ -n "$DESKTOP_USER" ] && [ "$DESKTOP_USER" != "root" ]; then
    USER_HOME="$(getent passwd "$DESKTOP_USER" | cut -d: -f6)"
    AUTOSTART="$USER_HOME/.config/autostart"
    echo "==> 配置桌面自启（用户 $DESKTOP_USER）"
    mkdir -p "$AUTOSTART"
    sed "s#__INSTALL_DIR__#$INSTALL_DIR#g" "$INSTALL_DIR/packaging/hddmon-kiosk.desktop" \
      > "$AUTOSTART/hddmon-kiosk.desktop"
    chown -R "$DESKTOP_USER": "$AUTOSTART/hddmon-kiosk.desktop"
    echo "   小屏常亮建议（以 $DESKTOP_USER 身份执行）："
    echo "     gsettings set org.gnome.desktop.session idle-delay 0"
    echo "     gsettings set org.gnome.desktop.screensaver idle-activation-enabled false"
  else
    echo "==> 跳过桌面自启（未检测到 SUDO_USER）。手动运行 ./kiosk.sh 即可。"
  fi
fi

PORT="$(python3 - "$INSTALL_DIR" <<'PY' 2>/dev/null || echo 8765
import json,sys,os
p=os.path.join(sys.argv[1],"config.json")
print(json.load(open(p)).get("port",8765) if os.path.exists(p) else 8765)
PY
)"

echo
echo "✅ 安装完成"
echo "   状态: systemctl status hddmon"
echo "   面板: http://127.0.0.1:$PORT/   （局域网/内网其它机器用本机 IP 访问）"
echo "   首次启动会自动发现本机机械盘；之后在网页 ⚙ 设置里勾选要监控的盘。"
