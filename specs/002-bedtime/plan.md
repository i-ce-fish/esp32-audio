# 睡前陪伴实施方案
在 Python 网关内完成，不改固件。沿用 SQLite、Alembic、异步模型客户端和设备确认协议。按 spec.md 验收。
1. 迁移保留最近正文，历史只参与推荐。升级前离线备份，回滚时恢复原库和原版本。
2. server/app/bedtime.py 处理方向、候选、去重、文稿校验、分段和反馈。server/app/cloud.py 提供结构化生成与向量。
3. server/app/assistant.py 路由中断与续播，server/app/hub.py 确认进度。事务外执行网络请求，换稿原子提交。
4. 使用 server/tests 模拟供应商、设备和中断，核对迁移与回归。
宪章检查在设计前后均通过。跨模块使用全量流程，不引入独立推荐平台。
