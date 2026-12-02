# 经典蓝牙音频对端

[API 总览](README.md) · [错误与清理](errors.md)

`run.classic` 提供与 Arcs 固件通信的虚拟电话端或音箱。使用电话端时，固件需通过
自身入口开启 Page Scan。连接地址使用固件实际报告的蓝牙地址；不从实例 UUID
推导。网关支持单连接、SSP Just Works、认证及 E0 加密，每实例保存一个配对。

```python
with run.classic as phone:
    connection = phone.connect(address, timeout=30)
    state = connection.wait_audio(timeout=10)
    rate = state["audio"]["rate"]
    connection.record_audio()
    connection.write_audio(pcm)  # mono s16le，1..384 个样本，采样率为 rate
    frames = connection.read_audio()
    connection.stop_audio()
    connection.disconnect()
```

`address`、`pcm` 由调用工程提供。写入只确认入队，固件对音频的处理结果应通过
其真实输出断言。没有输入时网关发送静音并累计 `silent_samples`。

## 连接与通话

| 方法 | 行为 |
| --- | --- |
| `phone.capabilities(timeout=5)` | 当前角色、编解码器与容量 |
| `phone.connect(address, timeout=30)` | 等待实际认证、加密及 HFP 服务连接完成 |
| `phone.status(timeout=5)` / `connection.status(timeout=5)` | 查询连接、音频、通话和错误状态 |
| `phone.forget(timeout=5)` | 断连状态下删除本实例的网关配对 |
| `connection.call(state, timeout=5)` | 显式设置电话端 incoming / outgoing / alerting / active / idle 状态 |
| `connection.gain(target, value, timeout=5)` | 发送 speaker / microphone 的 0..15 音量控制 |
| `connection.disconnect(timeout=10)` | 发送链路终止并等待结束 |

`connect` 拒绝覆盖活动连接。配对保存在实例内，重连和 worker 重启保留配对；
连接标识会变化，旧连接对象不可继续操作。通话控制仅产生真实 HFP 信令，不代表
拨通宿主电话或网络业务。

## 双向 PCM

`wait_audio(timeout=10)` 等待同步音频建立。mSBC 为 16000 Hz，CVSD 为 8000 Hz；
两者都使用单声道、有符号 16 位小端 PCM。通过返回状态的 `audio.rate` 选择
采样率。每次 `write_audio(pcm, timeout=5)` 接受 1..384 个完整样本；队列满时
整次拒绝，调用方保留原数据并在自己的有界期限内重试。

`record_audio(enabled=True, timeout=5)` 显式开启有界采集。
`read_audio(timeout=5)` 每次取最多八帧，返回字段如下：

| 字段 | 含义 |
| --- | --- |
| `pcm` | 实际收到的蓝牙音频解码为 bytes |
| `rate` | 本帧采样率 |
| `stream` | 同一 HFP 连接内的音频流标识 |
| `half_microseconds` | 空口收包虚拟时刻，单位为半微秒 |

采集队列溢出或 mSBC 序号缺失明确报错；调用方需及时读取，不以宿主轮询速度
推进或暂停虚拟时钟。普通状态查询不传输 PCM。

`stop_audio(timeout=10)` 等待 LMP 移除音频链路，保留 ACL 连接、配对和已采集帧。
未发送输入会取消，数量见 `audio.cancelled_samples`。
`start_audio(timeout=10)` 在同一 HFP 服务上建立新音频流，重置编解码历史；
旧输入不会进入新流。重新读取 `audio.stream` 和 `audio.rate` 后再发送数据。

## 期限与清理

timeout 为大于 0、至多 120 的宿主秒数，覆盖提交、RPC 与观察；空口事件由
虚拟时钟调度。退出 `with run.classic` 关闭其拥有的虚拟对端；运行终止、复位
或重连使旧身份失效。取消只影响该对端，设备继续运行。

CLI 使用 `lisem classic ID --run RUN --request JSON` 访问相同控制入口。
请求携带 `action` 及上一响应的 `peer`、`connection`；独立 CLI 调用保留对端，
调用方最后需显式执行 `close`。需要同步等待和自动清理时使用 Python SDK。


## A2DP 音箱

`listen()` 开启可发现的音箱，立即返回该监听会话的对象。固件通过真实 inquiry、
寻呼、配对和 AVDTP 协商建立连接；监听本身不代表已经连接。音箱提供 SBC Sink，
不公布 HFP 服务。虚拟电话和音箱互斥，同一实例同时只允许一个经典蓝牙对端。

```python
with run.classic as peer:
    sink = peer.listen()
    address = peer.status()["local_address"]
    # 调用工程通过原固件入口扫描并连接 address，再启动媒体发送。
    sink.record_audio()
    state = sink.wait_stream(timeout=30)
    frames = sink.read_audio()
```

`wait_stream()` 等待实际加密和媒体流启动；`sink.status()["sink"]` 返回协商状态、
实际收包数、解码帧数、丢失数和采集队列长度。未开启采集时只解码和计数，不保存音频。
`record_audio()` 开启最多 256 帧的严格采集，需持续、有界地读取，队列溢出和
RTP 丢包明确报错。`read_audio()` 每次最多返回八帧，包含 `pcm`、`rate`、
`channels`、`stream`、`timestamp` 和 `half_microseconds`；`timestamp` 为实际
RTP 样本时间戳。各帧 PCM 为交错 s16le，采样率及声道数取自实际 SBC 协商。

采集溢出、RTP 序号不连续、SSRC 改变或意外关闭媒体通道会停止本次采集，原因保留在
`sink.record_error`。已采集的连续前缀仍可读取，读完后 `read_audio()` 报告
该错误；再次显式开启采集前必须读完前缀。采集失败不关闭蓝牙连接，固件仍可
正常停止媒体或处理 AVRCP。`sink.discontinuity` 保留最近一次不连续的实际与
预期 RTP 序号、时间戳、SSRC 和当前包的 SBC 帧数，不修改原始时间戳。
序号连续且 SSRC 不变时，时间戳偏差只计入 `sink.timestamp_anomalies`，
不停止采集或重置解码器；实际解码的 PCM 按接收顺序完整保留。

`sink.disconnect()` 结束已建立的链路；尚未接入时取消监听。关闭对端、复位和
停机取消旧监听与待传输报文。已经采集的帧不会因主动停止媒体而被覆盖。

### AVRCP 控制

A2DP 对端同时提供 AVRCP 音量 Target 和播放按键 Controller。
`sink.status()["remote_ready"]` 表示实际控制通道已完成 L2CAP 配置；
`remote` 字段提供音量和当前命令的 `operation`、`pending`、`accepted`、`error` 状态。

```python
sink.button("play", True)
sink.button("play", False)
sink.volume(90)
```

`button(key, pressed, timeout=5)` 支持 `play`、`pause`、`stop`、`next` 和
`previous`，分别发送按下或松开，等待对应事务的真实应答。调用方须配对发送
按下和松开；对端拒绝、事务替换或超时均报错。应答接受只表示固件接收了命令，
业务是否开始播放须由调用工程观察。命令超时不会关闭媒体连接，后续命令使用
新的事务标识；状态查询不推进协议或改变连接状态。

`volume(value)` 设置对端自身的 0～127 音量值；固件注册音量通知后，变化会通过
AVRCP 通知固件。固件发送的绝对音量命令会更新该值，不回送重复的变化通知。
侧录保留解码后未经音量缩放的 PCM。停止链路或控制通道关闭会取消未完成事务，
不会以迟到应答完成下一条命令。不提供虚构的曲目、播放器列表或浏览内容。
