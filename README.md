# 好好睡觉 · ESP32-S3 双设备助手

微雪 ESP32-S3-AUDIO-Board，16 MB Flash、8 MB OPI PSRAM。`client/` 构建两个角色；`server/` 是单进程 Python 3.12 网关和中文 Web 管理台。设计依据：[产品 PRD](https://app.notion.com/p/4408f5193aae81e8af11db7a1528b655)、[系统架构](architecture.md)。

**安全边界**：自动接听前须获得双方同意。首次安装必须有线写入设备身份，不可只更新应用。不要把两台设备的身份混用。

## 本机服务

```sh
git submodule update --init --recursive
python3.12 -m venv .venv
.venv/bin/python -m pip install -r server/requirements.txt
# 全新部署才复制示例；已有配置切勿覆盖
[ -e server/.env ] || (umask 077; cp server/.env.example server/.env)
[ -e client/.env ] || (umask 077; cp client/.env.example client/.env)
# 完成下述配置后，从仓库根目录运行
(cd server && ../.venv/bin/python -m app.main)
```

- `server/.env`：CLIENT1_TOKEN、CLIENT2_TOKEN 分别用 `openssl rand -hex 32` 生成，不共享。新安装的设备首次认证后才能绑定。已有系统要沿用原设备令牌和同一时刻的数据库副本。不要把新令牌当旧设备配置，否则会新增身份。Web 新增设备只显示一次令牌，通过 `client/.env` 的 DEVICE_TOKEN 指定；用完清空覆盖项。令牌丢失或设备作废时，在设备卡片上点"删除"：令牌立即失效，配对、留言、通话、故事和日志一并删除，留言音频在网关下次重启时清理。按 `CLIENT1_TOKEN`、`CLIENT2_TOKEN` 自动注册的设备不能删除，要移除先清空 `.env` 中对应令牌并重启网关。
- 管理台用 Casdoor 登录，只放行 `CASDOOR_ALLOWED_USER` 中的登录名（逗号分隔，默认 libinyu），其他账号一律拒绝，原管理员密钥已停用。在 Casdoor 应用中登记回调地址 `https://ADMIN_DOMAIN/auth/callback`（本机调试可另加 `http://127.0.0.1:8791/auth/callback` 并设置 `CASDOOR_REDIRECT_URI`），填好 `CASDOOR_CLIENT_ID`、`CASDOOR_CLIENT_SECRET`。会话保存在进程内，12 小时后或重启后需重新登录。选择两台均已上线过的未绑定设备，点击绑定；解绑立即终止通话并撤回旧关系中的待播留言。管理页还可直接录音、定时发送、取消、查看故事和通话、调音量、模型、人格、记忆、音色和唤醒词。唤醒词可选关闭、你好小智、小爱同学、小滨小滨/小冰小冰、小明同学；新设备按角色默认 Client1 为小滨小滨/小冰小冰、Client2 为小明同学，跨模型组切换时设备会重启一次。
- 管理端默认 [本机 8791](http://127.0.0.1:8791)，公网与设备入口共用 `AUDIO_DOMAIN`（`ADMIN_DOMAIN` 填相同值），Caddy 把 `/device` 之外的路径转给管理台。未配置 Casdoor 登录时管理台返回 503，设备入口照常工作。
- 设备入口 `/device` 默认 8790，`BIND` 指定监听地址。只允许在可信局域网使用 `DEV_LAN=1` 和 `ws://电脑局域网IP:8790/device`。运行前确认端口和 IP，同一设备只接入一个网关。隔离测试可覆盖 `ADMIN_PORT`、`DEVICE_PORT`，同时调整测试设备 ENDPOINT。
- 本地开发配置已设为使用现有设备身份、数据库隔离副本和本地 Wi-Fi，管理密钥独立生成。若原服务还在使用，请在正式切换前重新备份并同步增量；本地快照不是实时副本。私密文件不进 Git，其他机器需自行配置。
- 助手对话走 `MODEL_URL` 指定的 OpenAI 兼容接口（默认 `https://wb.api.binyu.org/v1/chat/completions`），凭据为 `MODEL_KEY`，默认模型 `MODEL=deepseek-v4.1-flash`（ds4.1），该模型的请求显式关闭思考。`MODEL` 只在设备首次注册时写入数据库，之后按设备在后台修改。
- 阿里云百炼：`DASHSCOPE_API_KEY` 同时用于语音识别（`ASR_MODEL=paraformer-realtime-v2`，公共端点）和 Client1 的语音合成。Client1 合成固定使用 esp32-photo 的业务空间端点、`cosyvoice-v3.5-flash` 和定制音色；Client2 默认使用本地离线的免费 Piper 音色 `piper:zh_CN-huayan-medium`，不需要语音合成令牌或外部 TTS 服务，首次使用会把模型下载到 `data/models`（可用 `PIPER_MODELS` 更改目录），但语音识别和对话模型仍分别使用 `DASHSCOPE_API_KEY` 与 `MODEL_KEY`。音色可在后台按设备修改，`piper:` 前缀表示本地 Piper，`edge:` 前缀表示免费的 Edge TTS；`EXTRA_VOICES` 可追加逗号分隔的候选音色，例如 `edge:zh-CN-YunxiNeural`。`TTS_VOLUME` 为合成音量。未配置云端时仍可用按键通话、按键录留言和 Web 留言。对话文本发送至模型接口，通话和原声留言不进入 ASR 或合成器。

## 客户端

使用 ESP-IDF **5.5.2**，先激活其 `export.sh`，确认 `idf.py --version`。`client/upstream` 是固定提交的 [小智 v2.2.6](https://github.com/78/xiaozhi-esp32/tree/49ac8a6da399f27a9546d4f73640b7f86c24bac6)，不是浮动 main。正式构建 `DEV_LAN=0` 通过 [公共配置](https://config.binyu.org/services.json) 获取入口，强制 WSS，忽略 `ENDPOINT` 和预设 Wi-Fi。仅 `DEV_LAN=1` 使用固定 `ENDPOINT`。开发时可设 WIFI_SSID、WIFI_PASSWORD、WIFI2、PASS2；固件内置 `HOMEWIFI` 作为后备网络，NVS 配网和设备身份中的 Wi-Fi 优先。设备令牌和身份仍单独写入本机的 `identity.bin`，不写入应用；内置后备 Wi-Fi 的密码会出现在应用固件和 OTA 镜像中，不能当作秘密。

```sh
client/build.sh client2 build
client/build.sh client1 build
```

- `client/profiles/clientN.cmake` 分别指定版本。每个 `build-clientN/` 生成 `clientN.bin`、`manifest.json`、`identity.bin` 和 **私密** `identity.csv`。后两项仅用于该设备首次有线部署，不得公开或上传为 OTA。仅应用固件可用于同角色、同布局的 v2 OTA；唤醒词模型位于 model 分区，新增或切换模型组需同时烧录模型分区。`build.sh` 不会自动安装身份分区。不要仅用 `idf.py flash` 后就期待空白板能上线。
- 首次安装仅限已备份、允许重置的备用板：检查角色、目标板、分区表、串口和身份一致。构建目录内的 `factory_args` 在 IDF 的 `flash_args` 基础上增加了 **0x9000 处的 identity.bin**。在对应的构建目录中用 `esptool.py --chip esp32s3 -p <备用板串口> write_flash @factory_args` 一次性写入引导、分区表、OTA 初始数据、应用、模型和身份。这个操作会覆盖 NVS 中的旧网络和身份。未启用 Flash 加密或 Secure Boot。当前唯一在线的 Client1 不执行此步骤。
- 首次无网络，或未连接网关时按住任意实体按键（BOOT、KEY1–KEY3）6 秒进入 `Audio-Setup`；密码见该设备本地 `identity.csv` 的 `setup` 行。连接后开 `http://192.168.4.1` 配 2.4 GHz。NVS Wi-Fi 优先，然后轮换设备身份中的开发预设，最后回退到固件内置的 `HOMEWIFI`。橙色未联网、紫红网关离线、暗青待机、青色聆听、黄色思考、蓝色播放、红色录留言、黄绿闪烁即将接通、绿色通话。
- BOOT、KEY1、KEY2、KEY3 功能相同。短按或唤醒开始聆听、打断；语音唤醒后先本地播报“我在”。停顿约 0.75 秒或短按提交；回复后继续聆听，20 秒超时。双击或说“打电话”拨号，双方听到双音后自动接通；仅按键主动挂断，意外掉线保留 10 秒。通话时不响应唤醒。长按约 0.75 秒，听到单音后继续按住并说话录留言，松开即结束并发送，最长 60 秒；也可说“明天晚上八点发留言”“取消留言”。收到即时或定时留言时，先响一声再播放原声。语音定时按北京时间，网页按浏览器时区。
- 仅 Client1 支持睡前模式。说“开启睡前模式”直接开讲，也可说“讲十分钟海边的故事”。默认 15 分钟，最多 25 分钟，按每分钟约 180 字和当前语速估算，讲完或到时自动停止。
- 插问会简答后续播，来电结束自动恢复。“慢一点”从下次合成生效。“停止”后可说“接着讲”，“重讲”从头播，“续写”生成下一篇。“换一个”或“我不喜欢”会重新选题，按默认或新指定的时长重新计时。
- 每连续 4 次自动选题至少探索 1 次。明确评价权重为 ±4，换篇为 −1，无互动自然播完为 +1，每个标签弱反馈合计限制在 ±2。创作建议与偏好分开记录。选题默认使用百炼 text-embedding-v4，可用 EMBEDDING_URL 覆盖同一密钥所属工作空间的接口，失败时退回标题与摘要去重。
- 先生成整篇文字，仅将正文按标点切为最多 96 字符的短段。播放当前段时并行预合成下一段，以缩短段间等待；停止会取消预取，调语速会丢弃按旧语速预合成的后段。每台设备只保留最近成功的一篇正文与未播完的段缓存，保留历史选题、向量、标签、评审及反馈。普通对话仍流式生成。进度依据扬声器写入回执。

### 生产设备地址

设备优先读 NVS，无缓存或联网状态下连续三次连接失败才获取配置。收到有效网关状态即视为连接成功。配置获取失败时保留旧值，无缓存时每 15 秒重试。正常运行不轮询，已有连接不会主动切换。

广州现用 `wss://1.12.42.238:443/device` 和公网 IP 证书。仓库中的域名版 Caddyfile 是另一种部署示例，勿覆盖广州现网配置。

更新时先验证新入口的证书和服务，再修改 [services.json](cloudflare/services.json) 的 `esp32-audio` 并递增 `version`。保留其他服务，整个文件不超过 4096 字节。目录公开，禁止放入密钥。使用已授权的 Wrangler 在仓库根目录发布。

```sh
wrangler pages deploy cloudflare --project-name=binyu-services --branch=main
```

在 Cloudflare 清除单个 URL `https://config.binyu.org/services.json` 的缓存（边缘 TTL 30 天），用 `curl -i https://config.binyu.org/services.json` 核对新值。回退时恢复旧地址、递增版本并重复发布和清缓存。

## 测试与运维

```sh
.venv/bin/python -m pytest -q server/tests
```

[协议和事件](server/PROTOCOL.md) · [部署与恢复](OPERATIONS.md)。模拟端点验证路由和状态，假云端验证控制流，均不代替实机听感、云端音色、真实时延或 OTA 断电验收。Client2 的摄像头、MCP、主动感知及主动交互不启用。
