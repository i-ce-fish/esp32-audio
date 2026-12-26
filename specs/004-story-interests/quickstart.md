# 验证
在 server 目录执行 ../.venv/bin/python -m pytest -q。测试设备点题后说「再讲一个同类的」，检查生成独立新篇，重播不生成新篇。

服务端全套测试通过 77 项。覆盖迁移、别名确认、衰减、封顶、设备隔离、候选排序及向量降级。尚未验证线上语音与长期兴趣效果。

## 广州上线记录
2026-12-26 05:09 UTC，网关切换完成，容器内四个发布文件校验一致。v5 副本试迁移及现网 v6 完整性检查通过，保留 13 篇历史。管理页、未登录状态接口和未授权 WebSocket 分别返回 302、401、403。Client1 在 6 秒内恢复连接，Client2 上线前已离线。真实模型使用空历史生成文稿并返回 1024 维向量，未播放音频。

回滚目录为 `/opt/esp32-audio/.rollback-guangzhou.interests-1798261704800`，权限 700。回滚前停服并另存新增数据，恢复其中的 old/app、old/migrations 和 data，将 `server-gateway:rollback-interests-1798261704800` 重新标记为 server-gateway:latest 后仅重建 gateway 容器。
