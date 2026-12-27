# 功能规格：为 nana 开通管理台登录

## 目标与范围

Casdoor 已为 `binyu.org/nana` 配置 `esp32-audio` 应用许可。广州网关应同时允许 `libinyu` 和 `nana` 登录管理台。设备认证沿用原流程。

## 行为与验收

- `CASDOOR_ALLOWED_USER` 支持逗号分隔的登录名，兼容单账号配置。空名单拒绝所有账号，未设置时默认允许 `libinyu`。
- 使用 Casdoor UserInfo 的 `preferred_username` 精确匹配白名单。两个获准账号登录后分别建立自己的会话，其他账号、仅显示名匹配以及缺少登录名均返回 403。
- 上线仅重建网关容器。验证公网登录跳转、未登录拒绝和网关白名单。请账号本人完成真实登录验证。
- 如需撤销 `nana` 的网关权限，从白名单移除并重建网关。若本次上线失败，恢复原配置、认证源文件和网关镜像。

## 上线验证

2026-12-27，广州网关已加载 `libinyu,nana`，容器内验证白名单并确认认证文件与本次变更一致。本地 85 项服务端测试通过。公网 Casdoor 跳转、登录页、未登录状态接口和未授权设备 WebSocket 分别返回 302、200、401 和 403。实际账号登录待本人验证。

回滚备份位于 `/opt/esp32-audio/.rollback-guangzhou.casdoor-20261227-105225.So0Fm2Pt`，旧镜像标签为 `server-gateway:rollback-casdoor-20261227-105225`。
