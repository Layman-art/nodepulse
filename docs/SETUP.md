# 节点准备指南

rigdeck 对节点只有一个要求：**能 SSH 登录**。下面是三种常见情况。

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
rigdeck node add desk --host <上面的 IP> --user <Windows 用户名>
```

说明：

- 如果你用的是**微软账户**登录 Windows，SSH 用户名一般是 `C:\Users\` 下的那个文件夹名，密码是微软账户密码（不是 PIN）。
- 管理员账户的公钥要写进 `C:\ProgramData\ssh\administrators_authorized_keys`，并且这个文件只能由 Administrators 和 SYSTEM 访问。rigdeck 会自动处理（用 SID 授权，中文系统同样适用）。
- `nvidia-smi` 随 NVIDIA 驱动安装，位于 `C:\Windows\System32`，无需额外配置。
- 任务通过 `Win32_Process.Create` 启动，SSH 断开后不会被 sshd 连带杀掉。
- 如果训练在 conda 环境里：`rigdeck node set desk env_setup="call C:\Users\me\miniconda3\Scripts\activate.bat torch"`。

## Windows + WSL2

如果你的训练环境在 WSL2 里，推荐直接 SSH 进 WSL：

```bash
# 在 WSL 里
sudo apt install -y openssh-server
sudo sed -i 's/^#\?Port .*/Port 2222/' /etc/ssh/sshd_config
sudo service ssh start
```

Windows 11 22H2+ 建议在 `%UserProfile%\.wslconfig` 里开启镜像网络，这样 WSL 直接用 Windows 的 IP：

```ini
[wsl2]
networkingMode=mirrored
```

然后 `wsl --shutdown` 重启 WSL，并在 Windows 防火墙放行 2222 端口。Mac 上：

```bash
rigdeck node add laptop --host <Windows 的 IP> --port 2222 --user <WSL 用户名>
```

在 WSL 里 `nvidia-smi` 可以直接用（Windows 驱动自动映射），rigdeck 的 GPU 监控和 `CUDA_VISIBLE_DEVICES` 都正常工作。

> 同一台机器可以同时作为两个节点加进来（Windows 原生 22 端口 + WSL 2222 端口），但它们共享同一块 GPU，监控会显示两次。

## Linux

```bash
sudo apt install -y openssh-server && sudo systemctl enable --now ssh
```

## 云 GPU 平台

平台一般会给出类似 `ssh -p 41022 root@connect.region-x.example.com` 的登录命令和密码：

```bash
rigdeck node add cloud1 --host connect.region-x.example.com --port 41022 --user root \
    --env-setup "source /root/miniconda3/bin/activate" --tag rented
```

不想输密码的话，把 `rigdeck key show` 的输出贴进平台的「SSH 公钥」设置，再 `rigdeck node add ... `。

需要跳板机时用 `--jump <另一个节点名>`。

## 不在同一个网络

把所有机器装上 [Tailscale](https://tailscale.com)（或 ZeroTier 等），用 tailnet IP / MagicDNS 名字作为 `--host`。笔记本带出门也能连回家里的台式机。

## 排错

```bash
rigdeck node test desk       # 连接、识别系统、列出硬件、测往返时延
rigdeck probe show windows   # 看会在节点上跑的完整采集脚本
```

仪表盘下方的 **Wire** 面板列出了 rigdeck 执行过的每一条命令、耗时和退出码。
