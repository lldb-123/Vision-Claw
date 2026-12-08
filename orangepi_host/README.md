# VisionClaw 香橙派上位机

## 本地模拟

在仓库根目录运行，使用 Python 3.10 或以上版本。模拟模式只用 Python 标准库。

```bash
python orangepi_host/server.py --simulation
```

打开 [控制台](http://127.0.0.1:8080/)，点击「开始模拟并打开比赛显示」。这相当于按下一次模拟启动键。比赛显示位于 [／display](http://127.0.0.1:8080/display)。保持比赛显示页可见，页面会在图片和本件信息显示后自动回执。单件演示成功后，序号和成功总数都为 1。

完整演示按六类各三件运行。用 `Ctrl+C` 停止上一个服务，再运行：

```bash
python orangepi_host/server.py --simulation --demo full
```

打开同一个控制台启动整轮。正常结束时成功总数为 18，每盒 3 件。样例坐标、类别与照片供软件模拟使用，视觉识别由队友提供。

### 查看状态和运行回归

- `/api/state` 查看 XYZ、转盘、轮次、确认结果与阶段历史。
- `/api/command` 保留手动控制入口，返回 `QUEUED` 和 `ticket`。`/api/commands/<ticket>` 可查看该命令是否受理、完成或中断。分拣运行期间只开放状态查询、全部停止和急停命令。
- 运行失败时，比赛页保留最近一次确认结果。缺少显示回执时，3 秒后重发一次，第二次仍无回执则停止本轮。需要重新演示时重启模拟服务，恢复虚拟设备初始状态。

```bash
cd orangepi_host
python -B -m unittest discover -s tests -v
```

## 现有串口控制台

真实串口控制台需要 `pyserial`，连接完成后才开放手动命令。服务默认只监听 `127.0.0.1`，可通过 `--bind` 指定监听地址。也可设置 `VISIONCLAW_SERIAL` 和 `VISIONCLAW_PORT`。

```bash
python -m pip install pyserial
python orangepi_host/server.py --device /dev/ttyS3 --port 8080
```

目前自动分拣和比赛页启用于模拟模式。串口文本样例、模拟边界和待联调项见 [当前固件接口与实现](DESIGN.md)。
