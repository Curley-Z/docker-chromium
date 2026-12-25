#!/usr/bin/env bash
# 从 linuxserver/chromium 镜像准备 app/vendor/runtime/（原生包用的 rootfs）
#
# 适用：x86_64 fnOS 主机。会清掉运行时残留、修复 fnOS 解包器踩过的坑：
#   1. 删除 var/lib/dpkg（文件名含 ':' ，fnOS 解包器判为非法路径）
#   2. 绝对符号链接 -> 相对（fnOS 解包器不接受绝对符号链接）
#   3. 删除悬空符号链接（fnOS 设置 ACL 时 acl_get_file 会失败）
#   4. 清空 proc/net 运行时残留（含 FIFO 会让打包 tar 挂起）
#
# 需要 root。用法：sudo bash scripts/prepare-runtime.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
RUNTIME="$HERE/app/vendor/runtime"
IMAGE="${CHROMIUM_IMAGE:-linuxserver/chromium:latest}"

if [ ! -d "$RUNTIME" ] || [ -z "$(ls -A "$RUNTIME" 2>/dev/null)" ]; then
  echo ">> 从镜像导出 rootfs 到 $RUNTIME"
  mkdir -p "$RUNTIME"
  cid="$(docker create "$IMAGE")"
  docker export "$cid" | tar -x -C "$RUNTIME"
  docker rm "$cid" >/dev/null
fi

echo ">> 清理运行时残留（proc/dev/sys/tmp/config 等）"
rm -rf "$RUNTIME"/proc/* "$RUNTIME"/dev/* "$RUNTIME"/sys/* "$RUNTIME"/tmp/* 2>/dev/null || true
rm -rf "$RUNTIME"/run/* 2>/dev/null || true
rm -rf "$RUNTIME"/config/* "$RUNTIME"/config/.[!.]* 2>/dev/null || true
mkdir -p "$RUNTIME/tmp" "$RUNTIME/run" "$RUNTIME/config"
chmod 1777 "$RUNTIME/tmp" 2>/dev/null || true

echo ">> 删除 var/lib/dpkg（文件名含 ':' 会被 fnOS 解包器拒绝）"
rm -rf "$RUNTIME/var/lib/dpkg" 2>/dev/null || true
# 其余含 ':' 或反斜杠的文件名一并扫除
find "$RUNTIME" \( -name '*:*' -o -name '*\\*' \) -delete 2>/dev/null || true

echo ">> 精简运行时（删非必要组件，减小安装包体积、加快 install/info，避免应用中心安装超时）"
# 注意：图标主题【不能删】——breeze 大量图标是软链指向 breeze-dark（1704 条），删 breeze-dark 会
#       把 breeze 搞坏(缺图标)且产生大量悬空软链导致 fnOS 安装失败。故 Adwaita/breeze/breeze-dark/
#       Breeze_Light/breeze_cursors 全部保留。
# Chromium 语言包只留 en-US/zh-CN/zh-TW/en-GB
if [ -d "$RUNTIME/usr/lib/chromium/locales" ]; then
  find "$RUNTIME/usr/lib/chromium/locales" -maxdepth 1 -type f ! -name 'en-US*' ! -name 'zh-CN*' ! -name 'zh-TW*' ! -name 'en-GB*' -delete 2>/dev/null || true
fi
# 桌面翻译 .mo 只留 zh_CN/zh_TW/en
find "$RUNTIME/usr/share/locale" -type f -name '*.mo' 2>/dev/null | grep -vE '/(zh_CN|zh_TW|en)/' | xargs -r rm -f 2>/dev/null || true
# .pyc 字节码缓存
find "$RUNTIME" -name '*.pyc' -delete 2>/dev/null || true
# 文档 / 壁纸 / 打印 / locale 源数据
rm -rf "$RUNTIME/usr/share/i18n" "$RUNTIME/usr/share/doc" "$RUNTIME/usr/share/wallpapers" "$RUNTIME/usr/share/cups" "$RUNTIME/usr/lib/cups" 2>/dev/null || true
# 异体字体（保留 CJK/Emoji/西文）
find "$RUNTIME/usr/share/fonts" -type f 2>/dev/null | grep -iE 'SignWriting|Tangut|Cuneiform|Tibetan' | xargs -r rm -f 2>/dev/null || true
# 用不到的显卡固件（容器内不加载固件，由宿主内核负责）
rm -rf "$RUNTIME/usr/lib/firmware/amdgpu" "$RUNTIME/usr/lib/firmware/radeon" "$RUNTIME/usr/lib/firmware/nvidia" 2>/dev/null || true
# terminfo 精简（保留常用终端）
if [ -d "$RUNTIME/usr/share/terminfo" ]; then
  find "$RUNTIME/usr/share/terminfo" -type f 2>/dev/null | while IFS= read -r f; do
    case "$(basename "$f")" in
      xterm|xterm-256color|screen|screen-256color|tmux|tmux-256color|vt100|vt102|vt220|linux|ansi|dumb|rxvt|rxvt-unicode|alacritty|wezterm|cygwin|cons25|Eterm|konsole|konsole-256color) : ;;
      *) rm -f "$f" ;;
    esac
  done
  find "$RUNTIME/usr/share/terminfo" -type d -empty -delete 2>/dev/null || true
fi
echo -n "   精简后 runtime 大小: "; du -sh "$RUNTIME" 2>/dev/null | cut -f1

echo ">> 绝对符号链接 -> 相对；删除悬空符号链接"
python3 - "$RUNTIME" <<'PY'
import os, sys
rt = os.path.abspath(sys.argv[1])
conv = broken = 0
for dp, dns, fns in os.walk(rt):
    for nm in dns + fns:
        p = os.path.join(dp, nm)
        if os.path.islink(p):
            t = os.readlink(p)
            if t.startswith('/'):
                abs_t = os.path.normpath(rt + t)
                rel = os.path.relpath(abs_t, dp)
                os.unlink(p); os.symlink(rel, p); conv += 1
for dp, dns, fns in os.walk(rt):
    for nm in dns + fns:
        p = os.path.join(dp, nm)
        if os.path.islink(p) and not os.path.exists(p):
            os.unlink(p); broken += 1
print(f"   converted absolute symlinks: {conv}")
print(f"   removed broken symlinks:     {broken}")
PY

echo ">> 规范化属主/权限（root:root, 755/644）"
find "$RUNTIME" -type d -exec chmod 755 {} \; 2>/dev/null || true
find "$RUNTIME" -type f -exec chmod a-x {} \; 2>/dev/null || true
# 保留/恢复关键可执行位由 chroot 内程序自身决定；如需可执行文件按需 chmod +x

echo ">> 完成。复查："
echo -n "   绝对符号链接残留: "; find "$RUNTIME" -type l -lname '/*' | wc -l
echo -n "   悬空符号链接残留: "; find "$RUNTIME" -xtype l | wc -l
echo -n "   含冒号文件名:     "; find "$RUNTIME" -name '*:*' | wc -l
echo -n "   runtime 大小:     "; du -sh "$RUNTIME" | cut -f1
echo ">> start-native.sh 需随包放入 $RUNTIME/start-native.sh（见仓库内同名文件）"
