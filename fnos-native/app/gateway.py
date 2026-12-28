#!/usr/bin/env python3
"""agentbrowser-native 网关（纯 L4 字节透传 + 空闲休眠/按需唤醒）。

监听 unix socket app.sock，把连接原样转发给内部 Selkies 服务 127.0.0.1:<port>。

为什么用纯 L4：飞牛 nginx 已按前缀 /app/agentbrowser-native/ 路由到本 socket，
Selkies 侧 SUBFOLDER 也设成同前缀，后端自己认这个前缀。网关只需把字节双向搬运，
HTTP 静态、WebSocket 升级、chunked、keep-alive 全部天然支持，不再做 HTTP 解析。

空闲休眠（降低空载内存）：本进程常驻（内存极小）。当连续 idle 秒“没有任何真实使用”（无用户操作、
无 AI 操作，见下）时，调用外部控制脚本（cmd/main suspend）停掉 selkies+chromium 运行时（占内存大头），
但网关照常监听，应用对外仍“在线”。一旦有新连接：若后端 38200 未就绪，先调用 cmd/main wake 拉起运行时再转发。
（注：这里不再用“连接是否还开着”当活跃——那样页面开着不操作也永不睡；改为按真实输入/流量判活跃。）

AI / 自动化走 Chromium 的远程调试端口（9222，不经本网关）；用户观看走 Selkies 串流端口（38200）。
「是否有真实使用」分两类：
  - **用户在用 = 有“活着的”观看连接**（Selkies 串流连接开着，且最近 STALE_CONN 秒内有入站字节）。只要连着就当他要用，**不管手有没有动都不休眠**。用“最近有入站字节”而非“连接存在”来判，是为了排掉手机息屏/断网/浏览器崩溃留下的**半开僵尸连接**（真客户端每 ~10s 有看门狗心跳，僵尸连接完全静默 → 超 STALE_CONN 秒不算在用，不会导致永不休眠）。
  - **AI 在用 = 9222 上有真实的 CDP 流量**（AF_PACKET 嗅探；同样不能用“连接在不在”，因为客户端会残留空闲连接）。
  两者都没有、且连续 idle 秒后才休眠。所以：**连接关掉（或变僵尸静默）就按 idle 计时休眠**——哪怕 Chromium 里还开着一个视频页面（没人连、没人看，就该睡）。

只用标准库，无第三方依赖。
"""
import argparse
import asyncio
import collections
import logging
import os
import signal
import socket
import struct
import threading
import time

logging.basicConfig(level=logging.INFO, format="[gateway] %(message)s")
log = logging.getLogger("gateway")

BACKEND_HOST = "127.0.0.1"
BACKEND_PORT = 38200

# 手机端外壳页：顶层文档(/app/agentbrowser-native/)由网关直接返回带安全区的 wrapper.html，
# 再用 iframe 内嵌 selkies；其余请求（含改成 /selkies/ 子树的）经路径重写后原样透传给后端。
# 目的：解决飞牛 App 内嵌 webview 里“画面被顶栏/底栏遮挡、桌面分辨率不符手机、显示不全”的问题。
PREFIX = b"/app/agentbrowser-native"   # 仅网关内部用于区分“顶层外壳页 vs 内嵌串流”，运行时会用 --prefix 覆盖
WRAPPER_BYTES = b""                    # 外壳页 HTML 字节（main 里从 app/wrapper.html 读入）
WRAPPER_DISABLED = False               # True 时退回纯透传（兼容旧行为）

# 注入到 selkies 页面(<head> 后)的脚本：强制开启“单指滑动=滚动”。
# iOS 的 Chrome/部分 WebView 会拦截外壳页写 localStorage，导致单指滚动开关没生效；
# 这里直接在 selkies 页面里轮询 window.webrtcInput 调 setTouchScrollMode(true)，绕开存储限制。
IOS_TOUCH_SHIM = (
    b"<script>/*ab-ios-touch-scroll*/(function(){"
    b"function on(){try{var w=window.webrtcInput;if(w&&typeof w.setTouchScrollMode==='function'){w.setTouchScrollMode(true);return true;}}catch(e){}return false;}"
    b"try{var ve=(location.origin+location.pathname).replace(/[^a-zA-Z0-9._-]/g,'_');localStorage.setItem(ve+'_touch_scroll','true');}catch(e){}"
    b"var n=0,t=setInterval(function(){if(on()||++n>160)clearInterval(t);},250);"
    b"document.addEventListener('DOMContentLoaded',function(){on();setTimeout(on,500);setTimeout(on,1500);setTimeout(on,3000);});"
    b"})();</script>"
)


WAKE_TIMEOUT = 110      # 唤醒最长等待（覆盖 ~20s 冷启动 + 余量）
TICK = 10               # 空闲检查周期（秒）

CDP_PORT = 9222         # Chromium 远程调试端口（AI/自动化走这条，不经网关）
VIEW_PORT = 38200       # Selkies 观看串流端口（用户看的画面/输入走这条）
ACTIVE_WINDOW = 20.0    # 探测窗口：最近多少秒内的“真实使用”字节用于判断此刻是否有人在操作
CDP_ACTIVE_BYTES = 150  # 窗口内 CDP 负载超过此值 = AI 在操作（空闲心跳 ~64B/20s；慢速 eval ~360B/20s）
VIEW_ACTIVE_BYTES = 150 # 窗口内观看上行输入超过此值 = 用户在操作（鼠标/键盘；空闲 ~0）。注：下行(视频)不计，看视频不算操作
STALE_CONN = 45.0       # 连接超过这么多秒没任何入站字节 = 半开僵尸连接（真客户端每 ~10s 有看门狗心跳，不会超 45s）


def _tcp_payload(data, ports):
    """从 AF_PACKET 的 lo 帧解析 IPv4/TCP。命中 ports 之一则返回 (payload_bytes, dport)；否则 None。"""
    off = 14
    if len(data) < off + 20:
        return None
    if data[off] >> 4 != 4:
        return None
    ihl = (data[off] & 0x0f) * 4
    if data[off + 9] != 6:
        return None
    total_len = struct.unpack("!H", data[off + 2:off + 4])[0]
    tcp = off + ihl
    if len(data) < tcp + 20:
        return None
    sport, dport = struct.unpack("!HH", data[tcp:tcp + 4])
    if sport not in ports and dport not in ports:
        return None
    tcp_hlen = (data[tcp + 12] >> 4) * 4
    payload = total_len - ihl - tcp_hlen
    return (payload if payload > 0 else 0), dport


class CdpSniffer(threading.Thread):
    """后台线程：监听 lo 上 CDP_PORT(9222) 与 VIEW_PORT(38200) 的负载字节。

    samples 记录 (ts, kind, bytes)：kind = 'cdp'（AI 操作）或 'up'（观看端上行输入=用户在操作）。
    观看端下行（服务器→客户端，视频/画面）不计入活跃，避免“看视频时永远不休眠”。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples = collections.deque()   # (ts, kind, bytes)
        self._lk = threading.Lock()
        self._stop = False

    def run(self):
        import socket as _socket
        try:
            s = _socket.socket(_socket.AF_PACKET, _socket.SOCK_RAW, _socket.ntohs(0x0003))
            s.bind(("lo", 0))
            s.settimeout(0.3)
        except Exception as e:
            log.warning("activity sniffer disabled (need root/AF_PACKET): %s", e)
            return
        log.info("activity sniffer on lo:%d,%d (window=%.0fs, cdp=%dB, view_up=%dB)",
                 CDP_PORT, VIEW_PORT, ACTIVE_WINDOW, CDP_ACTIVE_BYTES, VIEW_ACTIVE_BYTES)
        ports = (CDP_PORT, VIEW_PORT)
        while not self._stop:
            try:
                data = s.recv(65535)
            except _socket.timeout:
                continue
            except Exception:
                break
            r = _tcp_payload(data, ports)
            if r is None:
                continue
            payload, dport = r
            if payload <= 0:
                continue
            now = time.monotonic()
            with self._lk:
                if dport == CDP_PORT:
                    self.samples.append((now, "cdp", payload))
                elif dport == VIEW_PORT:
                    # 客户端→服务器 = 用户输入；上行小、下行大，故按方向区分
                    self.samples.append((now, "up", payload))
                cutoff = now - max(ACTIVE_WINDOW, 10) - 5
                while self.samples and self.samples[0][0] < cutoff:
                    self.samples.popleft()
        try:
            s.close()
        except Exception:
            pass

    def recent(self, kind, window=None):
        window = ACTIVE_WINDOW if window is None else window
        now = time.monotonic()
        tot = 0
        with self._lk:
            for ts, k, b in self.samples:
                if k == kind and now - ts <= window:
                    tot += b
        return tot

    def stop(self):
        self._stop = True


_sniffer = None


def cdp_active():
    """AI 是否在操作（最近 ACTIVE_WINDOW 秒内有 CDP 负载）。"""
    return _sniffer is not None and _sniffer.recent("cdp", ACTIVE_WINDOW) > CDP_ACTIVE_BYTES


async def relay(src_reader, dst_writer):
    try:
        while True:
            data = await src_reader.read(131072)
            if not data:
                break
            dst_writer.write(data)
            await dst_writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError, OSError):
        pass
    finally:
        try:
            dst_writer.close()
        except Exception:
            pass


class Hub:
    def __init__(self, ctl, idle_seconds, idle_file=""):
        self.ctl = ctl
        self.idle_seconds = idle_seconds
        self.idle_file = idle_file
        self.active = 0
        self.idle_since = time.monotonic()
        self.suspended = False
        self._lock = asyncio.Lock()
        # 每条连接的“最近入站字节时刻”；用于区分“真连接着(有看门狗心跳)”与“半开僵尸连接(静默不动)”。
        self.conn_last_rx = {}   # cid -> monotonic()

    def live_conns(self):
        """还活着的观看连接数：最近 STALE_CONN 秒内收到过入站字节（真实观看端每 ~10s 有看门狗心跳）。
        手机息屏/断网/浏览器崩溃留下的半开僵尸连接不会再有任何入站字节，静默超过 STALE_CONN 后不再计为在用。"""
        now = time.monotonic()
        return sum(1 for t in self.conn_last_rx.values() if now - t <= STALE_CONN)

    async def run_ctl(self, action):
        if not self.ctl or not os.path.exists(self.ctl):
            log.warning("ctl script missing: %r", self.ctl)
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/bash", self.ctl, action,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=dict(os.environ),
            )
            rc = await proc.wait()
            log.info("ctl %s -> rc=%s", action, rc)
            return rc == 0
        except Exception as e:
            log.warning("ctl %s failed: %s", action, e)
            return False

    async def backend_ok(self):
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection(BACKEND_HOST, BACKEND_PORT), 3)
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False

    async def ensure_awake(self):
        if await self.backend_ok():
            return True
        async with self._lock:
            if await self.backend_ok():
                return True
            log.info("backend down, waking runtime ...")
            await self.run_ctl("wake")
            deadline = time.monotonic() + WAKE_TIMEOUT
            while time.monotonic() < deadline:
                if await self.backend_ok():
                    self.suspended = False
                    log.info("runtime awake")
                    return True
                await asyncio.sleep(1)
            log.warning("wake timeout (%.0fs)", WAKE_TIMEOUT)
            return False

    def reload_idle(self):
        """重读空闲时长配置文件（来自飞牛应用设置页），实现热更新。"""
        if not self.idle_file:
            return None
        try:
            with open(self.idle_file, "r") as fh:
                v = fh.read().strip()
        except Exception:
            return None
        if not v.isdigit():
            return None
        val = int(v)
        if val != self.idle_seconds:
            log.info("idle timeout changed: %ss -> %ss", self.idle_seconds, val)
            self.idle_seconds = val
        return val

    async def idle_loop(self):
        if self.idle_seconds <= 0:
            log.info("idle suspend currently disabled (idle=%s)", self.idle_seconds)
        while True:
            await asyncio.sleep(TICK)
            try:
                self.reload_idle()
                if self.idle_seconds <= 0:
                    self.idle_since = time.monotonic()
                    if self.suspended:
                        async with self._lock:
                            if self.suspended:
                                log.info("idle disabled by setting, waking runtime")
                                await self.run_ctl("wake")
                                if await self.backend_ok():
                                    self.suspended = False
                    continue
                # 活跃判定：有“活着的”观看连接(hub.live_conns>0) = 用户在连着用 → 不休眠（不管动不动）。
                # 半开僵尸连接（无入站字节超 STALE_CONN）不计；AI 按 CDP 流量；两者都没有满 idle 才睡。
                _el = time.monotonic() - self.idle_since
                _live = self.live_conns()
                _cdp = (_sniffer.recent("cdp", ACTIVE_WINDOW) if _sniffer else 0.0)
                if int(_el) % 60 < TICK:  # 约每分钟一条心跳，便于日后排查“为何没睡”
                    log.info("[idle] elapsed=%.0fs/%ds live_conns=%d cdp_bytes=%.0f susp=%s",
                             _el, self.idle_seconds, _live, _cdp, self.suspended)
                if _live > 0 or _cdp > CDP_ACTIVE_BYTES:
                    self.idle_since = time.monotonic()
                    continue
                if self.suspended:
                    continue
                if time.monotonic() - self.idle_since < self.idle_seconds:
                    continue
                async with self._lock:
                    # 进入临界区再确认，避免与刚到的连接/唤醒竞争
                    if self.live_conns() > 0 or cdp_active() or self.suspended:
                        continue
                    if time.monotonic() - self.idle_since < self.idle_seconds:
                        continue
                    log.info("idle %.0fs, suspending runtime", time.monotonic() - self.idle_since)
                    await self.run_ctl("suspend")
                    self.suspended = True
                    self.idle_since = time.monotonic()
            except Exception as e:
                log.warning("idle loop error: %s", e)


def _strip_query(p):
    """去掉路径里的 query / fragment（p 为 bytes）。"""
    for sep in (b"?", b"#"):
        i = p.find(sep)
        if i != -1:
            p = p[:i]
    return p


def _query(p):
    """取出路径里的 query 部分（? 之后，# 之前）；无则空 bytes。"""
    i = p.find(b"?")
    if i == -1:
        return b""
    q = p[i + 1:]
    j = q.find(b"#")
    if j != -1:
        q = q[:j]
    return q


def _serve_wrapper(writer):
    """返回外壳页 HTML。"""
    body = WRAPPER_BYTES or b"<!doctype html><meta charset=utf-8><title>AI Browser</title><p>wrapper missing</p>"
    hdr = (b"HTTP/1.1 200 OK\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n"
           b"Cache-Control: no-cache, no-store, must-revalidate\r\n"
           b"Content-Length: " + str(len(body)).encode() + b"\r\n"
           b"Connection: close\r\n\r\n")
    writer.write(hdr + body)


async def handle(reader, writer, hub):
    hub.active += 1
    cid = id(writer)
    hub.conn_last_rx[cid] = time.monotonic()
    if os.environ.get("ABGW_DEBUG") == "1":
        try:
            _sock = writer.get_extra_info("socket")
            _cred = _sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, _uid, _gid = struct.unpack("3i", _cred)
            log.info("conn from pid=%s uid=%s", _pid, _uid)
        except Exception:
            pass
    try:
        # --- 读取首个请求的头部块，判断是“顶层外壳页”还是“内嵌串流/资源” ---
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = await reader.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 262144:  # 头部异常大，直接透传不再解析
                break
        head, _, rest = buf.partition(b"\r\n\r\n")
        method_path = b""
        try:
            method_path = head.split(b"\r\n", 1)[0]
        except Exception:
            pass
        parts = method_path.split(b" ")
        method = parts[0] if len(parts) > 0 else b"GET"
        path = parts[1] if len(parts) > 1 else b"/"

        # 判定是否返回外壳页（不消耗已读字节，纯头部+路径解析）：
        # 只有“根路径且【不带 embed=1】”才发外壳页；iframe 用 /?embed=1 加载，直接透传给 selkies。
        # 这样彻底避免递归，且不需要改写任何子请求（selkies 仍在原前缀，静态资源照常）。
        q = _query(path)
        is_embed = b"embed=1" in q
        is_root_doc = (
            method == b"GET"
            and _strip_query(path) in (PREFIX + b"/", PREFIX)
            and not is_embed
        )

        # 解析 UA：iOS 的 Chrome/WebView 常拦截外壳页写 localStorage，需在 selkies 页内注入“单指滚动”开关
        _ua = b""
        try:
            for _ln in head.split(b"\r\n")[1:]:
                if _ln.lower().startswith(b"user-agent:"):
                    _ua = _ln.split(b":", 1)[1].strip()
                    break
        except Exception:
            pass
        _is_ios = (b"iPhone" in _ua or b"iPad" in _ua or b"iPod" in _ua
                   or (b"Macintosh" in _ua and b"Mobile" in _ua))

        # 后端未就绪先唤醒（两种请求都要）
        if not await hub.ensure_awake():
            try:
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\n"
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            except Exception:
                pass
            return

        # 根路径（非 embed）：直接返回外壳页（无需连后端）。
        if is_root_doc and not WRAPPER_DISABLED:
            _serve_wrapper(writer)
            try:
                await writer.drain()
            except Exception:
                pass
            return

        # ?embed=1 的 selkies 页面：iOS 注入“单指滚动”脚本（其余客户端原样透传）
        if is_embed and method == b"GET" and _is_ios:
            if await _serve_embed_with_shim(writer, head, rest):
                return

        # 其余（含 /?embed=1 的 iframe）：连后端，原样转发（含已读字节）。
        try:
            be_reader, be_writer = await asyncio.open_connection(BACKEND_HOST, BACKEND_PORT)
        except Exception as e:
            log.warning("backend connect failed: %s", e)
            try:
                writer.close()
            except Exception:
                pass
            return

        be_writer.write(head + b"\r\n\r\n" + rest)
        try:
            await be_writer.drain()
        except Exception:
            pass
        async def relay_with_rx(src_reader, dst_writer):
            # 客户端→后端：任何入站字节都刷新 conn_last_rx（看门狗心跳/操作）
            try:
                while True:
                    data = await src_reader.read(131072)
                    if not data:
                        break
                    hub.conn_last_rx[cid] = time.monotonic()
                    dst_writer.write(data)
                    await dst_writer.drain()
            except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError, OSError):
                pass
            finally:
                try:
                    dst_writer.close()
                except Exception:
                    pass

        t_up = asyncio.ensure_future(relay_with_rx(reader, be_writer))
        t_down = asyncio.ensure_future(relay(be_reader, writer))
        try:
            done, pending = await asyncio.wait(
                {t_up, t_down}, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for w in (writer, be_writer):
                try:
                    w.close()
                except Exception:
                    pass
    finally:
        hub.conn_last_rx.pop(cid, None)
        hub.active -= 1
        if hub.active <= 0:
            hub.active = 0
            # 关键：不要在这里重置 idle_since！否则每次健康探活（如应用中心约 30 秒一次的
            # status 检查会 curl app.sock 建连又断开）都会把空闲计时清零，导致永远攒不满设定时长。
            # idle_since 只由真实活动推进（活跃观看连接 / CDP 流量，见 idle_loop）。


async def _serve_embed_with_shim(writer, req_head, req_rest):
    """取回 selkies 页面并注入 IOS_TOUCH_SHIM（开启单指滚动）后返回；失败返回 False 交上层透传。"""
    try:
        be_r, be_w = await asyncio.open_connection(BACKEND_HOST, BACKEND_PORT)
    except Exception as e:
        log.warning("embed backend connect failed: %s", e)
        return False
    try:
        lines = req_head.split(b"\r\n")
        nh = [lines[0]]
        for ln in lines[1:]:
            if ln.lower().startswith(b"accept-encoding:"):
                continue
            nh.append(ln)
        be_w.write(b"\r\n".join(nh) + b"\r\n\r\n" + req_rest)
        await be_w.drain()
        rbuf = b""
        while b"\r\n\r\n" not in rbuf:
            c = await be_r.read(65536)
            if not c:
                break
            rbuf += c
        rhead, _, rbody = rbuf.partition(b"\r\n\r\n")
        clen = None
        for ln in rhead.split(b"\r\n")[1:]:
            if ln.lower().startswith(b"content-length:"):
                try:
                    clen = int(ln.split(b":", 1)[1])
                except Exception:
                    clen = None
        if clen is not None:
            while len(rbody) < clen:
                c = await be_r.read(65536)
                if not c:
                    break
                rbody += c
        injected = False
        if b"text/html" in rhead.lower() and b"<head" in rbody.lower():
            i = rbody.lower().find(b"<head")
            gt = rbody.find(b">", i)
            if gt != -1:
                rbody = rbody[:gt + 1] + IOS_TOUCH_SHIM + rbody[gt + 1:]
                injected = True
        out = [rhead.split(b"\r\n")[0]]
        for ln in rhead.split(b"\r\n")[1:]:
            low = ln.lower()
            if low.startswith((b"content-length:", b"transfer-encoding:",
                               b"connection:", b"content-encoding:")):
                continue
            if injected and low.startswith(b"cache-control:"):
                continue
            out.append(ln)
        out.append(b"Content-Length: " + str(len(rbody)).encode())
        if injected:
            out.append(b"Cache-Control: no-store, no-cache, must-revalidate")
        out.append(b"Connection: close")
        writer.write(b"\r\n".join(out) + b"\r\n\r\n" + rbody)
        try:
            await writer.drain()
        except Exception:
            pass
        return True
    except Exception as e:
        log.warning("embed touch-shim failed: %s", e)
        return False
    finally:
        try:
            be_w.close()
        except Exception:
            pass


async def main():
    global BACKEND_PORT, _sniffer
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True, help="unix socket path (app.sock)")
    ap.add_argument("--port", type=int, default=38200, help="backend selkies port")
    ap.add_argument("--prefix", default="/app/agentbrowser-native")  # 运行期用于外壳页/子路径分流
    ap.add_argument("--ctl", default="", help="cmd/main 控制脚本路径（wake/suspend）")
    ap.add_argument("--idle", type=int, default=600, help="空闲多少秒后休眠，<=0 禁用")
    ap.add_argument("--idle-file", default="", help="空闲设置文件（每轮重读，热更新）")
    ap.add_argument("--no-cdp-sniff", action="store_true", help="禁用 CDP 流量嗅探（调试用）")
    ap.add_argument("--no-wrapper", action="store_true", help="禁用手机外壳页，退回纯 L4 透传")
    args = ap.parse_args()
    BACKEND_PORT = args.port

    global PREFIX, WRAPPER_BYTES, WRAPPER_DISABLED
    PREFIX = args.prefix.rstrip("/").encode() or b"/app/agentbrowser-native"
    WRAPPER_DISABLED = bool(args.no_wrapper)
    # 读入外壳页 HTML（与本文件同目录的 wrapper.html；或 $TRIM_APPDEST/app/wrapper.html）
    for _p in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "wrapper.html"),
        os.path.join(os.environ.get("TRIM_APPDEST", ""), "app", "wrapper.html"),
    ):
        try:
            if _p and os.path.isfile(_p):
                with open(_p, "rb") as _f:
                    WRAPPER_BYTES = _f.read()
                break
        except Exception:
            pass
    if not WRAPPER_DISABLED and not WRAPPER_BYTES:
        log.warning("wrapper.html not found; falling back to passthrough (no mobile wrapper)")
        WRAPPER_DISABLED = True

    hub = Hub(args.ctl, args.idle, args.idle_file)
    hub.reload_idle()
    if args.ctl:
        vardir = os.environ.get("TRIM_PKGVAR", "")
        if vardir and os.path.exists(os.path.join(vardir, ".suspended")):
            hub.suspended = True

    if not args.no_cdp_sniff:
        try:
            if os.geteuid() == 0:
                _sniffer = CdpSniffer()
                _sniffer.start()
            else:
                log.warning("not root; CDP sniffer disabled (AI 使用将不计入活跃)")
        except Exception as e:
            log.warning("cdp sniffer start failed: %s", e)

    try:
        if os.path.exists(args.socket) or os.path.islink(args.socket):
            os.unlink(args.socket)
    except Exception:
        pass

    async def _handle(reader, writer):
        await handle(reader, writer, hub)

    server = await asyncio.start_unix_server(_handle, path=args.socket)
    os.chmod(args.socket, 0o777)
    log.info("listening on unix:%s -> 127.0.0.1:%d (prefix=%s, ctl=%s, idle=%ss, idle_file=%s)",
             args.socket, args.port, args.prefix, args.ctl or "-", hub.idle_seconds, args.idle_file or "-")

    idle_task = asyncio.ensure_future(hub.idle_loop())

    stop = asyncio.Event()

    def _stop(*_):
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            pass

    async with server:
        await stop.wait()
    idle_task.cancel()
    if _sniffer is not None:
        _sniffer.stop()
    log.info("gateway stopped")


if __name__ == "__main__":
    asyncio.run(main())
