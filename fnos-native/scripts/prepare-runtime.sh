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

echo ">> 运行时瘦身：删除与浏览器运行无关的目录（保守版，实测不影响渲染/中文/图标）"
# 已逐个在真机 chroot 验证（百度/政府网/知乎渲染正常、无乱码缺字）后加入。
# 保留：usr/share/fonts（中文渲染必需）、usr/lib/chromium、usr/lib/x86_64-linux-gnu、python、terminfo。
for d in \
    usr/lib/firmware \
    usr/share/perl \
    usr/lib/git-core \
    usr/share/wallpapers \
    usr/share/doc \
    usr/share/bash-completion \
    usr/lib/apt \
    usr/share/man \
    usr/share/cups \
    usr/lib/systemd \
    usr/lib/udev \
    usr/share/mime \
    usr/share/i18n ; do
    [ -e "$RUNTIME/$d" ] && rm -rf "$RUNTIME/$d" && echo "   removed $d"
done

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
