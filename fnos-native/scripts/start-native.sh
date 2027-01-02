#!/bin/bash
# 安全整改版：本脚本在 systemd 沙箱内以【非 root 用户】运行（RootDirectory=运行时、User=非root、
# PrivateDevices 私有最小 /dev、ProtectProc 私有 /proc、BindPaths 提供 /config）。
# 因此本脚本不做任何 mount/chroot/setuid，直接起 Selkies + chromium；chromium 不使用 --no-sandbox
# （依赖 user namespace 提供沙箱）。渲染用纯软件(llvmpipe)，不依赖 /dev/dri，任何机器都能用。
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/config LANG=zh_CN.UTF-8 LANGUAGE=zh_CN:zh LC_ALL=zh_CN.UTF-8 TZ=Asia/Shanghai
export XDG_RUNTIME_DIR=/config/.XDG DISPLAY=:1 PIXELFLUX_WAYLAND=true
# 渲染：有 GPU render 节点就用硬件加速；没有则纯软件(llvmpipe)，任何机器都能用。
if ls /dev/dri/renderD* >/dev/null 2>&1; then
  unset LIBGL_ALWAYS_SOFTWARE 2>/dev/null || true
  unset GALLIUM_DRIVER 2>/dev/null || true
  RENDER_MODE=gpu
else
  export LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe
  RENDER_MODE=software
fi
# 默认启用 CSS 缩放（=关闭“像素完美/HiDPI 1:1”）：客户端发较低分辨率、画布拉伸铺满。
export SELKIES_USE_CSS_SCALING=true
export SELKIES_ENCODER=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg
export SELKIES_ENABLE_BASIC_AUTH=false SELKIES_ALLOWED_ORIGINS='*' SELKIES_RATE_CONTROL_MODE=crf,cbr
export SUBFOLDER=/app/agentbrowser-native/ TITLE="AI 浏览器"
RUN=/config/.ab-native
mkdir -p /config/.XDG "$RUN" /config/.config/labwc /config/chromium-agent 2>/dev/null
echo "$RENDER_MODE" > "$RUN/render.mode" 2>/dev/null || true

# 安全：只绑 loopback（127.0.0.1:38200），仅由飞牛统一网关 app.sock 访问；不开 --https-port。
# --wm 启用 selkies 内置窗口管理器，窗口才有标题栏/正常尺寸。
/usr/bin/selkies session --runtime-dir=/config/.XDG \
  --session="bash /defaults/startwm.sh" --wayland-session="bash /defaults/startwm_wayland.sh" \
  --wm --wm-buttons=minimize,maximize,close \
  --addr=127.0.0.1 --port=38200 > "$RUN/selkies.log" 2>&1 &
SELKIES_PID=$!
echo "$SELKIES_PID" > "$RUN/selkies.pid"

for i in $(seq 1 120); do
  if [ -S /config/.XDG/wayland-1 ] && grep -q 'Socket listening' "$RUN/selkies.log" 2>/dev/null; then
    sleep 2; break
  fi
  sleep 0.5
done
export WAYLAND_DISPLAY=wayland-1

# chromium：非 root（本服务用户），不加 --no-sandbox（走 user namespace 沙箱）；纯软件渲染。
start_chromium() {
  /usr/lib/chromium/chromium \
    --test-type --start-maximized \
    --password-store=basic \
    --simulate-outdated-no-au='Tue, 31 Dec 2099 23:59:59 GMT' \
    --ozone-platform=wayland \
    --user-data-dir=/config/chromium-agent \
    --remote-debugging-port=9222 --remote-allow-origins='*' \
    --restore-last-session \
    --lang=zh-CN --no-first-run --no-default-browser-check \
    --disable-dev-shm-usage \
    >> "$RUN/chromium.log" 2>&1 &
  CHROME_PID=$!
  echo "$CHROME_PID" > "$RUN/chromium.pid"
}
start_chromium
sleep 4
for attempt in 1 2 3; do
  if kill -0 "$CHROME_PID" 2>/dev/null; then break; fi
  echo "chromium retry $attempt at $(date)" >> "$RUN/chromium.log"
  start_chromium; sleep 4
done
echo "started selkies=$SELKIES_PID chromium=$CHROME_PID"
wait $SELKIES_PID
