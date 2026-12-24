# 好好睡觉信令 v1 / v2
`/device`：Authorization: Bearer <独立随机令牌>、X-Role、X-Version；不接受 Origin。省略 X-Protocol 即 v1。v2 加 X-Protocol: 2 和 X-Audio: pcm,opus;16000;20（仅通话可 Opus），服务器在接通时返回 codec。无效版本不降级。

先下发 volume/wake/word（word 0 关闭、1 你好小智、2 小爱同学、3 小滨小滨/小冰小冰、4 小明同学），再下发 id；id 为 uint32，低字节 0 待机、1 聆听、2 通话、3 留言录制、4 播放、5 思考、6 来电、7 保持、8 提示、9 OTA。每次切换作废旧 id。上行 {"id":256,"event":"dial"}，禁止指定目标。listen/record/finish/ready/hangup/ack/failed 均带当期 id。双方 ready 重新查绑定后接通；断连最多保留 10 s。媒体前四字节小端当前 id（如 02 01 00 00 = 258），后接单声道 PCM16LE 16 kHz ≤3200 字节，或协商后的单包 Opus 20 ms。服务器改写为接收端 id。播放逐帧 ack，窗口 4；v2 ack 另带从 1 起的 seq，seq 是设备已播放帧的累计数，服务器接受跳号（丢失的 ack 不阻塞播放），忽略重复、倒退、非整数和超过已发送帧数的 seq；1.5 秒无进展时重发未确认的帧，连续 3 次无进展后不再重发，按 8 秒播放超时处理。时间戳及播放预算单位 ms，parts.offset 按 PCM 字节。消息与通话外键 pair 是不可复用的绑定代次。
