# fab831c4 ASR 修复意图分析

Commit：`fab831c4f15583e7c0262d4a7a3af288cd420a07`

这个 commit 的整体意图，是把三个 ASR 的连接生命周期统一修到“可观测、可恢复、可停止”，重点处理启动阻塞、异常关闭、重连竞态和供应商请求追踪。

## 1. Qwen ASR：解决启动时缓存音频阻塞连接建立

涉及：

- `ai_agents/agents/ten_packages/extension/qwen_asr_python/client.py`
- `ai_agents/agents/ten_packages/extension/qwen_asr_python/extension.py`

主要意图：

- WebSocket 和 Qwen task 建立后，立即完成连接启动。
- 把启动前缓存音频的发送改成独立后台任务，避免供应商发送阻塞导致 `on_connected` 或启动流程卡住。
- 用 `_buffer_flushing` 阻止实时音频越过缓存音频，保证音频顺序。
- 连接替换或停止时取消 flush task，并保留尚未发送的缓存帧。
- 增加连接代次和 client 校验，避免旧连接的回调关闭新连接或触发错误恢复。
- 记录完整请求链路信息：
  - WebSocket `x-request-id`
  - 客户端生成的 `task_id`
  - 供应商返回的 `task_uuid`
  - 结果中的 `output.request_id` 或顶层 `request_id`
- 将这些 ID 写入 ASR 结果和错误 metadata，便于线上定位供应商请求。

这部分本质上是在修复“连接看似建立，但缓存音频发送卡住”和“错误发生后 client 已清理，无法追踪原始请求”两类问题。

## 2. Soniox ASR：保证异常关闭一定触发断开和重连

涉及：

- `ai_agents/agents/ten_packages/extension/soniox_asr_python/websocket.py`
- `ai_agents/agents/ten_packages/extension/soniox_asr_python/tests/test_normal_close.py`

主要意图：

- 对非正常 WebSocket 关闭，先上报 `EXCEPTION`，再无条件上报 `CLOSE`。
- 即使错误上报回调自身抛异常，也不能阻断 `CLOSE`，否则上层不会进入重连流程。
- 使用 `_close_emitted` 保证一次连接只产生一次 close 事件，避免 exception、底层 close、stop timeout 重复触发多次重连。
- 停止超时也会产生一次 close 通知。
- 处于 `STOPPING` 或 `STOPPED` 状态的迟到异常不再通知已经废弃的 client。

这部分主要修复事件状态机问题：以前“错误回调失败”或“迟到 close”可能导致重复重连、漏重连或已停止连接再次报错。

## 3. 讯飞方言 ASR：完善连接状态和重连竞态控制

涉及：

- `ai_agents/agents/ten_packages/extension/xfyun_asr_dialect_python/extension.py`
- `ai_agents/agents/ten_packages/extension/xfyun_asr_dialect_python/recognition.py`
- `ai_agents/agents/ten_packages/extension/xfyun_asr_dialect_python/reconnect_manager.py`

主要意图：

- 明确发送 `connecting`、`connected`、`disconnected` 状态。
- 连接成功时调用 `on_connected()`，连接关闭时调用 `on_disconnected()`。
- 用 recognition epoch 标记连接代次，旧连接的 `on_open`、`on_error`、`on_result`、`on_close` 回调全部忽略。
- 用锁串行化连接创建，避免多个重连任务同时替换 recognition。
- 停止时取消重连任务、清空 callback，并递增 epoch，阻止停止后的迟到回调。
- 默认改为无限重试，指数退避上限为 4.8 秒；显式设置 `max_attempts` 时仍支持有限重试。
- 缺少凭据或配置错误直接标记为 fatal，不再无限重连。
- 修复 recognition 在自身 message task 中关闭并等待自身 task 的问题，避免 self-await。
- 对“消息处理错误但 WebSocket 仍然存活”的情况只上报错误，不立即误判为断线。

这部分的核心是解决“旧连接影响新连接”和“重连任务失控”问题，使讯飞 ASR 的状态变化能被框架正确感知。

## 总体判断

这个 commit 虽然标题是 `tmp fix asr`，但实际不是单点修复，而是一次针对 ASR 连接可靠性的集中修补，目标包括：

1. 连接建立不被缓存音频拖住。
2. 异常关闭一定能传递到上层并触发正确恢复。
3. 停止、重连和连接替换之间不互相干扰。
4. 旧连接回调不会污染新连接状态。
5. 供应商请求能够通过 request ID 关联到结果和错误。

commit 同时把 `qwen_asr_python` 和 `xfyun_asr_dialect_python` 纳入 ASR connection-status guarder，说明验收重点是连接状态、异常断开、停止和重连行为。

我尝试运行新增测试，但当前环境缺少 `ten_runtime`，测试未能进入执行阶段。
