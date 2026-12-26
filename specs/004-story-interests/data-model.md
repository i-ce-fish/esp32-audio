# 数据模型
stories.metadata 增加 primary_topic、related_topics，保留 tags.主题。以层级及规范名作自然键，二级键包含所属领域。历史首个有效主题作为核心，缺失时只计分类。
stories.feedback 保留 ±4、±1，新增 2 表示重听，3 表示同类请求。v6 增加可空毫秒时间 feedback_at，旧数据取 created。

每个主题的正负弱证据共享上限，取该主题在反馈中最高权重的一半。无互动播完只填充空反馈。换篇可替代播完，重听和同类请求按证据强度覆盖，明确喜恶可相互纠正。
