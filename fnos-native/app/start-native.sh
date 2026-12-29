#!/bin/bash
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/config LANG=zh_CN.UTF-8 LANGUAGE=zh_CN:zh LC_ALL=zh_CN.UTF-8 TZ=Asia/Shanghai
export XDG_RUNTIME_DIR=/config/.XDG DISPLAY=:1 PIXELFLUX_WAYLAND=true
# 默认启用 CSS 缩放（=关闭“像素完美/HiDPI 1:1”）：客户端发较低分辨率、画布拉伸铺满，
# 避免“输出分辨率≠显示区域”时画面被缩成一条（安卓网页桌面小窗、部分浏览器会遇到）。
export SELKIES_USE_CSS_SCALING=true
export SELKIES_ENCODER=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg
export SELKIES_ENABLE_BASIC_AUTH=false SELKIES_ALLOWED_ORIGINS='*' SELKIES_RATE_CONTROL_MODE=crf,cbr
export SUBFOLDER=/app/agentbrowser-native/ TITLE="AI 浏览器"
RUN=/config/.ab-native
mkdir -p /config/.XDG /config/ssl "$RUN" /config/.config/labwc
[ -f /config/ssl/cert.pem ] || openssl req -x509 -newkey rsa:2048 -nodes -keyout /config/ssl/cert.key -out /config/ssl/cert.pem -days 3650 -subj "/CN=localhost" 2>/dev/null

# 关键：--wm 启用 selkies 内置窗口管理器，窗口才有标题栏/正常尺寸（否则铺满全屏、地址栏被裁掉）。
# --wm-buttons 最小化/最大化/关闭按钮。桌面/应用二选一保持应用单独运行。
/usr/bin/selkies session --runtime-dir=/config/.XDG \
  --session="bash /defaults/startwm.sh" --wayland-session="bash /defaults/startwm_wayland.sh" \
  --wm --wm-buttons=minimize,maximize,close \
  --public --port=38200 --https-port=38201 \
  --https-cert=/config/ssl/cert.pem --https-key=/config/ssl/cert.key > "$RUN/selkies.log" 2>&1 &
SELKIES_PID=$!
echo "$SELKIES_PID" > "$RUN/selkies.pid"

# 等 wayland socket 真正可连接（不只是文件存在，且 selkies 已报 listening）
for i in $(seq 1 120); do
  if [ -S /config/.XDG/wayland-1 ] && grep -q 'Socket listening' "$RUN/selkies.log" 2>/dev/null; then
    sleep 2; break
  fi
  sleep 0.5
done
export WAYLAND_DISPLAY=wayland-1

# chromium：失败重试 3 次
start_chromium() {
  /usr/lib/chromium/chromium \
    --no-sandbox --test-type --start-maximized \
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
# 若 4 秒内死了，重试
sleep 4
for attempt in 1 2 3; do
  if kill -0 "$CHROME_PID" 2>/dev/null; then break; fi
  echo "chromium retry $attempt at $(date)" >> "$RUN/chromium.log"
  start_chromium; sleep 4
done
echo "started selkies=$SELKIES_PID chromium=$CHROME_PID"
wait $SELKIES_PID
