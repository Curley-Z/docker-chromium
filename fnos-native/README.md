# AI 浏览器（原生版） · agentbrowser-native

> 在飞牛 NAS（fnOS）上以**原生应用**形式运行的远程 Chromium 浏览器，**不依赖 Docker**。
> 桌面点图标即在飞牛窗口内打开一个完整的、可被 AI 控制的浏览器。

[![Platform](https://img.shields.io/badge/platform-fnOS%20x86-00A9E0)](#)
[![No Docker](https://img.shields.io/badge/runtime-native%20chroot-2ea44f)](#)
[![CDP](https://img.shields.io/badge/AI-Chrome%20DevTools%20Protocol-orange)](#)

> 📘 **完整实现/架构/改动清单/版本演进/排障** 见 [`docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md)；逐版本变更见 [`CHANGELOG.md`](CHANGELOG.md)。

---

## 这是什么

把 `linuxserver/chromium` 镜像里的整套浏览器运行时（Chromium + Selkies 串流 + Wayland 桌面栈）
**随包自带**，用 `chroot` 直接在飞牛主机上原生跑起来，再注册成飞牛应用中心的原生应用（FPK）。

- 从飞牛桌面点开即可获得一个桌面级 Chromium 窗口，自己上网、访问内网管理页都行；
- 内置 **Chrome DevTools Protocol（CDP，端口 9222）**，本地 AI 代理（Hermes 等）可以直接连上去做
  网页抓取、自动填表、点击、截图等自动化；
- 通过**飞牛统一网关**访问（`app.sock`），进入前需登录飞牛账号，浏览器不裸露公网端口；
- 浏览器 profile / 证书 / 登录态持久化在数据目录，停止或升级不丢。

## 核心特性

| 特性 | 说明 |
| --- | --- |
| 🖥 **完整浏览器体验** | 桌面级 Chromium，多标签、中文界面、地址栏齐全 |
| 📦 **零 Docker 依赖** | 运行时随包自带，chroot 原生运行，不拉镜像、不占容器资源 |
| 🤖 **为 AI 而生** | 内置 CDP（`--remote-debugging-port=9222`），供自动化/Agent 直连 |
| 🔒 **安全访问** | 统一走飞牛网关鉴权，无独立公网端口 |
| 💾 **数据持久化** | profile/证书/登录态存于 `$TRIM_PKGVAR`，升级重装不丢 |
| 📥 **下载直达 NAS** | 浏览器内下载直接落到指定 NAS 共享目录 |
| 😴 **空闲自动休眠** | 长时间无人使用时自动停掉浏览器运行时释放内存，再次打开自动唤醒；可在应用设置里调整休眠时长 |

## 为什么做成原生，而不是 Docker

飞牛应用中心也有 Docker 形式的浏览器应用，但原生包有几个决定性优势：

1. **桌面图标 + 生命周期托管**：原生 FPK 能被飞牛桌面注册图标、纳入应用的 start/stop/status
   统一管理；Docker 版只是一个容器，桌面集成度低。
2. **不依赖 Docker 服务**：目标机器即使没装/没开 Docker 也能用。
3. **启动更快、资源更省**：省掉了容器运行时那层开销。
4. **数据落点可控**：profile、下载目录直接映射到 NAS 目录。

代价是**自己要实现 `cmd/main` 的 start/stop/status**，并接受飞牛解包器、入口机制的各种约定
（见文末「踩坑记录」——我们为此付了不少学费）。

## 架构与数据流

```
┌──────────────────────────────────────────────────────────────────┐
│ 飞牛桌面 / 飞牛手机 App                                            │
│   └─ iframe: /app/agentbrowser-native/  (ui/config 声明)           │
└───────────────┬──────────────────────────────────────────────────┘
                │ HTTPS  https://<NAS>/app/agentbrowser-native/...
                ▼
┌──────────────────────────────────────────────────────────────────┐
│ 飞牛网关 (trim_http_cgi / nginx)   —— 鉴权、按前缀路由              │
│   └─ 转发到 unix socket: target/app.sock                          │
└───────────────┬──────────────────────────────────────────────────┘
                │ unix socket（纯字节）
                ▼
┌──────────────────────────────────────────────────────────────────┐
│ gateway.py（宿主侧，python312）                                    │
│   └─ 纯 L4 字节双向透传：app.sock  ⇄  127.0.0.1:38200              │
└───────────────┬──────────────────────────────────────────────────┘
                │ TCP 127.0.0.1:38200（HTTP/WebSocket，含 /api/websockets）
                ▼
┌──────────────────────────────────────────────────────────────────┐
│ chroot: app/vendor/runtime   (来自 linuxserver/chromium rootfs)    │
│   ├─ Selkies 2.x  —— WebSocket 串流 + 内建窗口管理器(--wm) :38200   │
│   │     └─ Pixelflux Wayland compositor（编码 H264/VP8/H265…）      │
│   └─ Chromium  —— Wayland 客户端, --remote-debugging-port=9222     │
│         └─ CDP :9222    ← AI/Agent 直连做浏览器自动化               │
└──────────────────────────────────────────────────────────────────┘
```

要点：

- **网关只搬字节，不解析 HTTP**。飞牛 nginx 已按前缀路由，后端 Selkies 也认同一前缀
  (`SUBFOLDER`)，所以 gateway 只做 L4 透传即可——静态资源、WebSocket 升级、chunked、keep-alive
  全部天然支持（早期版本做 HTTP 解析导致 WebSocket 立即断连，见踩坑 #6）。
- **窗口管理器用 Selkies 自带的 `--wm`**。不加时窗口在裸 Wayland 上被强制铺满、地址栏被裁到屏幕外
  （见踩坑 #7）。

## 目录结构

```
fnos-native/
├── manifest                 # 应用元信息：名称/版本/platform=x86/install_dep_apps=python312/checksum
├── ICON.PNG / ICON_256.PNG  # 应用图标（64/256）
├── config/
│   ├── privilege            # run-as=root，加入 render/video/audio 组（chroot + /dev/dri 需要）
│   └── resource             # data-share、api-scope、systemd-unit（声明为原生应用而非 docker-project）
├── cmd/
│   ├── main                 # 生命周期主脚本：start/stop/restart/status + 安装/卸载/升级回调
│   ├── install_init         # 下面是薄壳，exec 转发到 `main <子命令>`
│   ├── install_callback
│   ├── config_init / config_callback
│   ├── upgrade_init / upgrade_callback
│   └── uninstall_init / uninstall_callback
├── wizard/
│   ├── install              # 安装向导文案（JSON）
│   └── uninstall            # 卸载向导：是否删除应用数据
├── app/
│   ├── gateway.py           # 宿主侧网关：app.sock → Selkies，纯 L4 透传
│   ├── ui/
│   │   ├── config           # 桌面入口：type=iframe + gatewaySocket/gatewayPrefix
│   │   └── images/          # 图标
│   └── vendor/runtime/      # 【不入库】浏览器运行时 rootfs（构建时从镜像生成）
└── scripts/
    ├── prepare-runtime.sh   # 从镜像导出 rootfs 并清理（去绝对/悬空符号链接、剔除非法文件名等）
    └── start-native.sh      # chroot 内启动 Selkies(--wm) + Chromium
```

> `app/vendor/runtime/`（约 2.1GB）与 `*.fpk` **不入库**，`.gitignore` 已排除，构建时现取。

## 运行机制（生命周期）

`cmd/main` 是唯一承担逻辑的脚本，其余 `cmd/*` 都是 `exec main <子命令>` 的薄壳。飞牛在安装、启动、停止、卸载各阶段调用对应子命令：

| 调用 | 行为 |
| --- | --- |
| `install_callback` / `upgrade_callback` | `mkdir` 数据目录，尝试 `start_runtime` + `start_gateway` |
| `start` | 见下方四步 |
| `stop` | 停 gateway；杀 chroot 内 Chromium/Selkies；卸载 `dev/proc/sys/config` 等 bind mount；清理 socket |
| `status` | 探测：`38200` 端口 + `app.sock` 存在，并 `curl` 网关返回 2xx/3xx 才 `exit 0`（否则 `exit 3`）；**空闲挂起态**（`.suspended` 存在 + 网关在）也返回 0 |
| `suspend` / `wake` | 空闲休眠用：`suspend` 停掉运行时但保留网关；`wake` 重新拉起运行时 |
| `uninstall_callback` | 先 `stop`；按 `wizard_delete_data` 决定是否清空 `$TRIM_PKGVAR` |

**`start` 的四步**：

1. `prepare_chroot`：`mkdir` 数据目录；`mount --bind /dev /proc /sys` 进 runtime；把 `$TRIM_PKGVAR/config`
   绑到 runtime 的 `/config`（浏览器 profile/证书落这里，持久化）；把首个数据共享目录绑到 `/downloads`；
   拷贝 `/etc/resolv.conf`。
2. `start_runtime`：`setsid chroot $RUNTIME /bin/bash -c 'exec /start-native.sh'`，轮询 `38200` 端口直至就绪（最长 90s）。
3. `start_gateway`：用 `pick_python` 选解释器（优先 `/var/apps/python312/target/bin/python3`，回退系统 python3），
   `setsid python gateway.py --socket app.sock --port 38200 --prefix /app/agentbrowser-native`，等 socket 出现。
4. 写日志到 `$TRIM_PKGVAR/info.log` / `gateway.log` / `runtime-boot.log` / `config/.ab-native/*.log`。

> 进程归属判定用 `/proc/<pid>/root` 是否指向本 runtime（避免误杀系统里其它同名进程），见 `pid_in_runtime`。

**`gateway.py`** 是纯 L4 字节双向透传：监听 `app.sock`，每条连接 `open_connection` 到 `127.0.0.1:38200`，
两个方向各起一个 `relay` 协程，任一方向结束即取消另一方向并关闭两端。不解析 HTTP，故 WebSocket / chunked /
keep-alive 全部天然支持。

**空闲自动休眠**：`gateway.py` 统计当前打开的连接数；连续无人使用达到阈值（默认 10 分钟）即调用
`cmd/main suspend` 停掉 selkies+chromium（释放内存），网关保持监听、应用对外仍在线；有新连接时先
`wake` 拉起运行时再转发。休眠时长可在「应用中心 → 应用设置 → 空闲自动休眠」里调整（关闭 / 5 / 10 / 30 / 60 分钟）。

## 安装

### 方式一：应用中心手动安装（推荐）

1. 把 `agentbrowser-native-x.y.z-all-signed.fpk` 拷到 NAS；
2. 飞牛应用中心 → 手动安装 → 选择该 fpk；
3. 安装时会自动带上依赖 **python312**（`manifest` 的 `install_dep_apps`）；
4. 桌面出现「AI 浏览器（原生版）」图标，点开即可。

### 方式二：命令行本地安装

```bash
sudo appcenter-cli install-fpk /path/to/agentbrowser-native-x.y.z-all-signed.fpk
# 或（新版 cli）
sudo fnos-cli app install-fpk /path/to/xxx.fpk --yes
```

### 方式三：源码构建（见下文「构建」）

## 使用

- **桌面打开**：飞牛桌面点图标，窗口内即浏览器。首次启动需十几秒初始化运行时。
- **AI / 自动化**：本机 `127.0.0.1:9222` 是 CDP 端点，可直接连接：
  ```python
  import urllib.request, json
  v = json.load(urllib.request.urlopen("http://127.0.0.1:9222/json/version"))
  print(v["webSocketDebuggerUrl"])   # 用于 CDP / Puppeteer / Playwright connectOverCDP
  ```
- **下载**：浏览器内下载落到 `config/resource` 声明的数据共享目录。

## 配置

- `config/privilege`：`run-as=root` + `join-groups=[render,video,audio]`（chroot 与硬件渲染所需）。
- `config/resource`：`data-share`（下载目录）、`api-scope`（文件访问）、`systemd-unit: {}`
  （**关键**：声明为原生应用而非 `docker-project`）。
- `scripts/start-native.sh` 里的 `SELKIES_*` 环境变量可调编码器、码率、UI 等，例如：
  - `SELKIES_ENCODER=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg`
  - `--wm --wm-buttons=minimize,maximize,close`（内置窗口管理器）
  - `--manual-width/--manual-height`、`--resize-min-short-side`（固定/最小分辨率）

## 构建

运行时来自 `linuxserver/chromium` 镜像的 rootfs。完整流程：

```bash
# 0) 前置：Docker、fnpack（飞牛打包工具）、python3
# 1) 准备 runtime（从镜像导出 rootfs 到 app/vendor/runtime 并清理）
sudo bash scripts/prepare-runtime.sh          # 见脚本内注释，会自动修复 fnOS 解包器的各种坑
cp scripts/start-native.sh app/vendor/runtime/start-native.sh

# 2) 打包（生成已签名 fpk）
fnpack build                                   # 产出 agentbrowser-native.fpk
```

`prepare-runtime.sh` 会做的事（都是**必须**的，否则 fnOS 安装失败）：

- 清空 `proc/dev/sys/tmp/config/run` 运行时残留（含 FIFO 会让打包 tar 挂起）；
- **删除 `var/lib/dpkg`**（dpkg 元数据文件名含 `:`，fnOS 解包器判为非法路径）；
- **绝对符号链接 → 相对链接**（fnOS 解包器不接受绝对符号链接）；
- **删除悬空符号链接**（fnOS 设置目录 ACL 时会 `acl_get_file failed`）。

## 踩坑记录（血泪史，供后来者少走弯路）

打包一个 ~700MB 的原生浏览器包，真机装了好几轮才通。以下每个坑都是**真实遇到并解决**的：

| # | 现象 | 根因 | 解法 |
| --- | --- | --- | --- |
| 1 | 安装报「解压 app.tgz 失败」 | runtime 里有 **303 个绝对符号链接**（`/usr/bin/...`），fnOS 解包器拒绝 | 全部改成相对链接（chroot 内解析结果等价） |
| 2 | 仍「解压失败」，错误日志 `invalid tar entry path: ...dconf-gsettings-backend:amd64.list` | dpkg 元数据**文件名含冒号 `:`**，被判非法路径 | 删除整个 `var/lib/dpkg`（运行时用不到） |
| 3 | 报 `set app dir permissions failed ... acl_get_file failed`(10234) | **373 个悬空符号链接**，设 ACL 时跟随目标失败 | 删除全部悬空符号链接 |
| 4 | 报 `Required application [python312] is not installed` | `manifest` 声明了依赖但依赖没装 | 先装 python312（或让应用中心自动带依赖） |
| 5 | 启动报 `runtime missing: .../app/vendor/runtime` | app.tgz 顶层无 `app/` 包裹，实际路径是 `$APPDIR/vendor/runtime` | `cmd/main` 里修正路径层级 |
| 6 | 页面卡在加载 ~2/3，画面不出来；日志刷 `cannot reuse already awaited coroutine` | 网关用 asyncio 逐请求解析 + 双向 pipe，WebSocket 建连后立即崩 | 网关改为**纯 L4 字节透传** |
| 7 | 能出画面但**没有地址栏/工具栏** | Selkies 2.x 默认**无窗口管理器**，窗口铺满全屏、工具栏被裁到屏幕外 | 启动参数加 `--wm --wm-buttons=...` |
| 8 | 通过 fnos-cli / 网页上传 700MB 包, `http2 timeout awaiting response headers` | 大包走 upload 接口超时 | 改用本地 `appcenter-cli install-fpk`（直接读本地文件） |

## 已知限制

- **平台**：仅 x86（`platform=x86`）；ARM 的 rootfs 不同构，未打包。
- **体积**：fpk 约 700MB（运行时随包自带），首次安装/启动较慢。
- **触屏交互**：手机等触屏设备上，默认为桌面式鼠标交互（拖动=按下左键）。Selkies 网页侧栏可切换
  “One-Finger Scroll / 单指滚动”“Trackpad 触控板”等模式。
- **音频/麦克风**：依赖客户端浏览器授予 iframe 相应权限，部分场景需独立窗口打开。
- **硬件编码**：优先 VAAPI（`/dev/dri` 透传进 chroot）；无 GPU 时回落软件编码。

## 常见问题（FAQ）

**Q: 装完点开一直转圈/白屏？**
检查 `38200`（Selkies）与 `9222`（Chromium）端口是否起来，看 `$TRIM_PKGVAR/info.log`、
`config/.ab-native/selkies.log`、`chromium.log`。

**Q: 升级怎么弄？**
先卸载再安装（`install-fpk` 对已装应用会跳过；卸载时选择「保留数据」即可不丢 profile）。

**Q: 数据在哪？**
`/vol1/@appdata/agentbrowser-native`（`TRIM_PKGVAR`）；卸载时可选删除或保留。

**Q: 能同时开多个浏览器实例吗？**
单实例设计（固定端口 38200/9222）。需要多实例需改端口并注册多个应用。

## 许可与来源

- 运行时：`linuxserver/chromium`（各上游组件授权，含 GPL），Selkies（MIT）。
- 打包与胶水代码（本仓库 `fnos-native/`）：随主仓库许可。
