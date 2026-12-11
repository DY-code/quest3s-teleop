# Quest 头显遥操作 SO-101

VR 项目在 192 服务器的 `/home/vkrobot/VR/vr-teleop-kit`，运行时使用现有的 `lerobot_vk` 环境。

## 1. 接线并打开网页服务

- 打开 Quest 头显，等系统进入主界面，再用支持数据传输的 USB 线把 **Quest 直接接到 192 服务器（`192.168.31.200`）**。确认 Quest 已开启开发者模式。Quest 可以保持 Wi-Fi 关闭。
- 把 **SO-101 从臂接到同一台服务器**并接好电源。请让机械臂周围空旷，并从能安全卸力的姿态启动。
- 在服务器终端执行 `tmux has-session -t vr-quest-relay`。如果会话不存在，用下面的命令启动网页服务。

```bash
tmux new-session -d -s vr-quest-relay 'env -u CAM_TOP -u CAM_LEFT -u CAM_RIGHT /home/vkrobot/anaconda3/envs/lerobot_vk/bin/vr-teleop-relay --host 127.0.0.1 --port 8443'
```

## 2. 在服务器建立 USB 转发

在服务器终端用项目自带的 Linux 版 ADB 检查设备：

```bash
cd /home/vkrobot/VR
./platform-tools/adb devices -l
```

首次连接这台服务器时，在头显里点「允许 USB 调试」。如果显示 `unauthorized`，授权后重新检查。设备状态为 `device` 后，在同一个终端执行：

```bash
./platform-tools/adb -d reverse tcp:8443 tcp:8443
./platform-tools/adb -d reverse --list
```

列表应包含 `tcp:8443 tcp:8443`。这条规则把 Quest 上的 `localhost:8443` 转到服务器的 `127.0.0.1:8443`。如果服务器连接了多个 ADB USB 设备，把本节命令中的 `-d` 换成 `-s <Quest序列号>`，序列号可从 `devices -l` 的第一列查看。拔插 USB 后重新执行转发命令。

戴上头显，在 Quest 浏览器打开 **http://localhost:8443/**。看到绿色 `Ready` 后点一次 `Start Teleop`，随后松开右手柄握把和食指扳机。进入遥操作会话后仍可能看到现实环境，这是透视模式。

也可以在建立转发后，从服务器终端打开头显网页：

```bash
./platform-tools/adb -d shell am start -a android.intent.action.VIEW -d http://localhost:8443/ -p com.oculus.browser
```

## 3. 启动并操控从臂

在 192 的终端执行：

```bash
/home/vkrobot/VR/quest_so101.sh
```

启动脚本会使用从臂 ID `my_awesome_follower_arm`、USB 序列号 `5AB0180732`，以及 2026-08-20 的 `~/.cache/huggingface/lerobot/calibration/robots/so_follower/my_awesome_follower_arm.json`。如果意外出现标定不一致提示，按 `Ctrl+C` 暂停并核对硬件与标定路径。

启动时夹爪会缓慢移到 10% 开度，从臂会用约 6 秒移到初始位。真机平移和旋转倍率最高为 0.5×，即使网页保留了更高的滑块值。终端出现 `rest pose reached` 和 `vr-teleop running` 后，先按一下右手柄侧握键再松开。松开时用手柄当时的位姿和机械臂保持的目标位姿重新对齐，之后机械臂跟随。按住侧握键会暂停手臂和夹爪跟随，此时可以挪动手柄。再次松开会重新对齐并继续跟随。追踪中断后，先松开侧握键，再按下并松开一次。

跟随期间，缓慢扣动或松开食指扳机，经过与夹爪当前开度对应的位置后，扳机才接管。启动后的 10% 开度对应扳机扣下约八成。接管后，扣到底对应 0% 开度，完全松开对应 60% 开度。请在运行终端保留可随时停止程序的方式。

## 4. 结束

先让从臂回到可安全卸力的低位并确保有稳固支撑，再在运行脚本的终端按 `Ctrl+C`。退出时电机可能卸力。用完可以关闭头显页面，再拔下 Quest 的 USB 数据线。本流程只做真机遥操作，采集 LeRobot 数据需要另外启动录制程序。
