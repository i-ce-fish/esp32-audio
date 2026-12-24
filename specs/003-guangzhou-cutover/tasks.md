# 任务：广州测试网关部署

## 准备

- [x] T001 核对广州 `/opt/esp32-audio/server` 当前入口、数据状态和本地测试结果。

## 发布准备

- [x] T002 用 `server/Dockerfile` 构建候选镜像并独立初始化 v2 空库，预留回滚镜像和数据路径。

## US1 与 US2 切换

- [x] T003 [US2] 停止旧网关，验证 `server/data/audio.db` 完整性并保留完整旧目录。复制设备和有效配对，比对 ID、凭据、设置、配对与空白历史。
- [x] T004 [US1] 切换 `server/data/` 和网关镜像，启动新网关并验证公网管理、设备 WebSocket 和真实设备接入情况。

## 验收

- [x] T005 在 `specs/003-guangzhou-cutover/tasks.md` 记录核验和备份位置，注明实机覆盖范围。

T001 → T002 → T003 → T004 → T005。停服后的身份快照同时满足两个用户场景，操作按顺序执行。

## 验收记录

- 2026-12-24 UTC，本地 44 个服务端测试通过。广州网关镜像和 v2 空库已切换。
- 原有 2 台设备的 ID、凭据与设置及 1 组有效绑定逐条匹配。切换前六张交互历史表均为空。
- 公网管理页及 Casdoor 登录入口返回 302，未登录的状态接口返回 401，未授权的设备 WebSocket 握手返回 403。
- Client1 用原身份重连。Client2 截至验收尚未重连。实际语音与睡前朗读待实机验证。
- 受限回滚目录为 `/opt/esp32-audio/.rollback-guangzhou.isdmMDhG`，含原数据目录、配置、原运行代码和旧镜像标签。目录权限 700。
- 2026-12-25 UTC，MCP 工具版本已撤销并重新部署为原有睡前故事规则版本（仅保留 Client1/Client2 音色改动）。广州镜像重建并启动，`app/mcp.py` 已移除，数据库保持 v4，Client2 Piper 模型保留。本地 52 个服务端测试通过；管理入口 302、未登录状态接口 401，设备 WebSocket 已恢复连接。
- MCP 版本切换前的回滚目录为 `/opt/esp32-audio/.rollback-guangzhou.mcp-20261225-063721`，含旧代码、旧数据目录、配置和旧镜像标签 `server-gateway:rollback-mcp-20261225-063721`。
- 2026-12-24 UTC，语音停止判定与睡前分段预取修正部署到广州。仅替换 `server/app/assistant.py` 并重建网关镜像，现网 `.env` 与 Caddy 配置未变。本地 67 个服务端测试通过；容器运行正常，管理入口 302、未登录状态接口 401，设备 WebSocket 已恢复连接，数据库保持 v4，容器内 Piper 合成 55728 字节 PCM 成功。
- 本次回滚目录为 `/opt/esp32-audio/.rollback-guangzhou.voice-20261224-230758`，含旧代码、旧数据（停服后复制）、配置和旧镜像标签 `server-gateway:rollback-voice-20261224-230758`。
