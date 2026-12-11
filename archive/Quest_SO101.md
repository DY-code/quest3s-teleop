# Quest 头显遥操作 SO-101

VR 项目在 192 服务器的 `/home/vkrobot/VR/vr-teleop-kit`，运行时使用现有的 `lerobot_vk` 环境。

## 1. 接线并打开网页服务

- 先打开 Quest 头显，等系统进入主界面，再用可传数据的 USB 线把 **Quest 接到 Windows 电脑**，点击头显弹窗中的“允许”。把 **SO-101 从臂接到 192 服务器**并接好电源。请让机械臂周围空旷，并从能安全卸力的姿态启动。
- 在 192 的终端执行 `tmux has-session -t vr-quest-relay`。如果会话不存在，用下面的命令启动网页服务。

```bash
tmux new-session -d -s vr-quest-relay 'env -u CAM_TOP -u CAM_LEFT -u CAM_RIGHT /home/vkrobot/anaconda3/envs/lerobot_vk/bin/vr-teleop-relay --host 127.0.0.1 --port 8443'
```

## 2. 在 Windows 建立 USB 转发

继续使用已装好 ADB、且已获 Quest USB 调试授权的 Windows 电脑时，按本节下方的常规步骤操作，已有的 SSH 转发窗口可以沿用。换电脑或首次配置时，直接看本节的「换一台 Windows 电脑时」。

在一个 PowerShell 窗口执行下面的命令，并保持窗口打开。若正使用同一个 18443 转发，沿用现有窗口即可。

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:18443:127.0.0.1:8443 vkrobot@192.168.31.200
```

在另一个 PowerShell 窗口执行以下命令。头显弹出 USB 调试确认时，点「允许」。设备状态应为 `device`。

```powershell
$questAdb = "$env:LOCALAPPDATA\gcy-quest-tools\platform-tools\adb.exe"
& $questAdb devices -l
& $questAdb reverse tcp:8443 tcp:18443
```

戴上头显，在 Quest 浏览器打开 **http://localhost:8443/**。看到绿色 `Ready` 后点一次 `Start Teleop`，随后松开右手柄握把和食指扳机。进入遥操作会话后仍可能看到现实环境，这是透视模式。

如果在头显里找不到浏览器，可以在执行完 USB 转发后，用同一个 Windows PowerShell 窗口直接打开头显网页。

```powershell
& "$env:LOCALAPPDATA\gcy-quest-tools\platform-tools\adb.exe" shell am start -a android.intent.action.VIEW -d http://localhost:8443/ -p com.oculus.browser
```

### 换一台 Windows 电脑时

服务器端仍按第 1 步启动网页服务。新电脑需要能连到 192 服务器，Quest 可以保持 Wi-Fi 关闭。

1. 在新电脑的 PowerShell 运行 `ssh vkrobot@192.168.31.200`，确认能登录。首次连接时，核对服务器主机指纹后再接受。若服务器只允许密钥登录，用 `ssh-keygen -t ed25519` 创建新电脑自己的密钥，并通过已有登录渠道或请管理员把 **公钥** 加入服务器的 `~/.ssh/authorized_keys`。登录成功后输入 `exit` 返回本地。
2. 从 Android 官方下载 [SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools)，解压到任意目录。先打开 Quest 头显，等系统进入主界面，再用 USB 数据线把 Quest 连到新电脑。在头显里允许这台电脑的 USB 调试。
3. 在一个 PowerShell 窗口运行以下命令，并保持窗口打开。

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:18443:127.0.0.1:8443 vkrobot@192.168.31.200
```

4. 在另一个 PowerShell 窗口进入解压后的 `platform-tools` 目录。先确认 `devices -l` 输出的状态是 `device`，再执行端口转发。

```powershell
.\adb.exe devices -l
.\adb.exe reverse tcp:8443 tcp:18443
.\adb.exe reverse --list
```

5. 在 Quest 浏览器打开 `http://localhost:8443/`，也可以在当前 PowerShell 窗口运行下面的命令直接打开。

```powershell
.\adb.exe shell am start -a android.intent.action.VIEW -d http://localhost:8443/ -p com.oculus.browser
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

先让从臂回到可安全卸力的低位并确保有稳固支撑，再在运行脚本的终端按 `Ctrl+C`。退出时电机可能卸力。用完可以关闭头显页面和 Windows 的 SSH 转发窗口。本流程只做真机遥操作，采集 LeRobot 数据需要另外启动录制程序。
