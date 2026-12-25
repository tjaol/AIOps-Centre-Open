# 用手机访问指挥面板（Tailscale）

最省事的办法：在面板顶部点 **📱 手机访问**，照着那一页的 4 步做（只需做一次）。下面是同样的内容。

面板端口仍然只绑在电脑本机（127.0.0.1），不在公网出现。手机通过你自己的 Tailscale 私有网络连到电脑，Tailscale 负责 HTTPS 证书。

安卓手机可以装原生应用，见 [安卓应用.md](安卓应用.md)。

## Windows（一键）

1. **电脑上**：双击 AIOpsCentre 文件夹里的 `手机访问-开启.cmd`，问什么直接回车。它会（ADR-145）：
   - 检查面板在运行；
   - 没装 Tailscale 就用 winget 自动装（没有 winget 就打开下载页）；
   - 没登录就打开登录页（Google / 微软 / Apple 账号都行，记住是哪个）；
   - `ADMIN_TOKEN` 是默认值或短于 16 位时，问你要不要换成 48 位随机口令：写进 `.env`、重启 api 和 worker（数据不受影响）、新口令复制到剪贴板；
   - 运行 `tailscale serve --bg <WEB_PORT>`（第一次会给一个链接，点开点 Enable 打开 HTTPS）；
   - 把手机地址 `https://<电脑名>.<tailnet>.ts.net` 告诉面板，问你要不要“插电时不睡眠”，最后打开面板的“手机访问”页。
2. **手机上**：装 Tailscale App（页面上有二维码），用和电脑**同一个账号**登录，打开连接开关。
3. **手机扫码**：用相机扫“手机访问”页上的二维码。点“显示免输口令的登录码”会换成带口令的码（显示 60 秒，口令放在网址 `#` 后面，不会发到服务器也不进日志），扫完直接进去。
4. **添加到主屏幕**：iPhone 在 Safari 点“分享 → 添加到主屏幕”（Chrome 也行：地址栏右边的分享图标 → 添加到主屏幕，iOS 16.4+）；安卓 Chrome 点“⋮ → 添加到主屏幕 / 安装应用”（或页面上的“安装到主屏幕”按钮）。iPhone 的主屏幕图标要单独登录一次：先在页面上点“复制口令”，第一次从主屏幕打开时点登录框旁的“粘贴口令”。

关闭：双击 `手机访问-关闭.cmd`（即 `tailscale serve reset`）。查看状态：`.\scripts\phone-access.ps1 status`。

## Mac / Linux（手动）

```bash
openssl rand -hex 32            # 把输出填到 .env 的 ADMIN_TOKEN=，然后 ./scripts/start.sh
tailscale serve --bg 8080       # Mac App Store 版命令在 /Applications/Tailscale.app/Contents/MacOS/Tailscale
tailscale serve status          # 显示 https 地址
```

然后同上第 2–4 步。关闭：`tailscale serve reset`。

## 注意

- **电脑不能睡眠**：Windows 的开启脚本会帮你设“插电时不睡眠”；Mac 在系统设置 → 电池里设置，或运行 `caffeinate -dimsu &`。
- **不要用 `tailscale funnel`**：那会把面板放到公网。
- 想更稳妥：`.env` 里 `MULTI_USER_ENABLED=true`，给手机单独建一个 operator 账号；手机丢了在“用户”页作废它即可。
- 登录失败限流按真实访客地址计算（手机的 100.x 地址）：同一设备 10 分钟内输错 20 次会被锁 10 分钟，不影响其他设备。
- **推送提醒（ADR-146）**：手机从主屏幕图标打开「📱 手机访问」页，点「开启推送」，允许通知即可，不用任何账号或 key（iPhone 需 iOS 16.4 以上）。想用 Bark：在同一张卡片里粘贴 Bark key，保存即生效，不用改 `.env`、不用重启。
