# 任务清单
按序执行，各阶段按 spec.md 独立验收。
## 基础
- [x] T001 在 server/migrations/versions/v2.py 迁移缓存及历史数据
## 直接讲述
- [x] T002 [US1] 在 server/app/cloud.py 和 server/app/bedtime.py 生成候选与结构化整稿，校验时长、标签与内容
## 交互
- [x] T003 [US2] 在 server/app/assistant.py 和 server/app/hub.py 实现逐段合成、确认恢复、换篇和插问
## 长期推荐
- [x] T004 [US3] 在 server/app/bedtime.py 计算探索、标签偏好、语义去重，分离创作评审
## 验收
- [x] T005 在 server/tests 验证三组场景和升级，在 README.md 记录操作与限制
