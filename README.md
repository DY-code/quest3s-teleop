# Quest 3S 双臂遥操作与数据采集

本项目在 Ubuntu 服务器上运行，以 Quest 3S 的左右手柄分别操控两台 SO‑101，并可将双臂关节状态、控制目标和两路相机视频采集为本地 LeRobot 数据集。本文按当前服务器 `/home/vkrobot/VR` 的配置说明日常使用和维护。

注意：
- Quest 开机时会自动尝试连接海外 Meta 服务器进行系统验证，若网络无法访问外网会导致 DNS 长时间无响应，Quest 卡在主空室无法正常弹出界面和响应按键。若开机后出现类似情况，尝试将 Quest 带到无网络区域重新开机（关闭 wifi 可以避免此类情况，但并非最优方案）。
- 为实现 Quest 通过 wifi 与服务器通信，本方案用服务器 mihomo 接管 Quest 的普通 DNS 请求（meta.com 及其子域名的 A 查询），直接返回一个无效地址 0.0.0.0，从而避免 Quest 卡在等待 DNS 请求的进程中。

## 设备与接线

| 设备 | 当前连接与用途 |
| --- | --- |
| Quest 3S | 通过 Wi‑Fi 访问服务器的 HTTPS 网页，通过 WebSocket 发送 WebXR 位姿。 |
| 右臂 | SO‑101 从臂，USB 接服务器，串口标识尾段为 `5AB0180732-if00`。右手柄食指扳机控制夹爪。 |
| 左臂 | 原 SO‑101 主臂，USB 接同一服务器，串口标识尾段为 `5AE6086309-if00`。它作为执行臂，由左手柄操控，左手柄食指扳机驱动实体扳机。 |
| `camera1`、`camera2` | 两台 USB 相机均接服务器。`camera1` 是 `USB_Camera_CN02KX4NLG0004ABK00`，`camera2` 是 `RMONCAM_FHD_1080P`。 |

固定串口名在 `/dev/serial/by-id/` 下，固定相机名在 `/dev/v4l/by-id/` 下。接线变更后可用以下命令核对，保留 `by-id` 名称可以避免 `/dev/ttyACM*` 或 `/dev/video*` 编号变化带来的错配。

```bash
cd /home/vkrobot/VR
ls -l /dev/serial/by-id/ /dev/v4l/by-id/
./quest_so101_dual.sh preflight
./quest_so101_dual.sh record-preflight
```

`preflight` 只读检查双臂串口、标定、扭矩和当前姿态。`record-preflight` 单独检查两路相机的取帧速率及配对。两条命令都可在正式操控前运行。

## 服务器环境和项目配置

- 启动脚本使用 `/home/vkrobot/anaconda3/envs/lerobot_vk/bin`。当前环境为 Python 3.12、LeRobot 0.6.2、Rerun SDK 0.33.1，并包含本地 `vr-teleop-kit`、OpenCV、MuJoCo 和 HTTPS 中继依赖。启动脚本通过 `tmux` 管理中继和控制进程。
- [双臂配置](config/quest_so101_dual.json) 保存左臂端口、关节方向、实体扳机行程、两臂初始关节角和标定文件名。左右臂两份标定与主配置放在同一个 [config/](config/) 目录。右臂端口在 [双臂控制程序](vr-teleop-kit/examples/teleop_so101_dual.py) 的 `RIGHT_PORT` 中配置。
- 两台机械臂的 URDF 位于 [SO-ARM100/Simulation/SO101/](SO-ARM100/Simulation/SO101/)。服务器根据手柄相对位姿计算末端目标，并通过逆运动学得到关节角。终端同时显示原始头显位姿和右摇杆轴值，供观察。
- 更换相机时，在 [相机配置](vr-teleop-kit/src/vr_teleop_kit/dual_camera.py) 更新对应的 `by-id` 路径。更换机械臂、控制板或电机后，重新核对串口、标定和初始姿态，再启动控制。

## Quest 网络和 Mihomo

在 Quest 的 wifi-高级选项中填入对应设置，连接 VKROBOT_H_5G，用 Quest 自带浏览器（按下右手柄 Meta 键可打开应用菜单）打开完整的 https:// 网页地址。

| 项目 | 当前配置 |
| --- | --- |
| 服务器 Wi‑Fi 网卡 | `wlp0s20f3` |
| 服务器 Wi‑Fi 地址 | `192.168.31.200` |
| Quest 静态 IPv4 地址 | `192.168.31.128` |
| 网络前缀长度 | `24` |
| Quest IPv4 网关 | `192.168.31.200` |
| Quest DNS 和 Wi‑Fi 代理 | DNS `1.1.1.1`、`1.0.0.1`，Wi‑Fi 代理选「无」 |
| Quest 操作网页 | [https://192.168.31.200:8443/?mode=dual](https://192.168.31.200:8443/?mode=dual) |

### Mihomo 的范围

管理平台需要常开。服务器上的 `mihomo-quest-dns.service` 使用 `/usr/local/bin/mihomo` 和 `/etc/mihomo-quest-dns/config.yaml`，在 `192.168.31.200:1053` 提供 DNS。只将从 `wlp0s20f3` 进入、源地址为 Quest `192.168.31.128/32` 的 TCP/UDP 53 查询转给该监听端口。现有 `*.meta.com` 策略对 A 查询返回 `0.0.0.0`，对验收用的 AAAA、HTTPS 查询返回空答案。

Mihomo 的 TUN、`auto-route`、`auto-redirect` 均关闭。宿主机默认路由、系统 DNS 和管理平台回包继续走原有路径。Quest 的 `8443` HTTPS/WSS 直接通过局域网连接服务器。专用 DNS 覆盖普通 53 端口查询，Quest 的加密 DNS 经独立连接处理。遥操作验收以网页和手柄通信为准。

### 验收、重配与撤回

当前服务器已安装并启用 Quest 专用 DNS 的开机启动项。可在服务器终端用以下命令查看运行状态。

```bash
systemctl is-active mihomo-quest-dns.service
systemctl is-active mihomo.service
sudo ./temp/switch_quest_dns.sh status
```

预期专用服务为 `active`，旧 `mihomo.service` 为 `inactive`。`status` 同时检查本机 DNS 应答和专用防火墙规则，并显示 Quest 转发的计数。以管理平台客户端实际发起请求、收到回包作为平台验收，再用 Quest 打开 `8443` 网页验证双手柄通信。

[DNS 切换脚本](temp/switch_quest_dns.sh) 用于首次切换或撤回后重新应用。脚本先在回环地址验证新配置，再停用旧的全局服务，最后询问管理平台和 Quest 的验收结果。日常启动遥操作只检查 Mihomo 状态。需要退出专用 DNS 时，可用以下命令撤回。

```bash
sudo ./temp/switch_quest_dns.sh rollback
```

撤回会停止专用服务并移除对应转发规则，旧全局服务保持停用。旧安装包和排障材料留在 [archive/](archive/)，当前网络配置以专用 DNS 为准。

## 双臂遥操作

```bash
cd /home/vkrobot/VR
./quest_so101_dual.sh run
```

1. **执行命令前，确认两臂运动范围空旷。** 双手柄验收通过后，两臂会自动缓慢回到各自的初始位，无需在服务器输入 `yes`。
2. 在 Quest 打开上述网页。进入前选择沉浸模式、相机和「显示状态提醒」。透视叠加保留真实环境背景，可选「关闭」「camera1」「camera2」或「两路同时显示」。相机沉浸将相机画面显示在主要视野内，至少选一路。两种模式下，双路画面都是等大并排，`camera1` 在左、`camera2` 在右。等所选相机都显示「已就绪」后即可进入。状态提醒默认开启，关闭时整个底部状态面板隐藏，包括故障提示。
3. 点 **Start Teleop**，移动左右手柄各约 10 cm，等待服务器验收和两臂回位。
4. 每侧先松开侧握键，再按下并松开，开始跟随。跟随中按住侧握键可暂停本侧并重新对齐，松开后继续。

**操作比例。** 右手柄短按 **A** 降低一档动作幅度，短按 **B** 提高一档。左右臂共用 **25% / 50% / 75% / 100% / 125%** 五档，松开后保持当前档位。每次启动双臂程序默认 **100%（1:1）**，同一网页主动停止后再进入会保留当前档位。比例同时作用于平移和旋转，实际运动受可达范围和关节限位约束。切档时，下方状态栏短暂显示新档位。

**暂停与恢复。** 单侧位姿满 1 秒未更新时，本侧暂停发送新目标。信号恢复后，按该侧的侧握键流程继续。主动点 **Stop Teleop** 时，两臂保持当前位置。同一网页再次点 **Start Teleop** 后，等待双手柄恢复，再各自完成侧握操作，可在当前位置继续。切换相机可先主动停止，再从同一网页选好相机并重新进入。

**故障与退出。** 意外退出 WebXR、网页断连或串口异常会锁定双臂。排除故障后，先支撑机械臂并确认可以安全卸力，再结束旧进程并重新启动。以下命令会停止双臂及网页中继。

```bash
./quest_so101_dual.sh stop
```

## LeRobot 数据采集

在**服务器桌面终端**执行。Rerun 在服务器桌面显示相机和关节数据。

```bash
./quest_so101_dual.sh record-preflight &&
  ./quest_so101_dual.sh record local/dual_pick "把方块移到托盘"
```

操作网页和双手柄验收与 `run` 相同。待两臂就绪后，Quest 和独立终端都可以控制 episode。

| 操作 | Quest | 独立终端 |
| --- | --- | --- |
| 开始录制 | 左手柄 `Y` | `S` |
| 结束并保存 | 再按左手柄 `Y` | `E` |
| 废弃当前 episode | 左手柄 `X` 长按约 1 秒 | `D` |

独立终端先运行 `./quest_so101_dual.sh record-keys`。按 `Q` 只退出该按键面板。录制中主动停止遥操作、发生共享故障或两路相机无法配对时，当前未保存的 episode 按废弃处理。

数据默认保存在 `~/.cache/huggingface/lerobot/local/dual_pick`，也可由 `HF_LEROBOT_HOME` 指定 LeRobot 根目录。每条 episode 以 **640×480、15 FPS** 保存两路同步视频、双臂实际关节位置 `observation.state` 和最近成功发送的关节目标 `action`。两组关节向量均为 12 维，先右臂后左臂，每侧包含 6 个电机。原始 Quest 位姿不写入数据集。Quest 预览与采集共用相机取帧源，网页的显示选项独立于双路录制。同名数据集在任务描述和格式一致时继续追加。

## 排障和文件位置

| 现象 | 检查方法 |
| --- | --- |
| Quest 网页打不开 | 核对 Quest 与服务器的 Wi‑Fi、IP 和 `8443` 地址。先运行 `./quest_so101_dual.sh start`，再用 `check` 检查网页和手柄。 |
| 手柄有画面但机械臂暂停 | 检查终端位姿读数与 `dual-arm.log`，区分单侧超时和共享锁定，按对应流程恢复。 |
| 相机预检失败 | 查看 `record-preflight` 的实测 FPS 和读帧失败次数。双路预检门槛为每路 13.5 FPS，最终采集目标为 15 FPS。核对 USB 接线、补光和设备占用。 |
| 标定与电机不一致 | 对照报错中的串口、电机 ID、零偏和行程，检查是否接反或用了另一台臂的文件。标定和姿态通过 `preflight` 后再运行。 |
| Rerun 窗口未出现 | 在服务器桌面终端启动 `record`，用 `/home/vkrobot/anaconda3/envs/lerobot_vk/bin/rerun --version` 核对版本，并检查 `dual-arm.log`。 |
| 管理平台回包异常 | 用平台客户端发起实际请求，同时检查专用 DNS 与旧 Mihomo 的运行状态。旧全局服务应保持停用。 |

服务器日志默认在 `~/.local/state/quest-so101-wifi/` 下。`quest-check.log` 记录左右手柄首帧、位移达标时间、同帧有效计数、最近收帧和超时或取消。`relay.log` 记录中继连接，`dual-arm.log` 记录双臂控制和采集。

| 位置 | 用途 |
| --- | --- |
| [quest_so101_dual.sh](quest_so101_dual.sh) | 双臂遥操作、采集与预检的日常入口。 |
| [quest_so101_wifi.sh](quest_so101_wifi.sh)、[test_quest_web.py](test_quest_web.py) | HTTPS 中继启动、Quest 网页和手柄验收。 |
| [config/](config/)、[SO-ARM100/](SO-ARM100/) | 实机配置、标定和模型。 |
| [vr-teleop-kit/](vr-teleop-kit/) | 网页、中继、双臂控制和采集实现。 |
| [temp/](temp/)、[archive/](archive/) | 一次性维护入口和历史资料。 |
