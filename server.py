#!/usr/bin/env python3
"""hddmon —— 硬盘温度 + 健康(SMART/ZFS) 监控后端（阶段 3）

以 root 运行（系统级 systemd 服务）。职责：
  - 温度：hwmon(drivetemp) 免 sudo 读，5s。
  - 健康：后台线程调 smartctl(属性/自检日志) + zpool(状态/scrub)，判 ok/warn/crit/dropped。
  - 读写速率：读 /sys/block/sdX/stat 内核计数。
  - 历史：温度 60s 降采样、健康按变化追加，均滚动封顶。
  - API：/api/temps /api/disks /api/history /api/scrub /api/config /api/ack。

安全（涉及磁盘，务必守住）：
  - 只用只读/非破坏命令：smartctl -H -A -l selftest -t short -c、zpool status/list/scrub。
    绝不 smartctl -t long、绝不 badblocks、绝不任何写命令。
  - 所有子进程用 **参数列表 + 超时**，绝不 shell=True；by-id/pool 名先白名单校验。
仅用 Python 标准库。告警声由浏览器 Web Audio 播放，后端不碰声卡。
"""
import glob
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
TEMP_HIST_PATH = os.path.join(BASE_DIR, "temp_history.jsonl")
SMART_HIST_PATH = os.path.join(BASE_DIR, "smart_history.jsonl")
SELFTEST_MARKER = "/run/hddmon/selftest.done"

# ---- 采集节奏（秒）----
TICK = 5                    # 后台采集基础节拍
SMART_INTERVAL = 1800       # SMART 属性/自检日志：30 分钟（唯一碰盘的读，很轻）
ZPOOL_INTERVAL = 30         # zpool 平时：内核查询不碰盘
ZPOOL_SCRUB_INTERVAL = 5    # zpool scrub 进行中：刷进度
TEMP_HIST_INTERVAL = 60     # 温度历史降采样
# ---- 历史封顶 ----
TEMP_HIST_KEEP_HOURS = 72
SMART_HIST_KEEP = 3000
# ---- 子进程超时 ----
SMARTCTL_TIMEOUT = 30
ZPOOL_TIMEOUT = 15
# ---- 判定 ----
DROP_DEBOUNCE = 2           # 连续 N 次缺失才判"掉线"，防 spin-down 误报

# SMART 属性 ID（仅列出用到的）
A_REALLOC = 5
A_POH = 9
A_POWER_CYCLES = 12
A_REPORTED_UNCORR = 187
A_PENDING = 197
A_OFFLINE_UNCORR = 198
A_CRC = 199
# 增长即判黄的"磨损"指标
WEAR_ATTRS = [(A_REALLOC, "重映射"), (A_REPORTED_UNCORR, "报告不可纠错"), (A_CRC, "CRC")]

DEFAULT_CONFIG = {
    "port": 8765,
    "host": "0.0.0.0",   # 本机 + Tailnet + LAN（用户已知并接受）
    "poll_interval": 5,          # 前端刷新间隔(秒)
    "warn_c": 50,                # 温度偏热(黄)
    "crit_c": 55,                # 温度超温(红+声)
    "sound_enabled": True,       # 总发声开关（温度）
    "health_alarm": True,        # 健康 crit 是否发声
    "alarm_interval_s": 10,      # 告警声重复间隔：仍有 crit 就每隔这么久响一轮
    "alarm_beeps": 3,            # 每轮响几声
    "boot_selftest": True,       # 每次开机对各盘跑一次 SMART 短自检
    "scrub_reminder_days": 35,   # 距上次 scrub 超过则提示建议
    # 监控哪些盘（by-id，跨重启稳定）。首次运行留空 → 自动发现本机所有机械盘；
    # 之后可在网页设置面板里勾选增删。
    "disks": [],
}

_cfg_lock = threading.Lock()
_state_lock = threading.Lock()
_cache_lock = threading.Lock()

# 采集线程写、请求线程读的共享缓存
CACHE = {"disks": [], "pools": [], "ts": 0}


# ============================ 通用工具 ============================

def now_ts():
    return time.time()


def run_cmd(args, timeout):
    """安全执行外部命令：参数列表、无 shell、带超时。返回 stdout 字符串或 None。"""
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout, check=False)
        return p.stdout
    except (subprocess.TimeoutExpired, OSError):
        return None


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def atomic_write(path, text):
    # 每次唯一临时名，避免多线程/多写者共用 .tmp 竞争
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_" + os.path.basename(path) + "_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o644)   # 非敏感文件，便于用户查看
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ============================ 配置 / 状态 ============================

def discover_default_disks():
    """首次运行时自动发现本机机械盘（有稳定 by-id 的），作为默认监控集。"""
    return [{"id": d["id"]} for d in enumerate_disks() if d.get("id")]


def load_config():
    if not os.path.exists(CONFIG_PATH):
        cfg = dict(DEFAULT_CONFIG)
        cfg["disks"] = discover_default_disks()
        save_config(cfg)
        return cfg
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        return dict(DEFAULT_CONFIG)
    merged = dict(DEFAULT_CONFIG)
    merged.update({k: v for k, v in cfg.items() if v is not None})
    if not merged.get("disks"):      # 配置里没列盘（如直接用 example）→ 自动发现
        merged["disks"] = discover_default_disks()
    return merged


def save_config(cfg):
    atomic_write(CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))


def load_state():
    with _state_lock:
        return load_json(STATE_PATH, {})


def save_state(state):
    with _state_lock:
        atomic_write(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2))


# ============================ 设备枚举 / 温度 / 速率 ============================

def byid_dir_map():
    """{by-id 名 -> sdX}，只取整盘（ata-*，排除 -part）。"""
    m = {}
    for link in glob.glob("/dev/disk/by-id/ata-*"):
        name = os.path.basename(link)
        if "-part" in name:
            continue
        try:
            m[name] = os.path.basename(os.path.realpath(link))
        except OSError:
            continue
    return m


def resolve_dev(disk_id):
    link = os.path.join("/dev/disk/by-id", disk_id)
    if not os.path.exists(link):
        return None
    try:
        return os.path.basename(os.path.realpath(link))
    except OSError:
        return None


def enumerate_disks():
    """枚举所有机械整盘，供面板勾选。"""
    rev = {}
    for byid, dev in byid_dir_map().items():
        rev.setdefault(dev, byid)
    out = []
    for devpath in sorted(glob.glob("/sys/block/sd*")):
        dev = os.path.basename(devpath)
        try:
            rota = open(os.path.join(devpath, "queue/rotational")).read().strip()
        except OSError:
            rota = "0"
        if rota != "1":
            continue
        model = ""
        try:
            model = open(os.path.join(devpath, "device/model")).read().strip()
        except OSError:
            pass
        out.append({"id": rev.get(dev), "dev": dev, "model": model,
                    "present": rev.get(dev) is not None})
    return out


def disk_static(dev):
    """从 sysfs 读型号+容量（不碰盘、无需 SMART）。"""
    if not dev:
        return {"model": "", "size": ""}
    model = ""
    try:
        model = open("/sys/block/%s/device/model" % dev).read().strip()
    except OSError:
        pass
    size = ""
    try:
        sectors = int(open("/sys/block/%s/size" % dev).read().strip())
        tb = sectors * 512 / 1e12
        size = ("%.1fT" % tb) if tb >= 1 else ("%.0fG" % (tb * 1000))
    except (OSError, ValueError):
        pass
    return {"model": model, "size": size}


def read_temp(dev):
    if not dev:
        return None
    for path in glob.glob("/sys/block/%s/device/hwmon/hwmon*/temp1_input" % dev):
        try:
            with open(path) as f:
                return round(int(f.read().strip()) / 1000.0, 1)
        except (OSError, ValueError):
            continue
    return None


_rate_prev = {}  # dev -> (ts, sectors_read, sectors_written)


def read_rate(dev):
    """从 /sys/block/sdX/stat 算读写 MB/s（内核计数，不碰盘）。"""
    if not dev:
        return None
    try:
        parts = open("/sys/block/%s/stat" % dev).read().split()
        sr = int(parts[2])   # sectors read
        sw = int(parts[6])   # sectors written
    except (OSError, ValueError, IndexError):
        return None
    t = now_ts()
    prev = _rate_prev.get(dev)
    _rate_prev[dev] = (t, sr, sw)
    if not prev or t <= prev[0]:
        return {"r": 0.0, "w": 0.0}
    dt = t - prev[0]
    rd = max(0, sr - prev[1]) * 512 / 1e6 / dt
    wr = max(0, sw - prev[2]) * 512 / 1e6 / dt
    return {"r": round(rd, 1), "w": round(wr, 1)}


# ============================ SMART 采集 / 解析 ============================

def parse_smart(disk_id):
    """smartctl -H -A -l selftest -j /dev/disk/by-id/<id>。返回结构或 None。
    只读操作，绝不触发自检/写。"""
    if resolve_dev(disk_id) is None:
        return None
    devpath = "/dev/disk/by-id/" + disk_id
    # -l scttempsts 取 SCT 温度日志（含寿命最高温 lifetime_max）；均为只读
    out = run_cmd(["smartctl", "-i", "-H", "-A", "-l", "selftest", "-l", "scttempsts", "-j", devpath],
                  SMARTCTL_TIMEOUT)
    if not out:
        return None
    try:
        d = json.loads(out)
    except ValueError:
        return None
    attrs = {}          # 供健康判定按 ID 快速取值
    attr_table = []     # 完整属性表，供详情页展示
    for a in d.get("ata_smart_attributes", {}).get("table", []):
        aid = a.get("id")
        raw = a.get("raw") or {}
        attrs[aid] = {
            "value": a.get("value"),
            "worst": a.get("worst"),
            "thresh": a.get("thresh"),
            "raw": raw.get("value"),
        }
        attr_table.append({
            "id": aid, "name": a.get("name", ""),
            "value": a.get("value"), "worst": a.get("worst"),
            "thresh": a.get("thresh"), "raw_str": raw.get("string"),
        })
    # 自检日志：只看**最近一次**测试（表首）。旧的历史失败不长期判危（当前状态由 pending/growth 覆盖）。
    st_table = (d.get("ata_smart_self_test_log", {}) or {}).get("standard", {}).get("table", [])
    read_failure = False
    in_progress = False
    last_status = ""
    if st_table:
        s = (st_table[0].get("status") or {})
        last_status = s.get("string", "") or ""
        lc = last_status.lower()
        if "in progress" in lc:
            in_progress = True
        elif s.get("passed") is False or "fail" in lc:
            read_failure = True
    return {
        "passed": d.get("smart_status", {}).get("passed"),
        "attrs": attrs,
        "selftest_read_failure": read_failure,
        "selftest_in_progress": in_progress,
        "selftest_last": last_status,
        "model": d.get("model_name", ""),
        "serial": d.get("serial_number", ""),
        "firmware": d.get("firmware_version", ""),
        # 寿命最高温：来自盘 SCT 温度日志，不是本程序统计的
        "temp_lifetime_max": (d.get("temperature") or {}).get("lifetime_max"),
        "attr_table": attr_table,
    }


def raw_of(attrs, aid):
    a = attrs.get(aid)
    if not a or a.get("raw") is None:
        return None
    return a["raw"]


def snapshot(smart, present):
    """告警相关计数快照，用于基线/静音对比。"""
    a = smart["attrs"] if smart else {}
    def g(aid):
        v = raw_of(a, aid)
        return v if v is not None else 0
    return {
        "realloc": g(A_REALLOC), "reported": g(A_REPORTED_UNCORR), "crc": g(A_CRC),
        "pending": g(A_PENDING), "offline": g(A_OFFLINE_UNCORR),
        "dropped": (not present),
    }


def snap_worse(cur, base):
    """cur 比 base 更差（任一计数增长，或新掉线）→ 需要重新报警/复黄。"""
    if base is None:
        return True
    for k in ("realloc", "reported", "crc", "pending", "offline"):
        if cur.get(k, 0) > base.get(k, 0):
            return True
    if cur.get("dropped") and not base.get("dropped"):
        return True
    return False


# ============================ ZFS 采集 / 解析 ============================

_SCRUB_DONE_RE = re.compile(
    r"scrub repaired \S+ in (?P<dur>[\dA-Za-z: ]+?) with (?P<err>\d+) errors on (?P<date>.+)")
_RESILVER_DONE_RE = re.compile(
    r"resilvered \S+ in (?P<dur>[\dA-Za-z: ]+?) with (?P<err>\d+) errors on (?P<date>.+)")
_SCRUB_PROG_RE = re.compile(r"(?P<pct>[\d.]+)% done")
_SCRUB_TOGO_RE = re.compile(r"(\d[\dA-Za-z: ]*) to go")


def list_pools():
    out = run_cmd(["zpool", "list", "-H", "-o", "name,size,alloc,free,cap,health"],
                  ZPOOL_TIMEOUT)
    pools = []
    if not out:
        return pools
    for line in out.strip().splitlines():
        f = line.split("\t")
        if len(f) >= 6:
            pools.append({"name": f[0], "size": f[1], "alloc": f[2],
                          "free": f[3], "cap": f[4], "health": f[5]})
    return pools


def pool_status(name):
    """解析 zpool status <name>：成员(by-id)+读写校验错、池状态、扫描(scrub/resilver)信息。

    注意：zpool status 只显示**最近一次**扫描操作。若刚做过 resilver，
    上一次 scrub 的完成信息就看不到了，此时 last_kind 会是 "resilver"。
    """
    out = run_cmd(["zpool", "status", name], ZPOOL_TIMEOUT)
    if not out:
        return None
    members = {}
    scan = {"op": None,              # 进行中的操作："scrub" / "resilver" / None
            "in_progress": False, "percent": None, "togo": None,
            "last_kind": None,       # 最近一次完成的是 scrub 还是 resilver
            "last_date": None, "last_dur": None, "last_errors": None, "days_since": None}
    in_config = False
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("scan:"):
            if "resilver in progress" in s:
                scan["op"], scan["in_progress"] = "resilver", True
            elif "scrub in progress" in s:
                scan["op"], scan["in_progress"] = "scrub", True
            else:
                m = _SCRUB_DONE_RE.search(s)
                kind = "scrub"
                if not m:
                    m = _RESILVER_DONE_RE.search(s)
                    kind = "resilver"
                if m:
                    scan["last_kind"] = kind
                    scan["last_dur"] = m.group("dur").strip()
                    scan["last_errors"] = int(m.group("err"))
                    scan["last_date"] = m.group("date").strip()
        elif scan["in_progress"] and not in_config:
            pm = _SCRUB_PROG_RE.search(s)
            if pm:
                scan["percent"] = float(pm.group(1))
            tm = _SCRUB_TOGO_RE.search(s)
            if tm:
                scan["togo"] = tm.group(1).strip()
        if s.startswith("config:"):
            in_config = True
            continue
        if s.startswith("errors:"):
            in_config = False
        if in_config and s.startswith("ata-"):
            parts = s.split()
            if len(parts) >= 5:
                members[parts[0]] = {"state": parts[1],
                                     "read": parts[2], "write": parts[3], "cksum": parts[4]}
    if scan["last_date"]:
        try:
            dt = datetime.strptime(scan["last_date"], "%a %b %d %H:%M:%S %Y")
            scan["days_since"] = max(0, (datetime.now() - dt).days)
        except ValueError:
            pass
    return {"members": members, "scan": scan}


def collect_pools(scrub_active_hint=False):
    pools = []
    for p in list_pools():
        st = pool_status(p["name"])
        members = st["members"] if st else {}
        scan = st["scan"] if st else {}
        # 池级错误：任一成员 READ/WRITE/CKSUM 非 0，或池 health 非 ONLINE
        degraded = p.get("health", "ONLINE") != "ONLINE"
        pools.append({
            "name": p["name"], "size": p["size"], "alloc": p["alloc"],
            "cap": p["cap"], "health": p["health"], "degraded": degraded,
            "members": members, "scan": scan,
        })
    return pools


def pool_member_state(pools, disk_id):
    """该盘若是某池成员，返回 (pool_name, member_err_bool, pool_degraded)。"""
    for p in pools:
        if disk_id in p["members"]:
            mv = p["members"][disk_id]
            err = any((mv.get(k, "0") not in ("0",)) for k in ("read", "write", "cksum"))
            return p["name"], err, p["degraded"]
    return None, False, False


# ============================ 健康判定 ============================

def compute_health(disk_id, present, dropped, smart, pool_name, pool_err, pool_degraded, baseline):
    """返回 (state, reason)。state ∈ ok/warn/crit/dropped/removed/unknown。
    立即危险信号无条件 crit；磨损指标看"较基线增长"才 warn（危险信号不受此影响）。"""
    if dropped:
        return "dropped", "监控盘掉线（曾在场，现消失）"
    if not present:
        return "removed", "已移除/不在场"
    if smart is None:
        return "unknown", "无 SMART 数据"

    attrs = smart["attrs"]
    crit, warn = [], []

    if smart.get("passed") is False:
        crit.append("SMART 总体 FAILED")
    # 厂商阈值：任一归一值 ≤ 阈值 = 盘自己判失败
    for aid, a in attrs.items():
        v, th = a.get("value"), a.get("thresh")
        if th and v is not None and v <= th:
            crit.append("属性#%s 归一值%s≤阈值%s" % (aid, v, th))
    pending = raw_of(attrs, A_PENDING) or 0
    offline = raw_of(attrs, A_OFFLINE_UNCORR) or 0
    if pending > 0:
        crit.append("待映射扇区 %d" % pending)
    if offline > 0:
        crit.append("脱机不可读 %d" % offline)
    if smart.get("selftest_read_failure"):
        crit.append("自检读失败")
    if pool_err:
        crit.append("池校验/读写错")
    if pool_degraded:
        crit.append("所在池降级")

    # 磨损指标：较基线增长才黄
    for aid, label in WEAR_ATTRS:
        cur = raw_of(attrs, aid)
        base = baseline.get(str(aid)) if baseline else None
        if cur is not None and base is not None and cur > base:
            warn.append("%s %s→%s" % (label, base, cur))
    if crit:
        return "crit", "；".join(crit)
    if warn:
        return "warn", "；".join(warn)
    return "ok", "健康"


# ============================ 采集主循环 ============================

def append_capped_lines(path, line, keep):
    lines = []
    if os.path.exists(path):
        try:
            with open(path) as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
    lines.append(line)
    if len(lines) > keep:
        lines = lines[-keep:]
    atomic_write(path, "\n".join(lines) + "\n")


def append_temp_history(disks):
    entry = {"ts": int(now_ts()),
             "t": {d["id"]: d["temp_c"] for d in disks if d.get("id")}}
    # 按行数封顶（72h/60s ≈ 4320 行）
    append_capped_lines(TEMP_HIST_PATH, json.dumps(entry, ensure_ascii=False),
                        int(TEMP_HIST_KEEP_HOURS * 3600 / TEMP_HIST_INTERVAL) + 50)


_last_smart_sig = {}  # id -> snapshot 上次写历史时的值


def maybe_append_smart_history(disk_id, smart, present):
    """只在关键属性变化时追加（外加调用方每天心跳）。"""
    sig = snapshot(smart, present) if smart else None
    if sig is None:
        return
    prev = _last_smart_sig.get(disk_id)
    if prev is not None and prev == sig:
        return
    _last_smart_sig[disk_id] = sig
    entry = {"ts": int(now_ts()), "id": disk_id, **sig}
    append_capped_lines(SMART_HIST_PATH, json.dumps(entry, ensure_ascii=False), SMART_HIST_KEEP)


def run_boot_selftests(cfg):
    """开机对各监控盘跑一次短自检（只做一次，用户已授权）。短自检安全、~2 分钟。"""
    if not cfg.get("boot_selftest", True):
        return
    if os.path.exists(SELFTEST_MARKER):
        return
    try:
        os.makedirs(os.path.dirname(SELFTEST_MARKER), exist_ok=True)
    except OSError:
        pass
    started = []
    for d in cfg.get("disks", []):
        if resolve_dev(d["id"]) is None:
            continue
        # 只发起短自检；绝不 long。
        run_cmd(["smartctl", "-t", "short", "/dev/disk/by-id/" + d["id"]], SMARTCTL_TIMEOUT)
        started.append(d["id"])
    try:
        atomic_write(SELFTEST_MARKER, json.dumps({"ts": int(now_ts()), "disks": started}))
    except OSError:
        pass


def collector():
    """后台采集线程：温度/速率每 tick，zpool 勤查，SMART 30min，历史降采样。"""
    cfg = load_config()
    threading.Thread(target=run_boot_selftests, args=(cfg,), daemon=True).start()

    smart_cache = {}     # id -> smart 结构
    pools = []
    last_smart = 0.0
    last_zpool = 0.0
    last_temp_hist = 0.0
    last_smart_hist_day = None

    while True:
        cfg = load_config()
        state = load_state()
        monitored = cfg.get("disks", [])
        t = now_ts()

        # SMART：30 分钟一次（唯一碰盘）
        smart_refreshed = False
        if t - last_smart >= SMART_INTERVAL or last_smart == 0:
            for d in monitored:
                smart_cache[d["id"]] = parse_smart(d["id"])
            last_smart = t
            smart_refreshed = True

        # zpool：进行中更勤
        scrub_active = any(p.get("scan", {}).get("in_progress") for p in pools)
        zint = ZPOOL_SCRUB_INTERVAL if scrub_active else ZPOOL_INTERVAL
        if t - last_zpool >= zint or last_zpool == 0:
            pools = collect_pools()
            last_zpool = t

        # 组装每盘
        disks = []
        state_changed = False
        for d in monitored:
            did = d["id"]
            dev = resolve_dev(did)
            present = dev is not None
            temp = read_temp(dev)
            rate = read_rate(dev)
            smart = smart_cache.get(did)

            st = state.get(did, {"was_present": False, "miss": 0, "first": None, "ack": None})

            # 掉线去抖
            dropped = False
            if present:
                st["miss"] = 0
                st["was_present"] = True
                if st.get("first") is None and smart is not None:
                    st["first"] = snapshot(smart, True)
                    state_changed = True
            else:
                st["miss"] = st.get("miss", 0) + 1
                if st.get("was_present") and st["miss"] >= DROP_DEBOUNCE:
                    dropped = True
                state_changed = True
            state[did] = st

            baseline = st.get("ack") or st.get("first") or {}
            pool_name, pool_err, pool_degraded = pool_member_state(pools, did)
            hstate, hreason = compute_health(did, present, dropped, smart,
                                             pool_name, pool_err, pool_degraded, baseline)

            # 静音：已确认且未变更差
            cur_snap = snapshot(smart, present) if (smart or not present) else None
            ack = st.get("ack")
            muted = bool(ack) and cur_snap is not None and not snap_worse(cur_snap, ack)

            attrs = smart["attrs"] if smart else {}
            stat = disk_static(dev)
            disks.append({
                "id": did, "name": d.get("name", did), "dev": dev,
                "present": present, "temp_c": temp, "rw_rate": rate,
                "in_pool": pool_name, "health_state": hstate, "health_reason": hreason,
                "muted": muted,
                "model": stat["model"], "size": stat["size"],
                "serial": smart.get("serial") if smart else None,
                "firmware": smart.get("firmware") if smart else None,
                "smart_passed": smart.get("passed") if smart else None,
                "smart_ts": int(last_smart) if (smart and last_smart) else None,
                "temp_max": smart.get("temp_lifetime_max") if smart else None,
                "smart_attrs": smart.get("attr_table") if smart else None,
                "attrs": {
                    "realloc": raw_of(attrs, A_REALLOC),
                    "pending": raw_of(attrs, A_PENDING),
                    "offline": raw_of(attrs, A_OFFLINE_UNCORR),
                    "reported": raw_of(attrs, A_REPORTED_UNCORR),
                    "crc": raw_of(attrs, A_CRC),
                    "poh": raw_of(attrs, A_POH),
                    "power_cycles": raw_of(attrs, A_POWER_CYCLES),
                    "selftest": smart.get("selftest_last") if smart else None,
                },
            })

            if smart_refreshed and smart is not None:  # 本轮刚采过 SMART，按需记历史
                maybe_append_smart_history(did, smart, present)

        if state_changed:
            save_state(state)

        # scrub 提醒（池级 warn，仅提示）
        reminder_days = cfg.get("scrub_reminder_days", 35)
        for p in pools:
            sc = p.get("scan", {})
            # 只有"最近一次扫描确实是 scrub"时才谈超期；刚 resilver 过则无从判断
            ds = sc.get("days_since") if sc.get("last_kind") == "scrub" else None
            p["scrub_overdue"] = (ds is not None and ds > reminder_days
                                  and not sc.get("in_progress"))

        with _cache_lock:
            CACHE["disks"] = disks
            CACHE["pools"] = pools
            CACHE["ts"] = int(t)

        # 温度历史
        if t - last_temp_hist >= TEMP_HIST_INTERVAL:
            append_temp_history(disks)
            last_temp_hist = t
        # 健康历史每日心跳
        day = datetime.now().strftime("%Y-%m-%d")
        if day != last_smart_hist_day:
            last_smart_hist_day = day
            for d in monitored:
                _last_smart_sig.pop(d["id"], None)  # 强制今天写一条

        time.sleep(TICK)


# ============================ 历史读取（趋势图） ============================

def read_history():
    cutoff = now_ts() - TEMP_HIST_KEEP_HOURS * 3600
    temps = []
    if os.path.exists(TEMP_HIST_PATH):
        try:
            for line in open(TEMP_HIST_PATH):
                line = line.strip()
                if not line:
                    continue
                e = json.loads(line)
                if e.get("ts", 0) >= cutoff:
                    temps.append(e)
        except (OSError, ValueError):
            pass
    health = []
    if os.path.exists(SMART_HIST_PATH):
        try:
            for line in open(SMART_HIST_PATH):
                line = line.strip()
                if line:
                    health.append(json.loads(line))
        except (OSError, ValueError):
            pass
    return {"temps": temps, "health": health}


# ============================ HTTP ============================

def snapshot_cache():
    with _cache_lock:
        return {"disks": list(CACHE["disks"]), "pools": list(CACHE["pools"]),
                "ts": CACHE["ts"]}


def known_pool_names():
    with _cache_lock:
        return {p["name"] for p in CACHE["pools"]}


class Handler(BaseHTTPRequestHandler):
    server_version = "hddmon/3.0"

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_index(self):
        try:
            with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as f:
                html = f.read()
        except OSError:
            self.send_error(404); return
        boot = {"temps": snapshot_cache(), "config": load_config()}
        html = html.replace("/*__INITIAL__*/",
                            "window.__BOOT__=" + json.dumps(boot, ensure_ascii=False) + ";", 1)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_index()
        elif path == "/api/temps":
            self._json(snapshot_cache())
        elif path == "/api/config":
            self._json(load_config())
        elif path == "/api/disks":
            self._json({"disks": enumerate_disks()})
        elif path == "/api/history":
            self._json(read_history())
        else:
            self.send_error(404)

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return None

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self._read_body()
        if body is None:
            self._json({"error": "invalid json"}, 400); return

        if path == "/api/config":
            with _cfg_lock:
                cfg = load_config()
                for k in ("warn_c", "crit_c", "poll_interval", "sound_enabled",
                          "health_alarm", "alarm_interval_s", "alarm_beeps",
                          "boot_selftest", "scrub_reminder_days"):
                    if k in body:
                        cfg[k] = body[k]
                # disks：可增删（监控集），只取合法字符串 id + 名字
                if isinstance(body.get("disks"), list):
                    seen, disks = set(), []
                    for d in body["disks"]:
                        did = d.get("id")
                        if isinstance(did, str) and did and did not in seen:
                            seen.add(did)
                            disks.append({"id": did,
                                          "name": (d.get("name") or did).strip()[:40]})
                    if disks:
                        cfg["disks"] = disks
                save_config(cfg)
            self._json(load_config()); return

        if path == "/api/ack":
            # 确认某盘健康告警：基线归零 + 静音当前签名
            did = body.get("id")
            if not isinstance(did, str):
                self._json({"error": "bad id"}, 400); return
            state = load_state()
            st = state.get(did, {"was_present": False, "miss": 0, "first": None, "ack": None})
            with _cache_lock:
                cur = next((x for x in CACHE["disks"] if x["id"] == did), None)
            snap = {"realloc": (cur or {}).get("attrs", {}).get("realloc") or 0,
                    "reported": (cur or {}).get("attrs", {}).get("reported") or 0,
                    "crc": (cur or {}).get("attrs", {}).get("crc") or 0,
                    "pending": (cur or {}).get("attrs", {}).get("pending") or 0,
                    "offline": (cur or {}).get("attrs", {}).get("offline") or 0,
                    "dropped": bool(cur and cur.get("health_state") == "dropped")}
            st["ack"] = snap
            state[did] = st
            save_state(state)
            self._json({"ok": True}); return

        if path == "/api/scrub":
            action = body.get("action")
            pool = body.get("pool")
            if pool not in known_pool_names() or action not in ("start", "stop"):
                self._json({"error": "bad request"}, 400); return
            args = ["zpool", "scrub"] + (["-s"] if action == "stop" else []) + [pool]
            run_cmd(args, ZPOOL_TIMEOUT)
            self._json({"ok": True}); return

        self.send_error(404)

    def log_message(self, *a):
        pass


def main():
    cfg = load_config()  # 先确保 config.json 存在，再起采集线程，避免并发建档竞争
    threading.Thread(target=collector, daemon=True).start()
    addr = (cfg.get("host", "0.0.0.0"), int(cfg.get("port", 8765)))
    httpd = ThreadingHTTPServer(addr, Handler)
    print("hddmon v3 serving on http://%s:%d" % addr, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
