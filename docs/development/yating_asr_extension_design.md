# Yating 即時 ASR TEN Extension 實作設計

## 1. 文件目的

本文件定義 `yating_asr_python` 的第一版實作方式。本次驗收目標是台語
新聞音訊，固定使用 Yating 的 `asr-zh-tw-std` pipeline，並在 TEN 結果標示
`zh-TW`。Extension 把 Yating 即時語音轉文字服務接到 TEN 的標準 ASR 介面，並符合
`AsyncASRBaseExtension` 的連線、音訊、結果、finalize、錯誤、metrics
與重連契約。

目前狀態：extension、mock/standalone tests、台語 live wire validation 與 TEN
共用 ASR guarder 的適用案例均已完成。真實服務已確認 empty-frame EOF 會先
產生 final result，再回 `asr_eof`；finalize 後的下一段音訊會用新 token
延遲重連。`test_multi_language` 依 capability profile 跳過，因 Yating 不支援
在同一份 ASR 設定中切換語言。後續回歸預設只跑離線 suite，不再重複消耗
Yating 額度。

## 2. 參考資料

### Yating

- [ASR 即時語音轉文字](https://developer.yating.tw/doc/asr-ASR%20%E5%8D%B3%E6%99%82%E8%AA%9E%E9%9F%B3%E8%BD%89%E6%96%87%E5%AD%97)
- [官方 Python SDK](https://github.com/TaiwanAILabs-Yating/asr-sdk-python)
- [SDK audio EOF sender](https://github.com/TaiwanAILabs-Yating/asr-sdk-python/blob/main/ailabs_asr/clients/AbstractWebsocketClient.py)
- [SDK ASR EOF receiver](https://github.com/TaiwanAILabs-Yating/asr-sdk-python/blob/main/ailabs_asr/clients/WebSocketClient.py)
- [官方 Python 範例](https://github.com/TaiwanAILabs-Yating/asr-samples-python)

### TEN

- [`AsyncASRBaseExtension`](../../ai_agents/agents/ten_packages/system/ten_ai_base/interface/ten_ai_base/asr.py)
- [ASR interface](../../ai_agents/agents/ten_packages/system/ten_ai_base/api/asr-interface.json)
- [ASR plugin design and review guide](../ai/L1/L2/asr_plugin_design_review.md)
- [Extension development guide](../ai/L1/L2/extension_development.md)
- [TEN standalone extension testing](https://theten.ai/docs/ten_framework/testing_and_debugging/for_users_of_ten_framework)
- [ASR guarder](../../ai_agents/agents/integration_tests/asr_guarder/)

## 3. 已確認的 Yating 協定

### 3.1 建立連線

連線分成兩段：

1. 用長期 API key 呼叫 `POST https://asr.api.yating.tw/v1/token`。
2. 取得 `auth_token` 後，連線到
   `wss://asr.api.yating.tw/ws/v1/?token=<one-time-token>`。

Token 只能使用一次，有效期為 60 秒。每一次初始連線或重連都必須取得
新 token，不能快取或重用舊 token。

Token request：

```http
POST /v1/token
key: <YATING_API_KEY>
Content-Type: application/json
```

```json
{
  "pipeline": "asr-zh-tw-std",
  "options": {
    "s3CusModelKey": "optional-custom-model-id"
  }
}
```

成功回應為 HTTP 201：

```json
{
  "success": true,
  "auth_token": "one-time-token"
}
```

WebSocket 建立後仍不能立即送音訊。必須先收到：

```json
{"status": "ok"}
```

收到此訊息後，connection 才能從 `connecting` 轉成 `connected`。

### 3.2 音訊格式

Yating 接收 binary WebSocket frame：

- 16 kHz
- mono
- signed PCM16
- 建議每個 chunk 為 2000 bytes，約 62.5 ms
- 公開文件把空 binary frame 描述為可選的 sentence-end 訊號

公開文件沒有明載 PCM16 endianness。TEN/ASR guarder 的既有輸入採用
PCM16 little-endian；台語 live validation 已確認此格式可由目前服務正確
辨識。

TEN ASR guarder 以 320-byte、10 ms frame 傳入，因此 extension 不能假設
每個 TEN `AudioFrame` 已經是 2000 bytes，必須有自己的 chunk accumulator。

### 3.3 回應事件

Yating 的辨識欄位放在 `pipe` object。已知欄位如下：

| Yating 欄位 | 意義 |
| --- | --- |
| `status` | `ok` 代表可開始送音訊；`error` 代表 pipeline 錯誤 |
| `detail` | `status=error` 的錯誤原因 |
| `pipe.asr_state` | `first_chunk_received`、`utterance_begin`、`utterance_end` |
| `pipe.asr_sentence` | 從本句開始累積的文字，final 前可能改變 |
| `pipe.asr_final` | `true` 代表句子完成 |
| `pipe.asr_confidence` | 音訊品質參考值，不等同準確率 |
| `pipe.asr_begin_time` | 相對 WebSocket 連線時間的句子開始秒數 |
| `pipe.asr_end_time` | 相對 WebSocket 連線時間的句子結束秒數 |
| `pipe.asr_word_time_stamp` | 每個 word 的開始與結束秒數 |
| `pipe.asr_eof` | vendor buffer 已無待處理 audio frame |

支援的 pipeline：

| Pipeline | TEN 回報語言 | 用途 |
| --- | --- | --- |
| `asr-zh-en-std` | `zh-CN` | 國語為主，可混合英文 |
| `asr-zh-tw-std` | `zh-TW` | 國語為主，可混合台語 |
| `asr-en-std` | `en-US` | 英文 |
| `asr-jp-std` | `ja-JP` | 日文 |

Yating 回應沒有文件化的語言偵測欄位，因此 `ASRResult.language` 由
設定的 pipeline 決定，不能宣稱逐句自動偵測語言。

本次台語驗收不使用 `asr-zh-en-std`、`asr-en-std` 或既有 guarder 的英文／
華語音檔。唯一 live 組合是 `asr-zh-tw-std`、`zh-TW` 與已驗證格式的台語
WAV；其他 pipeline 僅保留為 extension 可設定能力。

### 3.4 補充能力說明與文件衝突

本設計另收到以下 vendor／PR 能力說明：

| 能力 | 目前狀態 | 對 extension 的影響 |
| --- | --- | --- |
| Hotwords / boosting | 不支援；roadmap 才評估後處理或 fine-tuning | manifest、README 不宣稱 hotword 支援 |
| 強制 finalize / flush | 目前沒有；只有連線結束後自動產生 final | TEN finalize 是 blocking issue |
| HA | 以 Kubernetes cluster 和多 GPU 建置 | 仍需 client reconnect；不等同正式 SLA |
| Endpoint | 未來會提供正式域名 | URL 必須可設定，不把暫時域名散落在程式碼 |

其中 finalize 說明和公開文件的「空 binary frame 可結束一句」曾有衝突。
官方 Python SDK 提供更具體的 wire evidence：WAV 最後一段送完後會送
zero-length binary frame；message handler 收到 `asr_eof=true` 後才關閉
WebSocket，且會先處理同一訊息中的 `asr_sentence/asr_final`。因此
台語 live validation 已確認 empty-frame 可作為 TEN finalize：服務會回傳
non-empty final 與 `asr_eof=true`，extension 再關閉該 WebSocket。

公開 token API 的 `s3CusModelKey` 是既有 custom language model 選項，
不等同即時 hotword/boosting API。README 必須分開描述，不能把 custom
model 宣稱成 hotword 支援。

這項契約由 `test_finalize.py`、metrics TTLW、同 session 連續辨識與真實
guarder case 覆蓋。若服務日後不再遵守 SDK 的 EOF flow，extension 應回報
vendor error，並要求 vendor 提供明確 finalize/drain handshake，不能用假的
final result 降級。

## 4. 核心設計決策

### 4.1 直接串 HTTP/WebSocket，不使用官方 SDK

第一版使用 `aiohttp.ClientSession` 完成 token request 與 WebSocket。

不直接依賴 `ailabs-asr`，原因如下：

- TEN 已經提供 PCM `AudioFrame`，不需要 SDK 的 PyAudio／麥克風流程。
- TEN extension 是 asyncio lifecycle，直接使用非同步 client 比同步
  `websocket-client` callback 更容易正確停止和重連。
- TEN 需要明確控制 ready handshake、finalize timeout、connection status、
  session metadata 和 metrics。
- 減少 PyAudio 等與 server-side extension 無關的相依套件。

官方 SDK 和 sample 仍作為 vendor message shape 的輔助參考，但 TEN
行為以 vendor wire protocol 和 TEN ASR contract 為準。

### 4.2 Finalize capability gate 與 connection mode

第一版採用官方 SDK 已實作、且已由真實服務驗證的 EOF flow：

1. 把 PCM remainder 送完。
2. 送 zero-length binary frame `b""`，代表 input EOF。
3. receiver 保持運作，等待 non-empty final result 與 `asr_eof=true`。
4. 收到 EOF 後才主動關閉舊 WebSocket。
5. 回覆 TEN `asr_finalize_end`；下一段音訊到達時再以新 token 建立連線。

官方 SDK 沒有證明 EOF 後同一 WebSocket 可直接重用，而且 one-time token
流程讓乾淨重建較容易定義。因此第一版不嘗試在同一 socket 開始下一句。

狀態流程：

```text
connect -> status:ok -> audio
  -> TEN finalize
  -> send b""
  -> final result + asr_eof
  -> expected client close
  -> finalize_end
  -> next audio -> new token -> new WebSocket -> next turn
```

Wire validation 已確認第 3 步的事件順序。正常 EOF close 和網路異常 close
必須分開；前者完成 finalize 並等待下一段音訊才延遲重連，後者才進
exponential backoff。

### 4.3 Extension 擁有重連，client 不自動重連

所有重連只能由 extension 的單一 reconnect task 發起：

```text
listener/send/connect failure
    -> classify error
    -> on_disconnected
    -> reconnect task
    -> public start_connection()
    -> new token
    -> new WebSocket
```

client 只負責一次連線的 wire I/O，不自行遞迴重連。

## 5. 套件結構

實際新增：

```text
ai_agents/agents/ten_packages/extension/yating_asr_python/
├── __init__.py
├── addon.py
├── client.py
├── config.py
├── const.py
├── extension.py
├── manifest.json
├── property.json
├── pyproject.toml
├── requirements.txt
├── README.md
└── tests/
    ├── __init__.py
    ├── bin/start
    ├── conftest.py
    ├── mock.py
    ├── configs/
    │   ├── property_invalid.json
    │   └── property_zh_tw.json
    ├── test_asr_result.py
    ├── test_client.py
    ├── test_dump.py
    ├── test_finalize.py
    ├── test_invalid_params.py
    ├── test_metrics.py
    ├── test_reconnect.py
    ├── test_live_service.py
    ├── test_ten_runtime.py
    ├── test_vendor_error.py
    └── test_wire_spike.py
```

職責分工：

- `client.py`：token HTTP request、一次 WebSocket 連線、ready handshake、
  binary send、JSON receive 與 close。
- `extension.py`：TEN lifecycle、狀態機、重連、chunking、result mapping、
  finalize、metrics、dump 和 metadata。
- `config.py`：Pydantic 驗證、pipeline/language 正規化、secret redaction。
- `mock.py`：可控制 token、ready、transcript、EOF 和斷線的假 vendor。

套件、addon decorator、manifest name 與 graph addon 必須全部使用：

```text
yating_asr_python
```

`manifest.json` 必須 import：

```text
../../system/ten_ai_base/api/asr-interface.json
```

## 6. 設定設計

### 6.1 建議 property

```json
{
  "url": "wss://asr.api.yating.tw/ws/v1/",
  "dump": false,
  "dump_path": "/tmp",
  "auto_connect": true,
  "params": {
    "api_key": "${env:YATING_ASR_API_KEY|}",
    "token_url": "https://asr.api.yating.tw/v1/token",
    "pipeline": "asr-zh-tw-std",
    "language": "zh-TW",
    "s3_cus_model_key": "",
    "chunk_size_bytes": 2000,
    "finalize_mode": "empty_frame_then_reconnect",
    "connect_timeout_ms": 10000,
    "finalize_timeout_ms": 15000,
    "reconnect_initial_delay_ms": 500,
    "reconnect_max_delay_ms": 10000,
    "max_reconnect_attempts": 0,
    "audio_buffer_byte_limit": 10485760
  }
}
```

### 6.2 驗證規則

`on_init()` 以 Pydantic 驗證：

- `api_key` 不可為空。
- WebSocket URL 必須是 `wss://`，測試可明確允許 localhost `ws://`。
- Token URL 必須是 `https://`，測試可明確允許 localhost `http://`。
- `pipeline` 必須是文件列出的四種值之一。
- `language` 必須和 pipeline mapping 一致，避免輸出錯誤的語言標籤。
- sample rate 固定 16000、channels 固定 1、sample width 固定 2。
- `chunk_size_bytes` 必須固定為官方文件指定的 2000；最後一塊 PCM remainder
  可在 finalize 前小於 2000 bytes。
- `finalize_mode` 第一版固定為 `empty_frame_then_reconnect`，對應官方 SDK
  的 EOF flow；若 wire validation 失敗則停止，不靜默降級成先 close。
  Vendor 日後提供正式功能時才新增 `vendor_command`。
- timeout 與 buffer limit 必須大於 0。

設定錯誤時：

1. 設定 `_init_failed` 與 `_fatal_error` latch。
2. 只送一次 `FATAL_ERROR`。
3. 不進行 token request 或 WebSocket connect。

有效設定以 `config:` 前綴記錄，API key 必須遮罩。one-time token 永遠不
進入 config log、vendor metadata 或 exception message。

### 6.3 Vendor metadata

`vendor_metadata()` 回傳：

```json
{
  "url": "wss://asr.api.yating.tw/ws/v1/",
  "token_url": "https://asr.api.yating.tw/v1/token",
  "pipeline": "asr-zh-tw-std",
  "language": "zh-TW",
  "custom_model": false
}
```

URL 不得包含 token query。設定尚未完成時回傳 `{}`。

## 7. 類別與狀態

### 7.1 `YatingASRExtension`

繼承 `AsyncASRBaseExtension` 並實作：

- `vendor()`
- `start_connection()`
- `stop_connection()`
- `is_connected()`
- `send_audio()`
- `finalize()`
- `input_audio_sample_rate()`
- `buffer_strategy()`

`vendor()` 固定回傳 `"yating"`。

### 7.2 主要狀態

```text
_client                   active YatingClient 或 None
_connection_epoch         每次建立 client 時遞增
_ready                    已收到 status:ok
_connection_swapping      connection 正在被替換
_stop_requested           stop/deinit 已開始
_fatal_error              不可再重連
_expected_finalize_close  本次 close 是 finalize protocol 的一部分
_listener_task            active connection receive loop
_reconnect_task           唯一的重連 owner
_pending_audio            尚未湊滿 2000 bytes 的 PCM
_pending_session_id       _pending_audio 所屬 session
_turn_saw_result          本 turn 是否收到非空 partial/final
_finalize_context         當前 finalize id、metadata 與 completion event
_utterance_metadata       utterance_begin 時的 metadata snapshot
_last_partial_text        用於抑制重複 partial
_last_final_key           用於抑制重複 final
```

### 7.3 Lock 順序

固定使用：

```text
connection swap lock -> send/finalize lock
```

- `start_connection()` 和 reconnect 使用 connection swap lock。
- `send_audio()`、finalize binary frame 和 close 使用 send/finalize lock。
- 慢速 token request 和 WebSocket connect 不持有 send lock。
- error handler 不在持有 send lock 時等待 swap lock。

每個 callback 帶入 `connection_epoch`。舊 client 的 late message 或 close
若 epoch 不符，直接忽略，不能關閉新 connection 或啟動第二條重連鏈。

## 8. Lifecycle

### 8.1 `on_init`

1. 先呼叫 `await super().on_init(ten_env)`。
2. 讀取並驗證 config。
3. 記錄遮罩後的 `config:`。
4. 建立 dumper，但只在需要時 start。
5. 初始化 locks、events 與 reconnect 狀態。

### 8.2 `on_start`

不覆寫時由 base 自動連線。若為了啟動額外 worker 而覆寫，必須呼叫
`await super().on_start(ten_env)`，不能自行重複發出 `connecting`。

### 8.3 `on_stop` / `on_deinit`

清理順序：

1. 設定 `_stop_requested`，阻止新 reconnect。
2. cancel 並 await reconnect task。
3. cancel 並 await listener task。
4. 在 send/finalize lock 下關閉 active WebSocket。
5. 關閉 `aiohttp.ClientSession`。
6. 停止 dumper。
7. 清除 client/task reference。
8. 保留 base cleanup chain。

`stop_connection()` 必須 idempotent，也必須能處理 token request 成功但
WebSocket 尚未建立完成等 partial initialization。

## 9. 連線流程

```text
AsyncASRBaseExtension.start_connection wrapper
  -> emits connecting
YatingASRExtension.start_connection
  -> create new epoch
  -> POST token with API key + pipeline/options
  -> validate HTTP 201, success=true, non-empty auth_token
  -> ws_connect(url, token query)
  -> wait for first status message
       status=ok    -> ready=true
                    -> on_connected()
                    -> send connect_delay metric
                    -> reset reconnect backoff
                    -> start listener
                    -> flush buffered TEN frames
       status=error -> fatal pipeline error
       timeout      -> non-fatal connect failure
```

`connect_delay` 從 token request 開始前計時，到 `status:ok` 為止，涵蓋
使用者實際等待的完整連線成本。

`is_connected()` 只有在以下條件全部成立時回傳 `True`：

- active client 存在且 socket open
- 已收到 `status:ok`
- 非 connection swap 中
- 非 stop/fatal 狀態

## 10. 音訊處理

### 10.1 TEN 輸入契約

```python
def input_audio_sample_rate() -> int:
    return 16000

def input_audio_channels() -> int:
    return 1

def input_audio_sample_width() -> int:
    return 2
```

第一版不做 resample。graph 必須送入 PCM16 mono 16 kHz；若 frame metadata
宣告不同格式，記錄錯誤並拒絕，不能只改宣告值後把錯誤格式送給 vendor。

### 10.2 Chunk accumulator

`send_audio()`：

1. 檢查 active epoch 和 ready 狀態。
2. 以 `try/finally` lock/unlock `AudioFrame` buffer。
3. 把原始 frame 寫入 dumper一次。
4. 以 `_pending_session_id` 記錄 accumulator ownership；若新 frame 的
   session 不同，先把舊 remainder 計為 dropped，不能跨 session 拼接。
5. 把 bytes 加入 `_pending_audio`。
6. 每累積 2000 bytes，送一個 binary WebSocket frame。
7. 只有 WebSocket send 成功後，才把該段加入 `AudioTimeline`。
8. 保留不足 2000 bytes 的尾端，等下一個 frame；finalize 時是否能直接
   送出不足 2000 bytes 的 remainder，先由 wire test 確認。

`_pending_audio` 在 send 失敗時不能先刪除；只有 send 成功後才移除，
使尚未送出的 bytes 能在 reconnect 後補送。已成功交給 WebSocket 的 bytes
不重送，避免重複辨識。

若 vendor 不接受不足 2000 bytes 的最後 chunk，不能補零後當成使用者音訊
而污染 timestamp。此時需要 vendor 提供 end-of-stream API 對內部 remainder
做 drain；在協定確認前，這也是 finalize capability gate 的一部分。

`send_audio()` 只有在本次呼叫確實把至少一個 chunk 成功交給 active
transport 時回傳 `True`；不足 2000 bytes 而只留在 accumulator 的 frame
回傳 `False`。因此 base class 的 TTFW 起點不會早於第一次 WebSocket send。
disconnected、swap 或 send failure 也回傳 `False`。

### 10.3 TEN disconnected buffer

使用有上限的 keep 策略：

```python
ASRBufferConfigModeKeep(byte_limit=10 * 1024 * 1024)
```

收到 `status:ok` 後主動 flush base `buffered_frames`，不能等待下一個新
frame 才觸發。flush 每個 frame 時都重新讀取它自己的 metadata，並同步
更新 `buffered_frames_size`，避免跨 session 誤配或重送。

reconnect 暴露 connected 狀態前，先檢查 buffered／queued frame 的 session。
若它和 `_pending_session_id` 不同，丟棄舊 connection 留下的 partial chunk；
相同 session 才能先送舊 remainder 再 replay frame。

## 11. Result mapping

### 11.1 事件處理

- `first_chunk_received`：只記錄 vendor diagnostic。
- `utterance_begin`：snapshot 目前 audio metadata，作為本句結果 ownership。
- `asr_sentence` 且非 final：送 partial；相同文字連續出現時去重。
- `asr_final=true` 且文字非空：送 final。
- `utterance_end`：清除本句 partial/dedupe state。
- `asr_eof=true`：記錄 vendor buffer 已 drain；只有 wire test 證明它是
  finalize acknowledgement 時，才用它喚醒 finalize。
- 空 partial/final 不送 `asr_result`。

### 11.2 TEN `ASRResult`

```json
{
  "text": "今天天氣很好",
  "final": true,
  "start_ms": 4386,
  "duration_ms": 4627,
  "language": "zh-TW",
  "words": [
    {
      "word": "今天",
      "start_ms": 4386,
      "duration_ms": 1170,
      "stable": true
    }
  ],
  "metadata": {
    "session_id": "session-123",
    "asr_info": {
      "vendor": "yating",
      "pipeline": "asr-zh-tw-std",
      "locked": false,
      "confidence": 0.91
    }
  }
}
```

規則：

- `id` 由 base class 管理，不保存 vendor id 到 `id`。
- `session_id` 只能放在 `metadata.session_id`。
- vendor 欄位只能放在 `metadata.asr_info`。
- Yating partial 可修改，因此 `final=false`、`locked=false`。
- final word 的 `stable=true`。
- `asr_confidence` 放在 `metadata.asr_info.confidence`。

### 11.3 Timestamp mapping

Yating timestamp 是相對 WebSocket 建立時間的秒數，先轉成毫秒，再使用
`AudioTimeline.get_audio_duration_before_time()` 映射到真實 user audio
timeline。

```text
vendor_start_ms = round(asr_begin_time * 1000)
vendor_end_ms   = round(asr_end_time * 1000)
start_ms        = timeline.map(vendor_start_ms) + prior_connection_offset
duration_ms     = max(0, vendor_end_ms - vendor_start_ms)
```

每次 reconnect 前累加已完成 connection 的 real user-audio duration，然後
reset `AudioTimeline`。如此新 WebSocket 的 timestamp 從 0 重算時，TEN
timeline 仍保持單調遞增。

每個 word 也使用相同 offset/mapping。缺少 begin/end 時不得製造負值；
partial 缺少 end time 時，用已成功送出的 audio position 估算 duration。

## 12. Finalize 設計

TEN finalize 是 request/response handshake，不是「有空就送一個訊號」：

```text
asr_finalize(finalize_id, metadata)
  -> vendor-supported drain/end-of-stream
  -> final result when speech exists
  -> asr_finalize_end(same finalize_id, same metadata.session_id)
```

目前 vendor 沒有具名的 finalize function，但官方 SDK 把 zero-length
binary frame 當作 input EOF，並在 `asr_eof` 後關閉連線。`test_finalize.py`
以此作為 contract，且真實台語 wire validation 已確認目前服務相容。

### 12.1 Metadata 與序列化

override `on_data()`：

1. 若不是 `asr_finalize`，呼叫一次 `super().on_data()`。
2. 若是 finalize，先解析並 deep-copy `finalize_id` 和 metadata。
3. 以 `_finalize_lock` 序列化整個 `super().on_data()` 呼叫。
4. `finalize()` 使用獨立 `FinalizeContext`，不依賴稍後可能改變的 audio
   metadata。

base 只有一個 mutable `finalize_id`，所以不能讓兩個 finalize 同時執行。

### 12.2 完成條件

第一版 empty-frame-then-reconnect 路徑：

1. 停止本 turn 的新 audio send，後續 frame 進入 bounded buffer。
2. 在 send/finalize lock 下送出不足 2000 bytes 的 PCM remainder。
3. 送出 zero-length binary frame `b""`，但保持 receiver 和 socket 開啟。
4. 若本 turn 曾收到 non-empty partial/final，等待 non-empty final result
   與 `asr_eof=true`；兩者若在同一訊息，必須先送 final result。若整個
   turn 沒有任何 non-empty result，vendor 的 `asr_eof=true` 即為 silent
   turn 已完成的 acknowledgement，不等待不存在的 transcript。
5. 設定 `_expected_finalize_close`，主動關閉已 drain 的舊 socket。
6. 發出一次 `asr_finalize_end`。
7. 不立即取得新 token；等待下一段音訊到達。
8. 下一段音訊用全新的 one-time token 建立連線，`status:ok` 後 flush
   buffered frame，讓同 session 下一輪繼續。

若真實服務沒有在 `b""` 後回 final/EOF，此方案即判定失敗，實作必須
等待 vendor finalize function，不能先 close 再期待 application data，
也不能用 timeout 產生假的 final result。

以下情況也必須在 bounded timeout 內發出一次 finalize end：

- 當下 disconnected
- 本輪沒有語音
- vendor 沒有送 final
- vendor 沒有送 `asr_eof`
- empty-frame send 失敗
- listener 在 finalize 期間斷線
- vendor 在 TEN finalize 前已經 auto-finalize

但是，當輸入確實含有語音時，只有 finalize end 而沒有 non-empty final
仍不符合 ASR guarder；timeout fallback 只能防止 caller 永久等待，不能把
缺少 vendor finalize capability 包裝成成功。

發送 finalize end 前，把 `self.metadata` 設為 context 的 deep copy，使 base
helper 輸出的 `metadata.session_id` 和該 finalize request 完全一致。

同一個 session 必須連續通過至少兩輪：

```text
audio -> final -> finalize_end -> reconnect/ready
  -> audio -> final -> finalize_end
```

## 13. 重連與錯誤分類

### 13.1 重連策略

- 單一 `_reconnect_task`。
- exponential backoff：500 ms、1 s、2 s、4 s、8 s，之後 cap 10 s。
- transient error 的 production 預設 `max_reconnect_attempts=0`，持續重試
  直到恢復、stop 或 fatal latch；單次 backoff 仍由 10 秒 cap 限制。
- 正整數是部署方明確選用的 retry ceiling；到達上限後以
  `retry_exhausted` fatal error 停止。
- 會消耗真實額度的 wire／guarder 測試使用明確的正整數上限或 no-retry
  probe；production 預設不因測試額度政策而降低可用性。
- `status:ok` 後 reset backoff counter。
- stop、fatal error、expected replacement 不可啟動重連。
- 每次 retry 都呼叫 public `start_connection()`，確保 base 發出
  `disconnected -> connecting`。
- 每次 retry 都取得新的 one-time token。

### 13.2 錯誤 mapping

| 情況 | TEN severity | vendor code | 是否重連 |
| --- | --- | --- | --- |
| token HTTP 401/403 | `FATAL_ERROR` | HTTP status | 否 |
| token HTTP 5xx | `NON_FATAL_ERROR` | HTTP status | 是 |
| token timeout/network | `NON_FATAL_ERROR` | exception type | 是 |
| token response 缺 `auth_token` | `FATAL_ERROR` | `invalid_token_response` | 否 |
| WebSocket `status:error` | `FATAL_ERROR` | `pipeline_error` | 否 |
| ready timeout | `NON_FATAL_ERROR` | `ready_timeout` | 是 |
| abnormal socket close | `NON_FATAL_ERROR` | close code/type | 是 |
| expected finalize close | 不送 ASR error | close code | 下一段音訊到達時建立連線 |
| unexpected completed normal close | 不送 ASR error | close code | session 尚活著則重連 |
| invalid local config | `FATAL_ERROR` | `invalid_config` | 否 |

所有 vendor-originated error 必須包含：

```json
{
  "vendor_info": {
    "vendor": "yating",
    "code": "401",
    "message": "sanitized vendor message"
  }
}
```

framework `code` 只能是 `-1000` 或 `1000`，不能直接放 HTTP status。
同一 root cause 只能由 error/close 其中一條路啟動重連，不能形成 reconnect
storm。

## 14. Metrics、dump 與安全

### 14.1 Metrics

- `connect_delay`：extension 在 `status:ok` 後送出。
- `ttfw`、`ttlw`：由 base class 管理，不重複送。
- `actual_send`：每個成功送到 WebSocket 的 PCM chunk 更新
  `AudioTimeline`。
- 可選 vendor metrics：token HTTP latency、ready handshake latency、
  reconnect attempt count。

除了連線前就可能發出的 `connect_delay`，turn metrics 必須帶正確
`metadata.session_id`。

### 14.2 Audio dump

- dump 寫入每個 TEN 輸入 frame 的原始 PCM bytes，且只寫一次。
- 空 finalize frame、protocol message 和 vendor 回應不得寫入 PCM dump。
- reconnect 後不能重複寫已 dump 的 frame。
- dumper start/stop 必須 idempotent。

### 14.3 Secret handling

禁止記錄：

- API key
- one-time token
- 含 token query 的 WebSocket URL
- token response 原文
- request headers

exception 若包含 URL，送 error/log 前必須移除 query。測試必須檢查
`connection_status_changed`、error 與 log capture 中不存在 key/token。

## 15. 測試計畫

### 15.1 TEN standalone testing 架構

測試主體採用 TEN 官方的 standalone extension testing mechanism。這個
機制會啟動測試 app，在隔離 graph 中載入未修改的正式 extension，並以
testing extension 作為 proxy，把測試輸入送進受測 extension，再把輸出
送回 tester。

Python 使用目前 repo 的 async API：

- `AsyncExtensionTester`：測試 driver，負責整個 case 的生命週期。
- `AsyncTenEnvTester`：在 tester callback 中送出 `AudioFrame`／`Data`，
  並接收 extension 的輸出。
- `set_test_mode_single()`：只載入 `yating_asr_python`，不需要 voice
  assistant graph 或其他 extension。
- `stop_test()`：成功或失敗時明確結束 case，避免 timeout 被誤認為成功。

測試不修改 production extension。只有 HTTP/WebSocket 邊界被 mock，TEN
lifecycle、base class、message routing、metadata merge 與 output schema 都
走真實 runtime path。

基本骨架：

```python
class YatingASRExtensionTester(AsyncExtensionTester):
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        await ten_env.send_audio_frame(make_pcm_frame(...))
        await ten_env.send_data(make_finalize(...))

    async def on_data(
        self, ten_env: AsyncTenEnvTester, data: Data
    ) -> None:
        if data.get_name() == "asr_result":
            # Assert the emitted Data JSON, not only an internal model.
            ...
        elif data.get_name() == "asr_finalize_end":
            ten_env.stop_test()


def test_finalize(mock_yating_server):
    tester = YatingASRExtensionTester()
    tester.set_test_mode_single(
        "yating_asr_python", json.dumps(test_property)
    )
    err = tester.run()
    assert err is None
```

`conftest.py` 沿用 repo 現有 ASR extension pattern：以 session-scoped
`FakeApp` 在 thread 中啟動 runtime，等 `on_init` 後才讓 pytest cases 執行，
suite 結束時 close app 並 join thread。

### 15.2 測試分層

| 層級 | 網路 | 目的 | 何時執行 |
| --- | --- | --- | --- |
| Client unit | mock | token、JSON parser、chunk accumulator | 每次修改 |
| TEN standalone | mock | 真實 extension lifecycle 與 message contract | 每次修改 |
| ASR guarder profile | 無網路 | provider routing、音訊 preflight、capability skip | 每次修改 |
| ASR guarder case | 真實 Yating | framework contract | 逐項、人工核准額度後 |
| Taiwanese wire probe | 真實 Yating | 台語模型、final/EOF、關鍵詞 | 人工批准一次 token 後 |
| Example smoke | 真實 Yating | graph wiring、RTC 到 ASR end-to-end | 另行核准額度後 |

Client unit test 可以直接測純函式和 `YatingClient`，但不能取代 standalone
test。所有對 TEN output 的 assertion 都必須至少有一個
`AsyncExtensionTester` case 覆蓋。

### 15.3 Mock vendor 設計

`mock.py` 提供可程式控制的 fake token endpoint 和 fake WebSocket：

- 記錄 token request headers/body，但 assertion failure 不印出 key。
- 可回 201、401、403、5xx、malformed JSON 或延遲到 timeout。
- 每次 201 產生不同 token，並拒絕重用 token。
- WebSocket 可以延遲 `status:ok`、回 `status:error`、送 transcript/EOF、
  指定 close code 或在 send 中拋錯。
- 記錄 binary frames 和 close sequence，讓測試精確驗證 2000-byte
  chunk、remainder 與官方 SDK 的 `b"" -> final/EOF -> close` 流程；wire
  validation 若不符，必須同步修改 mock 和設計。
- 每條 connection 有獨立 epoch 和 message queue，方便製造 stale close。

mock 以 `asyncio.Queue`／`Event` 同步，避免 `time.sleep()` 和固定秒數造成
flaky test。只有 TEN runtime 自己需要的 FakeApp 使用 thread。

### 15.4 Standalone mock cases

已知先前開發只跑過 `test_asr_result.py`。這只能證明 happy-path transcript，
無法證明 extension 符合 TEN lifecycle。PR 至少要補齊以下七個 regression
files，全部通過才解除原本的 integration-test blocking issue：

```text
test_asr_result.py
test_dump.py
test_finalize.py
test_invalid_params.py
test_metrics.py
test_reconnect.py
test_vendor_error.py
```

本設計另外要求 token、chunking、connection status、reconnect lifecycle、
timeline 和 vendor metadata tests；七項是最低門檻，不是完整上限。

#### Config/token

- 缺 key 只送一次 fatal error，且不 connect。
- token 201 正確解析。
- 401/403 fatal、不 retry。
- 5xx/network timeout non-fatal 並 retry。
- 每次 reconnect 使用新 token。
- custom model ID 只在非空時加入 `options.s3CusModelKey`。

#### Connection

- 事件順序為 `connecting -> connected -> disconnected`。
- 收到 `status:ok` 前完全不送音訊。
- ready timeout 進入 reconnect。
- stale epoch 的 message/close 不影響新 connection。
- stop 期間不會 reopen socket。

#### Audio

- 320-byte TEN frames 正確組成 2000-byte vendor frame。
- remainder 保留到下一 frame。
- finalize 前依 wire contract 處理 remainder，不補零污染音訊。
- send failure 不丟掉尚未成功送出的 remainder。
- buffer 永遠 unlock。
- dump bytes 和原始輸入完全相同，不包含 finalize frame。

#### Result

- partial/final、language、session、metadata shape 正確。
- 相同 partial 不重複發送。
- 空 partial/final 不下送。
- confidence 放在 `asr_info`。
- word timestamp 和 stability 正確。
- emitted `Data` JSON 而非只有 pre-send model 通過 assertion。
- reconnect 前後 timestamp 單調且無負值。

#### Finalize

- final result 先於 finalize end。
- finalize 送 `b""`，收到 final/EOF 後才 close。
- expected close 後不預取 token；下一段音訊才以新 token 建立連線。
- 無 result、disconnected、timeout、trigger failure 都會完成 finalize end，
  但語音存在卻無 final 必須讓 acceptance test 失敗。
- finalize id 和 session metadata 原樣 echo。
- concurrent finalize 被序列化。
- 同一 session 連續兩輪 audio/finalize。

#### Reconnect/error/cleanup

- transient error 會持續 retry，成功後 reset counter。
- fatal error 後不 retry。
- error 與 close 不會啟動兩個 reconnect task。
- stop/deinit cancel 並 await 所有 background task。
- vendor error 有完整 `vendor_info`。
- metadata 與 log 不洩漏 secret。

### 15.5 Standalone test 執行方式

完整安裝後執行：

```bash
task test-extension \
  EXTENSION=agents/ten_packages/extension/yating_asr_python
```

已安裝依賴、只做快速 iteration 時：

```bash
task test-extension-no-install \
  EXTENSION=agents/ten_packages/extension/yating_asr_python
```

單一 case：

```bash
ai_agents/agents/ten_packages/extension/yating_asr_python/tests/bin/start \
  -q -k test_finalize
```

每個 tester 都要有 bounded test timeout；失敗時用 `TenError` 呼叫
`stop_test()`，並在 `on_stop()` cancel/await audio sender 等 background
task。case 不可依賴 pytest 結束時自動清理 task。

### 15.6 Guarder

台語驗收只提供：

```text
tests/configs/property_zh_tw.json
tests/configs/property_invalid.json
```

離線執行：

```bash
task test-extension \
  EXTENSION=agents/ten_packages/extension/yating_asr_python

```

共用 guarder 已加入 provider profile routing。Yating profile 固定讀取
`property_zh_tw.json`、預期 `zh-TW`，並要求
`YATING_ASR_GUARDER_AUDIO_FILE` 指向 headerless 16 kHz mono signed PCM16
little-endian 台語音訊。preflight 會在 extension 啟動與 token request 前
拒絕缺檔、WAV、空檔或奇數 byte 的 PCM。`test_multi_language` 依 capability
自動跳過。

每個 guarder case 可能建立一條或多條 WebSocket，因此只能逐項執行，不能
在有限額度下盲跑完整 suite：

```bash
export YATING_ASR_GUARDER_AUDIO_FILE=/absolute/path/to/16k_zh_tw_news.pcm
task asr-guarder-test EXTENSION=yating_asr_python -- \
  -k test_connection_status
```

本次驗證已逐項通過 result、dump、finalize、metrics、timestamp、connection
status/timing、reconnect、vendor error、same-session finalize/reconnect 與
long-duration 等適用案例；之後的日常回歸只跑離線 suite，除非另有明確
live-service 額度。

最後執行：

```bash
task format
task check
task lint
```

### 15.7 Example graph smoke test

standalone 全綠且台語 wire probe 通過後，另行核准額度才把 extension 加入
voice-assistant graph，
並使用真實 RTC 音訊驗證：

1. 台語新聞使用 `asr-zh-tw-std`，結果回報 `zh-TW`。
2. 以預先決定的台語新聞關鍵詞驗證 final transcript，不以「有文字」當成功。
3. 若另有足夠額度，再做兩輪連續對話，確認 finalize 後 extension 會自行建立
   下一條連線，不需重啟 graph。
4. 人為中斷網路再恢復，確認 connection status 和重連期間的 buffer。
5. 檢查 log、error 和 connection metadata 不含 API key 或 token。
6. 以設定切換暫時 endpoint 和候選正式域名，不需修改或重新打包程式碼。

Vendor 的 Kubernetes／多 GPU 架構可作為 HA 背景資訊，但 client test 仍以
實際可觀察行為驗收：斷線可恢復、每次重連取得新 token、長時間串流不
中斷。沒有 SLA、健康檢查或 failover 測試證據前，README 不宣稱特定
availability 數字。

### 15.8 測試實作里程碑

測試和 production code 以同一個小步驟前進：

1. **Harness gate**：FakeApp、`AsyncExtensionTester` 和最小 addon load
   case 可執行。
2. **Auth gate**：token success/fatal/transient cases 全綠。
3. **Connection gate**：ready handshake、status events、stop cleanup 全綠。
4. **Audio gate**：320-to-2000 chunking、remainder、dump equality 全綠。
5. **Result gate**：partial/final/words/timeline 和 emitted JSON 全綠。
6. **Finalize capability gate**：真實服務已驗證 SDK 的
   `b"" -> final/EOF -> close` sequence；timeout、disconnected、
   same-session two cycles 亦已全綠。
7. **Recovery gate**：unlimited default transient recovery、opt-in bounded
   retry、epoch guard、no retry after fatal/stop 全綠。
8. **External gate**：一次、無重試的真實台語 Yating wire validation 已通過。
9. **Guarder gate**：適用的 TEN 共用規範案例已逐項通過；multi-language
   依 capability 跳過。
10. **Graph gate**：voice-assistant smoke test 不在本 PR 範圍。

前一 gate 未通過時不進入下一層整合，避免把 protocol、TEN lifecycle 和
graph wiring 問題混在同一個失敗裡。

## 16. 實作順序

1. 在不讀取真實 key 的環境建立 package skeleton、manifest、config、
   README 與 in-memory token/WebSocket transport。
2. 先完成一次性 token、ready handshake、音訊 chunking、result mapping、
   finalize/reconnect 的 production code 與離線測試。
3. 離線測試與 lint 全綠後，才以一次 token 的 wire probe 驗證官方 SDK 的
   `b"" -> final/EOF -> close` flow；確認無法 drain final 時停止 live 測試
   並向 vendor 要 finalize function。
4. 確認 target endpoint、TLS、token URL 與正式域名切換方式。
5. 以 wire probe 的實際事件更新 mock contract。
6. 完成音訊 chunking、timeline 和 dump 的 standalone 驗證。
7. 完成 result/word/timestamp mapping 的 standalone 驗證。
8. 完成 empty-frame finalize context、expected-close/new-token 流程與
   timeout fallback。
9. 完成 single-owner reconnect、epoch guard 和 cleanup。
10. 跑最低七項與新增的 standalone tests。
11. 跑離線測試、lint 和 format；live ASR guarder 只在人工核准後逐項執行，
    任一失敗即停止。
12. voice-assistant example graph 不在本 PR 範圍；extension 與共用 guarder
    驗證不依賴完整 graph。

## 17. 真實服務驗證清單

Yating 公開文件沒有完全定義所有 wire 細節，因此提供可重複使用的短程式，
並以 extension integration test 記錄實際行為：

已提供不輸出 API key／one-time token 的 probe：

```bash
python3 ai_agents/agents/scripts/yating_asr_wire_spike.py \
  --audio /absolute/path/to/16k_zh_tw_news.wav \
  --expected-keyword 南投 \
  --expected-keyword 鄉土教材
```

以上命令只做離線 preflight，不讀 key。Probe 解析台語 WAV 並確認 16 kHz、
mono、PCM16，剝除 WAV header，固定使用 `asr-zh-tw-std`、2000-byte chunk
和即時 pacing。只有人工核准一個 token 後才能加上 `--confirm-live`。確認後
程式至多發出一次 token request、建立一條 WebSocket 且不重試；最後必須
同時收到 non-empty final、`asr_eof=true`，且 final transcript 包含全部指定
關鍵詞才以 exit code 0 結束。Key 只從 `YATING_ASR_API_KEY` 讀取，不可放在
command line。

已由目前服務確認：

1. `asr_eof` 位於 `pipe` 的 bool 欄位。
2. 空 binary frame 後可收到 non-empty final 與 `asr_eof=true`，之後才由
   client 關閉 WebSocket。
3. 小於 2000 bytes 的最後 PCM remainder 可直接送出。
4. PCM16 little-endian、mono、16 kHz 可正確辨識台語新聞內容。
5. `asr_begin_time`／`asr_end_time` 以秒為單位；TEN timestamp mapping 已由
   guarder 驗證。

目前實作不依賴、仍可由 vendor 補充文件的項目：`status:error` 是否有穩定
error code、EOF 後同一 WebSocket 是否可重用、長連線 idle/max duration、
expired/reused token 的固定 close code，以及未來 endpoint 的 SLA 與
failover contract。Extension 對這些項目採 bounded timeout、fresh token per
WebSocket 和 client-side reconnect，不宣稱未驗證的能力。

若真實行為和本設計不同，先更新本文件與 mock contract，再調整
extension；不能只在程式碼裡加入無文件的特殊判斷。

## 18. 完成條件

- package/addon/manifest 名稱一致。
- config validation、secret redaction 和 fatal latch 正確。
- `status:ok` 前不會標記 connected 或送音訊。
- audio chunking、timeline、dump 和 reconnect buffer 不遺失或重複資料。
- partial/final/word/timestamp/language mapping 符合 TEN schema。
- 真實服務已證明可以在 TEN finalize 後取得 non-empty final；若不能，
  vendor finalize function 已提供並文件化。
- 所有 finalize 路徑都 exactly once 回覆 finalize end，語音輸入不會用
  timeout fallback 假裝辨識成功。
- transient reconnect 無風暴、fatal/stop 後不重連、舊 callback 無效。
- 最低七項 standalone tests、新增 lifecycle tests 與 targeted
  format/lint 全部通過；適用的 live guarder 已逐項通過，multi-language
  依 capability 跳過。
- README 清楚列出 `YATING_ASR_API_KEY`、pipeline、custom model、hotword
  不支援、finalize mode、endpoint 狀態與限制。

## 19. 額度安全與目前驗證狀態

截至 2026-11-28，驗證狀態如下：

- Extension-local clean-checkout suite：42 passed、2 skipped；HTTP/WebSocket
  皆為 mock，包含真實 `AsyncExtensionTester` runtime path。兩個 skip 是明確
  opt-in 的 live service case 與未提交本機 WAV 才執行的 cadence case。
- 台語 live acceptance：16 kHz mono PCM16 新聞音訊使用
  `asr-zh-tw-std`，取得 non-empty final、`asr_eof=true` 與 `zh-TW` 結果。
- TEN ASR guarder：connection status/timing、result、dump、finalize、metrics、
  timestamp、reconnect、vendor error、same-session finalize/reconnect 與
  long-duration 等適用案例已逐項通過；multi-language capability skip。
- 開發期間包含前置驗證累計約 14 次真實服務驗證；本 PR 的 live 額度驗證
  已結束，不再為整理 diff、文件或提交內容呼叫 Yating。

後續預設安全機制：

1. `tests/bin/start` 會移除 API key 與所有 live-test opt-in 環境變數，再設定
   `YATING_ASR_TEST_MODE=offline`。production client 在此模式下若未注入 fake
   session，會以 `offline_test_network_blocked` 阻止網路。
2. Wire probe 不帶 `--confirm-live` 時只做 WAV/PCM、pipeline、chunk size 與
   關鍵詞 preflight，不讀 key；live 模式限制一個 token request、一條
   WebSocket 且不重試。
3. Guarder 的台語 PCM preflight 在 extension 啟動前執行；case 必須逐項且
   經人工核准。任何失敗都先修正 mock／程式，不以重跑碰運氣。
4. 真實 graph smoke 不在本 PR 範圍，也不應為本次提交再消耗 token。

## 20. Pull Request 與合併狀態

本節是 2026-11-28 23:58 CST（UTC+8）取得的 GitHub snapshot。CI、review、
diff 統計與 merge state 會隨後續 commit 和 workflow 執行而改變；即時狀態
以 [PR #2432](https://github.com/TEN-framework/ten-framework/pull/2432)
為準。本 snapshot 的 head 是 `30fcb77b4`，尚未包含新增本節的文件 commit；
push 本節後 GitHub 會重新計算 diff 並啟動新一輪 checks。

### 20.1 PR 基本資料

| 項目 | Snapshot 值 |
| --- | --- |
| PR | [TEN-framework/ten-framework#2432](https://github.com/TEN-framework/ten-framework/pull/2432) |
| Title | `feat(asr): add yating streaming asr extension` |
| Author | `harold-2022-cloud` |
| 狀態 | Open、Ready for review（非 Draft） |
| 建立時間 | 2026-11-28 23:54:47 CST |
| Base | `TEN-framework/ten-framework:main` |
| Head | `harold-2022-cloud/ten-framework:feat/yating-asr-python` |
| Snapshot commits | 3 |
| Snapshot diff | 49 files、+5303 / -145 |
| Git mergeability | `MERGEABLE` |
| GitHub merge state | `BLOCKED` |
| Review decision | `REVIEW_REQUIRED` |
| Requested reviewers | `halajohn`、`plutoless` |
| Reviews / comments | 0 / 0 |
| Labels / assignees | 無 / 無 |

`MERGEABLE` 表示 Git 層沒有和 `main` 的 merge conflict；`BLOCKED` 表示尚有
required review、pending checks 或 failed checks，不能解讀為程式碼衝突。

### 20.2 Snapshot commits

| Commit | 內容 |
| --- | --- |
| `329e37726` | `feat(asr): add yating streaming asr extension` |
| `e17e82875` | `test(asr): add provider-aware asr guarder profiles` |
| `30fcb77b4` | `docs(asr): document yating integration validation` |

PR scope 包含 Yating extension、extension-local tests、quota-safe wire probe、
provider-aware ASR guarder routing/capability、README 與本設計文件。台語 WAV、
raw PCM、API key、generated `.ten` runtime 和其他工作樹專案均未提交。

### 20.3 CI snapshot

23:58 CST 共觀察到 47 個 checks：9 passed、2 failed、36 pending。

已通過的主要 gate：

- commit message lint 與 PR title lint。
- CodeQL orchestration gate。
- Linux x64 與 macOS ARM64 的 from-scratch Python 3.10 build。
- Linux、Windows 與 macOS 的多個 workflow dispatch/status gate。

失敗項目：

1. 自動 review workflow：workflow 明確記錄 fork PR author 對 upstream 只有
   `read` 權限，而該 workflow 設定不允許 fork PR，因此在開始 code review
   前結束。這是 repository permission/policy gate，不是本 PR 程式或測試
   failure；需要 maintainer 調整 workflow／權限或由 maintainer 觸發。
2. [Windows MinGW debug build](https://github.com/TEN-framework/ten-framework/actions/runs/46162345428/job/141032251121)：
   job 以 exit code 1 結束；snapshot 時同一 workflow 仍在執行，因此完整
   failed-step log 尚不可取得，是否由本 PR 引起仍待確認。現有 annotation
   只有 generic exit-code failure，另有 Node.js 20 deprecation warning，不能
   據此把 deprecation warning 判定為 build root cause。

其餘 36 個 pending checks 包含 CodeQL language analysis、跨平台 build、
Docker examples、from-scratch platforms 與另一個自動 review。文件更新 push
後 checks 會重新觸發，因此上述數量只代表此 snapshot。

### 20.4 目前處置

1. 不為 CI status 更新重新呼叫 Yating；vendor validation 已完成且額度關閉。
2. 等待新一輪 CI 收斂後，再讀取 MinGW failed-step log 並判斷是否需要修正。
3. 等待 requested reviewers；目前沒有 reviewer comment 或 change request。
4. 自動 review 的 fork permission failure 應由 upstream maintainer 處理，
   不以修改 extension 或重跑 Yating 規避。

### 20.5 2026-11-30 CodeQL remediation

CodeQL 對 wire probe 的 missing-credential error 提出 clear-text sensitive
information finding。原始程式只輸出 `args.api_key_env` 的環境變數名稱，沒有
輸出該變數內容或 API key；但 credential source 名稱不影響除錯，因此改成
固定訊息，完全移除 tainted argument 到 stderr 的資料流。

新增 regression test 驗證 missing-key 路徑不會在 stdout 或 stderr 出現自訂
credential source 名稱。驗證結果：targeted wire-spike tests 7 passed；完整
extension-local offline suite 42 passed、2 skipped。測試 runner 已移除 API key
與 live opt-in，這次 remediation 沒有呼叫 Yating。

### 20.6 2026-11-30 ASR design review remediation

自動 review 依 ASR guide 提出三個 P1 merge blocker 與一個 P2 metrics 問題。
本輪修正如下：

| Finding | 修正 | Regression |
| --- | --- | --- |
| Partial chunk 跨 session | `_pending_session_id` 綁定 accumulator ownership；disconnected buffer、queued replay 或 live frame 切換 session 時，舊 remainder 先記為 dropped，不送入新 session | session A 留 320 bytes、斷線後 replay session B；第一個 2000-byte transport chunk 只能包含 B |
| Silent PCM + EOF timeout | finalize 改以「是否曾收到 non-empty result」判斷；沒有 result 時 `asr_eof=true` 直接完成 silent turn，有 partial 時仍要求 final | 真正的 `AsyncExtensionTester` 經 in-memory Yating transport 送 silent PCM，只回 EOF，必須收到 `asr_finalize_end` 且無 error/result；另驗證 partial + EOF 缺 final 仍 timeout |
| Bounded retry production default | `config.py` 與 shipped `property.json` 預設改為 `0`（unlimited）；正整數上限仍是 opt-in 且保留 exhaustion test | 預設設定連續三次 transient failure 後第四次恢復，不產生 fatal error |
| TTFW 早於 transport send | `_flush_pending_locked()` 回報實際送出 bytes；`send_audio()` 只有送出至少一個 vendor chunk 才回傳 `True` | 前六個 320-byte frame 不啟動 `first_audio_time`，第七個形成 2000-byte send 後才啟動 |

完整 extension-local offline suite 結果為 47 passed、2 skipped。這些測試會移除
API key 與所有 live opt-in，使用 mock／in-memory transport；本輪沒有呼叫
Yating，也沒有取得或消耗 one-time token。

### 20.7 2026-12-02 maintainer review remediation

Maintainer 在 head `c085136f2` 提出兩個 P1、兩個 P2，以及獨立 lifecycle／
timeline coverage 要求。本輪處置如下：

| Finding | 修正與驗證 |
| --- | --- |
| Stale vendor event | `_on_vendor_event()` 在解析任何 status／pipe 前先檢查 stop latch 與 connection epoch；late `utterance_begin`、sentence、EOF、`utterance_end`、error 均不能修改新 connection 狀態 |
| Vendor metrics session | token／ready latency 改為 connection-scoped pending metrics；直到該 connection 的第一個帶 session audio frame 才輸出。actual emitted Data regression 覆蓋 early auto-connect 與 reconnect 後新 session |
| Close without code | `close_code=None` 改列 abnormal retryable close；只有 1000／1001 屬正常關閉，並驗證 extension 送出 non-fatal error 與 `vendor_info` |
| Windows collection | `uvloop` import 與 event-loop policy 加上 `sys.platform != "win32"` guard，Windows 保留 asyncio default loop |
| Missing suites | 新增獨立 `test_connection_status.py`、`test_reconnect_lifecycle.py`、`test_audio_timeline.py`；補齊 stop cancellation、stale callback、cross-connection timestamp、所有 pipeline/language pair、dump enabled/disabled 與 failed-send session ownership |

完整 extension-local offline suite 結果為 62 passed、2 skipped。runner 仍會移除
API key 與所有 live opt-in；本輪只使用 fake WebSocket、mock 與 TEN standalone
runtime，沒有呼叫 Yating 或消耗 one-time token。
