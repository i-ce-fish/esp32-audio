# 公共配置契约
HTTPS GET /services.json 必须返回 200 和 JSON 对象。esp32-audio 要求正整数 version、固定 wss 协议 protocol、主机 host 和端口 port（1 到 65535）。路径固定 /device，其他服务忽略。
