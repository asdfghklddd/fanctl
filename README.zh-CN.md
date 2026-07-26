# fanctl — 夺回 Mac 风扇的控制权

Apple Silicon Mac 的本地风扇控制器：网页仪表盘、真实 RPM 自定义曲线、性能监控（CPU 功耗 / P·E 簇频率 / 降频状态）。零第三方依赖。

[English README](README.md)

macOS 的默认策略极度偏向静音：M4 Mac mini 的 CPU 簇烧到 80°C+ 时风扇还趴在 1000rpm 最低转速，芯片靠 thermal pressure **悄悄降频**保命——你感受到的就是"中温状态性能变差"。fanctl 让你自己决定风扇几度开始转、转多快。

## 功能

- **网页仪表盘**（`http://127.0.0.1:8737`，仅本机可见）：实时温度、转速、CPU 功耗、P/E 簇频率、**散热压力（是否在降频）**
- **真实 RPM 曲线**：性能 / 激进 / 均衡 / 安静 四预设 + 可视化曲线编辑器（2~8 个点，温度 → 转速）
- **常驻底速**：低温时也保持指定转速（如 1800rpm），不让热量积累——要性能不要优雅
- **一键烤机**：60 秒全核满载验证曲线效果，图表实时反馈
- **过热通知**、**CSV 导出**（约 3 小时历史）、**全传感器面板**、**开机自启**、**配置持久化**
- **多重保险**，见下文安全设计

## 环境要求

- Apple Silicon Mac（在 M4 Mac mini 上开发验证；M1~M3 理论通用，SMC 风扇键位一致）
- Xcode Command Line Tools（`xcode-select --install`，用于一次性编译 C 辅助工具）
- 系统自带 Python 3，无需任何 pip 包

不支持 Intel Mac（SMC 写入机制不同）。

## 快速开始

```bash
git clone https://github.com/asdfghklddd/fanctl.git
cd fanctl
make                          # 编译 smc_fan
sudo python3 fan_server.py    # 或直接在 Finder 双击 fanctl.command
```

浏览器会自动打开仪表盘。改转速必须 root（SMC 写入是特权操作），只读监控不需要。

偏好纯命令行：`sudo ./fan_curve.sh aggressive`，同样的曲线逻辑、没有网页。

## 曲线预设（温度°C : 转速rpm，0 = 该温度以下不强制）

| 预设 | 曲线 | 适合 |
|---|---|---|
| performance | 45:1800 → 55:2800 → 65:3800 → 75:4900 | 跑模型/编译/长时间重负载 |
| aggressive | 52:0 → 62:2800 → 75:4300 → 85:4900 | 日常性能优先 |
| balanced | 58:0 → 70:2400 → 82:3700 → 92:4900 | 平衡 |
| quiet | 65:0 → 75:2200 → 88:3700 → 95:4900 | 夜间/录音 |

配合**常驻底速**（如 1800rpm）可实现"永不交还系统、全程自主控制"。

## 安全设计

风扇控制是"安全方向"的干预——这个工具只会让机器比原厂更凉，且有多重保险：

1. 目标转速在 C 工具层就被钳制在硬件上报的 min~max 范围内，写不出停转或超转
2. 一切退出路径（Ctrl+C、SIGTERM、关终端窗口的 SIGHUP、页面退出按钮、崩溃时的 atexit）都恢复系统自动控制
3. 即使被 `kill -9`，风扇也只是停在"比原厂更凉"的转速，重启后 SMC 自动复位
4. HTTP 服务只绑定 127.0.0.1

## HTTP API

见英文 README 的 API 表，接口完全一致。

## 卸载

```bash
sudo launchctl bootout system/com.fanctl.daemon 2>/dev/null
sudo rm -f /Library/LaunchDaemons/com.fanctl.daemon.plist
sudo ./smc_fan auto
# 然后删除文件夹即可
```

## 常见问题

- **功耗/频率一直"采样中…"**：你的芯片 powermetrics 输出格式可能不同，首次采样原始输出在 `/tmp/fanctl_powermetrics_sample.txt`，提 issue 附上该文件
- **写入失败提示 sudo**：改转速必须以 root 运行服务
- **8737 端口被占**：`sudo python3 fan_server.py --port 8888`

## 免责声明

本软件会写入 SMC（系统管理控制器）。设计上它只会比原厂策略更激进地散热，且所有写入都钳制在硬件上报范围内，但使用风险自负。MIT 协议，见 [LICENSE](LICENSE)。
