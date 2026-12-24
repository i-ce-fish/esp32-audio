# 听伴 · ESP32-S3 Audio

微雪 ESP32-S3-AUDIO-Board（16 MB Flash、8 MB OPI PSRAM）。`client/` 是 ESP-IDF 5.5.2 固件；`server/` 是 Node.js 22.18+、SQLite、WebSocket 和中文管理台。板级接线参考小智的 `waveshare-s3-audio-board` 和相框工程中的同名板型，不驱动 LCD 或相机。需求基线：[双设备 PRD](https://app.notion.com/p/4408f5193aae81e8af11db7a1528b655)。

## 本机联调

已有本地配置时不要覆盖 `.env`。从仓库根目录执行：

```sh
npm --prefix server ci
npm --prefix server test
npm --prefix server start
# 另一终端查看连接状态
node --env-file=server/.env server/status.mjs
# macOS：只把管理密钥复制到剪贴板，不在终端显示
node --env-file=server/.env -p 'process.env.ADMIN_TOKEN' | pbcopy
```

访问 http://127.0.0.1:8791 ，粘贴管理密钥。录音需要浏览器麦克风权限。后台只监听本机，设备网关用 TCP 8790。Mac 要保持唤醒，允许 Node 接收入站连接，路由器不能开启无线客户端隔离。开发环境的 `ws://` 是明文，只用于可信局域网，不能直接映射公网。Mac 地址变化需更新 `client/.env` 的 ENDPOINT 并重新烧录。

全新安装时各复制 `.env.example` 为同目录 `.env`。为管理员和两台设备各执行一次 `openssl rand -hex 24`，填入不同值。配置文件权限设为 600。新增设备在管理台生成独立令牌，构建前用 `client/.env` 中的 DEVICE_TOKEN 覆盖默认角色令牌，构建后移除覆盖。不可将同一固件复制给多台机器。首次上线后才允许配对；解绑撤回旧关系下的未播留言。

在 `server/.env` 设置中国内地百炼 `DASHSCOPE_API_KEY`、`TTS_MODEL` 和与该模型匹配、已有授权的 `CLONE_VOICE`。更改环境变量后重启后台。已有设备在管理页设置各自音色 ID 与对话模型；Client1 不会自动回退到陌生音色。服务端使用 qwen3-asr-flash、可配置对话模型和 CosyVoice 双工接口。未配置时按键通话与原声留言独立可用，语音识别、聊天和故事不可用。非通话的主动对话音频发给阿里云识别；来电时中止在途 AI 请求，通话帧不发给 AI。管理者能查看故事、记忆、通话元数据并代发留言，务必保护令牌、数据库和备份。

## 固件

安装 ESP-IDF v5.5.2 和 ESP32-S3 工具，激活 `export.sh`。本次本机的 SDK 缓存在 `.local/idf`，构建脚本可自动加载本地环境。使用 USB 数据线，先核对串口与 MAC、备份整片 Flash。下例中的串口须换成实际设备；不要把 Client2 烧进 Client1。

```sh
client/build.sh client1 build
client/build.sh client2 build
client/build.sh client1 -p /dev/cu.usbmodem14201 flash monitor
```

固件按角色分别输出到 `client/build-client1/client1.bin`、`client/build-client2/client2.bin`。首次必须完整 flash，包括 WakeNet 模型、双 OTA 分区和引导程序。App OTA 只更新应用，不能修改分区表和模型文件。编译产物包含 Wi-Fi 和设备凭据，**不得公开发布**。OTA 需目标设备空闲、短期受控 HTTPS 下载地址、与角色一致的镜像及 `shasum -a 256` 摘要。新镜像需通过音频运行和网关连接检查才确认，否则在约 90 秒后尝试回滚；须有可用的旧分区。生产升级前先在备用板验证断电和回滚。当前未启用 Secure Boot 或 Flash 加密。

Client1 原始全片备份为本机 `.local/original.bin`，MAC `84:c7:bb:78:f5:dc`，SHA-256 `547ef9b9581eb80286a3561ecb0bcbd70853bfaec2ccb568b3c8f04a5a3948d2`。仅恢复到该板，先核对摘要和 MAC。恢复会覆盖全部新数据：

```sh
source .local/env.sh
esptool.py -p /dev/cu.usbmodem14201 read_mac
shasum -a 256 .local/original.bin
esptool.py --chip esp32s3 -p /dev/cu.usbmodem14201 -b 921600 write_flash 0 .local/original.bin
```

## 使用

- 短按 BOOT 或说“你好小智”进入聆听。管理页可按设备切换为“小爱同学”或关闭唤醒。说完停顿约 0.75 秒提交，短按也可提交。回复后继续聆听，20 秒超时。播放中再次唤醒或短按可打断。
- 双击或对助手说“打电话”。**配对后对方可触发自动接听**，请事先取得两端使用者同意。黄绿灯提示约 1.3 秒后亮绿灯，通话期间任一端按键挂断。意外断线从网关发现掉线起保留 10 秒。
- 长按约 1 秒松开录制，红灯时说留言，再短按发送，最长 60 秒。也可说“明天晚上八点发留言”，等红灯后再录制，或说“取消留言”取消最近一条待发留言。语音按北京时间解析，网页按浏览器本地时间。设备离线或忙时留在队列；播放开始后如被打断，标为中断而不自动重放。网关重启时正在播放的标为未确认，避免重复。
- Client1 说“讲个睡前故事”“讲十分钟海边的故事”“换个故事”“慢一点”“停止”“继续讲”。不指定时长默认 15 分钟，单次最多 30 分钟。按播放确认累计；通话期间不计时。明确反馈和最近主题用于个性化，不从沉默推断喜恶。采用分段生成，网络慢时段间有等待。
- 橙灯表示 Wi-Fi 未连，紫红灯表示网关未连，暗青待机、青色聆听、黄色思考、蓝色播放。长按 6 秒进入 `Audio-Setup`，密码为该设备令牌前 12 位，连接后访问 http://192.168.4.1 设置 2.4 GHz 网络。NVS 保存的热点优先，再轮换预置的两组网络。不要在复位时按住 BOOT。

## VPS

单进程运行，不要用多 worker（通话路由在内存）。在 `/opt/esp32-audio/server` 安装依赖并为 `audio` 用户准备可写的 `data/`，使用 `audio.service` 示例；设置 BIND=127.0.0.1。配置域名和 Caddy 的 AUDIO_DOMAIN，参考 `Caddyfile` 仅反代 `/device`，公网只开放 HTTPS 所需端口。设备 ENDPOINT 改为 `wss://域名/device`。管理通过 `ssh -L 8791:127.0.0.1:8791 用户@主机`，浏览器访问本地 8791。迁移先停服再复制整个 `data/` 和服务端配置，避免丢失绑定、凭据和进度。定期备份并限制聊天和日志留存。

## 联调边界

v1 协议用 JSON 状态和带 4 字节小端流 ID 的 16 kHz 单声道 PCM16LE（单向约 256 kbps，未压缩）。流 ID 低字节区分空闲、听写、通话、录留言、播放等，切换后旧帧丢弃。来电优先级高于对话和留言；播放窗口 4 × 100 ms，进度按扬声器写入确认，非声学测量。设备采用 ESP-SR AEC + VAD + WakeNet。Client2 暂不实现摄像头、MCP 或主动感知。

交付前需双板异网测试同时发声、扬声器回声、长时间运行、网络恢复、通话中按键、两端录音与 OTA 失败；需有效云凭据验收 ASR、音色和故事质量。软件模拟测试不替代这些实测。
