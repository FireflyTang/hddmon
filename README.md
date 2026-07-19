# hddmon

[![CI](https://github.com/FireflyTang/hddmon/actions/workflows/ci.yml/badge.svg)](https://github.com/FireflyTang/hddmon/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**中文** · [English](README.en.md)

给家用 NAS / 服务器用的**硬盘温度 + 健康监控面板**，专为接在机器上的**小尺寸触控屏**（如 1024×600 HDMI 屏）设计，同时也能从局域网/内网远程打开。

后端只用 **Python 3 标准库**（无第三方依赖），前端是**单个 HTML 文件**（无构建、无框架）。整个组件就 3 个源文件。

![仪表盘](docs/dashboard.png)

*按 ZFS 池分组的实时面板。图中两个池正在做镜像重建（resilver），此时 scrub 按钮自动禁用；
左侧那块盘有 2096 个历史重映射扇区但长期稳定，因此只淡色标注、不误报为告警。*

## 特性

- **温度**：走内核 `drivetemp`(hwmon) 读取，**免 sudo、不唤醒盘**，秒级刷新。
- **健康**：`smartctl` 读 SMART 属性/自检日志 + `zpool status`，综合判定 ok / warn / crit。
- **按池分组**：自动发现所有 ZFS 池，界面按「池 → 盘」两级组织；未入池的盘单独一组。
- **醒目告警**：整块卡片变色（绿/黄/红）+ 浏览器 Web Audio 循环告警声（间隔可配）+ 掉线/池降级整屏红横幅。
- **掉盘检测**：监控盘突然消失（带去抖，spin-down 不误报）→ 红色告警；主动移除则安静。
- **磁盘详情页**：型号、容量、**序列号**、固件、by-id + 完整 SMART 属性表（常见属性中文名 + 单位换算，如通电小时→年）。
- **趋势图**：过去 48h 温度曲线 + 坏扇区/重映射历史（带十字游标 tooltip）。
- **scrub**：按池一键触发 / 停止，显示进度与"距上次 scrub 天数"，超期提示。
- **说明页**：内置一页，逐条写清"多久检查一次什么 / 何时变黄 / 何时变红 / 怎么消除 / 怎么再次触发"，阈值从当前配置回填。
- **全部配置在网页里改**：监控哪些盘、刷新间隔、温度阈值、告警声间隔与响几声等。
- **触控友好**：按钮/勾选框加大，适配小触摸屏；页面自动全屏，点"最小化"可退出去用桌面。

## 界面

<details>
<summary><b>磁盘详情页</b> —— 型号 / 容量 / 序列号 / 固件 + 完整 SMART 属性表（点击展开）</summary>

![磁盘详情](docs/disk-detail.png)

常见属性带中文名与单位换算：通电小时→年、温度从 `39 (Min/Max 33/44)` 这类原始串里取实际 ℃、
各类计数带"次/个扇区"。拿不准的（如受扇区大小影响的 LBA 累计写入量）保留原始值不乱换算。
归一值 ≤ 厂商阈值的行标红。历史最高温取自盘自己的 SCT 温度日志，不是本程序统计的。
</details>

<details>
<summary><b>说明页</b> —— 内置的判定规则说明（点击展开）</summary>

![说明页](docs/help.png)

逐条写清"多久检查一次什么 / 何时变黄 / 何时变红 / 怎么消除 / 怎么再次触发"，
阈值从当前配置回填，保证与真实行为一致。涉及磁盘安全，这页刻意写得啰嗦。
</details>

<details>
<summary><b>趋势图</b> —— 48h 温度曲线 + 坏扇区历史（点击展开）</summary>

![趋势](docs/trend.png)

多盘折线带十字游标，悬停显示该时刻各盘数值。另有"健康"页签，
按盘展示待映射 + 重映射随时间的阶梯变化，专门用来看慢性恶化。
</details>

## 安全设计（重要）

这个工具会以 root 运行并访问你的硬盘，所以明确约束：

- **只执行只读 / 非破坏命令**：`smartctl -i -H -A -l selftest -l scttempsts`、`smartctl -t short`（短自检）、`zpool status/list/scrub`。
- **绝不**执行：`smartctl -t long`、`badblocks`、任何写盘或 `zpool` 破坏性子命令。
- 所有外部命令用**参数列表调用（无 shell）+ 超时**；磁盘 by-id 与池名先做**白名单校验**，杜绝命令注入。
- `scrub` 是只读校验，不会修改数据；面板上触发前有二次确认。
- 采集失败/超时一律降级为"无数据（灰）"，不影响温度显示，服务 `Restart=always`。

> ⚠️ **网络暴露**：默认监听 `0.0.0.0`，即同网段任何人都能打开面板并触发 scrub / 改配置。若不需要远程访问，请把 `host` 改成 `127.0.0.1`，或用防火墙 / 只绑内网 VPN 地址。

## 环境要求

| 项 | 说明 |
|---|---|
| 系统 | Linux（systemd）。开发验证于 Ubuntu 26.04 |
| Python | 3.8+（仅标准库） |
| `smartmontools` | 提供 `smartctl`；没有则只有温度、无健康信息 |
| `drivetemp` 内核模块 | 提供免 sudo 的硬盘温度；`install.sh` 会自动加载 |
| ZFS（可选） | 有 `zpool` 才有池分组 / scrub / 池错误检测 |
| 浏览器（可选） | 本机小屏展示用 Firefox；纯远程访问则任意浏览器 |

## 安装

```bash
git clone https://github.com/FireflyTang/hddmon.git
cd hddmon
sudo ./install.sh            # 加 --no-kiosk 可跳过桌面自启
```

`install.sh` 会：加载并持久化 `drivetemp` → 安装并启用 systemd 服务 `hddmon`（root 运行）→ 为当前桌面用户配置开机自启打开仪表盘。

装完访问 `http://<本机IP>:8765/`。**首次启动会自动发现本机所有机械盘**，之后在网页 ⚙ 里勾选实际要监控的。

### 手动安装

```bash
sudo modprobe drivetemp && echo drivetemp | sudo tee /etc/modules-load.d/drivetemp.conf
sudo python3 server.py                       # 前台跑，验证没问题后再做成服务
./kiosk.sh                                   # 在本机屏幕上打开面板（会自建 Firefox profile）
```

小屏常亮（GNOME）：

```bash
gsettings set org.gnome.desktop.session idle-delay 0
gsettings set org.gnome.desktop.screensaver idle-activation-enabled false
```

## 配置

配置存在 `config.json`（首次运行自动生成，见 `config.example.json`）。**推荐直接在网页 ⚙ 设置里改**，改完即时生效。

| 键 | 默认 | 说明 |
|---|---|---|
| `host` / `port` | `0.0.0.0` / `8765` | 监听地址与端口 |
| `poll_interval` | `5` | 前端刷新间隔（秒） |
| `warn_c` / `crit_c` | `50` / `55` | 温度偏热（黄）/ 超温（红+声）阈值 ℃ |
| `sound_enabled` | `true` | 温度超温是否发声 |
| `health_alarm` | `true` | 健康 crit 是否发声 |
| `alarm_interval_s` | `10` | 仍有 crit 时，每隔多少秒响一轮 |
| `alarm_beeps` | `3` | 每轮响几声 |
| `boot_selftest` | `true` | 每次开机对各监控盘跑一次 SMART **短**自检（约 1-2 分钟） |
| `scrub_reminder_days` | `35` | 距上次 scrub 超过多少天则提示"建议运行" |
| `disks` | 自动发现 | 监控哪些盘，用 by-id（跨重启稳定） |

## 判定规则

采集节奏：温度每 `poll_interval` 秒；**SMART 每 30 分钟**（唯一会碰盘的操作）；`zpool` 平时 30 秒、scrub 进行中 5 秒；温度历史 60 秒降采样保留 48h；健康历史按变化 + 每日心跳。

**变红（crit）—— 立即危险信号，无条件触发 + 发声**

- 温度 ≥ `crit_c`
- 当前待映射扇区(197) > 0，或脱机不可读(198) > 0
- **最近一次** SMART 自检为读失败（只看最新一次，历史旧失败不长期判危）
- SMART 总体 FAILED，或任一属性归一值 ≤ 厂商阈值
- 所在 ZFS 池 读/写/校验错 > 0，或池状态非 ONLINE
- 监控盘**突然掉线**（曾在场却消失，连续 2 次探测缺失才判，防 spin-down 误报）

**变黄（warn）—— 看"增长"不看"非零"**

- 磨损指标（重映射 5 / 报告不可纠错 187 / CRC 199）**较基线增长**
- 距上次 scrub 超过 `scrub_reminder_days` 天（仅提示、不发声）
- 非零但**稳定**的重映射（例如某老盘 2096 且长期不变）只淡色标注、**不**变黄 —— 避免老盘长期常黄导致告警疲劳

**消除 / 再次触发**

- 温度降回阈值下自动消；池恢复 ONLINE / 错误清零自动消
- 健康：点卡片「确认」→ 基线归零 + 消声（红/黄仍显示，只是不再响）
- 掉线：点「换盘移除」从监控移除，或「静音」
- **确认后指标再进一步增长**（如待映射 48 → 60）→ 重新报警

> 说明：SMART 显示绿色 **不等于**盘绝对健康（业界统计约四成故障事先无 SMART 预警）。真正的全盘确定性来自 `zpool scrub`（读遍所有数据逐块校验，且**可跨重启续跑**，适合不常开机的机器）。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 仪表盘页面（服务端注入首屏数据，无加载闪白） |
| GET | `/api/temps` | 主数据：各盘温度/健康/速率 + 各池用量/scrub 状态 |
| GET | `/api/disks` | 枚举本机机械盘（供设置面板勾选） |
| GET | `/api/history` | 温度序列（48h）+ 健康趋势序列 |
| GET/POST | `/api/config` | 读取 / 写入配置 |
| POST | `/api/ack` | `{id}` 确认某盘告警：基线归零 + 静音 |
| POST | `/api/scrub` | `{pool, action:"start"\|"stop"}` 按池触发/停止 scrub |

## 项目结构

```
server.py              后端：采集线程 + HTTP API（仅标准库）
static/index.html      前端：仪表盘 + 设置/说明/趋势/详情弹层（单文件）
kiosk.sh               在本机屏幕上打开面板（自建 Firefox profile）
install.sh             一键安装
packaging/             systemd 服务 & 桌面自启模板
config.example.json    配置示例
```

运行时会生成（已在 `.gitignore` 中，**含本机磁盘序列号，勿提交**）：
`config.json`、`state.json`（在场状态/去抖/告警基线）、`temp_history.jsonl`、`smart_history.jsonl`。

## 开发提示

前端是单文件、无构建，改完刷新即可。页面支持这些自测入口：

- `?mock` —— 用样例数据渲染各种状态（正常/偏热/超温/无数据），方便调样式
- `#help` / `#trend` / `#set` / `#info` —— 直接打开对应弹层，方便截图

无头截图（配合上面的入口做视觉回归）：

```bash
firefox --headless --new-instance -profile ./ff-profile-shot \
        --window-size=1024,600 --screenshot ./shot.png 'http://127.0.0.1:8765/#help'
```

## License

MIT，见 [LICENSE](LICENSE)。
