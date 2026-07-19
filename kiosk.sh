#!/bin/bash
# 在本机屏幕上打开 hddmon 仪表盘。
# 用普通窗口（不是 --kiosk，那会锁死无法退出）；页面加载后自动请求全屏，
# 点页面上的"最小化"退出全屏去用桌面，点"全屏"再回来。
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE="${HDDMON_FF_PROFILE:-$SCRIPT_DIR/ff-profile}"
PORT="${HDDMON_PORT:-8765}"
URL="${HDDMON_URL:-http://127.0.0.1:$PORT/}"
FIREFOX="${HDDMON_FIREFOX:-firefox}"

# 首次运行：创建独立 profile 并预置必要的 pref
if [ ! -f "$PROFILE/user.js" ]; then
  mkdir -p "$PROFILE"
  cat > "$PROFILE/user.js" <<'EOF'
// hddmon 仪表盘专用 Firefox 配置
user_pref("media.autoplay.default", 0);                           // 允许自动播放（告警声）
user_pref("media.autoplay.blocking_policy", 0);
user_pref("full-screen-api.allow-trusted-requests-only", false);  // 允许页面加载即自动全屏
user_pref("full-screen-api.warning.timeout", 0);
user_pref("network.proxy.type", 0);                               // 不走系统代理，localhost 直连
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.aboutConfig.showWarning", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.tabs.warnOnClose", false);
EOF
fi

# 等后端端口就绪，避免开机时浏览器抢先打开导致"无法连接"
for _ in $(seq 1 30); do
  if (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then exec 3>&- 3<&-; break; fi
  sleep 1
done

exec "$FIREFOX" -profile "$PROFILE" "$URL"
