# AI 浏览器（原生版）· agentbrowser-native

在飞牛 NAS（fnOS）上以**原生应用**形式运行的远程 Chromium 浏览器，**不依赖 Docker**。

浏览器运行时（Chromium + Selkies 串流 + Wayland 桌面栈）随安装包自带，用 `chroot`
直接在本机运行；通过飞牛统一网关（`app.sock`）访问，进入前需登录飞牛账号，不裸露公网。
内置 Chrome DevTools Protocol（CDP），可供本地 AI 代理连接做网页自动化。

> 本仓库**只包含源码与打包配置**。约 2.1GB 的浏览器运行时（`app/vendor/runtime/`）
> 和构建产物 `.fpk` 不入库，构建时从基础镜像现取（见下文「构建」）。

---

## 目录结构

```
agentbrowser-native/
├── manifest              # 应用元信息（名称/版本/平台/依赖等）
├── ICON.PNG / ICON_256.PNG
├── config/
│   ├── privilege         # 运行身份（run-as root，加入 render/video/audio 组）
│   └── resource          # 数据共享、api-scope、systemd-unit（原生而非 docker-project）
├── cmd/
│   ├── main              # 生命周期主脚本：start/stop/restart/status + 各回调
│   ├── install_callback  # 均为转发到 `main <子命令>` 的薄壳
│   ├── install_init
│   ├── uninstall_callback
│   ├── upgrade_*
│   └── config_*
├── wizard/
│   ├── install           # 安装向导文案
│   └── uninstall         # 卸载向导（是否删除数据）
└── app/
    ├── gateway.py        # 宿主侧网关：unix socket → Selkies，纯 L4 字节透传（含 WebSocket）
    ├── ui/
    │   ├── config        # 桌面入口（iframe + gatewaySocket/gatewayPrefix）
    │   └── images/
    └── vendor/runtime/   # 【不入库】浏览器运行时 rootfs（构建时生成）
```

## 工作原理

1. **安装**：应用中心把 `app.tgz` 解到 `target/`（即 `/vol1/@appcenter/agentbrowser-native`）。
2. **启动**（`cmd/main start`）：
   - `chroot` 进 `vendor/runtime`，运行 `start-native.sh`：
     - 起 **Selkies**（WebSocket 串流 + 内建窗口管理器 `--wm`）监听 `38200`
     - 起 **Chromium**（`--remote-debugging-port=9222`）作为 Wayland 客户端
   - 在宿主起 `gateway.py`：监听 `app.sock`，把飞牛网关转发来的请求透传给 Selkies。
3. **访问**：飞牛桌面图标 → `ui/config` 声明的 iframe，经 `app.sock` 走网关到 Selkies。

## 依赖

- fnOS ≥ 1.1.3100，x86 架构
- 应用中心安装 **python312**（`manifest` 的 `install_dep_apps` 会自动带上）——网关用它
- 宿主需支持 `chroot` 与 `mount --bind`（以 root 运行，见 `config/privilege`）

## 构建

运行时来自 `linuxserver/chromium` 镜像的 rootfs。完整构建步骤：

```bash
# 1) 准备 runtime（从镜像导出 rootfs 到 app/vendor/runtime/）
#    docker create linuxserver/chromium:latest
#    docker export <容器> | tar -x -C app/vendor/runtime/
#    （再清理 proc/dev/sys/tmp、清空 config、去掉悬空/绝对符号链接与非法文件名，详见 scripts/prepare-runtime.sh）

# 2) 打包（生成签名 fpk）
fnpack build      # 产出 agentbrowser-native.fpk
```

> 由于 fnOS 解包器较严格，runtime 需满足：无绝对符号链接、无悬空符号链接、
> 文件名不含 `:` 等特殊字符（dpkg 元数据 `var/lib/dpkg` 已剔除）。

## 许可与来源

- 运行时：`linuxserver/chromium`（GPL/各上游组件授权），Selkies-GStreamer（MIT）
- 打包与胶水代码：本仓库
