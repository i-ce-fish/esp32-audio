# 数据模型

| 数据 | 切换规则 |
| --- | --- |
| `devices` | 保留全部记录及 ID、凭据摘要、角色和设置。 |
| `pairs` | 复制有效记录，保留 ID 和两端设备引用。 |
| `turns`、`stories`、`parts`、`messages`、`calls`、`logs` 和音频目录 | v2 新库中从空白开始。 |
| `alembic_version` | 新库由新版网关初始化至 v2。 |

逐行核对两张迁移表，并校验有效绑定引用的两个设备都存在。
