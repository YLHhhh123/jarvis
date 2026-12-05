# usage 真实化：curl 实录

环境：WSL Ubuntu，`jarvis serve`（`127.0.0.1:18999`），上游为一个最小 OpenAI 兼容桩
（`127.0.0.1:18080`，每次固定返回 `prompt=1234 / completion=567 / reasoning=89 / cached=1000`）。

固定值是有意的：这样一眼就能看出响应里是「上游原值」还是「硬编码的 0」。

复现方式：

```bash
python3 _usage_demo/mock_upstream.py 18080 &   # 带 usage 的上游桩
jarvis --config _usage_demo/jarvis.toml serve --bind 127.0.0.1:18999 &
```

---

## 1) 非流式 `POST /v1/chat/completions`

```console
$ curl -s -X POST http://127.0.0.1:18999/v1/chat/completions \
    -H "content-type: application/json" \
    -H "authorization: Bearer sk-demo-usage" \
    -d '{"model":"jarvis","messages":[{"role":"user","content":"你好"}]}'
```

```json
{
    "choices": [
        {
            "finish_reason": "stop",
            "index": 0,
            "message": {
                "content": "这是一条来自 mock 上游的回复。",
                "role": "assistant"
            }
        }
    ],
    "created": 1796483711,
    "id": "chatcmpl-a8cc4299718e4db8be0f191b650789dd",
    "jarvis": {
        "elapsed_ms": 2,
        "executed": false,
        "session_id": "openai-k8220204f"
    },
    "model": "mock-model",
    "object": "chat.completion",
    "usage": {
        "completion_tokens": 567,
        "completion_tokens_details": {
            "reasoning_tokens": 89
        },
        "prompt_tokens": 1234,
        "prompt_tokens_details": {
            "cached_tokens": 1000
        },
        "total_tokens": 1801
    }
}
```

`usage` 与上游逐字一致；`total_tokens = 1234 + 567 = 1801`（reasoning / cached 是子集，不计入）。

---

## 2) 流式 + `stream_options.include_usage`

```console
$ curl -s -N -X POST http://127.0.0.1:18999/v1/chat/completions \
    -H "content-type: application/json" \
    -H "authorization: Bearer sk-demo-usage" \
    -d '{"model":"jarvis","stream":true,
         "stream_options":{"include_usage":true},
         "messages":[{"role":"user","content":"你好"}]}'
```

收尾两帧（中间的 delta 帧略）：

```
data: {"choices":[{"delta":{},"finish_reason":"stop","index":0}],
       "created":1796483715,"id":"chatcmpl-194bb0f636cf430f9f704f4300540305",
       "jarvis":{"elapsed_ms":1,"executed":false,"session_id":"openai-k8220204f"},
       "model":"mock-model","object":"chat.completion.chunk"}

data: {"choices":[],"created":1796483715,"id":"chatcmpl-194bb0f636cf430f9f704f4300540305",
       "model":"mock-model","object":"chat.completion.chunk",
       "usage":{"completion_tokens":567,
                "completion_tokens_details":{"reasoning_tokens":89},
                "prompt_tokens":1234,
                "prompt_tokens_details":{"cached_tokens":1000},
                "total_tokens":1801}}

data: [DONE]
```

位置与 OpenAI 规范一致：`finish_reason: "stop"` 之后**追加一帧** `choices: []` + `usage`。
不请求 `include_usage` 时这一帧不出现（见测试 `chat_completions_stream_carries_usage_when_requested` 的分支 A）。

---

## 3) 自定义端点 `POST /v1/chat`

```console
$ curl -s -X POST http://127.0.0.1:18999/v1/chat \
    -H "content-type: application/json" \
    -d '{"session_id":"s-usage-demo","text":"你好"}'
```

```json
{
  "prompt_tokens": 1234,
  "completion_tokens": 567,
  "total_tokens": 1801,
  "prompt_tokens_details": {
    "cached_tokens": 1000
  },
  "completion_tokens_details": {
    "reasoning_tokens": 89
  }
}
```

（上面是响应里 `usage` 字段本身；外层还有 `reply` / `executed` / `elapsed_ms` 等。）

---

## 4) 上游不返回 `usage` → 回 0，不估算

把上游桩换成 `mock_nousage.py`（同一份代码删掉 `usage` 整块），先确认上游真的没给：

```console
$ curl -s -X POST http://127.0.0.1:18080/v1/chat/completions -d '{}' \
  | python3 -c 'import json,sys; print("has usage:", "usage" in json.load(sys.stdin))'
has usage: False
```

同一对话请求打到 jarvis：

```json
{
  "completion_tokens": 0,
  "prompt_tokens": 0,
  "total_tokens": 0
}
```

```
reply: 这是一条来自 mock 上游的回复。
```

要点：
- `usage` 键**仍然存在**（计量契约的一部分，不能因为没数据就消失）。
- 三个数字都是 0，`prompt_tokens_details` / `completion_tokens_details` **整键不出现**
  ——「不知道」与「确实是 0」在语义上必须可区分。
- 对话本身照常成功，只是用量未知。
