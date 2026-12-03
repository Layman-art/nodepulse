# 节点准备指南

NodePulse 对节点只有一个要求：**能 SSH 登录**。下面是常见环境配置方法。

## Windows 原生（OpenSSH Server）

以管理员身份打开 PowerShell：

```powershell
# 1. 安装并启动 OpenSSH Server（Windows 10 1809+ / Windows 11 自带）
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic

# 2. 防火墙（安装时通常已自动创建，确认一下）
Get-NetFirewallRule -Name *OpenSSH-Server* | Select-Object Name, Enabled

# 3. 查本机 IP
ipconfig | findstr IPv4
```

然后在 Mac 上：

```bash
nodepulse node add desk --host <上面的 IP> --user <Windows 用户名>
```

说明：

- 如果你用的是**微软账户**登录 Windows，SSH 用户名一般是 `C:\Users\` 下的那个文件夹名，密码是微软账户密码（不是 PIN）。
- 管理员账户的公钥要写进 `C:\ProgramData\ssh\administrators_authorized_keys`，并且这个文件只能由 Administrators 和 SYSTEM 访问。NodePulse 会自动处理（用 SID 授权，中文系统同样适用）。
- `nvidia-smi` 随 NVIDIA 驱动安装，位于 `C:\Windows\System32`，无需额外配置。
- 任务通过 `Win32_Process.Create` 以 `BelowNormal` 优先级启动：SSH 断开后不会被连带杀掉，且保持桌面流畅不卡死（GPU 依然可跑满 100%）。
- 如果训练在 conda 环境里：`nodepulse node set desk env_setup="call C:\Users\me\miniconda3\Scripts\activate.bat torch"`。

## Windows + WSL2（Ubuntu 26.04 等）

如果你的训练环境在 WSL2（例如 Ubuntu 26.04）里，推荐直接 SSH 进 WSL：

1. 在 Windows 上创建或编辑 `%UserProfile%\.wslconfig`，开启镜像网络（让 WSL 直接共享 Windows 的局域网 IP）：

```ini
[wsl2]
networkingMode=mirrored
```

在 Windows PowerShell 重启 WSL：`wsl --shutdown`，然后重新打开 Ubuntu。

2. 在 WSL Ubuntu 里安装并启动 OpenSSH（用 `2222` 端口，避免与 Windows 自带 22 端口冲突）：

```bash
sudo apt update && sudo apt install -y openssh-server
sudo sed -i 's/^#\?Port .*/Port 2222/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication yes/' /etc/ssh/sshd_config
sudo systemctl enable --now ssh || sudo service ssh start
```

3. 在 Windows 管理员 PowerShell 放行 2222 端口并查看局域网 IP：

```powershell
New-NetFirewallRule -DisplayName "WSL SSH 2222" -Direction Inbound -Protocol TCP -LocalPort 2222 -Action Allow
ipconfig | findstr IPv4
```

4. 在 Mac 上接入（输一次 WSL 密码即可自动装好免密密钥）：

```bash
nodepulse node add win1 --host <Windows IP> --port 2222 --user <Ubuntu 用户名>
```

在 WSL 里 `nvidia-smi` 可直接使用（Windows 驱动自动透传），NodePulse 的 GPU 监控、CPU 监控与 `CUDA_VISIBLE_DEVICES` 都会正常工作。

## Android 手机（Termux，如 Xiaomi 15 Ultra）

1. 从 [F-Droid](https://f-droid.org/packages/com.termux/) 或 GitHub Releases 安装 **Termux**（不要用 Google Play 旧版）。
2. 打开 Termux，安装并启动 OpenSSH（Termux 默认端口 `8022`）：

```bash
pkg update && pkg upgrade -y
pkg install -y openssh
passwd                 # 设置一次 SSH 密码（仅首次配对用）
whoami                 # 记下用户名，如 u0_a321
ifconfig               # 或在手机「WLAN 详情」里查看局域网 IP
termux-wake-lock       # 防止锁屏后后台断连
sshd                   # 启动 SSH 服务（监听 8022 端口）
```

3. 在小米 HyperOS 设置中将 Termux 设为「省电策略 → 无限制」并开启「自启动」，避免后台被杀。
4. 在 Mac 上接入：

```bash
nodepulse node add mi15u --host <手机 IP> --port 8022 --user <whoami 输出> --tag android
```

> 手机非 root 环境下 Android 会限制读取 `/proc/stat`，NodePulse 已内置兼容回退，可正常展示 Android 版本、芯片型号、内存及 Termux 侧 CPU 占用，并可跑 Python / llama.cpp 等轻量 CPU 任务。

## Linux

```bash
sudo apt install -y openssh-server && sudo systemctl enable --now ssh
```

## 云 GPU 平台

平台一般会给出类似 `ssh -p 41022 root@connect.region-x.example.com` 的登录命令和密码：

```bash
nodepulse node add cloud1 --host connect.region-x.example.com --port 41022 --user root \
    --env-setup "source /root/miniconda3/bin/activate" --tag rented
```

不想输密码的话，把 `nodepulse key show` 的输出贴进平台的「SSH 公钥」设置，再 `nodepulse node add ...`。

需要跳板机时用 `--jump <另一个节点名>`。

## 不在同一个网络

把所有机器装上 [Tailscale](https://tailscale.com)（或 ZeroTier 等），用 tailnet IP / MagicDNS 名字作为 `--host`。笔记本带出门也能连回家里的台式机。

## 排错

```bash
nodepulse node test desk       # 连接、识别系统、列出硬件、测往返时延
nodepulse probe show windows   # 看会在节点上跑的完整采集脚本
```

仪表盘右上角 `>_` 按钮可打开 **SSH 通信日志**，查看每一条执行过的命令、耗时和退出码。
