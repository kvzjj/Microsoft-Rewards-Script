#!/usr/bin/env python3
"""Microsoft Rewards 控制面板 —— 静态 UI + API 反向代理 + 计划任务
只用标准库，无第三方依赖。监听 0.0.0.0:5310。
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import socket
import platform
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

BASE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(BASE, "panel.conf")
SCHED = os.path.join(BASE, "schedule.json")
VERSION = "2.7.1"
BUILD_DATE = "2026-11-07"
STATE = os.path.join(BASE, "state.json")
PORT = int(os.environ.get("PANEL_PORT", "5310"))


def run_history_today():
    """从 v5 的 config/run-history.json 汇总「当天」每账号：余额、当日得分、状态、最后运行时间。
    容器重建、API 日志缓冲被冲掉时，这份文件依然是权威数据。"""
    path = "/root/microsoft-rewards-script/config/run-history.json"
    out = {}
    try:
        runs = json.load(open(path, encoding="utf-8"))
    except Exception:
        return out
    if isinstance(runs, dict):
        runs = runs.get("runs") or []
    today = time.strftime("%Y-%m-%d")
    for r in runs:
        ts = str(r.get("endedAt") or r.get("startedAt") or "")
        try:
            dt = datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue
        if dt.astimezone().strftime("%Y-%m-%d") != today:
            continue
        for acc in (r.get("run") or {}).get("accounts") or []:
            email = str(acc.get("email") or "").strip()
            if "@" not in email:
                continue
            k = email.split("@")[0]
            it = out.setdefault(k, {"initial": None, "balance": None, "status": "", "lastRunAt": ""})
            init, final = acc.get("initialPoints"), acc.get("finalPoints")
            if isinstance(init, int) and (it["initial"] is None or ts < it.get("firstTs", "9")):
                it["initial"] = init
                it["firstTs"] = ts
            if isinstance(final, int) and ts >= it.get("lastTs", ""):
                it["balance"] = final
                it["lastTs"] = ts
                it["status"] = str(acc.get("status") or "")
                it["lastRunAt"] = ts
    for it in out.values():
        if it["initial"] is not None and it["balance"] is not None:
            it["today"] = max(0, it["balance"] - it["initial"])
    return out


def sh(cmd, timeout=60, env=None):
    """跑一条只读 shell 命令，返回 (rc, stdout+stderr)。env 为空时继承当前环境。"""
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)


UPDATE_LOG = "/tmp/ms-update.log"
UPDATE_STATE = os.path.join(BASE, "update.json")
# 本部署跟踪的上游是 fork 的 CN 一体化镜像（运行时 + 中文面板 + docker CLI）。
# 以前这里是 thenetsky 原版：digest 与本机镜像完全没有可比性，右上角「有新版本」永远不亮。
BASE_IMAGE = "docker.io/wangxiangya/ms-rewards-v5:5-cn-allinone-docker"
DERIVED_IMAGE = "ms-rewards:local"
PANEL_APP = "/opt/panel-app"


def _img_digest(ref):
    rc, out = sh(f"docker image inspect -f '{{{{index .RepoDigests 0}}}}' {ref} 2>/dev/null", timeout=20)
    out = out.strip()
    return out.split("@")[-1] if rc == 0 and out else ""


def _img_created(ref):
    rc, out = sh(f"docker image inspect -f '{{{{.Created}}}}' {ref} 2>/dev/null", timeout=20)
    return out.strip()[:19] if rc == 0 and out else ""


def _img_size(ref):
    rc, out = sh(f"docker image inspect -f '{{{{.Size}}}}' {ref} 2>/dev/null", timeout=20)
    try:
        return round(int(out.strip()) / 1024 / 1024)
    except Exception:
        return None


def update_status():
    st = load_json(UPDATE_STATE, {})
    pid = st.get("pid")
    running = False
    if pid:
        try:
            os.kill(int(pid), 0)
            running = True
        except Exception:
            running = False
    tail = ""
    try:
        with open(UPDATE_LOG, "r", encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-40:])
    except Exception:
        pass
    if pid and not running and not st.get("finishedAt"):
        st["finishedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        st["exitCode"] = 0 if "✅ 更新完成" in tail else 1
        try:
            save_json(UPDATE_STATE, st)
        except Exception:
            pass
    rc, ps = sh(f"docker ps --filter name=ms-rewards-api --format '{{{{.Status}}}}|{{{{.Image}}}}'", timeout=15)
    container = ps.strip() if rc == 0 else ""
    return {
        "running": running,
        "startedAt": st.get("startedAt", ""),
        "finishedAt": st.get("finishedAt", ""),
        "exitCode": st.get("exitCode"),
        "log": tail,
        "container": container,
        "derived": {"tag": DERIVED_IMAGE, "digest": _img_digest(DERIVED_IMAGE)[:19], "created": _img_created(DERIVED_IMAGE), "sizeMB": _img_size(DERIVED_IMAGE)},
        "base": {"tag": BASE_IMAGE, "digest": _img_digest(BASE_IMAGE)[:19]},
    }


def start_update():
    """后台执行 update-image.sh；返回 (ok, msg)"""
    st = load_json(UPDATE_STATE, {})
    pid = st.get("pid")
    if pid:
        try:
            os.kill(int(pid), 0)
            return False, "更新任务已在运行"
        except Exception:
            pass
    if run_state() == "running":
        return False, "正在跑积分任务，等它结束后再更新（避免打断运行）"
    try:
        os.chmod("/root/ms-panel/update-image.sh", 0o755)
    except Exception:
        pass
    with open(UPDATE_LOG, "w", encoding="utf-8") as f:
        f.write("")
    proc = subprocess.Popen(
        ["/bin/bash", "/root/ms-panel/update-image.sh"],
        stdout=open(UPDATE_LOG, "ab"), stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    save_json(UPDATE_STATE, {"pid": proc.pid, "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "exitCode": None})
    return True, "已开始更新"


def self_update_status():
    st = load_json(os.path.join(BASE, "selfupdate.json"), {})
    running = False
    if st.get("unit"):
        rc, out = sh(f"systemctl is-active {st['unit']}", timeout=10)
        running = out.strip() in ("active", "activating", "start")
    else:
        pid = st.get("pid")
        if pid:
            try:
                os.kill(int(pid), 0)
                running = True
            except Exception:
                running = False
    tail = ""
    try:
        with open("/tmp/ms-panel-selfupdate.log", "r", encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-30:])
    except Exception:
        pass
    return {"running": running, "startedAt": st.get("startedAt", ""), "log": tail}


def start_self_update():
    st = load_json(os.path.join(BASE, "selfupdate.json"), {})
    pid = st.get("pid")
    if pid:
        try:
            os.kill(int(pid), 0)
            return False, "面板更新已在运行"
        except Exception:
            pass
    os.chmod(os.path.join(BASE, "self-update.sh"), 0o755)
    open("/tmp/ms-panel-selfupdate.log", "w").close()
    # 关键：脚本最后要 `systemctl restart ms-panel`，若作为面板子进程会被一起杀掉（日志只剩 "Terminated"）。
    # 用 systemd-run 起独立 transient 单元，脱离面板 cgroup。
    script = os.path.join(BASE, "self-update.sh")
    cmd = [
        "systemd-run", "--unit=ms-panel-selfupdate", "--collect", "--quiet",
        "--property=StandardOutput=append:/tmp/ms-panel-selfupdate.log",
        "--property=StandardError=append:/tmp/ms-panel-selfupdate.log",
        "/bin/bash", script,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        ok, err = r.returncode == 0, (r.stderr or "").strip()
    except Exception as e:
        ok, err = False, str(e)
    if not ok:
        return False, f"启动更新任务失败：{err[:200]}"
    save_json(os.path.join(BASE, "selfupdate.json"),
              {"pid": None, "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "unit": "ms-panel-selfupdate"})
    return True, "已开始更新面板程序（约 10 秒，期间页面会短暂断开）"


def start_self_restart():
    subprocess.Popen(["/bin/bash", "-c", "sleep 1; systemctl restart ms-panel"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True, "面板将在 1 秒后重启"


SESS_DB = "/root/microsoft-rewards-script/sessions/sessions.db"
# 一体化镜像（脚本 + 面板同一容器）里不需要 docker cp / docker exec：
#   容器内直接跑面板目录自带的 rewards-center.js，cookie 也写在本地面板目录
IN_CONTAINER = os.environ.get("PANEL_IN_CONTAINER", "").lower() in ("1", "true", "yes") or os.path.exists("/.dockerenv")
RC_SCRIPT = os.environ.get("RC_SCRIPT") or (
    os.path.join(BASE, "rewards-center.js") if IN_CONTAINER else "/root/ms-panel/rewards-center.js"
)
RC_DIR = os.environ.get("RC_DIR") or (os.path.join(BASE, "tmp") if IN_CONTAINER else "/root/ms-rewards-probe")
RC_CACHE = {}
RC_LOCK = threading.Lock()
_DOCKER_OK = {"at": 0, "val": None}


def docker_ok(ttl=120):
    """容器内是否真的能操作 docker（需要 CLI + docker.sock）。宿主机模式恒为 True。"""
    if not IN_CONTAINER:
        return True
    if time.time() - _DOCKER_OK["at"] < ttl and _DOCKER_OK["val"] is not None:
        return _DOCKER_OK["val"]
    rc, _ = sh("docker info >/dev/null 2>&1", 12)
    _DOCKER_OK.update(at=time.time(), val=(rc == 0))
    return rc == 0


def export_cookies(email):
    """从 v5 的 sessions.db 导出该账号 desktop 会话 cookie 为 Playwright 格式 JSON。"""
    import sqlite3
    con = sqlite3.connect(f"file:{SESS_DB}?mode=ro", uri=True)
    try:
        row = con.execute(
            "select storage_state from sessions where email=? and platform='desktop'", (email,)
        ).fetchone()
    finally:
        con.close()
    if not row:
        raise RuntimeError(f"{email} 没有 desktop 会话（可能需先跑一次登录）")
    st = json.loads(row[0])
    out = []
    for c in st.get("cookies") or []:
        ss = c.get("sameSite")
        item = {
            "name": c["name"], "value": c["value"], "domain": c["domain"],
            "path": c.get("path") or "/", "secure": bool(c.get("secure")),
            "httpOnly": bool(c.get("httpOnly")),
            "sameSite": ss if ss in ("Strict", "Lax", "None") else "Lax",
        }
        if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0:
            item["expires"] = float(c["expires"])
        out.append(item)
    local = str(email).split("@")[0]
    path = os.path.join(RC_DIR, f"cookies_{local}.json")
    os.makedirs(RC_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f)
    return path


def rewards_run(email, claim=False, use_cache=True):
    """在 API 容器里跑 rewards-center.js，返回结构化 dict。单账号约 25 秒。"""
    key = str(email).split("@")[0]
    if use_cache and not claim:
        hit = RC_CACHE.get(key)
        if hit and time.time() - hit[0] < 120:
            return hit[1]
    with RC_LOCK:
        try:
            ck = export_cookies(email)
        except Exception as e:
            return {"ok": False, "errors": [str(e)]}
        flag = "--claim" if claim else ""
        if IN_CONTAINER:
            # 同一容器：直接本地跑，省掉 docker cp/exec（一体化镜像没有 docker CLI）
            env = dict(os.environ)
            env.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                           "/usr/src/microsoft-rewards-script/node_modules/patchright-core/.local-browsers")
            rc, out = sh(
                f"cd /usr/src/microsoft-rewards-script && node {RC_SCRIPT} {ck} {flag}",
                timeout=240, env=env,
            )
        else:
            sh(f"docker cp {ck} ms-rewards-api:/tmp/rc-cookies.json", timeout=20)
            sh(f"docker cp {RC_SCRIPT} ms-rewards-api:/tmp/rewards-center.js", timeout=20)
            rc, out = sh(
                "docker exec -e PLAYWRIGHT_BROWSERS_PATH=/usr/src/microsoft-rewards-script/node_modules/"
                f"patchright-core/.local-browsers ms-rewards-api node /tmp/rewards-center.js /tmp/rc-cookies.json {flag}",
                timeout=240,
            )
    data = {"ok": False, "errors": [out.strip()[-400:] or "无输出"]}
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
                break
            except Exception:
                continue
    if not claim:
        RC_CACHE[key] = (time.time(), data)
    return data


def rewards_conf():
    return load_json(os.path.join(BASE, "rewards.json"),
                     {"autoClaim": True, "cron": "10 9 * * *", "accounts": [1, 2]})


def account_email(idx):
    for a in env_accounts():
        if int(a.get("index") or 0) == int(idx):
            return a.get("email")
    return None


def _cron_daily_due(cron):
    """只支持 "M H * * *"：返回今天该触发时刻的时间戳，其他格式返回 None。"""
    parts = (cron or "").split()
    if len(parts) != 5 or parts[2:] != ["*", "*", "*"]:
        return None
    m, h = parts[0], parts[1]
    if not (m.isdigit() and h.isdigit()):
        return None
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, int(h), int(m), 0, 0, 0, -1))


def rewards_loop():
    """每天定时领取：到点触发；若面板在到点后才启动，当天补跑一次（lastRun 记账防重复）。"""
    last = ""
    while True:
        try:
            cfg = rewards_conf()
            cron = (cfg.get("cron") or "").strip()
            if cfg.get("autoClaim") and cron:
                tm = time.localtime()
                today = time.strftime("%Y-%m-%d", tm)
                stamp = time.strftime("%Y%m%d%H%M", tm)
                hit = cron_match(cron, tm) and last != stamp
                due = _cron_daily_due(cron)
                catchup = bool(due and time.time() >= due + 90 and cfg.get("lastRun") != today)
                if hit or catchup:
                    last = stamp
                    cfg["lastRun"] = today
                    save_json(os.path.join(BASE, "rewards.json"), cfg)
                    log(f"[rewards] 开始自动领取 cron={cron} 补跑={'是' if catchup else '否'} 账号={cfg.get('accounts')}")
                    for idx in cfg.get("accounts") or []:
                        email = account_email(idx)
                        if not email:
                            continue
                        d = rewards_run(email, claim=True, use_cache=False)
                        log(f"[rewards] {email} 领取={d.get('claimed')} 可领取={d.get('claimable')} 错误={d.get('errors')}")
        except Exception as e:
            log("[rewards] 自动领取异常", e)
        time.sleep(30)


def account_sched_loop():
    """账号独立任务：每个账号可配自己的 cron，到点只跑该账号。"""
    fired = {}
    while True:
        try:
            cfg = load_json(SCHED, {})
            tasks = cfg.get("accounts") or {}
            tm = time.localtime()
            stamp = time.strftime("%Y%m%d%H%M", tm)
            for key, t in tasks.items():
                if not isinstance(t, dict) or not t.get("enabled"):
                    continue
                cron = str(t.get("cron") or "").strip()
                if len(cron.split()) != 5:
                    continue
                if not cron_match(cron, tm) or fired.get(str(key)) == stamp:
                    continue
                fired[str(key)] = stamp
                if run_state() == "running":
                    log(f"[sched] 账号 {key} 到点，但已有任务在跑，跳过本次")
                    continue
                code, body = api_call("POST", "/start", {"accountIndex": int(key)}, timeout=30)
                log(f"[sched] 账号 {key} 独立任务触发（cron={cron}, HTTP {code}）")
        except Exception as e:
            log("[sched] 账号独立任务异常", e)
        time.sleep(20)


def load_kv(path):
    out = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


try:
    CONF_D = load_kv(CONF)
except Exception as e:
    raise SystemExit(f"读不到 {CONF}：{e}")
for _k in ("API_TOKEN", "PANEL_PASSWORD"):
    if not CONF_D.get(_k):
        raise SystemExit(f"panel.conf 缺少 {_k}，拒绝以空密钥启动")
API_BASE = CONF_D.get("API_BASE", "http://127.0.0.1:3010").rstrip("/")
API_TOKEN = CONF_D["API_TOKEN"]
PASSWORD = CONF_D["PANEL_PASSWORD"]
COOKIE_KEY = hmac.new(API_TOKEN.encode(), b"panel-cookie", hashlib.sha256).digest()
COOKIE_NAME = "msr_auth"
LOCK = threading.Lock()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------- 计划任务 ----------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


CRON_FIELDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def cron_match(expr, tm):
    """极简 cron：支持 * 数字 列表 范围 /步长。
    非法表达式（*/0、a-b、越界）一律判不匹配，绝不抛异常——否则调度线程会一直进 except。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        return False
    values = [tm.tm_min, tm.tm_hour, tm.tm_mday, tm.tm_mon, (tm.tm_wday + 1) % 7]
    try:
        for part, (lo, hi), val in zip(parts, CRON_FIELDS, values):
            if part == "*":
                continue
            ok = False
            for token in part.split(","):
                step = 1
                if "/" in token:
                    token, s = token.split("/", 1)
                    step = int(s)
                    if step < 1:
                        continue
                if token == "*":
                    start, end = lo, hi
                elif "-" in token:
                    a, b = token.split("-", 1)
                    start, end = int(a), int(b)
                else:
                    start = int(token)
                    end = hi if step > 1 else start
                if start < lo or end > hi or start > end:
                    continue
                if val in range(start, end + 1, step):
                    ok = True
                    break
            if not ok:
                return False
    except (ValueError, ZeroDivisionError, TypeError):
        return False
    return True


def api_call(method, path, body=None, timeout=60):
    url = API_BASE + path
    data = None
    headers = {"Authorization": "Bearer " + API_TOKEN}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 502, json.dumps({"error": str(e)}).encode()


def proxy_blocked(target):
    """面板不代理 /config（API_ALLOW_CONFIG_REVEAL=true 时能读出账号明文密码）。
    先做 URL 解码 + 路径规范化，避免 //config、/%63onfig、/x/../config 之类绕过。"""
    from urllib.parse import unquote
    p = (target or "").split("?", 1)[0]
    for _ in range(5):          # 迭代解码到不动点，挡 /%2563onfig 这类多重编码
        q = unquote(p)
        if q == p:
            break
        p = q
    p = "/" + "/".join(seg for seg in p.replace("\\", "/").split("/") if seg and seg != ".")
    parts = []
    for seg in p.split("/"):
        if seg == "..":
            if parts:
                parts.pop()
        elif seg:
            parts.append(seg)
    return bool(parts) and parts[0] == "config"


def update_state(patch):
    """state.json 的读改写必须原子，否则调度线程与 HTTP 线程会互相覆盖。"""
    with LOCK:
        st = load_json(STATE, {})
        st.update(patch)
        save_json(STATE, st)
        return st


def _recent_schedule_hit(expr, now_min=None, window_min=360):
    """返回「最近一次 cron 命中」距现在的分钟差；没有命中过返回 None。
    用于面板重启/宕机后的补跑判断，避免整天的任务直接丢失。"""
    now = time.localtime() if now_min is None else None
    base = time.mktime(now) if now is not None else None
    for back in range(0, window_min + 1):
        t = time.localtime(base - back * 60) if base is not None else time.localtime(time.time() - back * 60)
        if cron_match(expr, t):
            return back
    return None


def scheduler_loop():
    last_fire = load_json(STATE, {}).get("lastFire", "")
    if IN_CONTAINER:
        # 单一调度原则：一体化镜像里定时完全交给容器 cron（CRON_SCHEDULE），
        # 面板这份表单只是它的控制台，自身不再起第二个定时器——否则同一时间会跑两次。
        log("[sched] 容器模式：面板定时线程不启用，唯一调度=容器 cron")
        return
    while True:
        try:
            cfg = load_json(SCHED, {"enabled": False, "cron": "0 7 * * *"})
            cron = (cfg.get("cron") or "").strip()
            if cfg.get("enabled") and cron:
                tm = time.localtime()
                stamp = time.strftime("%Y%m%d%H%M", tm)
                fire = cron_match(cron, tm)
                reason = "定时命中"
                if not fire:
                    # 补跑：今天该跑的点已经过去了（面板重启/宕机导致错过），且最近 6 小时内命中过
                    st_json = load_json(STATE, {})
                    today = time.strftime("%Y-%m-%d", tm)
                    if st_json.get("lastFireDate") != today:
                        back = _recent_schedule_hit(cron)
                        if back is not None and back >= 1:
                            fire = True
                            reason = f"补跑（错过 {back} 分钟）"
                today_str = time.strftime("%Y-%m-%d", tm)
                if fire and last_fire != stamp:
                    st_prev = load_json(STATE, {})
                    # 失败退避：10 分钟内不重复尝试，避免 API 挂掉时每 20 秒洪泛
                    if reason.startswith("补跑") and time.time() - float(st_prev.get("lastAttemptAt") or 0) < 600:
                        last_fire = stamp
                        time.sleep(20)
                        continue
                    running = False
                    code, body = api_call("GET", "/status", timeout=15)
                    if code == 200:
                        try:
                            running = json.loads(body).get("state") == "running"
                        except Exception:
                            running = False
                    if running:
                        # 今天这个点已经“处理过了”，必须写盘，否则任务跑完后补跑逻辑会再触发一次
                        log("[sched] 已在运行，跳过本次触发")
                        update_state({"lastFire": stamp, "lastFireDate": today_str,
                                      "lastFireAt": int(time.time()), "lastResult": "already-running"})
                    else:
                        code, _ = api_call("POST", "/start", {}, timeout=30)
                        log(f"[sched] 触发运行（{reason}，cron={cron}，HTTP {code}）")
                        if code < 400:
                            update_state({"lastFire": stamp, "lastFireDate": today_str,
                                          "lastFireAt": int(time.time()), "lastResult": "started",
                                          "lastAttemptAt": int(time.time())})
                        else:
                            update_state({"lastAttemptAt": int(time.time()),
                                          "lastAttemptStamp": stamp,
                                          "lastResult": f"failed-{code}"})
                    last_fire = stamp
        except Exception as e:
            log("[sched] 异常", e)
        time.sleep(20)


# ---------- 日志采集 → 统计 ----------
RUNLOG = os.path.join(BASE, "runlog.jsonl")
_SEEN_PATH = os.path.join(BASE, "runlog.seen")


def _load_seen():
    """游标 = {"id": 最后采集的日志 id, "t": 最后采集条目的 receivedAt}。
    兼容旧的纯数字格式。"""
    try:
        with open(_SEEN_PATH, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return {"id": 0, "t": ""}
        if raw.startswith("{"):
            d = json.loads(raw)
            return {"id": int(d.get("id") or 0), "t": str(d.get("t") or "")}
        return {"id": int(raw), "t": ""}
    except Exception:
        return {"id": 0, "t": ""}


def _save_seen(v):
    """原子写游标：掉电/崩溃时不会留下半截文件（否则游标归零会重复落盘）。"""
    tmp = _SEEN_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(v))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _SEEN_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def collector_loop():
    """把控制 API 的日志落盘（API 日志是内存态，容器重启就丢），并刷新统计。"""
    import stats as statsmod
    seen = _load_seen()
    last_id = seen["id"]
    last_t = seen["t"]
    last_refresh = 0
    while True:
        try:
            code, body = api_call("GET", "/logs?limit=1000", timeout=20)
            if code == 200:
                try:
                    data = json.loads(body)
                except Exception:
                    data = {}
                entries = data.get("logs") or []
                # 控制 API 重启后日志 id 从 1 重新计数，会用 last_id 永远过滤掉所有新日志。
                # 用 latestLogId < last_id 判定“日志流已重置”，把游标归零重新采集。
                try:
                    latest = int(data.get("latestLogId") or 0)
                except Exception:
                    latest = 0
                first_t = str((entries[0] or {}).get("receivedAt") or "") if entries else ""
                epoch_reset = bool((latest and latest < last_id) or
                                   (last_id and last_t and first_t and first_t > last_t))
                if epoch_reset:
                    # 控制 API 重启后日志 id 从 1 重新计数：游标归零，但保留 last_t
                    # 作为水位线，避免把整个缓冲区重新落盘导致统计重复计数。
                    log(f"[collector] 日志流重置（latest={latest} / 游标={last_id}），按时间水位线续采")
                    last_id = 0
                new_lines = []
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    eid = e.get("id") or 0
                    et = str(e.get("receivedAt") or e.get("ts") or "")
                    if eid <= last_id:
                        continue
                    if last_t and et:
                        # 只有新周期的第一轮才允许丢弃“同一时间戳”的条目（防重复落盘）；
                        # 平时必须用严格小于，否则同一秒内的第 2 条日志会被永久丢弃。
                        if et < last_t or (epoch_reset and et == last_t):
                            continue
                    raw = e.get("raw") or e.get("message")
                    if raw:
                        item = {"id": eid, "t": et, "raw": raw}
                        # v5 控制 API 给的是结构化日志：把归一等价字段一并落盘，
                        # stats.py 优先按结构化解析（raw 只作兜底）
                        if e.get("title"):
                            item.update({
                                "ti": str(e.get("title") or ""),
                                "msg": str(e.get("message") or ""),
                                "u": str(e.get("user") or ""),
                                "p": str(e.get("platform") or ""),
                                "lv": str(e.get("level") or ""),
                                "ts": str(e.get("ts") or ""),
                            })
                        new_lines.append(item)
                    if eid > last_id:
                        last_id = eid
                    if et > last_t:
                        last_t = et
                if new_lines:
                    with open(RUNLOG, "a", encoding="utf-8") as f:
                        for item in new_lines:
                            f.write(json.dumps(item, ensure_ascii=False) + "\n")
                if new_lines or last_id:
                    _save_seen({"id": last_id, "t": last_t})
            if time.time() - last_refresh > 120:
                statsmod.refresh(14)
                last_refresh = time.time()
        except Exception as e:
            log("[collector] 异常", e)
        time.sleep(30)



# ---------- 账号管理（env.list） ----------
ENVFILE = os.path.join(BASE, "env.list")
RECREATE = CONF_D.get("RECREATE_SCRIPT") or os.path.join(os.path.dirname(BASE), "recreate_ms.sh")
# 面板重建容器时必须显式传镜像：recreate_ms.sh 的默认值是 v4.3.3，
# 不传就会把 v5 容器悄悄降级回 v4（2026-11-07 踩过）。
def _current_image():
    """容器模式下：读出自己在跑的镜像，作为重建默认镜像（避免重建出没有面板的运行时镜像）。"""
    rc, out = sh("docker inspect --format '{{.Config.Image}}' $(hostname) 2>/dev/null", 15)
    val = (out or "").strip().splitlines()[-1] if out.strip() else ""
    return val or "ms-rewards:v5-cn"


PANEL_IMAGE = CONF_D.get("IMAGE") or (_current_image() if IN_CONTAINER else "ms-rewards:v5-cn")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def env_lines():
    if not os.path.exists(ENVFILE):
        return []
    with open(ENVFILE, "r", encoding="utf-8") as f:
        return [ln.rstrip("\n") for ln in f]


def env_accounts():
    rows = {}
    for line in env_lines():
        m = re.match(r"^ACCOUNT_(\d+)_([A-Z0-9_]+)=(.*)$", line)
        if not m:
            continue
        idx, key, val = int(m.group(1)), m.group(2), m.group(3)
        rows.setdefault(idx, {})[key] = val
    out = []
    for idx in sorted(rows):
        d = rows[idx]
        if not d.get("EMAIL"):
            continue
        out.append({
            "index": idx,
            "email": d["EMAIL"],
            "geoLocale": d.get("GEO_LOCALE", ""),
            "hasPassword": bool(d.get("PASSWORD")),
            "hasTotp": bool(d.get("TOTP_SECRET")),
            "proxy": ({
                "type": (d.get("PROXY_URL", "").split("://")[0] or "http"),
                "host": d.get("PROXY_URL", "").split("://")[-1].split("/")[0],
                "port": d.get("PROXY_PORT", ""),
                "username": d.get("PROXY_USERNAME", ""),
            } if d.get("PROXY_URL") else None),
        })
    return out


def _backup_env():
    if os.path.exists(ENVFILE):
        bak = ENVFILE + ".bak." + time.strftime("%Y%m%d_%H%M%S")
        with open(ENVFILE, "rb") as src, open(bak, "wb") as dst:
            dst.write(src.read())


def _write_env(lines):
    tmp = ENVFILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
    os.replace(tmp, ENVFILE)


def add_account(payload):
    email = str(payload.get("email", "")).strip()
    password = str(payload.get("password", ""))
    geo = str(payload.get("geoLocale", "") or "cn").strip()
    totp = str(payload.get("totp", "")).strip()
    recovery = str(payload.get("recoveryEmail", "")).strip()
    if not EMAIL_RE.match(email):
        return {"error": "邮箱格式不对"}
    if not password:
        return {"error": "密码不能为空"}
    if any(a["email"].lower() == email.lower() for a in env_accounts()):
        return {"error": "该邮箱已在账号列表里"}
    idx = max([a["index"] for a in env_accounts()] or [0]) + 1
    lines = env_lines()
    while lines and lines[-1].strip() == "":
        lines.pop()
    lines += [
        f"ACCOUNT_{idx}_EMAIL={email}",
        f"ACCOUNT_{idx}_PASSWORD={password}",
        f"ACCOUNT_{idx}_GEO_LOCALE={geo}",
    ]
    if totp:
        lines.append(f"ACCOUNT_{idx}_TOTP_SECRET={totp}")
    if recovery:
        lines.append(f"ACCOUNT_{idx}_RECOVERY_EMAIL={recovery}")
    _backup_env()
    _write_env(lines)
    return {"ok": True, "index": idx, "email": email}


def remove_account(idx):
    accs = {a["index"]: a for a in env_accounts()}
    if idx not in accs:
        return {"error": f"没有序号 {idx} 的账号"}
    if len(accs) <= 1:
        return {"error": "至少保留一个账号"}
    keep = [ln for ln in env_lines() if not re.match(rf"^ACCOUNT_{idx}_", ln)]
    _backup_env()
    _write_env(keep)
    return {"ok": True, "removed": accs[idx]["email"]}


# ---------- 代理管理（仅长效/静态 socks5 + http，按账号绑定） ----------
PROXIES = os.path.join(BASE, "proxies.json")
PROXY_ENV_RE = r"^ACCOUNT_{}_PROXY_(?:URL|PORT|USERNAME|PASSWORD|HTTP|AXIOS)="


def proxies_all():
    data = load_json(PROXIES, {"proxies": []})
    if isinstance(data, dict):
        return data.get("proxies") or []
    return data or []


def proxies_write(lst):
    save_json(PROXIES, {"proxies": lst})


def _proxy_public(p):
    return {
        "id": p["id"], "name": p.get("name") or p["host"],
        "type": p.get("type", "http"), "host": p.get("host"), "port": p.get("port"),
        "username": p.get("username") or "", "hasPassword": bool(p.get("password")),
        "note": p.get("note") or "", "createdAt": p.get("createdAt", ""),
    }


def account_proxy(idx):
    """读 env.list 里该账号当前代理，返回 {url, port, username, hasPassword, type, host} 或 None。"""
    url = port = user = pwd = ""
    for line in env_lines():
        m = re.match(rf"^ACCOUNT_{idx}_PROXY_(URL|PORT|USERNAME|PASSWORD)=(.*)$", line)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if k == "URL":
            url = v
        elif k == "PORT":
            port = v
        elif k == "USERNAME":
            user = v
        elif k == "PASSWORD":
            pwd = v
    if not url:
        return None
    scheme = url.split("://")[0] if "://" in url else "http"
    host = url.split("://")[-1].split("/")[0]
    return {"type": scheme, "host": host, "port": port or "", "username": user,
            "hasPassword": bool(pwd), "url": url}


def set_account_proxy(idx, proxy):
    """把代理写进/清出 env.list（ACCOUNT_N_PROXY_*）；proxy=None 表示解除绑定。"""
    lines = [ln for ln in env_lines() if not re.match(PROXY_ENV_RE.format(idx), ln)]
    if proxy:
        scheme = proxy.get("type") or "http"
        lines.append(f"ACCOUNT_{idx}_PROXY_URL={scheme}://{proxy['host']}")
        lines.append(f"ACCOUNT_{idx}_PROXY_PORT={proxy['port']}")
        # proxyHttp：让 HTTP 请求（axios/查询引擎）也走代理；socks5 只作用于浏览器
        lines.append(f"ACCOUNT_{idx}_PROXY_HTTP={'true' if scheme in ('http', 'https') else 'false'}")
        if proxy.get("username"):
            lines.append(f"ACCOUNT_{idx}_PROXY_USERNAME={proxy['username']}")
            lines.append(f"ACCOUNT_{idx}_PROXY_PASSWORD={proxy.get('password') or ''}")
    _backup_env()
    _write_env(lines)


PROXY_URL_RE = re.compile(
    r"^(?:(?P<scheme>https?|socks5h?|socks4a?)://)?"
    r"(?:(?P<user>[^:@/\s]+)(?::(?P<pwd>[^@/\s]*))?@)?"
    r"(?P<host>\[[0-9a-fA-F:]+\]|[^:@/\s]+)"
    r":(?P<port>\d{1,5})/?$",
    re.I,
)


def parse_proxy_url(raw):
    """把一整串代理地址拆成 {type,host,port,username,password}。识别失败返回 None。

    支持 socks5://user:pass@host:port、http://host:port、host:port 等写法。
    """
    raw = str(raw or "").strip()
    if not raw:
        return None
    m = PROXY_URL_RE.match(raw)
    if not m:
        return None
    scheme = (m.group("scheme") or "http").lower()
    if scheme in ("socks5h", "socks5"):
        ptype = "socks5"
    elif scheme in ("socks4a", "socks4"):
        ptype = "socks4"
    elif scheme.startswith("http"):
        ptype = "http"
    else:
        ptype = "http"
    host = (m.group("host") or "").strip("[]")
    try:
        port = int(m.group("port"))
    except (TypeError, ValueError):
        return None
    return {"type": ptype, "host": host, "port": port,
            "username": m.group("user") or "", "password": m.group("pwd") or ""}


def add_proxy(payload):
    name = str(payload.get("name", "")).strip()
    ptype = str(payload.get("type", "http")).strip().lower()
    host = str(payload.get("host", "")).strip()
    user = str(payload.get("username", "")).strip()
    pwd = str(payload.get("password", ""))
    note = str(payload.get("note", "")).strip()
    try:
        port = int(str(payload.get("port", "")).strip())
    except Exception:
        port = None

    # 整串地址优先级最高：填了就直接覆盖上面的分字段
    raw_url = str(payload.get("url") or payload.get("proxy") or "").strip()
    if raw_url:
        parsed = parse_proxy_url(raw_url)
        if not parsed:
            return {"error": "代理地址格式不对，示例：socks5://user:pass@1.2.3.4:1080"}
        ptype = parsed["type"]
        host = parsed["host"]
        port = parsed["port"]
        user = parsed["username"]
        pwd = parsed["password"]
    if port is None:
        return {"error": "端口必须是数字"}
    if ptype not in ("http", "socks5", "socks4"):
        return {"error": "只支持 http / socks5（socks4 仅限不带认证）"}
    if not host or re.search(r"\s", host):
        return {"error": "代理地址不合法"}
    if not (1 <= port <= 65535):
        return {"error": "端口要在 1–65535"}
    if ptype == "socks5" and user:
        return {"error": "Patchright 不支持 SOCKS5 账号密码认证，请改用 IP 白名单授权的长效 SOCKS5"}
    lst = proxies_all()
    if any(p.get("host") == host and str(p.get("port")) == str(port) and p.get("type") == ptype for p in lst):
        return {"error": "这个代理已经在列表里"}
    p = {
        "id": f"p{int(time.time() * 1000) % 10 ** 9}",
        "name": name or f"{ptype}://{host}:{port}",
        "type": ptype, "host": host, "port": port,
        "username": user, "password": pwd, "note": note,
        "createdAt": time.strftime("%Y-%m-%d %H:%M"),
    }
    lst.append(p)
    proxies_write(lst)
    return {"ok": True, "proxy": _proxy_public(p)}


def del_proxy(pid):
    lst = proxies_all()
    keep = [p for p in lst if p.get("id") != pid]
    if len(keep) == len(lst):
        return {"error": "没有这个代理"}
    proxies_write(keep)
    # 顺带解绑所有指向它的账号
    dead = next((p for p in lst if p.get("id") == pid), None)
    if dead:
        for a in env_accounts():
            cur = account_proxy(a["index"])
            if cur and cur["host"] == dead["host"] and str(cur["port"]) == str(dead["port"]):
                set_account_proxy(a["index"], None)
    return {"ok": True}


def test_proxy(p, timeout=18):
    raw_url = str((p or {}).get("url") or (p or {}).get("proxy") or "").strip()
    if raw_url:
        parsed = parse_proxy_url(raw_url)
        if not parsed:
            return {"ok": False, "detail": "代理地址格式不对"}
        p = dict(p or {})
        p.update(parsed)
    scheme = "socks5h" if p.get("type") == "socks5" else p.get("type", "http")
    auth = ""
    if p.get("username"):
        auth = f"{p['username']}:{p.get('password') or ''}@"
    url = f"{scheme}://{auth}{p['host']}:{p['port']}"
    cmd = ("curl -s -o /dev/null -m %d -w '%%{http_code} %%{time_total}' -x %s "
           "--proxy-anyauth https://www.bing.com/") % (timeout, "'" + url + "'")
    rc, out = sh(cmd, timeout=timeout + 8)
    out = (out or "").strip()
    code = out.split()[0] if out else "000"
    return {"ok": code not in ("000", "") and code.startswith(("2", "3")),
            "httpCode": code, "detail": out[:120], "proxy": url.replace(auth, "***@") if auth else url}


CONFIG_JSON = "/root/microsoft-rewards-script/config/config.json"


def config_read():
    """直接读 v5 的 config.json（不经过 API：面板明确不代理 /config，因为里面有账号密码）。"""
    with open(CONFIG_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


def config_redacted(cfg):
    """回传前把账号密码/TOTP 打码，前端只需要结构。"""
    out = json.loads(json.dumps(cfg))
    for a in out.get("accounts") or []:
        if a.get("password"):
            a["password"] = "******"
        if a.get("totpSecret"):
            a["totpSecret"] = "******"
        if a.get("recoveryEmail"):
            a["recoveryEmail"] = "******"
    return out


def config_patch(patch):
    """合并写回 config.json（保留密码等未传字段），成功后备份。"""
    if not isinstance(patch, dict) or not patch:
        return {"error": "空 patch"}
    cfg = config_read()
    for k, v in patch.items():
        if k == "accounts":
            continue  # 账号信息只走 env.list / 面板账号页，避免 JSON 编辑器把密码写坏
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    bak = CONFIG_JSON + ".bak"
    try:
        with open(bak, "w", encoding="utf-8") as f:
            json.dump(config_read(), f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    tmp = CONFIG_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_JSON)
    return {"ok": True, "config": config_redacted(cfg)}


def set_env_key(key, value):
    """设置/覆盖 env.list 里某个全局键（如 CONFIG_CLUSTERS）。"""
    lines = [ln for ln in env_lines() if not re.match(rf"^{re.escape(key)}=", ln)]
    if value is not None and str(value) != "":
        lines.append(f"{key}={value}")
    _backup_env()
    _write_env(lines)


def get_env_key(key, default=""):
    for ln in env_lines():
        m = re.match(rf"^{re.escape(key)}=(.*)$", ln)
        if m:
            return m.group(1).strip()
    return default


def set_clusters(n):
    """clusters = 同时跑几个账号（v5 原生 cluster 支持，每个 worker 一个账号分片）。"""
    n = max(1, min(4, int(n)))
    set_env_key("CONFIG_CLUSTERS", n)
    return n


SKIP_ENV = {"PATH", "HOSTNAME", "HOME", "LANG", "PWD", "SHLVL", "TERM", "LC_ALL",
            "GPG_KEY", "PYTHON_VERSION", "NODE_VERSION", "YARN_VERSION"}


def cron_state():
    """读「真实生效」的调度：容器 crontab 实际行 > env.list 持久值 > 进程环境变量。
    保存计划只改 env.list 与 crontab，进程环境变量不会变，所以不能只看 os.environ。"""
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, timeout=8).stdout.decode(errors="ignore")
        for line in out.splitlines():
            ln = line.strip()
            if ln and not ln.startswith("#") and "run_daily.sh" in ln:
                return {"cron": " ".join(ln.split()[:5]), "on": True}
        if out is not None:
            env_file = os.path.join(DATA_DIR, "env.list") if "DATA_DIR" in globals() else "/opt/data/env.list"
            try:
                for l in open(env_file, encoding="utf-8", errors="ignore"):
                    if l.startswith("CRON_SCHEDULE="):
                        return {"cron": l.split("=", 1)[1].strip(), "on": False}
            except Exception:
                pass
            return {"cron": "", "on": False}
    except Exception:
        pass
    cron = os.environ.get("CRON_SCHEDULE", "")
    return {"cron": cron, "on": os.environ.get("DISABLE_SCHEDULE", "0") not in ("1", "true", "yes")}


def apply_cron_local(cron, enabled):
    """不依赖 docker CLI：把定时直接写进容器 crontab 并让 cron 重载。
    兼容 Debian 系（crontab 命令/ spool 目录）与 Alpine（/etc/crontabs/root）。"""
    text = ("PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            "TZ=Asia/Shanghai\n")
    if enabled:
        text += (f"{cron} /bin/bash /usr/src/microsoft-rewards-script/scripts/docker/run_daily.sh "
                 ">> /proc/1/fd/1 2>&1\n")
    err = None
    try:
        r = subprocess.run(["crontab", "-"], input=text.encode(), timeout=15,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r.returncode != 0:
            err = (r.stderr or b"").decode(errors="ignore")[:120]
    except Exception as e:
        err = str(e)[:120]
    if err:
        for path in ("/etc/crontabs/root", "/var/spool/cron/crontabs/root"):
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                err = None
                break
            except Exception as e:
                err = str(e)[:120]
    if err:
        return {"ok": False, "err": err}
    for cmd in (["pkill", "-HUP", "-x", "cron"], ["pkill", "-HUP", "-x", "crond"]):
        try:
            subprocess.run(cmd, timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    return {"ok": True, "cron": cron if enabled else "disabled"}


def _apply_saved_schedule():
    """容器模式下用 schedule.json 重新落 crontab。

    容器重建后 /var/spool/cron 会重置，entrypoint 只按环境变量写一次；
    面板里改过的计划靠这里补回，否则更新镜像后计划会静默回到旧值。"""
    if not IN_CONTAINER:
        return
    try:
        cfg = load_json(SCHED, {})
        if not isinstance(cfg, dict):
            return
        cron = str(cfg.get("cron") or "").strip()
        if not cron:
            return
        res = apply_cron_local(cron, bool(cfg.get("enabled")))
        log(f"[sched] 应用 schedule.json | cron={cron} | enabled={bool(cfg.get('enabled'))} | ok={res.get('ok')}")
    except Exception as e:
        log("[sched] 应用 schedule.json 失败", e)


def recreate_in_container(image, timeout=300):
    """一体化镜像内的「重建容器」：用 docker CLI 读自身规格，交给一个脱离本容器的
    短命容器去 rm + run，避免把自己杀掉时动作只做了一半。"""
    rc, out = sh("docker inspect --format '{{.Name}}' $(hostname) 2>/dev/null", 20)
    name = (out or "").strip().splitlines()[-1].lstrip("/") if out.strip() else ""
    if rc != 0 or not name:
        return {"code": -1, "err": "docker CLI 或 docker.sock 不可用，无法在容器内重建"}
    rc, raw = sh(f"docker inspect {shlex.quote(name)}", 25)
    try:
        spec = json.loads(raw)[0]
    except Exception:
        return {"code": -1, "err": "读取自身容器规格失败"}
    # 环境变量：当前容器里除 ACCOUNT_* 之外的（含 API_MODE/CRON_SCHEDULE 等），
    # 账号部分以面板改过的 env.list 为准，这样面板里加/改账号能真正生效
    # 环境变量：先取当前容器的，再用 env.list（面板改过的）覆盖——这样面板里改账号/并发才真正生效
    env_map = {}
    for e in spec.get("Config", {}).get("Env", []):
        k, _, v = e.partition("=")
        if k and k not in SKIP_ENV:
            env_map[k] = v
    for ln in env_lines():
        if not ln or ln.lstrip().startswith("#") or "=" not in ln:
            continue
        k, _, v = ln.strip().partition("=")
        if k:
            env_map[k] = v
    # 面板里保存的计划以 schedule.json 为准：env.list 在容器启动时会被 entrypoint
    # 用 ACCOUNT_* 重写，靠它记 CRON_SCHEDULE 会丢。
    try:
        sch = load_json(SCHED, {})
        if isinstance(sch, dict):
            if str(sch.get("cron") or "").strip():
                env_map["CRON_SCHEDULE"] = str(sch["cron"]).strip()
            if "enabled" in sch:
                env_map["DISABLE_SCHEDULE"] = "0" if sch.get("enabled") else "1"
    except Exception:
        pass
    envs = [f"{k}={v}" for k, v in env_map.items()]
    hc = spec.get("HostConfig", {})
    binds = hc.get("Binds") or []
    ports = hc.get("PortBindings") or {}
    restart = (hc.get("RestartPolicy") or {}).get("Name") or "unless-stopped"

    # --init：用 tini 当 PID 1，负责回收 chrome 等孙进程；否则每跑一次任务都会留下僵尸进程。
    # log-opt：json-file 默认无上限，长期运行要把容器日志按住。
    cmd = ["docker", "run", "-d", "--init", "--name", name, "--restart", restart,
           "--log-opt", "max-size=10m", "--log-opt", "max-file=3"]
    for cport, arr in (ports or {}).items():
        for b in (arr or []):
            host_ip = b.get("HostIp") or ""
            host_port = b.get("HostPort") or ""
            cmd += ["-p", f"{host_ip + ':' if host_ip else ''}{host_port}:{cport}"]
    for b in binds:
        cmd += ["-v", b]
    for e in envs:
        cmd += ["-e", e]
    cmd.append(image)

    script = "\n".join([
        "set -e",
        "sleep 3",
        f"docker rm -f {shlex.quote(name)} >/dev/null 2>&1 || true",
        " ".join(shlex.quote(x) for x in cmd),
    ]) + "\n"

    # 只有带 registry 的镜像才需要拉取；ms-rewards:local 这类本地标签直接 404，白白报一条失败。
    if "/" in str(image):
        rc, out = sh(f"docker pull {shlex.quote(image)}", timeout)
        pulled = rc == 0
    else:
        rc, out, pulled = 0, "", True
    # 拉取失败时不能只说「使用本地镜像」就算数：这个网络走代理拉 ghcr 要 4 分钟以上，
    # 超时/失败必须把原因带出来，否则「一键更新」看起来成功、实际还是老镜像。
    pull_detail = ""
    if not pulled:
        tail = [ln for ln in (out or "").strip().splitlines() if ln.strip()]
        pull_detail = (tail[-1][:160] if tail else "未知原因")

    helper = f"ms-rebuild-{int(time.time())}"
    rc2, out2 = sh(
        "docker run -d --rm --name " + shlex.quote(helper)
        + " -v /var/run/docker.sock:/var/run/docker.sock --entrypoint sh "
        + shlex.quote(image) + " -c " + shlex.quote(script),
        60,
    )
    if rc2 != 0:
        return {"code": rc2, "err": ("重建助手启动失败：" + (out2 or "").strip()[-300:])}
    return {"code": 0, "pulled": pulled,
            "out": f"容器 {name} 将在 3 秒后用 {image} 重建"
                   + ("" if pulled else f"（拉取镜像失败：{pull_detail}；使用本地镜像）")}


def run_rebuild(timeout=900):
    if IN_CONTAINER:
        try:
            return recreate_in_container(PANEL_IMAGE, timeout)
        except Exception as e:
            return {"code": -1, "err": str(e)}
    try:
        p = subprocess.run(["bash", RECREATE, PANEL_IMAGE], capture_output=True, text=True, timeout=timeout)
        return {"code": p.returncode,
                "out": (p.stdout or "").strip()[-1200:],
                "err": (p.stderr or "").strip()[-600:]}
    except subprocess.TimeoutExpired:
        return {"code": -1, "err": "重建超时"}
    except Exception as e:
        return {"code": -1, "err": str(e)}


def run_state():
    code, body = api_call("GET", "/status", timeout=10)
    if code != 200:
        return "unknown"
    try:
        return json.loads(body).get("state", "unknown")
    except Exception:
        return "unknown"


# ---------- 推送 ----------
MEDALS = ("\U0001F947", "\U0001F948", "\U0001F949")


def _fmt_num(n):
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n)


def stats_settle(max_wait=90, quiet=8):
    """等统计数据落稳：今日账号数齐、每个号都带余额、总分连续 quiet 秒不变。

    跑完瞬间 stats 还没聚合第二个号（余额为空、总分偏小），直接 build_summary
    会推出「本轮 +201 · 余额 15,792」这种半截数据。返回 True=已稳定，False=超时。
    """
    import stats as statsmod
    deadline = time.time() + max_wait
    last_total, stable_since = None, None
    while True:
        try:
            data = statsmod.refresh(2)
        except Exception:
            data = {}
        days = data.get("days") or []
        today = days[-1] if days else {}
        accts = today.get("accounts") or {}
        total = int(today.get("total") or 0)
        missing = [k for k, v in accts.items() if not v.get("balance")]
        if total != last_total:
            last_total, stable_since = total, time.time()
        ready = bool(accts) and not missing and stable_since and (time.time() - stable_since) >= quiet
        if ready:
            return True
        if time.time() >= deadline:
            log(f"[notify] 统计未在 {max_wait}s 内落稳（总分 {total}，缺余额 {len(missing)} 个），按当前数据推送")
            return False
        time.sleep(5)


def build_summary():
    """从统计里拼当天收益摘要，返回 (分数, 正文)。正文用 Telegram HTML。"""
    import stats as statsmod
    data = statsmod.refresh(2)
    days = data.get("days") or []
    if not days:
        return 0, "暂无统计数据"
    today = days[-1]
    yest = days[-2] if len(days) > 1 else {"total": 0}
    accts = today.get("accounts") or {}
    total = int(today.get("total") or 0)
    yest_total = int(yest.get("total") or 0)
    rows = sorted(accts.items(), key=lambda kv: -(kv[1].get("total") or 0))

    lines = [f"\U0001F4C5 <b>{time.strftime('%Y-%m-%d')}</b> \u00b7 {len(rows)} \u4e2a\u8d26\u53f7\u5df2\u5b8c\u6210",
             "\u2501" * 12]
    for i, (acct, v) in enumerate(rows):
        got = int(v.get("total") or 0)
        bal = v.get("balance")
        badge = MEDALS[i] if i < len(MEDALS) else "\u25aa\ufe0f"
        head = f"{badge} <b>{acct}</b>"
        if not got:
            head += "  <i>\u4eca\u65e5 0 \u5206</i>"
        lines.append(head)
        bits = [f"\u4eca\u65e5 <b>+{got}</b> \u5206"]
        if bal:
            bits.append(f"\u4f59\u989d <code>{_fmt_num(bal)}</code>")
        lines.append("    " + " \u00b7 ".join(bits))

    total_bal = sum((v.get("balance") or 0) for v in accts.values())
    missing_bal = [k for k, v in accts.items() if not v.get("balance")]
    lines.append("\u2501" * 12)
    tail = f"\U0001F4B0 \u5408\u8ba1 <b>+{total}</b> \u5206"
    if total_bal and not missing_bal:
        tail += f" \u00b7 \u4f59\u989d <b>{_fmt_num(total_bal)}</b>"
    elif total_bal and missing_bal:
        tail += f" \u00b7 \u4f59\u989d <b>{_fmt_num(total_bal)}</b>+（{len(missing_bal)} \u4e2a\u53f7\u672a\u62c9\u5230\uff09"
    lines.append(tail)
    if yest_total:
        diff = total - yest_total
        arrow = "\U0001F4C8" if diff > 0 else ("\U0001F4C9" if diff < 0 else "\u2796")
        sign = f"+{diff}" if diff > 0 else str(diff)
        lines.append(f"{arrow} \u5bf9\u6bd4\u6628\u65e5 {yest_total} \u5206\uff1a<b>{sign}</b>")
    return total, "\n".join(lines)


def notify_loop():
    """监听运行状态变化 → 推送；另管每日汇总。"""
    import notify as notifymod
    prev = None
    daily_sent = ""
    while True:
        try:
            cfg = notifymod.load()
            ev = cfg.get("events") or {}
            code, body = api_call("GET", "/status", timeout=10)
            st = json.loads(body) if code == 200 else {}
            state = st.get("state")
            if prev == "running" and state in ("idle", "failed", "error", "stopped"):
                last = st.get("lastExit") or {}
                code_exit = last.get("code")
                # 先等 stats 聚合完（否则会推出半截账号/余额）
                try:
                    stats_settle()
                except Exception as _se:
                    log("[notify] stats_settle 异常", _se)
                score, text = build_summary()
                # —— 连续失败 / 连续 0 分告警（状态落盘，重启不清零） ——
                try:
                    as_ = load_json(ALERT_FILE, {"fails": 0, "zeros": 0, "failAlerted": False, "zeroAlerted": False})
                    bad = code_exit not in (0, None, 143)
                    as_["fails"] = as_.get("fails", 0) + 1 if bad else 0
                    as_["zeros"] = as_.get("zeros", 0) + 1 if (score or 0) == 0 else 0
                    if bad and as_["fails"] >= 2 and not as_.get("failAlerted"):
                        notifymod.broadcast(f"🚨 微软积分 · 连续 {as_['fails']} 次异常退出",
                                            f"已连续 {as_['fails']} 次异常退出（最近退出码 {code_exit}）\n{text}")
                        as_["failAlerted"] = True
                        log(f"[notify] 连续失败告警（{as_['fails']} 次）")
                    if as_["fails"] == 0:
                        as_["failAlerted"] = False
                    if (score or 0) == 0 and as_["zeros"] >= 2 and not as_.get("zeroAlerted"):
                        notifymod.broadcast(f"🟡 微软积分 · 连续 {as_['zeros']} 次 0 分",
                                            f"已连续 {as_['zeros']} 次运行没有得分，检查登录/地区/配额\n{text}")
                        as_["zeroAlerted"] = True
                        log(f"[notify] 连续 0 分告警（{as_['zeros']} 次）")
                    if (score or 0) > 0:
                        as_["zeroAlerted"] = False
                    save_json(ALERT_FILE, as_)
                except Exception as _e:
                    log("[notify] 告警状态处理异常", _e)
                if code_exit not in (0, None, 143):
                    if ev.get("on_error", True):
                        t = f"⚠️ 微软积分 · 运行异常（退出码 {code_exit}）"
                        res = notifymod.broadcast(t, text)
                        log(f"[notify] 异常通知渠道 {len(res or [])} 个" if res else "[notify] 未配置渠道，异常未外发")
                elif ev.get("on_finish", True):
                    res = notifymod.broadcast(f"✅ 微软积分 · 本轮 +{score} 分", text)
                    if res:
                        okn = sum(1 for r in res if r.get("ok"))
                        log(f"[notify] 完成通知已发送 {okn}/{len(res)} 个渠道")
                    else:
                        log("[notify] 未配置推送渠道，跳过完成通知（每日汇总仍由 hermes cron 发送）")
            if ev.get("daily_summary"):
                now = time.strftime("%H:%M")
                stamp = time.strftime("%Y%m%d") + now
                if now == (ev.get("daily_time") or "10:00") and daily_sent != stamp:
                    score, text = build_summary()
                    notifymod.broadcast(f"📅 微软积分 · 今日汇总 {score} 分", text)
                    daily_sent = stamp
                    log("[notify] 已推送每日汇总")
            prev = state
        except Exception as e:
            log("[notify] 异常", e)
        time.sleep(15)


# ---------- HTTP ----------
def sign_cookie(ts):
    msg = str(ts).encode()
    return hmac.new(COOKIE_KEY, msg, hashlib.sha256).hexdigest()


def make_cookie():
    ts = int(time.time())
    return f"{COOKIE_NAME}={ts}.{sign_cookie(ts)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"


def check_cookie(header):
    if not header:
        return False
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(COOKIE_NAME + "="):
            raw = part.split("=", 1)[1]
            try:
                ts, sig = raw.split(".", 1)
                if int(ts) + 604800 < time.time():
                    return False
                return hmac.compare_digest(sig, sign_cookie(ts))
            except Exception:
                return False
    return False


# ---------- 登录限速（防局域网爆破） ----------
_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_MAX_FAIL = 5
LOGIN_LOCK_SEC = 300


def _login_state(ip):
    now = time.time()
    with _LOGIN_LOCK:
        n, until = _LOGIN_FAILS.get(ip, (0, 0))
        if until and now > until:
            _LOGIN_FAILS.pop(ip, None)
            return 0, 0
        return n, until


def _login_fail(ip):
    with _LOGIN_LOCK:
        now = time.time()
        if len(_LOGIN_FAILS) > 500:          # 扫描器伪造来源时防止内存无界增长
            for k in [k for k, (_n, u) in _LOGIN_FAILS.items() if not u or u < now][:400]:
                _LOGIN_FAILS.pop(k, None)
        n, until = _LOGIN_FAILS.get(ip, (0, 0))
        n += 1
        until = time.time() + LOGIN_LOCK_SEC if n >= LOGIN_MAX_FAIL else until
        _LOGIN_FAILS[ip] = (n, until)
        return n, until


def _login_ok(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------- 发布中心
GHCR_CN = "ghcr.io/wangixangya/microsoft-rewards-script:5-cn"
JS_FILE = os.path.join(BASE, "ql", "ms-rewards-single-v5.js")
JS_HASH = os.path.join(BASE, "ql", ".single-v5-hash")
SYNC_LOG = "/root/.hermes/logs/ms-rewards-sync-v5.log"
PUB_LOG = "/root/.hermes/logs/ms-sync-publish.log"
V5_WORK = "/root/repos/ms-rewards-v5"
SYNC_SCRIPT = "/root/.hermes/scripts/sync-ms-rewards-v5.sh"
SYNC_JOB = "f1661c51bde3"

REMOTE_IMG = "ghcr.io/wangixangya/microsoft-rewards-script:5-cn"
REMOTE_TAG = "ms-rewards:v5-ci"
REMOTE_LOG = os.environ.get("REMOTE_LOG") or (
    os.path.join(BASE, "tmp", "ms-remote-image.log") if IN_CONTAINER
    else "/root/.hermes/logs/ms-remote-image.log"
)
REMOTE_SCRIPT = os.path.join(BASE, "update-remote.sh")


def _sh(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _fmt_size(n):
    try:
        n = float(n)
    except Exception:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return "—"


def _image_local(tag):
    out = _sh(["docker", "image", "inspect", tag, "--format",
               "{{.Id}}|{{.Created}}|{{.Size}}|{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}"], 15)
    if not out:
        return None
    parts = (out.split("|") + ["", "", "", ""])[:4]
    return {
        "tag": tag,
        "id": parts[0].replace("sha256:", "")[:12],
        "created": parts[1][:19].replace("T", " "),
        "size": _fmt_size(parts[2]),
        "digest": parts[3].split("@")[-1].replace("sha256:", "")[:12] if "@" in parts[3] else "本地构建",
    }


_REMOTE_CACHE: dict = {}


def _registry_ref(tag):
    """把 ghcr/ docker.io/ 裸名 统一拆成 (registry, repo, tag)。"""
    ref = str(tag or "")
    registry = "registry-1.docker.io"
    for prefix, reg in (("ghcr.io/", "ghcr.io"),
                        ("docker.io/", "registry-1.docker.io"),
                        ("registry-1.docker.io/", "registry-1.docker.io")):
        if ref.startswith(prefix):
            ref, registry = ref[len(prefix):], reg
            break
    else:
        if "/" not in ref.split(":")[0]:
            ref = "library/" + ref
    name, _, ver = ref.partition(":")
    return registry, name, ver or "latest"


def _registry_digest(tag, timeout=20):
    """registry API 的 manifest 摘要：和镜像 RepoDigests 同一口径，可直接比较。

    `docker manifest inspect` 在多架构镜头上返回的是子 manifest 的 digest，
    跟 `image inspect .RepoDigests` 的 index digest 对不上，所以改成问 registry 要。"""
    registry, name, ver = _registry_ref(tag)
    accept = ",".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ])
    token = ""
    try:
        req = urllib.request.Request(
            f"https://{registry}/token?scope=repository:{name}:pull&service={registry}",
            headers={"User-Agent": "ms-panel"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            token = (json.loads(r.read().decode() or "{}") or {}).get("token") or ""
    except Exception:
        token = ""
    headers = {"Accept": accept, "User-Agent": "ms-panel"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        req = urllib.request.Request(f"https://{registry}/v2/{name}/manifests/{ver}",
                                     headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            dig = r.headers.get("Docker-Content-Digest") or ""
        return dig.replace("sha256:", "")[:12]
    except Exception:
        return ""


def _image_remote(tag, ttl=300):
    """远端镜像 manifest 摘要（需要本机已 docker login ghcr.io，失败返回 None）
    manifest inspect 要 10~20 秒，按 tag 缓存 5 分钟，避免每次打开页面都卡住。"""
    now = time.time()
    cached = _REMOTE_CACHE.get(tag) or {}
    if cached.get("val") is not None and now - cached.get("at", 0) < ttl:
        return cached["val"]
    raw = _sh(["docker", "manifest", "inspect", tag], 25)
    if not raw:
        return None
    try:
        d = json.loads(raw)
        ms = d.get("manifests") or []
        archs = {m.get("platform", {}).get("architecture", "?") for m in ms}
        plat = ",".join(sorted(a for a in archs if a in ("amd64", "arm64", "386", "arm")))
        val = {"tag": tag,
               "digest": _registry_digest(tag) or (ms[0]["digest"].replace("sha256:", "")[:12] if ms else ""),
               "platforms": plat}
        _REMOTE_CACHE[tag] = {"at": time.time(), "val": val}
        return val
    except Exception:
        return None


DEPLOYED_IMAGE_FILE = os.path.join(BASE, "deployed-image.json")
_BADGE_KICK: dict = {"thread": None}


OFFICIAL_IMAGE = BASE_IMAGE


def record_deployed_digest(image=None, digest=None):
    """记下「上次确认过的上游摘要」。

    口径必须和 update_badge 里比对的远端摘要一致（_image_remote 取的那个），
    用镜像的 RepoDigests（index digest）跟远端子 manifest digest 比永远不相等。"""
    image = image or OFFICIAL_IMAGE
    if not digest:
        remote = _image_remote(image, ttl=0) or {}
        digest = str(remote.get("digest") or "")
    if not digest:
        return ""
    try:
        save_json(DEPLOYED_IMAGE_FILE,
                  {"official_digest": digest, "image": image,
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    except Exception:
        pass
    return digest


def deployed_image_digest():
    """部署基线摘要（部署/更新时写入 deployed-image.json）。"""
    try:
        with open(DEPLOYED_IMAGE_FILE) as f:
            d = json.load(f)
        return str(d.get("official_digest") or d.get("digest") or "").strip()
    except Exception:
        return ""


def _kick_remote_manifest_check():
    """首次访问时异步拉 ghcr manifest（10~20 秒），不阻塞页面。"""
    th = _BADGE_KICK.get("thread")
    if th and th.is_alive():
        return

    def run():
        try:
            _image_remote(OFFICIAL_IMAGE, ttl=0)
        except Exception:
            pass

    t = threading.Thread(target=run, daemon=True)
    _BADGE_KICK["thread"] = t
    t.start()


def update_badge():
    """右上角「有新版本」提示用的轻量接口：只比对摘要，不做任何写操作。"""
    remote = _image_remote(OFFICIAL_IMAGE)
    if not remote:
        _kick_remote_manifest_check()
        return {"checking": True, "has_update": False, "local_version": VERSION}
    dep = deployed_image_digest()
    digest = remote.get("digest") or ""
    return {
        "checking": False,
        "has_update": bool(dep) and bool(digest) and dep != digest,
        "baseline_missing": not dep,
        "local_version": VERSION,
        "deployed_digest": dep,
        "remote_digest": digest,
        "remote_tag": remote.get("tag") or OFFICIAL_IMAGE,
        "platforms": remote.get("platforms") or "",
    }


def _js_info():
    if not os.path.exists(JS_FILE):
        return None
    st = os.stat(JS_FILE)
    payload = ""
    try:
        payload = open(JS_HASH).read().strip()[:12]
    except Exception:
        pass
    return {
        "file": os.path.basename(JS_FILE),
        "size": _fmt_size(st.st_size),
        "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
        "payload": payload,
    }


def _repo_info():
    out = _sh(["git", "-C", V5_WORK, "log", "-1", "--format=%h|%ci|%s"], 15)
    if not out:
        return None
    h, d, s = (out.split("|") + ["", "", ""])[:3]
    behind = _sh(["git", "-C", V5_WORK, "rev-list", "--count", "HEAD..thesnetsky/v5"], 15)
    return {"commit": h, "date": d[:19], "subject": s[:80], "behind": int(behind) if behind and behind.isdigit() else None}


def _tail_lines(path, needles, limit=3, max_bytes=60000):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            text = f.read().decode("utf-8", "replace")
    except Exception:
        return []
    hits = [ln for ln in text.splitlines() if any(n in ln for n in needles)]
    return hits[-limit:]


def _notify_target():
    try:
        jobs = json.load(open("/root/.hermes/cron/jobs.json"))
        arr = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
        for j in arr:
            if str(j.get("id") or j.get("job_id")) == SYNC_JOB:
                return j.get("deliver") or "—"
    except Exception:
        pass
    return "—"


def _sync_running():
    """精确判断同步脚本是否在跑：pgrep -f 会被「命令行里包含该字符串」的进程误命中"""
    out = _sh(["ps", "-eo", "args"], 8) or ""
    for ln in out.splitlines():
        t = ln.strip()
        if t in (f"bash {SYNC_SCRIPT}", f"/bin/bash {SYNC_SCRIPT}", f"/usr/bin/bash {SYNC_SCRIPT}"):
            return True
    return False


def release_info():
    syncing = _sync_running()
    return {
        "local": _image_local(PANEL_IMAGE),
        "remote": _image_remote(GHCR_CN),
        "js": _js_info(),
        "repo": _repo_info(),
        "sync": {
            "running": syncing,
            "recent": _tail_lines(SYNC_LOG, ["代码更新", "同步完成", "镜像更新"], 4),
            "publish": _tail_lines(PUB_LOG, ["面板", "JS 单文件"], 3),
            "notify": _notify_target(),
            "log": SYNC_LOG,
        },
    }


def start_sync():
    if _sync_running():
        return False
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    subprocess.Popen(["bash", SYNC_SCRIPT], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, env=env)
    return True


def _remote_running():
    if IN_CONTAINER:
        return bool(_CT_UPDATE["running"])
    out = _sh(["ps", "-eo", "args"], 8) or ""
    for ln in out.splitlines():
        t = ln.strip()
        if t in (f"bash {REMOTE_SCRIPT}", f"/bin/bash {REMOTE_SCRIPT}", f"/usr/bin/bash {REMOTE_SCRIPT}",
                 f"bash {REMOTE_SCRIPT} --no-recreate"):
            return True
    return False


CONTAINER_UPDATE_IMAGE = (CONF_D.get("UPDATE_IMAGE") or os.environ.get("UPDATE_IMAGE")
                          or "docker.io/wangxiangya/ms-rewards-v5:5-cn-allinone-docker")
_CT_UPDATE = {"running": False, "log": []}


def _ct_log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    _CT_UPDATE["log"] = (_CT_UPDATE["log"] + [line])[-40:]
    try:
        os.makedirs(os.path.dirname(REMOTE_LOG), exist_ok=True)
        with open(REMOTE_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def build_derived_image(base, tag=DERIVED_IMAGE, timeout=900):
    """把拉下来的上游镜像 + 本镜像自带的面板/运行时补丁重打成一体化镜像。

    上游镜像里的 /opt/panel-app 是上游的面板；容器启动时 entrypoint 会用它覆盖
    /opt/data，所以直接拿上游镜像重建 = 面板修复与 runtime 补丁全丢。
    这里用当前容器的 /opt/panel-app 当构建上下文重打，保持修复。
    返回 (镜像名, 是否构建成功)。"""
    ctx = PANEL_APP if os.path.isdir(PANEL_APP) else BASE
    patch = os.path.join(ctx, "deploy", "patch-runtime.py")
    df = os.path.join(BASE, "tmp", "Dockerfile.derived")
    lines = [f"FROM {base}", "COPY . /opt/panel-app/"]
    if os.path.exists(patch):
        lines.append("RUN python3 /opt/panel-app/deploy/patch-runtime.py /usr/src/microsoft-rewards-script/dist")
    try:
        os.makedirs(os.path.dirname(df), exist_ok=True)
        with open(df, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        log("[update] 写 Dockerfile 失败", e)
        return base, False
    rc, out = sh(f"docker build -t {shlex.quote(tag)} -f {shlex.quote(df)} {shlex.quote(ctx)}", timeout)
    if rc != 0:
        log("[update] 重打一体化镜像失败", (out or "").strip()[-300:])
        return base, False
    return tag, True


def _ct_update_worker(image, recreate):
    try:
        _ct_log(f"拉取镜像 {image}")
        rc, out = sh(f"docker pull {shlex.quote(image)}", 900)
        if rc != 0:
            _ct_log(f"拉取失败（超时或网络不可达，已放弃更新）：{(out or '').strip()[-200:]}")
            return
        _ct_log("拉取完成")
        record_deployed_digest(image)
        if not recreate:
            return
        target, built = build_derived_image(image)
        if built:
            _ct_log(f"已基于新镜像重打 {target}（面板修复已带上）")
        else:
            _ct_log("重打一体化镜像失败，仅拉取（已放弃重建，避免丢失面板修复）")
            return
        res = recreate_in_container(target)
        _ct_log(f"重建：{res.get('out') or res.get('err')}")
    except Exception as e:
        _ct_log(f"更新异常：{e}")
    finally:
        _CT_UPDATE["running"] = False


def start_container_update(no_recreate=False):
    """容器内更新：拉 Docker Hub 上的最新镜像，再按规格重建自己。"""
    if _CT_UPDATE["running"]:
        return False
    if run_state() == "running":
        return None
    _CT_UPDATE["running"] = True
    threading.Thread(target=_ct_update_worker,
                     args=(CONTAINER_UPDATE_IMAGE, not no_recreate),
                     daemon=True).start()
    return True


def start_remote_update(no_recreate=False):
    if IN_CONTAINER:
        # 一体化镜像里没有宿主脚本，直接走「拉镜像 + 自助重建」
        return start_container_update(no_recreate)
    if _remote_running():
        return False
    if run_state() == "running":
        return None
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    args = ["bash", REMOTE_SCRIPT] + (["--no-recreate"] if no_recreate else [])
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, env=env)
    return True


def remote_status():
    lines = []
    try:
        lines = open(REMOTE_LOG, encoding="utf-8", errors="replace").read().splitlines()[-14:]
    except Exception:
        pass
    return {"running": _remote_running(), "log": lines, "tag": REMOTE_TAG, "source": REMOTE_IMG}



# ---------------------------------------------------------------- 系统状态 / 运行历史 / 备份 / JS 重建
RUNS_FILE = os.path.join(BASE, "runs.json")
NOTES_FILE = os.path.join(BASE, "accounts.json")
ALERT_FILE = os.path.join(BASE, "alert-state.json")


def notes_load():
    try:
        d = json.load(open(NOTES_FILE))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def notes_save(d):
    tmp = NOTES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NOTES_FILE)

BACKUP_DIR = os.path.join(BASE, "backups")
JS_LOG = "/root/.hermes/logs/ms-js-build.log"
JS_SCRIPT = os.path.join(BASE, "ql", "build-single-v5.sh")
_runs_lock = threading.Lock()
_cpu_prev = {"t": 0.0, "busy": 0, "total": 0}


def _rd(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return ""


def _cpu_pct():
    try:
        parts = _rd("/proc/stat").splitlines()[0].split()[1:]
        v = [int(x) for x in parts[:8]]
        busy = sum(v[:3]) + v[5] + v[6] + v[7]
        total = sum(v)
        pt, pb, ptt = _cpu_prev["t"], _cpu_prev["busy"], _cpu_prev["total"]
        _cpu_prev.update(t=time.time(), busy=busy, total=total)
        if pt and total > ptt:
            return round(100.0 * (busy - pb) / (total - ptt), 1)
    except Exception:
        pass
    return None


def _temp_c():
    """温度：不同机器传感器路径不一样（x86 走 hwmon、ARM 走 thermal_zone），全部扫一遍。"""
    import glob
    cands = sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")) + \
            sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input"))
    for p in cands:
        t = _rd(p).strip()
        if t.isdigit():
            c = int(t) / 1000.0
            if 1 < c < 130:      # 过滤掉 0 和明显异常的读数
                return round(c, 1)
    return None


def _host_info():
    """这台机器的身份：换机器打开面板时，一眼看出数据来自哪台设备。"""
    osrel = {}
    for ln in _rd("/etc/os-release").splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            osrel[k] = v.strip().strip('"')
    return {
        "name": socket.gethostname(),
        "kernel": platform.release(),
        "os": osrel.get("PRETTY_NAME") or osrel.get("NAME") or "",
        "arch": platform.machine(),
    }


def _fmt_mb(kb):
    return round(kb / 1024.0)


def sys_info():
    mem = {}
    for ln in _rd("/proc/meminfo").splitlines():
        if ":" in ln:
            k, rest = ln.split(":", 1)
            try:
                mem[k.strip()] = int(rest.split()[0])
            except Exception:
                pass
    total_kb = mem.get("MemTotal", 0)
    avail_kb = mem.get("MemAvailable", 0)
    du = {"total": 0, "used": 0, "free": 0, "percent": 0}
    try:
        u = shutil.disk_usage("/")
        du = {"total": round(u.total / 2**30, 1), "used": round(u.used / 2**30, 1),
              "free": round(u.free / 2**30, 1),
              "percent": round(100.0 * u.used / u.total, 1)}
    except Exception:
        pass
    cname = "ms-rewards-api"
    fmt = "{{.State.Status}}|{{.State.StartedAt}}|{{.Config.Image}}|{{.HostConfig.Memory}}"
    raw = _sh(["docker", "inspect", cname, "--format", fmt], 10) or ""
    if not raw:
        # 换机器时容器名可能不是 ms-rewards-api，按镜像名兜底找
        listing = _sh(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Image}}"], 10) or ""
        for line in listing.splitlines():
            n, _, img = line.partition("|")
            if "microsoft-rewards" in img or img.startswith("ms-rewards"):
                cname = n
                raw = _sh(["docker", "inspect", cname, "--format", fmt], 10) or ""
                break
    parts = (raw.split("|") + ["", "", "", ""])[:4]
    cont = {"name": cname, "status": parts[0] or "未运行", "since": parts[1][:19].replace("T", " "),
            "image": parts[2], "memLimit": parts[3] not in ("", "0")}
    up = float((_rd("/proc/uptime").split() or ["0"])[0] or 0)
    return {
        "cpu": {"load1": round(os.getloadavg()[0], 2), "load5": round(os.getloadavg()[1], 2),
                "pct": _cpu_pct(), "cores": os.cpu_count()},
        "mem": {"total": _fmt_mb(total_kb), "used": _fmt_mb(total_kb - avail_kb),
                "avail": _fmt_mb(avail_kb),
                "percent": round(100.0 * (total_kb - avail_kb) / total_kb, 1) if total_kb else 0},
        "disk": du,
        "temp": _temp_c(),
        "uptime": f"{int(up // 86400)}天{int(up % 86400 // 3600)}h",
        "container": cont,
        "host": _host_info(),
        "at": time.strftime("%H:%M:%S"),
    }


def runs_load():
    try:
        data = json.load(open(RUNS_FILE))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def runs_append(rec):
    with _runs_lock:
        data = runs_load()
        data.append(rec)
        data = data[-300:]
        tmp = RUNS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, RUNS_FILE)


def runs_loop():
    """轮询 API 状态，自动记录每次运行（cron 触发和手动触发都能记）。"""
    prev = None
    started = None
    while True:
        try:
            code, body = api_call("GET", "/status", timeout=8)
            st = json.loads(body) if code == 200 else {}
            state = st.get("state")
            if prev != "running" and state == "running":
                started = time.time()
            elif prev == "running" and state != "running" and started:
                last = st.get("lastExit") or {}
                dur = int(time.time() - started)
                try:
                    score = build_summary()[0]
                except Exception:
                    score = None
                runs_append({
                    "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(started)),
                    "dur": dur,
                    "exit": last.get("code"),
                    "state": state,
                    "score": score,
                })
                started = None
            prev = state
        except Exception:
            pass
        time.sleep(15)



RUNHIST = "/root/microsoft-rewards-script/config/run-history.json"


def runs_container(days=3, account=None):
    """从 v5 自己的 run-history.json 读运行记录（含每账号收集分），默认最近 3 天。"""
    import datetime as _dt
    try:
        data = json.load(open(RUNHIST))
        if not isinstance(data, list):
            data = []
    except Exception:
        data = []
    cutoff = time.time() - days * 86400
    rows = []
    for e in data:
        try:
            ts = _dt.datetime.strptime(str(e.get("startedAt"))[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=_dt.timezone.utc).astimezone().timestamp()
        except Exception:
            continue
        if ts < cutoff:
            continue
        run = e.get("run") or {}
        totals = run.get("totals") or {}
        exitinfo = e.get("exit") or {}
        accs = []
        for a in (run.get("accounts") or []):
            accs.append({"email": a.get("email"),
                         "collected": a.get("collectedPoints"),
                         "before": a.get("initialPoints"),
                         "after": a.get("finalPoints")})
        collected = totals.get("collected")
        if account:
            hit = [x for x in accs if (x.get("email") or "").lower() == str(account).lower()]
            if not hit:
                continue
            collected = hit[0].get("collected")
        rows.append({
            "start": time.strftime("%m-%d %H:%M", time.localtime(ts)),
            "ts": ts,
            "dur": round(float(totals.get("runtimeMinutes") or 0)),
            "status": exitinfo.get("status") or run.get("status") or "",
            "code": exitinfo.get("code"),
            "collected": collected,
            "accounts": accs,
        })
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows


def runs_fallback(days=3, account=None):
    cutoff = time.time() - days * 86400
    out = []
    for r in runs_load()[::-1]:
        try:
            ts = time.mktime(time.strptime(r.get("start") + ":00", "%Y-%m-%d %H:%M:%S"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        out.append({"start": r.get("start")[5:], "ts": ts, "dur": r.get("dur"), "status": r.get("state") or "",
                    "code": r.get("exit"), "collected": r.get("score"), "accounts": []})
    return out

def backup_create(note=""):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = "panel-" + time.strftime("%Y%m%d-%H%M%S") + ".zip"
    path = os.path.join(BACKUP_DIR, name)
    files = ["config.json", "env.list", "schedule.json", "proxies.json", "rewards.json", "notify.json"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            if f == "config.json":
                src = CONFIG_JSON
            else:
                src = os.path.join(BASE, f)
            if os.path.exists(src):
                z.write(src, f)
    return {"name": name, "size": _fmt_size(os.path.getsize(path)),
            "note": note, "at": time.strftime("%Y-%m-%d %H:%M")}


def backup_list():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    out = []
    for f in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if f.endswith(".zip"):
            p = os.path.join(BACKUP_DIR, f)
            out.append({"name": f, "size": _fmt_size(os.path.getsize(p)),
                        "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p)))})
    return out[:30]


def backup_restore(name):
    if not re.fullmatch(r"panel-\d{8}-\d{6}\.zip", name or ""):
        return {"error": "非法备份名"}
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.exists(path):
        return {"error": "备份不存在"}
    bak = os.path.join(BASE, "restore-before-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(bak, exist_ok=True)
    for f in ("config.json", "schedule.json", "proxies.json", "rewards.json", "notify.json"):
        src = CONFIG_JSON if f == "config.json" else os.path.join(BASE, f)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(bak, f))
    with zipfile.ZipFile(path) as z:
        for member in z.namelist():
            if ".." in member or member.startswith("/"):
                continue
            if member == "config.json":
                z.extract(member, os.path.dirname(CONFIG_JSON))
            else:
                z.extract(member, BASE)
    return {"ok": True, "restored": name, "before": os.path.basename(bak)}


def _js_running():
    out = _sh(["ps", "-eo", "args"], 8) or ""
    for ln in out.splitlines():
        t = ln.strip()
        if t in (f"bash {JS_SCRIPT}", f"/bin/bash {JS_SCRIPT}", f"/usr/bin/bash {JS_SCRIPT}"):
            return True
    return False


def start_js_build():
    if _js_running():
        return False
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    env["HOME"] = "/root"
    with open(JS_LOG, "w") as f:
        f.write("")
    subprocess.Popen(["bash", JS_SCRIPT], stdout=open(JS_LOG, "a"), stderr=subprocess.STDOUT,
                     start_new_session=True, env=env, cwd=os.path.dirname(JS_SCRIPT))
    return True


def set_account_secret(idx, password=None, totp=None):
    idx = int(idx)
    if not any(a["index"] == idx for a in env_accounts()):
        return {"error": f"账号 {idx} 不存在"}
    lines = env_lines()
    def put(key, val):
        nonlocal lines
        lines = [ln for ln in lines if not re.match(rf"^ACCOUNT_{idx}_{key}=", ln)]
        if val:
            lines.append(f"ACCOUNT_{idx}_{key}={val}")
    if password is not None:
        put("PASSWORD", password)
    if totp is not None:
        put("TOTP_SECRET", totp.replace(" ", "").upper())
    _backup_env()
    _write_env(lines)
    return {"ok": True, "index": idx, "rebuild": run_rebuild()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30          # 单连接读写超时，防 slowloris 占线程

    def log_message(self, fmt, *a):
        pass

    def handle_one_request(self):
        # 手机/浏览器随手关页面会 reset 连接，别让 traceback 刷满 journal
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    # --- helpers ---
    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, rel):
        root = os.path.realpath(BASE)
        path = os.path.realpath(os.path.join(root, rel.lstrip("/")))
        # 只允许两种目标：BASE/index.html 与 BASE/static/ 下的静态资源。
        # 仅做「在根目录内」判断不够——panel.conf / notify.json / runlog.seen 都在根目录里，
        # /static/../panel.conf 会直接读到密钥。
        static_dir = os.path.join(root, "static")
        allowed = path == os.path.join(root, "index.html") or path.startswith(static_dir + os.sep)
        ext = os.path.splitext(path)[1].lower()
        if not allowed or ext not in MIME or not os.path.isfile(path):
            self.send_json(404, {"error": "not found"})
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        # 面板更新很勤：index.html 必须 no-store，否则手机上一直加载旧版 UI（版本号显示上一版就是这个原因）
        if ext == ".html":
            self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        return check_cookie(self.headers.get("Cookie"))

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n > 1_048_576:          # 面板最大 1MB，别被超大 body 拖死线程
            return b""
        return self.rfile.read(n) if n else b""

    # --- routes ---
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path

        if p in ("/", "/index.html"):
            return self.send_file("index.html")
        if p.startswith("/static/"):
            return self.send_file(p)

        if p == "/login":
            return self.send_file("index.html")

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/proxies":
            lst = proxies_all()
            accs = env_accounts()
            binds = {}
            for a in accs:
                if not a.get("proxy"):
                    continue
                hit = next((x for x in lst
                            if x["host"] == a["proxy"]["host"] and str(x["port"]) == str(a["proxy"]["port"])
                            and x["type"] == a["proxy"]["type"]), None)
                binds[str(a["index"])] = hit["id"] if hit else "__unmanaged__"
            return self.send_json(200, {"proxies": [_proxy_public(x) for x in lst],
                                        "accounts": accs, "bindings": binds})

        if p == "/panel/rewards":
            qs = parse_qs(u.query)
            idx = int((qs.get("account") or ["1"])[0])
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            return self.send_json(200, {"email": email, "account": idx, "data": rewards_run(email)})

        if p == "/panel/rewards/config":
            return self.send_json(200, rewards_conf())

        if p == "/panel/update/remote/status":
            return self.send_json(200, remote_status())

        if p == "/panel/update/status":
            return self.send_json(200, update_status())

        if p == "/panel/self-update/status":
            return self.send_json(200, self_update_status())

        if p == "/panel/schedule":
            d = load_json(SCHED, {"enabled": False, "cron": "0 7 * * *"})
            if isinstance(d, dict):
                # 回显必须取「真实生效」的调度（crontab/env.list），否则保存后刷新还是旧值
                st = cron_state()
                d["cron"] = st["cron"]
                d["cronOn"] = st["on"]
                d["enabled"] = st["on"]
            return self.send_json(200, d)

        if p == "/panel/version":
            return self.send_json(200, {"version": VERSION, "build": BUILD_DATE,
                                        "docker": docker_ok(),
                                        "cron": os.environ.get("CRON_SCHEDULE", ""),
                                        "cronOn": os.environ.get("DISABLE_SCHEDULE", "0") not in ("1", "true", "yes"),
                                        "schedule": load_json(SCHED, {})})

        if p == "/panel/system":
            try:
                return self.send_json(200, sys_info())
            except Exception as e:
                return self.send_json(500, {"error": f"读取系统状态失败: {e}"})

        if p == "/panel/runs":
            q = parse_qs(u.query)
            try:
                days = int((q.get("days") or ["3"])[0])
            except Exception:
                days = 3
            days = max(1, min(days, 30))
            account = (q.get("account") or [""])[0].strip() or None
            rows = runs_container(days, account)
            if not rows:
                rows = runs_fallback(days, account)
            return self.send_json(200, {"runs": rows, "days": days, "account": account})

        if p == "/panel/backup/list":
            return self.send_json(200, {"backups": backup_list()})

        if p == "/panel/backup/download":
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not re.fullmatch(r"panel-\d{8}-\d{6}\.zip", name):
                return self.send_json(400, {"error": "非法备份名"})
            path = os.path.join(BACKUP_DIR, name)
            if not os.path.exists(path):
                return self.send_json(404, {"error": "备份不存在"})
            data = open(path, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if p == "/panel/release/rebuild-js/status":
            lines = []
            try:
                lines = open(JS_LOG, encoding="utf-8", errors="replace").read().splitlines()[-12:]
            except Exception:
                pass
            return self.send_json(200, {"running": _js_running(), "log": lines})

        if p == "/panel/update/badge":
            try:
                return self.send_json(200, update_badge())
            except Exception as e:
                return self.send_json(200, {"checking": False, "has_update": False, "error": str(e)})

        if p == "/panel/release":
            try:
                return self.send_json(200, release_info())
            except Exception as e:
                return self.send_json(500, {"error": f"读取发布信息失败: {e}"})

        if p == "/panel/config":
            try:
                return self.send_json(200, {"config": config_redacted(config_read()), "path": CONFIG_JSON})
            except Exception as e:
                return self.send_json(500, {"error": f"读取 config.json 失败: {e}"})

        if p == "/panel/clusters":
            return self.send_json(200, {"clusters": int(get_env_key("CONFIG_CLUSTERS", "1") or 1),
                                        "accounts": len(env_accounts())})

        if p == "/panel/notify":
            import notify as notifymod
            safe = notifymod.load()
            # 不回传密码类字段的明文
            out = {"events": safe.get("events"), "channels": []}
            for ch in safe.get("channels", []):
                meta = notifymod.TYPES.get(ch.get("type"), {})
                secret_keys = {f[0] for f in meta.get("fields", []) if len(f) > 4 and f[4]}
                cfg = {}
                for k, v in (ch.get("config") or {}).items():
                    cfg[k] = ("******" if (k in secret_keys and v) else v)
                out["channels"].append({"id": ch.get("id"), "type": ch.get("type"),
                                        "name": ch.get("name"), "enabled": ch.get("enabled", True),
                                        "config": cfg})
            out["types"] = {k: {"label": v["label"], "hint": v["hint"], "fields": v["fields"]}
                            for k, v in notifymod.TYPES.items()}
            return self.send_json(200, out)

        if p == "/panel/accounts":
            # API 的账号运行状态是内存态，容器重建后就归零（累计积分/连续成功全变 0）。
            # 这里用面板自己落盘的统计补齐「累计余额 / 今日 / 近7日」，前端不再依赖内存态。
            accs = env_accounts()
            try:
                import stats as statsmod
                data = statsmod.build(7)
                days = data.get("days") or []
                today = days[-1].get("accounts", {}) if days else {}
                per = {}
                for d in days:
                    for name, v in (d.get("accounts") or {}).items():
                        k = str(name).split("@")[0]
                        e = per.setdefault(k, {"d7": 0, "balance": None})
                        e["d7"] += int(v.get("total") or 0)
                        if v.get("balance") is not None:
                            e["balance"] = v["balance"]
                today_norm = {str(k).split("@")[0]: v for k, v in (today or {}).items()}
                rh = run_history_today()
                for a in accs:
                    key = str(a.get("email") or "").split("@")[0]
                    info = per.get(key) or {}
                    a["balance"] = info.get("balance")
                    a["todayPoints"] = int((today_norm.get(key) or {}).get("total") or 0)
                    a["points7d"] = info.get("d7", 0)
                    # run-history.json 是权威汇总：容器重建/日志被冲后依然准确，优先覆盖
                    h = rh.get(key) or {}
                    if h.get("balance") is not None:
                        a["balance"] = h["balance"]
                    if h.get("today") is not None:
                        a["todayPoints"] = max(int(a.get("todayPoints") or 0), int(h["today"]))
                    if h.get("status"):
                        a["lastStatus"] = h["status"]
                    if h.get("lastRunAt"):
                        a["lastRunAt"] = h["lastRunAt"]
            except Exception as e:
                log("[panel] 账号统计补全失败", e)
            _notes = notes_load()
            for a in accs:
                a["note"] = _notes.get(str(a.get("index")), "")
            return self.send_json(200, {"accounts": accs, "state": run_state()})

        if p == "/panel/stats":
            import stats as statsmod
            data = statsmod.refresh(14)
            try:
                n = int((parse_qs(u.query).get("days") or ["7"])[0])
            except Exception:
                n = 7
            n = max(1, min(14, n))
            return self.send_json(200, {
                "generatedAt": data["generatedAt"],
                "days": data["days"][-n:],
                "categories": data["categories"],
                "accounts": data["accounts"],
            })

        if p.startswith("/api/"):
            target = p[4:] or "/"
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            qs = ("?" + u.query) if u.query else ""
            code, body = api_call("GET", target + qs, timeout=30)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        body = self.read_body()

        if p == "/login":
            ip = self.client_address[0]
            n, until = _login_state(ip)
            if until and time.time() < until:
                return self.send_json(429, {"ok": False, "error": f"尝试过多，请 {int((until - time.time()) / 60) + 1} 分钟后再试"})
            try:
                data = json.loads(body or b"{}")
            except Exception:
                data = {}
            if hmac.compare_digest(str(data.get("password", "")), PASSWORD):
                _login_ok(ip)
                self.send_response(200)
                self.send_header("Set-Cookie", make_cookie())
                payload = b'{"ok":true}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                fails, lock_until = _login_fail(ip)
                if lock_until and time.time() < lock_until:
                    log(f"[login] {ip} 连续失败 {fails} 次，锁定 {LOGIN_LOCK_SEC}s")
                time.sleep(0.6)
                self.send_json(401, {"ok": False, "error": "密码错误"})
            return

        if p == "/logout":
            self.send_response(200)
            self.send_header("Set-Cookie", f"{COOKIE_NAME}=; Path=/; Max-Age=0")
            payload = b'{"ok":true}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/config":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            # 允许两种：{patch:{...}} 增量，或直接给完整对象
            patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else payload
            res = config_patch(patch)
            if res.get("error"):
                return self.send_json(400, res)
            return self.send_json(200, res)

        if p == "/panel/clusters":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再改并发"})
            try:
                n = set_clusters(int(payload.get("clusters") or 1))
            except Exception:
                return self.send_json(400, {"error": "并发数需要是 1–4"})
            return self.send_json(200, {"ok": True, "clusters": n, "rebuild": run_rebuild()})

        if p == "/panel/run":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            acc = payload.get("account")
            body_obj = {"accountIndex": int(acc)} if acc else {}
            code, resp = api_call("POST", "/start", body_obj, timeout=30)
            if code not in (200, 202):
                msg = "启动失败"
                if isinstance(resp, dict):
                    msg = resp.get("error") or msg
                elif isinstance(resp, (bytes, bytearray)):
                    msg = resp.decode("utf-8", "replace").strip()[:200] or msg
                return self.send_json(code if isinstance(code, int) and code >= 400 else 502,
                                      {"ok": False, "error": msg})
            return self.send_json(200, {"ok": True, "account": acc or "all",
                                        "message": "已启动" + (f"（账号 {acc}）" if acc else "（全部账号）")})

        if p == "/panel/version":
            return self.send_json(200, {"version": VERSION, "build": BUILD_DATE,
                                        "docker": docker_ok(),
                                        "cron": os.environ.get("CRON_SCHEDULE", ""),
                                        "cronOn": os.environ.get("DISABLE_SCHEDULE", "0") not in ("1", "true", "yes"),
                                        "schedule": load_json(SCHED, {})})

        if p == "/panel/backup":
            try:
                return self.send_json(200, backup_create("手动备份"))
            except Exception as e:
                return self.send_json(500, {"error": f"备份失败: {e}"})

        if p == "/panel/backup/restore":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务运行中，先停下再恢复配置"})
            res = backup_restore(str(_pl.get("name") or ""))
            if res.get("error"):
                return self.send_json(400, res)
            return self.send_json(200, {"ok": True, "note": "已恢复文件；env.list 变更需重建容器才生效", **res})

        if p == "/panel/release/rebuild-js":
            ok = start_js_build()
            return self.send_json(202 if ok else 409,
                                  {"ok": ok, "message": "已开始重建 JS 单文件" if ok else "已在重建中"})

        if p == "/panel/accounts/note":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            idx = str(int(_pl.get("index") or 0))
            if not any(str(a["index"]) == idx for a in env_accounts()):
                return self.send_json(400, {"error": f"账号 {idx} 不存在"})
            note = str(_pl.get("note") or "").strip()[:40]
            d = notes_load()
            if note:
                d[idx] = note
            else:
                d.pop(idx, None)
            notes_save(d)
            return self.send_json(200, {"ok": True, "index": int(idx), "note": note})

        if p == "/panel/accounts/secret":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务运行中，先停下再改账号密码"})
            res = set_account_secret(_pl.get("index") or 0, _pl.get("password"), _pl.get("totp"))
            if res.get("error"):
                return self.send_json(400, res)
            return self.send_json(200, res)

        if p == "/panel/release/sync":
            if run_state() == "running":
                return self.send_json(409, {"ok": False, "error": "积分任务正在运行，先停下再同步，避免重建镜像时打断"})
            started = start_sync()
            return self.send_json(202 if started else 409,
                                  {"ok": started, "message": "已开始检查上游并同步" if started else "同步任务已在运行"})

        if p == "/panel/proxies":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            res = add_proxy(payload)
            if res.get("error"):
                return self.send_json(400, res)
            if payload.get("test"):
                res["test"] = test_proxy(next(x for x in proxies_all() if x["id"] == res["proxy"]["id"]))
            return self.send_json(200, res)

        if p == "/panel/proxies/delete":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            res = del_proxy(str(payload.get("id", "")))
            if res.get("error"):
                return self.send_json(400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if p == "/panel/proxies/test":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            pid = str(payload.get("id", ""))
            if pid:
                tgt = next((x for x in proxies_all() if x["id"] == pid), None)
            else:
                tgt = {"type": payload.get("type", "http"), "host": payload.get("host"),
                       "port": payload.get("port"), "username": payload.get("username", ""),
                       "password": payload.get("password", "")}
            if not tgt or not tgt.get("host"):
                return self.send_json(400, {"error": "缺少代理地址"})
            return self.send_json(200, test_proxy(tgt))

        if p == "/panel/accounts/proxy":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            idx = int(payload.get("account") or 0)
            pid = str(payload.get("proxyId") or "")
            if not idx:
                return self.send_json(400, {"error": "缺少 account"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再改代理"})
            if pid and pid != "none":
                tgt = next((x for x in proxies_all() if x["id"] == pid), None)
                if not tgt:
                    return self.send_json(404, {"error": "代理不存在"})
                set_account_proxy(idx, tgt)
                bound = _proxy_public(tgt)
            else:
                set_account_proxy(idx, None)
                bound = None
            return self.send_json(200, {"ok": True, "account": idx, "proxy": bound, "rebuild": run_rebuild()})

        if p == "/panel/rewards/claim":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            idx = int(payload.get("account") or 1)
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            return self.send_json(200, {"email": email, "data": rewards_run(email, claim=True, use_cache=False)})

        if p == "/panel/rewards/config":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cfg = rewards_conf()
            if "autoClaim" in payload:
                cfg["autoClaim"] = bool(payload.get("autoClaim"))
            if str(payload.get("cron") or "").strip():
                if len(str(payload["cron"]).split()) != 5:
                    return self.send_json(400, {"error": "cron 需要 5 段，例如 10 9 * * *"})
                cfg["cron"] = str(payload["cron"]).strip()
            save_json(os.path.join(BASE, "rewards.json"), cfg)
            return self.send_json(200, cfg)

        if p == "/panel/self-update":
            ok, msg = start_self_update()
            return self.send_json(200 if ok else 409, {"ok": ok, "message": msg})

        if p == "/panel/self-restart":
            ok, msg = start_self_restart()
            return self.send_json(200, {"ok": ok, "message": msg})

        if p == "/panel/update":
            if IN_CONTAINER:
                rc = start_container_update()
                if rc is None:
                    return self.send_json(409, {"ok": False, "error": "积分任务正在运行，先停下再更新"})
                return self.send_json(202 if rc else 409,
                                      {"ok": rc, "message": "已开始拉取新镜像" if rc else "更新进行中",
                                       "image": CONTAINER_UPDATE_IMAGE})
            ok, msg = start_update()
            return self.send_json(200 if ok else 409, {"ok": ok, "message": msg, "status": update_status()})

        if p == "/panel/update/remote":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                _pl = {}
            rc = start_remote_update(no_recreate=bool(_pl.get("pullOnly")))
            if rc is None:
                return self.send_json(409, {"ok": False, "error": "积分任务正在运行，先停下再重建"})
            return self.send_json(202 if rc else 409,
                                  {"ok": rc, "message": "已开始拉取远端镜像" if rc else "已在拉取中"})

        if p == "/panel/update/check":
            # 只检查：拉一下官方镜像，比对 digest 是否比本地派生镜像新
            rc, out = sh(f"docker pull -q {BASE_IMAGE}", timeout=900)
            if rc != 0:
                return self.send_json(502, {"ok": False, "error": "拉取官方镜像失败（网络？）", "detail": out.strip()[-300:]})
            cur = _img_digest(DERIVED_IMAGE)
            new = _img_digest(BASE_IMAGE)
            base_created = _img_created(BASE_IMAGE)
            return self.send_json(200, {
                "ok": True,
                "baseDigest": new[:19], "derivedDigest": cur[:19],
                "baseCreated": base_created,
                "note": "派生镜像是本地重建的，digest 与官方不同，仅作参考；点「立即更新」会重新打补丁+瘦身并重建容器",
            })

        if p == "/panel/notify/test":
            import notify as notifymod
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cid = payload.get("id")
            results = notifymod.broadcast("🔔 微软积分 · 测试推送", "这是一条来自控制台的测试推送。\n如果收到说明渠道配置可用。",
                                          only=[cid] if cid else None)
            if not results:
                return self.send_json(400, {"error": "没有启用的渠道"})
            return self.send_json(200, {"results": results})

        if p == "/panel/accounts":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再加账号"})
            res = add_account(payload)
            if res.get("error"):
                return self.send_json(400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if p.startswith("/api/"):
            target = p[4:] or "/"
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            try:
                payload = json.loads(body) if body else {}
            except Exception:
                payload = {}
            code, resp = api_call("POST", target, payload, timeout=120)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        return self.send_json(404, {"error": "not found"})

    def do_PUT(self):
        self._write("PUT")

    def do_PATCH(self):
        self._write("PATCH")

    def do_DELETE(self):
        self._write("DELETE")

    def _write(self, method):
        u = urlparse(self.path)
        p = u.path
        body = self.read_body()

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/schedule" and method == "PUT":
            try:
                data = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cron = str(data.get("cron", "")).strip()
            if cron and len(cron.split()) != 5:
                return self.send_json(400, {"error": "cron 需要 5 段，例如 0 7 * * *"})
            cfg = load_json(SCHED, {})
            cfg["enabled"] = bool(data.get("enabled"))
            cfg["cron"] = cron or "0 7 * * *"
            if isinstance(data.get("accounts"), dict):
                clean = {}
                for k, v in data["accounts"].items():
                    if not isinstance(v, dict):
                        continue
                    c = str(v.get("cron") or "").strip()
                    if c and len(c.split()) != 5:
                        return self.send_json(400, {"error": f"账号 {k} 的 cron 需要 5 段"})
                    clean[str(int(k))] = {"enabled": bool(v.get("enabled")), "cron": c}
                cfg["accounts"] = clean
            save_json(SCHED, cfg)
            if IN_CONTAINER:
                # 单一调度：面板这份表单直接写容器的 CRON_SCHEDULE，改完自重建，
                # 从此全局只有「容器 cron」一个定时器（面板自身的定时线程永久停用）。
                set_env_key("CRON_SCHEDULE", cfg["cron"])
                set_env_key("DISABLE_SCHEDULE", "0" if cfg["enabled"] else "1")
                # 进程内环境同步，保证同一个进程后续 GET 立刻看到新值
                os.environ["CRON_SCHEDULE"] = cfg["cron"]
                os.environ["DISABLE_SCHEDULE"] = "0" if cfg["enabled"] else "1"
                # 先直接在容器内落 crontab（无 docker CLI 的裸一体化镜像靠这条立即生效）
                # 只改计划不需要重建容器：写 crontab 立即生效，同时落 schedule.json，
                # 下一次重建（如更新镜像）时由 recreate_in_container 把 CRON_SCHEDULE 带回去。
                local = apply_cron_local(cfg["cron"], cfg["enabled"])
                if local.get("ok"):
                    return self.send_json(200, {"ok": True, "schedule": cfg, "applied": local,
                                                "message": "已写入容器 crontab 并立即生效（无需重建容器）"})
                res = recreate_in_container(PANEL_IMAGE)
                msg = ("crontab 写入失败，已重建容器（按 CRON_SCHEDULE 生效）" if res.get("code") == 0
                       else "写入容器 crontab 失败：" + str(local.get("err") or res.get("err") or "未知"))
                return self.send_json(200, {"ok": True, "schedule": cfg, "rebuild": res,
                                            "applied": local, "message": msg})
            return self.send_json(200, {"ok": True, "schedule": cfg})

        if p == "/panel/notify" and method == "PUT":
            import notify as notifymod
            try:
                data = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            old = notifymod.load()
            old_by_id = {c.get("id"): c for c in old.get("channels", [])}
            channels = []
            for ch in (data.get("channels") or []):
                t = ch.get("type")
                if t not in notifymod.TYPES:
                    return self.send_json(400, {"error": f"未知渠道类型 {t}"})
                conf = ch.get("config") or {}
                # ****** 表示沿用旧值
                prev_conf = (old_by_id.get(ch.get("id")) or {}).get("config") or {}
                for k, v in list(conf.items()):
                    if v == "******":
                        conf[k] = prev_conf.get(k, "")
                for f in notifymod.TYPES[t]["fields"]:
                    if f[2] and not str(conf.get(f[0], "")).strip():
                        return self.send_json(400, {"error": f"{notifymod.TYPES[t]['label']} 缺少 {f[1]}"})
                channels.append({"id": ch.get("id") or str(int(time.time() * 1000)),
                                 "type": t, "name": ch.get("name") or notifymod.TYPES[t]["label"],
                                 "enabled": bool(ch.get("enabled", True)), "config": conf})
            notifymod.save({"events": data.get("events") or old.get("events"), "channels": channels})
            return self.send_json(200, {"ok": True, "count": len(channels)})

        if p == "/panel/accounts" and method == "DELETE":
            qs = parse_qs(u.query)
            try:
                idx = int((qs.get("index") or ["0"])[0])
            except Exception:
                return self.send_json(400, {"error": "index 参数错误"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再删账号"})
            res = remove_account(idx)
            if res.get("error"):
                return self.send_json(400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if method == "DELETE" and p.startswith("/api/sessions/"):
            # v5 的会话删除是「按账号整删」（桌面+移动一起），没有按平台的删除接口；
            # 前端仍可能带 ?platform=xxx，这里丢掉该参数并统一走整号删除。
            email = unquote(p[len("/api/sessions/"):]).strip()
            if not email:
                return self.send_json(400, {"error": "缺少邮箱"})
            code, resp = api_call("DELETE", "/sessions/" + quote(email, safe=""), None, timeout=30)
            try:
                data = json.loads(resp) if resp else {}
            except Exception:
                data = {"raw": resp.decode("utf-8", "replace") if isinstance(resp, bytes) else str(resp)}
            if code < 400 and isinstance(data, dict):
                data["note"] = "v5 按账号整删：该号的桌面与移动会话都已清除"
            out = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if p.startswith("/api/"):
            target = p[4:] + (("?" + u.query) if u.query else "")
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            payload = None
            if body:
                try:
                    payload = json.loads(body)
                except Exception:
                    payload = {}
            code, resp = api_call(method, target, payload, timeout=120)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        return self.send_json(404, {"error": "not found"})


def _rotate_runlog(max_bytes=20 * 1024 * 1024, keep_lines=50000):
    """runlog.jsonl 无上限增长会拖慢统计解析，超阈值时只保留最近 keep_lines 行。"""
    try:
        if not os.path.exists(RUNLOG) or os.path.getsize(RUNLOG) < max_bytes:
            return
        with open(RUNLOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        with open(RUNLOG, "w", encoding="utf-8") as f:
            f.writelines(lines[-keep_lines:])
        log(f"[collector] runlog 已裁剪：{len(lines)} → {min(len(lines), keep_lines)} 行")
    except Exception as e:
        log("[collector] runlog 裁剪失败", e)


def main():
    _rotate_runlog()
    if not os.path.exists(SCHED):
        save_json(SCHED, {"enabled": True, "cron": "0 7 * * *"})
    _apply_saved_schedule()
    # 首次部署（或清过数据）时把当前上游摘要登记为基线，否则「有新版本」永远不会亮
    if IN_CONTAINER and not deployed_image_digest():
        threading.Thread(target=lambda: record_deployed_digest(), daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=account_sched_loop, daemon=True).start()
    threading.Thread(target=rewards_loop, daemon=True).start()
    threading.Thread(target=runs_loop, daemon=True).start()
    threading.Thread(target=collector_loop, daemon=True).start()
    threading.Thread(target=notify_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.timeout = 30          # 慢连接（slowloris）超时断开
    log(f"面板已启动 http://0.0.0.0:{PORT}  → {API_BASE}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
