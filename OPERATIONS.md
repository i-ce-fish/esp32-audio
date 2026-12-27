# 部署与恢复

## 固件与依赖

- [小智 ESP32 v2.2.6](https://github.com/78/xiaozhi-esp32/tree/49ac8a6da399f27a9546d4f73640b7f86c24bac6) 作为固定提交的 Git 子模块，直接编译 AudioCodec、BoxAudioCodec 和 Settings，使用微雪板型配置。此版本要求 ESP-IDF ≥5.5.2。分发时须遵守各组件和模型的许可证。
- 无屏板型启用功放、灯环、BOOT 与 TCA9555 扩展的 KEY1–KEY3 和双工编解码器，不初始化相机、LCD、官方云激活、遥测或 MQTT。音频采用 16 kHz，ESP-SR AFE 负责 AEC、VAD 和唤醒。通话按 20 ms 组包，双方均协商支持时使用 Opus。固件内置 `HOMEWIFI` 后备网络；NVS 配网和设备身份中的 Wi-Fi 优先，后备密码位于应用镜像中。

## 数据与备份

1. 网关只运行一个实例和一个调度器。数据库及音频目录不得被多个实例共写或共用。生产数据、环境配置、固件和设备标识的备份应限制访问，不纳入 Git。
2. 停服后从仓库根目录导出备份。目标必须不存在；失败时不要使用未完成的目标：

   ```sh
   .venv/bin/python server/app/backup.py server/data/audio.db /安全备份目录/audio-日期.db
   ```

3. 恢复时使用独立的数据目录和对应的设备凭据。先在隔离环境核对设备 ID、绑定、待播留言和故事偏移，再接入设备。故事、偏好、聊天记录和留言属于私人数据，应加密备份并设定留存期。

首次升级到睡前文稿 v2 前请按上文停服备份。启动迁移会清除每台设备最近一篇以外的旧正文和音频引用，保留最新正文、已有偏移与历史选题。旧库未生成的后文无法恢复。导出文件沿用源库版本，回滚须使用升级前备份和旧版网关。

## VPS

1. 将域名指向 VPS，安全组仅放通 HTTPS/HTTP 及受限 SSH。设置 `server/.env` 中的 AUDIO_DOMAIN 和 ADMIN_DOMAIN（两者相同），保持默认端口。创建 `server/data/audio`、`server/releases`，数据目录权限 700，配置 600。容器使用宿主挂载，确保有对应读写权限。Caddy 在该域名上把 `/device` WebSocket 反代到 8790，其余路径反代到管理端口 8791，不提供音频文件。设备使用 `wss://域名/device` 并校验证书。
2. 在 Casdoor 应用中登记回调地址 `https://ADMIN_DOMAIN/auth/callback`，填写 `CASDOOR_CLIENT_ID`、`CASDOOR_CLIENT_SECRET`，并确认 `CASDOOR_ALLOWED_USER` 包含获准的登录名（逗号分隔）。管理台只接受 Casdoor 登录，其他账号返回 403；管理员密钥已停用。`docker compose -f server/compose.yaml config -q` 检查配置，再 `docker compose -f server/compose.yaml up -d --build`。不要扩容副本。管理页需要 HTTPS 或 localhost 才能录音。
3. OTA 先在 Client2 上验证，观察至少 24 小时，再手动批准 Client1。核对 `manifest.json` 的角色、协议、上游提交、版本、回滚槽、分区哈希和开发标记。Compose 默认 RELEASE_ONLY=1，将审批过的生产清单保存为 `server/releases/<应用sha256>.json`，应用镜像单独放在短期受限的 HTTPS 下载地址，不允许重定向。只在设备空闲时升级。设备校验镜像摘要与项目名，重启后检查音频和网关健康再确认；失败时依赖有效回退槽。首次安装不能假设存在回退槽。设备密钥轮换须协调服务端和本地 NVS，身份包不得上传至 OTA 站点。

## 交付验收

- 获得授权音色和阿里云凭据后，检查真实 ASR、首音耗时、合成音色与流式打断。
- 在两台实机及不同网络上检查双向说话、回声、掉线、续播、重启、堆余量和 24 小时稳定性；模拟帧不代表实机音质。
- 仅在可恢复备用板测试错误角色、错误摘要、断电、断网和启动回滚。验证 VPS TLS、管理入口隔离与备份恢复。
