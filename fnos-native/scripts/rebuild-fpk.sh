#!/usr/bin/env bash
# 一键重打 agentbrowser-native fpk —— 上游 linuxserver/chromium 镜像更新后使用。
#
# 用法（必须 root；docker export / chown 需要 root）：
#   bash scripts/rebuild-fpk.sh <新版本号>
# 例：
#   bash scripts/rebuild-fpk.sh 1.0.1
#
# 做的事：
#   1. docker pull 上游镜像（默认 linuxserver/chromium:latest）
#   2. 删旧 app/vendor/runtime → prepare-runtime.sh 重新导出+清 fnOS 坑
#   3. 放 start-native.sh、chown 给打包用户
#   4. manifest 版本号改写、旧 checksum 删掉让 fnpack 重算
#   5. fnpack build（自动签名）
#   6. 校验 version / checksum==app.tgz md5 / 签名指纹 → 拷到交付目录
set -euo pipefail

NEWVER="${1:-}"
if [ -z "$NEWVER" ]; then
  echo "用法: $0 <新版本号，如 1.0.1>" >&2
  exit 1
fi
if [ "$(id -u)" != "0" ]; then
  echo "请用 root 运行（docker export + chown 需要 root）" >&2
  exit 1
fi

HERE="$(cd "$(dirname "$0")/.." && pwd)"
PACK_USER="${PACK_USER:-hermes-webapp}"
# 基础镜像：钉到具体 digest，避免 :latest 漂移。基础包更新时【显式】改这一行的 digest 即完成升级。
# 历史：9a0ba085…(2026-12-20, Debian13) → 0f5eaa91…(2026-12-24 更新)
IMAGE="${CHROMIUM_IMAGE:-linuxserver/chromium@sha256:0f5eaa917f8fbe5cfbf828f7e3951668babf4d9995aa851020d9cbeda31e8bfb}"
DELIVER_DIR="${DELIVER_DIR:-/vol2/1000/应用/飞牛fpk/agentbrowser-native}"

echo ">> [1/6] 拉取上游镜像: $IMAGE"
docker pull "$IMAGE"

echo ">> [2/6] 清空旧 runtime → 重新导出+清理（prepare-runtime.sh）"
rm -rf "$HERE/app/vendor/runtime"
bash "$HERE/scripts/prepare-runtime.sh"
cp "$HERE/scripts/start-native.sh" "$HERE/app/vendor/runtime/start-native.sh"
chmod +x "$HERE/app/vendor/runtime/start-native.sh"
chown -R "$PACK_USER" "$HERE/app/vendor/runtime"

echo ">> [3/6] manifest 版本 → $NEWVER（删旧 checksum 让 fnpack 重算）"
sed -i -E "s/^version[[:space:]]*=.*/version               = ${NEWVER}/" "$HERE/manifest"
sed -i -E '/^checksum[[:space:]]*=/d' "$HERE/manifest"

echo ">> [4/6] fnpack build（打包 + 自动签名）"
rm -f "$HERE/agentbrowser-native.fpk"
runuser -u "$PACK_USER" -- bash -c "cd '$HERE' && fnpack build"

FPK="$HERE/agentbrowser-native.fpk"
[ -f "$FPK" ] || { echo "打包失败：未生成 $FPK" >&2; exit 1; }

echo ">> [5/6] 校验（version / checksum == app.tgz md5 / 签名指纹）"
python3 - "$FPK" "$NEWVER" <<'PY'
import sys, tarfile, hashlib, json, subprocess, re

fpk, want_ver = sys.argv[1], sys.argv[2]
t = tarfile.open(fpk)
man = t.extractfile('manifest').read().decode()
fields = {}
for line in man.splitlines():
    if '=' in line:
        k, v = line.split('=', 1)
        fields[k.strip()] = v.strip()

assert fields.get('version') == want_ver, f"version mismatch: {fields.get('version')} != {want_ver}"

md5 = hashlib.md5(t.extractfile('app.tgz').read()).hexdigest()
assert fields.get('checksum') == md5, f"checksum mismatch: {fields.get('checksum')} != {md5}"

sig = json.loads(t.extractfile('META-INF/signature.json').read())
cert_sha = sig.get('certificate_sha256', '')

out = subprocess.run(['fnpack', 'cert', 'status'], capture_output=True, text=True).stdout
m = re.search(r'Fingerprint:\s*\n\s*SHA256:\s*([0-9A-Fa-f:]+)', out)
want_sha = m.group(1).replace(':', '').lower() if m else ''
assert cert_sha == want_sha, f"signature cert mismatch: {cert_sha} != {want_sha}"

print(f"✅ version={fields['version']} checksum={md5} cert_sha={cert_sha[:16]}… 全部一致")
PY

echo ">> [6/6] 复制到交付目录"
mkdir -p "$DELIVER_DIR"
OUT="$DELIVER_DIR/agentbrowser-native-${NEWVER}-all-signed.fpk"
cp -f "$FPK" "$OUT"
chown dragonfly:Users "$OUT" 2>/dev/null || true
ls -lah "$OUT"
md5sum "$OUT"

echo
echo "完成：$OUT"
echo "下一步：真机装一遍验证（画面/鼠标/中文正常）→ 上传开发者平台"
