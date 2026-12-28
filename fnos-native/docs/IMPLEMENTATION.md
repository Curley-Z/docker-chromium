# agentbrowser-native 实现文档（Architecture & Implementation）

> 本文件是「AI 浏览器（原生版）」的**完整实现与变更记录**，供复现/接手/排障使用。
> 覆盖：架构、相对上游基础镜像的全部自定义改动、逐版本演进、构建流程、安装升级、排障手册。
> 对应源码目录：`fnos-native/`（本仓库）。运行时体积大、证书、fpk 均**不入库**（见 `.gitignore`）。

---

## 0. 一句话概述

把 `linuxserver/chromium` 镜像里的整套浏览器运行时（Chromium + Selkies 串流 + Wayland 桌面栈）
**随包自带**，用 `chroot` 在飞牛 NAS（fnOS）上原生运行，再注册成飞牛应用中心的原生应用（FPK）。
**不依赖 Docker**；经飞牛统一网关（`app.sock`）鉴权访问；内置 CDP（9222）供 AI 自动化；
空闲自动休眠、按需唤醒以省内存；手机端有专门适配外壳页。

---

## 1. 总体架构与数据流

```
                     飞牛 App / 浏览器（手机、PC）
                                │  HTTPS  https://<NAS>:5667/app/agentbrowser-native/
                                ▼
                    飞牛 nginx（统一鉴权，按前缀 /app/agentbrowser-native/ 反代）
                                │  （登录校验在 nginx 层）
                                ▼
        /vol1/@appcenter/agentbrowser-native/app.sock   （unix socket，网关监听）
                                │
                         ┌──────┴───────┐
                         │  gateway.py  │  宿主机 python，常驻，极小内存
                         │  (L4 透传)   │  · 首请求分流：根路径→外壳页 wrapper.html
                         └──────┬───────┘  · 其余原样转发后端；空闲休眠/按需唤醒
                                │  TCP 127.0.0.1:38200
                                ▼
                    Selkies（Wayland 无头合成器 + 串流，端口 38200 / 38201 https）
                                │  Wayland
                                ▼
                    Chromium（原生，跑在 chroot 内；--remote-debugging-port=9222）

   AI / 自动化 ──直连──▶ 127.0.0.1:9222 (CDP，不经网关)
```

要点：
- **用户观看**走 `nginx → app.sock → gateway → selkies(38200)`。
- **AI/自动化**直连 `9222` CDP，不经网关。
- 网关是 **L4 字节透传**（HTTP 静态、WebSocket 升级、chunked、keep-alive 全天然支持），只对"首个请求"做极轻量分流判断。
- 应用**不暴露独立公网端口**，统一走飞牛网关鉴权。

---

## 2. 目录与路径约定（fnOS）

| 用途 | 变量 | 实际路径 |
| --- | --- | --- |
| 应用安装目录 | `TRIM_APPDEST` | `/vol1/@appcenter/agentbrowser-native`（`/var/apps/<app>` 是软链） |
| 应用数据目录 | `TRIM_PKGVAR` | `/vol1/@appdata/agentbrowser-native`（日志、idle.conf、证书、浏览器 profile） |
| 应用 home | `TRIM_PKGHOME` | `/vol1/@apphome/agentbrowser-native`（**运行时解压在这里**：`runtime/`） |

关键文件：
- 网关 socket：`/vol1/@appcenter/agentbrowser-native/app.sock`
- 运行时（chroot 根）：`/vol1/@apphome/agentbrowser-native/runtime/`
- 浏览器 profile / 证书 / 休眠文件：`/vol1/@appdata/agentbrowser-native/`（挂进 chroot 的 `/config`）
- 休眠配置：`/vol1/@appdata/agentbrowser-native/idle.conf`（秒，0=关闭）
- 挂起哨兵：`/vol1/@appdata/agentbrowser-native/.suspended`
- 端口：Selkies **38200**（http）/ **38201**（https）；CDP **9222**

日志：
- 网关：`/vol1/@appdata/agentbrowser-native/gateway.log`
- 生命周期：`/vol1/@appdata/agentbrowser-native/info.log`
- 运行时启动：`/vol1/@appdata/agentbrowser-native/runtime-boot.log`
- Selkies（含**实际输出分辨率**）：`/vol1/@apphome/agentbrowser-native/runtime/config/.ab-native/selkies.log`

---

## 3. 运行时从哪来（基础镜像 → runtime → 首启解压）

1. **构建期**：`scripts/prepare-runtime.sh` 用 `docker export` 把 `linuxserver/chromium` 镜像的 rootfs 导成 `app/vendor/runtime/`，并做瘦身（见 §6）。
2. **打包**：`app/vendor/runtime/` 被打成**单个** `app/runtime.tar.gz` 随包分发（体积大但条目少 → 安装校验快，见 §5 版本演进）。
3. **首启**：`cmd/main` 的 `ensure_runtime()` 把 `app/runtime.tar.gz` 校验 sha256 后解压到 `$TRIM_PKGHOME/runtime`（打 `.runtime-ok` 标记；升级保留、不重复解压）。
4. **启动**：`cmd/main start_runtime()` → `prepare_chroot()`（bind 挂 /dev /proc /sys /config /downloads）→ `chroot $RUNTIME /start-native.sh`。
5. **启动定制以随包为准**：`start_runtime()` 每次把 `$APPDIR/start-native.sh` 覆盖到 `$RUNTIME/start-native.sh`，保证启动参数永远来自本仓库而非旧运行时包。

> 基础镜像应**钉 digest**（`scripts/rebuild-fpk.sh` 里 `IMAGE=linuxserver/chromium@sha256:…`），升级由用户显式决定，不跟 `:latest` 漂移。

---

## 4. 相对 linuxserver/chromium 基础镜像的【全部自定义改动】★最重要

> 换基础镜像重建时，下面这些是"我们自己加的、必须保留/复现"的东西。镜像自带的（如 `wrapped-chromium`、`/etc/s6-overlay/...`、`/defaults/*`）不用管。

### 4.1 应用层文件（随 FPK 分发，`fnos-native/`）

| 文件 | 作用 | 备注 |
| --- | --- | --- |
| `manifest` | 飞牛应用清单：appname/version/desc/changelog/依赖(`install_dep_apps=python312`)/`ctl_stop=true` 等 | |
| `cmd/main` | **生命周期脚本**（start/stop/restart/status/suspend/wake/install_callback…）。核心：`ensure_runtime`、`prepare_chroot`、`start_runtime`、`start_gateway`、`suspend_runtime`、`wake_runtime` | 本文 §5/§7 详解 |
| `cmd/{install,upgrade,config,uninstall}_{init,callback}` | 飞牛生命周期回调（多数是转发到 `main` 对应动作） | |
| `app/gateway.py` | **网关**：L4 透传 + 首请求分流（外壳页）+ 空闲休眠/按需唤醒 + CDP/观看流量嗅探 | 本文 §7 详解 |
| `app/wrapper.html` | **手机端外壳页**（安全区、等比缩放、键盘防抖） | 本文 §8 详解 |
| `app/start-native.sh` | chroot 内启动 Selkies(--wm) + Chromium（CDP 9222、`--restore-last-session`） | 覆盖到 `$RUNTIME/start-native.sh` |
| `app/ui`, `wizard/*`, `config/*` | 应用图标/设置向导/权限与资源声明（设置页有"闲置休眠分钟"下拉） | |
| `scripts/prepare-runtime.sh` | 从镜像导出+瘦身运行时（§6） | 构建期用 |
| `scripts/rebuild-fpk.sh` | 一键重打 fpk（拉镜像→抠运行时→重打→校验→交付） | §9 |
| `scripts/start-native.sh` | 与 `app/start-native.sh` 同源（构建拷入） | |

### 4.2 启动参数定制（`start-native.sh`）——镜像**没有**、我们加的

Selkies 启动加了（相对镜像默认）：
- `--wm --wm-buttons=minimize,maximize,close`：启用 selkies 内置窗口管理器，窗口才有标题栏、正常尺寸（**否则铺满全屏、地址栏被裁掉**）。★关键
- `--public --port=38200 --https-port=38201`：串流端口。
- `--wayland-session="bash /defaults/startwm_wayland.sh"`：无头 Wayland（`startwm*.sh` 实为 `sleep infinity`，桌面由 `--wm` 合成器提供）。

Chromium 启动加了（相对镜像默认）：
- `--remote-debugging-port=9222 --remote-allow-origins='*'`：**CDP 供 AI 自动化**（镜像默认没有）。★关键
- `--ozone-platform=wayland`、`--user-data-dir=/config/chromium-agent`（profile 持久化）、`--restore-last-session`（睡醒/重启恢复标签页）、`--start-maximized`、`--no-sandbox --test-type`、中文 locale。

### 4.3 运行时内的定制脚本（`run-native.sh` / `start-selkies.sh`）

- `run-native.sh`：设置 `PATH/HOME/LANG/SUBFOLDER=/app/agentbrowser/` 等（镜像原无）。
- `start-selkies.sh`：另一套启动封装（镜像原无；当前主用 `start-native.sh`）。
- ⚠️ 这三个脚本（`run-native.sh`/`start-native.sh`/`start-selkies.sh`）都是**基础镜像里没有、我们加的**；`wrapped-chromium`、`/etc/s6-overlay/s6-rc.d/init-selkies-config/run`、`/defaults/autostart` 是**镜像自带**，不要误当自己的改动。

### 4.4 运行时瘦身（`prepare-runtime.sh` 内固化的删除逻辑）

为把 install 体积/条目降下来，导出后删除：图标主题保留 Adwaita/breeze/breeze_cursors/hicolor、chromium locales 仅留 en-US/en-GB/zh-CN/zh-TW、`.mo` 仅 zh_CN/zh_TW/en、`.pyc`、`/usr/share/{i18n,doc,wallpapers,cups}`、`/usr/lib/cups`、异体字体（SignWriting/Tangut/Cuneiform/Tibetan）、`/usr/lib/firmware/{amdgpu,radeon,nvidia}`、terminfo 按白名单精简。
**教训**：瘦身**必须**清理因此产生的**悬空软链**（`find -xtype l`），否则 fnOS 解包器 `acl_get_file` 会失败导致安装失败（曾踩坑 4377 个悬空链）。保留 CJK/Emoji/西文字体、常用 terminfo。

---

## 5. 版本演进时间线（从开始到现在）

> 规则：每次升版本号，`CHANGELOG.md` 追加一段；`manifest.changelog` 只放当前版本说明。

| 版本 | 关键变更 / 修复 |
| --- | --- |
| **1.0.0** | 首版：原生 chroot 方案跑通，注册为 FPK；CDP 可用；网关做 L4 透传。 |
| **1.0.0-1** | 修空闲休眠判定：观看连接改按"存活"（最近 `STALE_CONN`≈5s 有入站字节）判，排掉手机息屏/断网的半开僵尸连接导致永不休眠。 |
| **1.0.0-2** | 运行时瘦身（2.1G/110k 文件 → 1.6G/22.7k 文件，fpk 708M→589M）；修瘦身引入的 4377 个悬空软链。 |
| **1.0.0-3** | **架构改造：小包 + 首启本地解压**。runtime 打成**单个** `app/runtime.tar.gz`，`app.tgz` 条目 6万→17，`install/info` **107s→34s**（解决应用中心装不上）。首启解压到 `$TRIM_PKGHOME/runtime`。 |
| **1.0.0-4** | ① `--ctl` 改用**稳定路径** `/var/apps/<app>/cmd/main`（首启 `$0` 可能是会被清理的临时目录 `...-tpk/cmd`，导致全新装后休眠/唤醒失效需手动重启）② 真正加上 `--restore-last-session`（此前只在说明里提过、代码未实现） |
| **1.0.0-5** | **修空闲不休眠的大 bug**：`handle()` 收尾在"连接关闭、活动归 0"时会重置 `idle_since`，而应用中心约每 30s 做健康检查（`cmd/main status` curl `app.sock` 建连又断开），每次把空闲计时清零 → 设 5 分钟也永不休眠。修复：连接关闭不再重置计时，空闲只由真实活动推进。加每分钟 `[idle]` 心跳日志。 |
| **1.0.0-6** | **手机适配（外壳页）**：新增 `app/wrapper.html`（`viewport-fit=cover` + `env(safe-area-inset-*)` 安全区 + iframe 内嵌 selkies + 唤醒提示）；网关加"首请求分流"（根路径→外壳页，`?embed=1`→透传 selkies）；修 `stop_gateway` 按进程 comm 精确杀（避免漏杀旧网关）。 |
| **1.0.0-7** | **修手机右侧被裁**：chromium 有**最小窗口宽(实测~500 CSS)**，手机(417 CSS)按窄宽渲染时窗口永远超屏 → 右侧被裁。改为「固定较宽逻辑宽(≥600)+CSS 整体等比缩放」，完整不裁（代价：整体略小）。 |
| **1.0.0-8** | **修键盘跳变**：软键盘弹/收改变视口高度触发重排，画面跳/拉伸。改为**只在宽度显著变化时重排**（高度变化=键盘引起，忽略），加 `interactive-widget=overlays-content`；仅旋转屏幕才重新适配。 |

---

## 6. 构建与打包流程（`scripts/rebuild-fpk.sh`）

一键重打 fpk。步骤（脚本内）：
1. `docker pull` 上游镜像（**钉 digest**，当前 `linuxserver/chromium@sha256:0f5eaa91…b31e8bfb`）。
2. 清 `app/vendor/runtime` → `prepare-runtime.sh`：`docker export` 导出 rootfs + **瘦身**（§4.4）+ 修软链/权限。
3. 把 `scripts/start-native.sh` 拷入 `app/vendor/runtime/`（与 `app/start-native.sh` 同源）。
4. 把整个 `app/vendor/runtime` 打**单个** `app/runtime.tar.gz`（`prepare`/blob 脚本），重算 sha256 写进 `cmd/main` 的 `RUNTIME_SHA256`。
5. 改 `manifest` 版本号、删旧 `META-INF/checksums.json` 让 `fnpack` 重算。
6. `fnpack build`（自动签名，证书在 `~/.config/fnpack/certificates`，**在仓库外、不入库**）。
7. 校验：包内 version / runtime sha 一致 / `META-INF/{signature,checksums}.json` 齐全 → 拷到交付目录。

打包用户：`hermes-webapp`；`fnpack` 用其 HOME 运行。
交付目录示例：`/vol2/1000/应用/飞牛fpk/agentbrowser-native/agentbrowser-native-<ver>-all-signed.fpk`。

### GitHub 同步（务必主动，不等催）
- 仓库 `Curley-Z/docker-chromium`（`linuxserver/docker-chromium` 的 fork），源码在 `fnos-native/` 子目录。
- 只把**源码**同步进去（`git archive` → 解到 fork 的 `fnos-native/`），**不含** runtime blob / fpk / 证书。
- 推送前**扫描并禁止**证书/私钥/签名入库（`.gitignore` 已排除 `*.pem *.key *.crt *.cer *.p12 *.pfx certificates/ *_cert* signature.json`）。
- 上游基础镜像更新 = **两层**：① 上游 git 仓库 → fork 用 `merge-upstream` 同步（不 force，保留 `fnos-native/`）；② 上游镜像更新 → 跑 `rebuild-fpk.sh` 重打。

---

## 7. 网关 `app/gateway.py` 详解

**职责**：监听 `app.sock`，把字节双向转发给 `127.0.0.1:38200`（Selkies）；并实现空闲休眠/按需唤醒、手机外壳页分流。纯标准库。

### 7.1 纯 L4 透传
读首个请求头做判断后，其余用两条 `relay` 协程双向搬运（`relay_with_rx`：客户端→后端，并刷新该连接的"最近入站字节时刻" `conn_last_rx`；`relay`：后端→客户端）。HTTP/WS/分块/keep-alive 全都天然支持。

### 7.2 首请求分流（手机外壳页，1.0.0-6+）
- 读首个请求行：`GET <prefix>/`（可带尾斜杠、可带 query）且 **query 不含 `embed=1`** → 直接返回 `app/wrapper.html`（内存缓存）；**不连后端**。
- 其余（`/?embed=1` 的 iframe、所有静态资源、WS 升级…）→ **原样透传**后端（`head + rest` 先写给后端，再接两条 relay）。
- 为什么用 `?embed=1` 区分而非请求头：彻底避免"外壳页无限嵌套自己"的递归，且无需改写任何子请求路径（Selkies 仍在原前缀，静态资源照常）。
- `--no-wrapper` 可整体回退为纯透传（兼容旧行为）。
- ⚠️ 实现坑：`StreamWriter.write()` **不是协程**，不能 `await`（会 `TypeError: object NoneType can't be used in 'await'`，现象是返回 Empty reply）；只有 `drain()` 需要 `await`。

### 7.3 空闲休眠 / 按需唤醒（省内存）
- 运行时（chromium+selkies，占内存大头）空闲时用 `cmd/main suspend` 停掉；网关常驻（内存极小），socket 保留 → 应用对外仍"在线"。
- 新连接进来若后端未就绪：先 `cmd/main wake` 拉起运行时（`ensure_awake()`，最长等 `WAKE_TIMEOUT=110s`），再转发。
- **活跃判定**（`TICK=10s` 轮询）：
  - **用户在用** = 有"活着的"观看连接：`hub.live_conns()>0`（最近 `STALE_CONN`≈45s 内有入站字节）。手机息屏/断网/崩溃留下的**半开僵尸连接**静默超 45s 后不算在用。
  - **AI 在用** = 最近 20s 内有真实 **CDP 流量**（AF_PACKET 在 lo 上嗅探 9222；空闲心跳~64B/20s，阈值 `CDP_ACTIVE_BYTES=150`）。
  - 两者都没有、连续 `idle_seconds` 秒后才 `suspend`。
- ★**大坑（1.0.0-5 修复）**：`handle()` 的 `finally` 里**不要**在"连接关闭、活动归 0"时重置 `idle_since`。因为应用中心约每 30s 会 `cmd/main status` → `curl app.sock` 建连又断开，这条探活连接会把它清零，导致**永远攒不满设定时长**（设 15/20s 能睡，设 300s 永不睡）。诊断：idle 循环每分钟打 `[idle] elapsed=…/live_conns=…/cdp_bytes=…` 心跳，若 elapsed 每隔 ~30s 被打回小数、而 live/cdp 恒 0，即是此坑。
- `idle.conf` 每轮重读（热更新）；`<=0` 表示禁用休眠。

---

## 8. 手机适配专题（外壳页 `app/wrapper.html`）

### 8.1 为什么需要外壳页
Selkies 自带前端是"桌面串流"取向：`1920×1080` 横屏输出、没处理移动安全区；在飞牛 App 内嵌 webview（有顶栏/底栏/手机状态栏/刘海）里会**被遮挡 + 16:9 挤在竖屏 + 太宽**。

### 8.2 外壳页三件事
1. **安全区**：`<meta viewport ... viewport-fit=cover>` + `#app{ padding: env(safe-area-inset-*) }`，把画面放进"去掉 App 工具栏/系统栏/刘海"后的真实可见区。
2. **最小窗口宽修正（1.0.0-7）**：远端 chromium 有**最小窗口宽（实测约 500 CSS，与 dpr 有关）**，`Browser.setWindowBounds` 强行设更小会被回弹。若按手机窄宽（如 417）渲染，浏览器窗口永远比屏宽 → 右侧被裁 ~1/6。
   **解法**：iframe 用**固定较宽逻辑宽 `LOGICAL_MIN=600`**（≥600 保证窗口完整），`scale = 可用宽/逻辑宽`（<1），`height = 可用高/scale`，`transform:scale()` 整体缩到手机宽。**完整不裁**，代价是整体略小。
3. **键盘防抖（1.0.0-8）**：软键盘弹/收改变视口高度会触发重排 → 画面跳/拉伸。
   **解法**：`layout()` 里**只在宽度显著变化（阈值 24px）时才重排**；纯高度变化（键盘引起）直接 return、保持上次布局。加 `interactive-widget=overlays-content` 让键盘浮于内容之上；仅 `orientationchange`（旋转）才强制重排。
   > 若某些安卓 webview 不支持 `overlays-content` 且仍强制改视口高度：可再加"记录键盘态、键盘期间完全冻结 iframe 高度"的兜底。

### 8.3 验证方法（无头难验证串流时的技巧）
- 本地 `python3 -m http.server` 托管一个等价布局页 → 用浏览器 `Emulation.setDeviceMetricsOverride(417×812)` 模拟手机 → 截图看顶/底/右边缘标志是否都在框内、`transform` 是否为预期 `scale`。
- 查远端真实输出分辨率：`runtime/config/.ab-native/selkies.log` 里的 `[Wayland] Output 0 resized to WxH scale S`（÷S = CSS 尺寸）。
- 查远端窗口/内容尺寸：CDP `Browser.getWindowForTarget`（窗口 bounds）+ `Runtime.evaluate {innerWidth,innerHeight,devicePixelRatio}`。**三者对比**判断是"输出 vs 窗口不一致"还是"页面 bug"。

---

## 9. 安装与升级

- **安装（推荐用应用中心／开发者平台云端安装）**：把 `.fpk` 传到飞牛开发者平台 → 应用中心下载安装（云端安装实测可过；`install/info` 当前约 34s）。
- **CLI 安装**：`/usr/trim/bin/appcenter-cli install-fpk <fpk> -v 1 -e <env>`（env 里可设 `idle_minutes`）；启动 `appcenter-cli start agentbrowser-native`。
- **首启**：`ensure_runtime` 解压 `app/runtime.tar.gz` 到 `$TRIM_PKGHOME/runtime`（约 1–2 分钟，无需联网），完成即可用；升级保留、不重复解压。
- **设置**：应用设置页可选"闲置休眠分钟"（0=关闭，下限 5 分钟），写入 `idle.conf` 热生效。
- 数据（profile/证书）持久化在 `$TRIM_PKGVAR`，停止/升级不丢。

---

## 10. 排障手册（现象 → 原因 → 定位/修复）

| 现象 | 原因 | 定位/修复 |
| --- | --- | --- |
| 应用中心安装失败 | `install/info` 超时（包内条目过多/体积大） | 看 `install/info` 耗时；用"运行时单文件"方案（§5 1.0.0-3）降到 ~34s |
| 设了 N 分钟永不休眠 | 连接关闭重置了 `idle_since`（应用中心 30s 健康探活所致） | 看 `gateway.log` 的 `[idle]` 心跳是否每隔~30s 被清零；已 1.0.0-5 修 |
| 全新装后休眠/唤醒失效，重启才好 | 网关 `--ctl` 指向临时目录 `...-tpk/cmd` | 用稳定路径 `/var/apps/<app>/cmd/main`（1.0.0-4 修） |
| 页面开着不动却被休眠 | 直连 38200 绕过网关 / 或活跃判定误伤 | 真实路径必须 `nginx→app.sock→网关`；判定见 §7.3 |
| 视频页没人看仍不休眠 | 连接关闭即开始 idle 计时（与页面内容无关） | 正常行为：没人连就按 idle 休眠 |
| 僵尸连接导致永不睡 | 半开连接一直"在" | 用"最近入站字节超 `STALE_CONN` 不算"（§7.3） |
| 手机画面被顶/底栏遮挡、或右侧被裁 | 无安全区 / chromium 最小窗口宽 | 外壳页安全区 + 逻辑宽≥600 等比缩放（§8） |
| 手机键盘弹出画面跳/拉伸 | 键盘改高度触发重排 | 只在宽度变化重排 + `overlays-content`（§8.2） |
| 改了代码不生效 | 旧网关进程用内存旧代码继续应答 | `ps etime` 看跑了好几天；按进程 comm 精确 kill 再起；确认换的新进程 |
| `pkill -f <脚本名>` 把执行命令的 shell 也杀了 | 命令行含相同字符串 | 遍历 `pgrep` 结果、按 `/proc/$p/comm` 是 `python*` 再精确 kill |
| `cmd/main start` 没把网关拉起来 | 启动时序偶发 | 手动 `setsid python3 gateway.py ... --ctl /var/apps/<app>/cmd/main --idle … --idle-file …`，再确认进程/socket |

---

## 11. 安全与合规

- 应用**不暴露独立公网端口**，统一经飞牛网关鉴权；不上传数据到第三方。
- **证书/私钥绝不入库**：飞牛开发者证书在 `~/.config/fnpack/certificates`（仓库外，权限 700）。`.gitignore` 已排除 pem/key/crt/cer/p12/pfx/certificates/signature。
- 推送 GitHub 前**必扫**：`find ... -iname '*.pem'`、`grep -rl 'BEGIN .*PRIVATE KEY'` 应为空；仓库里唯一"许可类"文件是上游的 `LICENSE`（开源许可文本，非私钥），属正常。

---

## 12. 关键文件索引

```
fnos-native/
├─ manifest                     # 应用清单（版本/描述/changelog/依赖）
├─ CHANGELOG.md                 # 逐版本变更（详细）
├─ docs/IMPLEMENTATION.md       # 本文件
├─ cmd/
│  ├─ main                      # 生命周期核心：ensure_runtime/prepare_chroot/start_runtime/start_gateway/suspend/wake
│  └─ *_{init,callback}
├─ app/
│  ├─ gateway.py                # 网关：L4透传+外壳页分流+空闲休眠/唤醒
│  ├─ wrapper.html              # 手机外壳页（安全区/等比缩放/键盘防抖）
│  ├─ start-native.sh           # chroot 内启动 selkies(--wm)+chromium(CDP9222/restore)
│  ├─ runtime.tar.gz            # 运行时单文件（构建产物，不入库）
│  └─ ui/, vendor/              # 图标 / 运行时（vendor 不入库）
├─ scripts/
│  ├─ prepare-runtime.sh        # 导出+瘦身运行时
│  └─ rebuild-fpk.sh            # 一键重打 fpk
├─ wizard/, config/            # 设置向导/权限与资源
└─ .gitignore                   # 排除 runtime/fpk/证书
```

---

_最后更新：随 1.0.0-8（手机键盘防抖）整理。_
