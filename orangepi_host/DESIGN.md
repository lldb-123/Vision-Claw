# 当前固件接口与模拟实现

## 本地 STM32 文本协议

以下格式来自本地 `master` 的 `platform/main.c`，USART2 为 115200 8N1。命令和回包以 CRLF 分行。示例数值用于软件测试。

`STATUS` 单独返回 X、Y、Z 三行。转盘使用 `TRAY STATUS` 查询，两条查询各自收齐预期行后结束。

```text
> STATUS
STATUS X pos_steps=800 pos_mm=10.00 target=1600 state=1 enabled=1 homed=1 min=0 max=0
STATUS Y pos_steps=1480 pos_mm=18.50 target=1480 state=0 enabled=1 homed=1 min=0 max=0
STATUS Z pulse_us=1690 target_us=2500 enabled=1 busy=1 estop=0 feedback=NONE
> TRAY STATUS
STATUS TRAY state=1 dir=2 speed=25 pulse_us=1357 remaining_ms=340 feedback=OPEN_LOOP
> SERVO Z 2500 700
ACK
> TRAY CW 101 1000
ERR FORMAT
```

| 项目 | 当前值或语义 |
| --- | --- |
| X/Y | `target` 和 `pos_steps` 以脉冲为单位，两轴均为 80 脉冲/mm。`state` 的 0～5 依次为 IDLE、MOVING、HOMING、LIMIT、ESTOP、FAULT。`enabled`、`homed`、`min`、`max` 为 0 或 1。 |
| Z | `pulse_us` 和 `target_us` 为微秒，`busy`、`enabled`、`estop` 为 0 或 1。`feedback=NONE` 表示无实物位置回读。 |
| 转盘 | `state` 的 0、1、2 分别为 IDLE、RUNNING、ESTOP。`dir` 的 0、1、2 分别为无方向、CW、CCW。`speed` 为百分比，`remaining_ms` 为毫秒。 |
| `HOME ALL` | 本地版本按物理限位寻原点。模拟过程按时钟经历 HOMING 后到达原点。 |
| `GOTO_XYZ x y z_us v [z_ms]` | XY 用毫米，Z 用微秒，速度用 mm/s，可省略的 Z 时间单位是 ms。绝对 XY 运动依赖已回零。本地固件的 Y 速度分配和禁用检查误用 X 当前位置计算 Y 增量。模拟按正确 Y 坐标执行，实机前仍需修订固件。 |
| `SERVO Z us ms` | 脉宽 500～2500 µs，时长 20～30000 ms。忙时固件可把后续目标放入 Z 动作队列。 |
| `TRAY CW\|CCW speed [ms]` | 速度 1～100%，时长 1～30000 ms，默认 1000 ms。一条相同的新指令会重新开始定时。 |
| `STOP ALL`、`ESTOP`、`CLEAR` | 停止、进入急停、清故障。模拟器记录被停止动作的中断结果。XY 的实物制动延迟和急停口时延需实测。 |

HTTP 返回的 `QUEUED` 表示已进入上位机队列，固件 `ACK` 表示受理。模拟设备另外跟踪该动作自然完成或被中断。真实串口当前只把动作标记到 `ACCEPTED`。固件协议尚待加入请求编号、去重、动作完成原因、`STATUS END`、`boot` 和传感器计数。当前轮询从两条查询合成页面快照，采样存在时间差。

## 模拟分拣

- 模拟回零前先抬 Z，开始分拣后在抬起位置运行快速 XY。转盘按六盒最短路径定时转动，180° 固定顺时针。自然停止并等待稳定后才可下降 Z。旋转中断或动作结果未知时，作废逻辑盒号并停止本轮。
- `config/simulation.json` 保存演示几何、脉宽、速度和超时。单件场景从虚拟 6 号盒转到 1 号盒以覆盖转盘动作，完整场景从虚拟 1 号盒开始。模拟参数不作机器标定依据。
- 模拟启动和模拟光电事件独立于串口 `ACK`。同一轮同一件只接受推料窗口内的事件，重复事件 ID 去重，多条独立边沿或复拍结果存疑则不增加成功总数。
- `/display` 通过 SSE 读取已确认结果。图片解码、字段绘制且页面可见后，浏览器用本轮 ID 和结果序号回执。回执限制在回环地址，令牌由该服务的本机显示页提供。缺失时按配置有界重试，保留已确认画面。到 180 秒时停止该轮。
- 样例 PNG 裁自现有 `midterm-vision/results/val_batch0_pred.jpg`。带「模拟污渍」的第六类是演示输入，暂用同一张红色圆锥样例图。

当前结果和阶段历史保存在进程内存中。持久化、实机串口事务、队友视觉模块接入、标定和香橙派部署待接续开发。
