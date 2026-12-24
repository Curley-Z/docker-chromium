#!/usr/bin/env python3
"""agentbrowser-native 网关（纯 L4 字节透传）。

监听 unix socket app.sock，把连接原样转发给内部 Selkies 服务 127.0.0.1:<port>。

为什么用纯 L4：飞牛 nginx 已按前缀 /app/agentbrowser-native/ 路由到本 socket，
Selkies 侧 SUBFOLDER 也设成同前缀，后端自己认这个前缀。网关只需把字节双向搬运，
HTTP 静态、WebSocket 升级、chunked、keep-alive 全部天然支持，不再做 HTTP 解析，
避免之前 asyncio 逐请求解析/双向 pipe 的并发 bug（cannot reuse already awaited
coroutine），该 bug 会导致 WebSocket 建立后立即断开、画面卡在加载。

只用标准库，无第三方依赖。
"""
import argparse
import asyncio
import logging
import os
import signal

logging.basicConfig(level=logging.INFO, format="[gateway] %(message)s")
log = logging.getLogger("gateway")

BACKEND_HOST = "127.0.0.1"
BACKEND_PORT = 38200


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


async def handle(reader, writer):
    """每条来自 app.sock 的连接：连后端，双向搬运字节，直到任一方向结束。"""
    try:
        be_reader, be_writer = await asyncio.open_connection(BACKEND_HOST, BACKEND_PORT)
    except Exception as e:
        log.warning("backend connect failed: %s", e)
        try:
            writer.close()
        except Exception:
            pass
        return
    t_up = asyncio.ensure_future(relay(reader, be_writer))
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


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True, help="unix socket path (app.sock)")
    ap.add_argument("--port", type=int, default=38200, help="backend selkies port")
    ap.add_argument("--prefix", default="/app/agentbrowser-native")  # 仅日志用
    args = ap.parse_args()
    global BACKEND_PORT
    BACKEND_PORT = args.port

    try:
        if os.path.exists(args.socket) or os.path.islink(args.socket):
            os.unlink(args.socket)
    except Exception:
        pass

    server = await asyncio.start_unix_server(handle, path=args.socket)
    os.chmod(args.socket, 0o777)  # 飞牛 nginx worker 需要能连
    log.info("listening on unix:%s -> 127.0.0.1:%d (prefix=%s)",
             args.socket, args.port, args.prefix)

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
    log.info("gateway stopped")


if __name__ == "__main__":
    asyncio.run(main())
