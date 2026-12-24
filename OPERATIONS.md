# 部署、迁移与恢复

## 方案及来源

| 来源 | 取舍 |
|---|---|
| [78/xiaozhi-esp32 v2.2.6](https://github.com/78/xiaozhi-esp32/tree/49ac8a6da399f27a9546d4f73640b7f86c24bac6) | Git 子模块，MIT，保留上游 LICENSE。直接编译 AudioCodec、BoxAudioCodec、Settings，使用微雪板型 config.h。此版本要求 IDF ≥5.5.2。子模块不做本地修改。|
| [微雪板型](https://github.com/78/xiaozhi-esp32/tree/v2.2.6/main/boards/waveshare/esp32-s3-audio-board) | 无屏变体。只开启功放、灯环、BOOT 和双工编解码器，不初始化相机、LCD、官方云激活、遥测或 MQTT。board.h 隔离无关上游依赖。沿用旧版 16 kHz、参考通道、模型分区和本地热点；不配置上游默认的 24 kHz。|
| 小智 AudioService 与乐鑫 | 采用小智的 Opus 编解码接口和队列设计，但没有照搬整套 Application / AudioService：v1 混合通话要支持 PCM、播放需要逐帧回执、通话必须连续采集。保留旧的单一 ESP-SR AFE（AEC/VAD/WakeNet），通话按 20 ms 组包，双端 v2 才用 Opus。乐鑫依赖由 dependencies.lock 锁定，分发须遵守各组件及模型许可。|
| 本机 esp32-audio MVP | 复用原配网、LED、按键、OTA 和管理页面。旧版分区表和新版一致不等于可跨代 OTA：v2 新增 NVS identity 数据。服务端按旧 SQLite 字段和 HTTP 契约重写。|
| esp32-photo-gpt、第三方小智服务端 | 仅参考客户端组织与语音服务边界，不引入相框显示、图库、私有配置或第三方服务端。|

Client2 的新能力应单独接事件层，生命周期 Init/Start/Stop/Suspend/Resume；来电先停后台任务。当前不提供摄像头、工具调用或主动感知权限。

## 网关交接

1. 仅一个进程、一个调度器。停止旧实例再复制数据库，禁止共写。保留原 `data/`、环境文件、固件和各设备标识的受限备份；原厂 Flash 不是当前 MVP 备份。不要对唯一 Client1 试刷。请勿把备份放入 Git。
2. 旧库用 SQLite `.backup` 或下方导出工具生成新文件。使用新的空数据目录，把副本作为 `server/data/audio.db`。恢复同一组设备令牌，核对 ID、绑定版本、待播数、故事偏移。配置只在启动时读取。若本地已有旧快照，先另行保全，不直接覆盖。
3. FastAPI 启动执行 Alembic、关闭遗留通话、将播放中留言标记 unknown（不重发），把 BLOB 校验后转成同目录 `audio/` 下的 SHA-256 文件。每个数据库使用独立目录，不能让两个库共享音频目录；未引用的音频在下次启动时清理。运行日志只存状态，不存令牌和通话媒体。故事、偏好、聊天记录和留言属于私人数据，须加密备份并管理好留存期。
4. 在可信局域网交接原 IP:8790/device；管理页 8791 不对公网开放。发生异常先停止新版，导出包含增量及音频的独立数据库，核对未确认消息和进度后再启动旧实例。旧版不理解 Opus，新设备连接旧网关时因没有 codec 字段使用 PCM。

```sh
# 停服后从仓库根执行。目标必须不存在；失败时不要使用未完成的目标。
.venv/bin/python server/app/backup.py server/data/audio.db /安全备份目录/audio-日期.db
# Node 基线需在其目录内准备独立 .env 与 data/audio.db（使用上一步成功导出的文件）
(cd server/legacy && npm ci && npm start)
```

## VPS

1. 将域名指向 VPS，安全组仅放通 HTTPS/HTTP 及受限 SSH。设置 `server/.env` 中的 AUDIO_DOMAIN，保持默认端口。创建 `server/data/audio`、`server/releases`，数据目录权限 700，配置 600。容器使用宿主挂载，确保有对应读写权限。Caddy 只反代 `/device` WebSocket，不提供音频或管理 API。设备只使用 `wss://域名/device`，校验证书。开发固件需重新构建。
2. `docker compose -f server/compose.yaml config -q` 检查配置，再 `docker compose -f server/compose.yaml up -d --build`。不要扩容副本。管理使用 `ssh -L 8791:127.0.0.1:8791 用户@VPS`，浏览器开本机 8791。保持麦克风页面为 localhost 或 HTTPS。停服导出须使用与宿主机数据文件权限匹配的用户。
3. 新版 OTA：先 Client2，观察至少 24 小时，再手动批准 Client1。核对 `manifest.json` 的角色、协议、上游提交、版本、回滚槽、分区哈希和开发标记。Compose 默认 RELEASE_ONLY=1，将审批过的生产清单保存为 `server/releases/<应用sha256>.json`，应用镜像单独放在短期受限的 HTTPS 下载地址，不允许重定向。管理页只提供空闲设备升级。设备再验镜像 SHA-256 与项目名，重启后音频任务及网关健康才确认，约 90 秒失败尝试回滚，依赖前一有效分区。首次安装不能假设存在回退槽。不可从 v1 直接推送 v2 应用。设备密钥轮换需协调服务端凭据和本地 NVS，不能把身份包放上 OTA 站点。

## 交付前还需进行的环境验收

- 获得授权音色和阿里云凭据后检查真实 ASR、首音耗时、合成音色与流式打断。未配置时按键通话和原声留言仍可工作。
- 备用 Client2 有线安装后，用两个真实网络检查同时说话、回声、掉线时限、续播、重启、堆余量及 24 小时稳定性。模拟帧不代表实机音质。
- 仅在可恢复备用板测试错误角色、错误摘要、断电、断网和启动回滚。验证 VPS TLS、管理入口隔离、备份恢复和旧版回切，通过后才安排 Client1 迁移。
