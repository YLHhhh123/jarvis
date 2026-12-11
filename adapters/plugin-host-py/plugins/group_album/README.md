# group_album —— 群相册上传

> 由 `astrbot_plugin_group_album` v1.0.0（337 行）移植。

## 状态：`partial`

相册业务（挑相册、逐张上传与重试、结果汇总、错误分类）**在 Jarvis 里是完整的**；
缺的只是 `AlbumClient` 的真实实现 —— 那需要 NapCat 的扩展 API，Jarvis 没有 NapCat。

## 原插件做什么

把图片存进 QQ 群相册。两个指令：

```
/上传相册 [相册名]   把本条消息里、或引用消息里的图片上传到群相册
/相册列表            列出这个群有哪些相册
```

图片收集有三个来源：当前消息链里的 `Image` 段、`Reply` 段指向的原消息
（`call_action("get_msg")` 拿回来再解）、AstrBot 内置的
`extract_quoted_message_images()`（能穿透合并转发聊天记录）。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 依赖 `get_qun_album_list` / `upload_image_to_qun_album` | 这两个是 **NapCat 往 OneBot v11 上加的非标准 action**，AstrBot 只是转发（`event.bot.call_action(...)`）。换任何别的适配器都不存在 |
| `_download_to_local()` 的两级降级（`get_image` → `download_file`） | 群消息里图片段的 `file` 是 NapCat 容器内的缓存键（形如 `ABCDEF.image`）。`get_image` 对 `file` 有效、对 http url 报 file not found；`download_file` 反过来 |
| `_pick_file_field()` 拿到的路径**不做宿主机 isfile 校验** | 那是 NapCat 容器内路径，宿主机当然查不到 |
| `_upload_batch()` 先试 `files=[...]` 数组，报 invalid/param 就回退逐张 | 原实现自己也不确定 NapCat 支不支持批量，所以写成试探式 |
| `_parse_album_list()` 三次兜底解包 | NapCat 各版本返回形状不一样：外层 `data`/`result`，内层 `albums`/`album_list`/`albumList`/`list`/`items`，最后 `list(data.values())` |

## 在 Jarvis 里换成什么

- **协议抽象出来。** `AlbumClient`（`runtime_checkable` Protocol）定义三个方法：

  | 方法 | 对应 |
  | --- | --- |
  | `list_albums(group_id)` | `get_qun_album_list` |
  | `upload(group_id, album_id, album_name, files)` | `upload_image_to_qun_album`（单张，批量由调用方循环） |
  | `resolve_image(ref)` | 原 `get_image` / `download_file` 的两级降级 |

- **`UnsupportedAlbumClient` 是默认实现。** 每个方法都抛
  `AlbumUnsupported`，消息里写清缺哪个 action。
  **不做成「什么都不做返回空」**：那样上层区分不了「这个群没有相册」和
  「根本没有相册能力」，用户会收到一句误导性的「该群暂无相册」。
- **`parse_album_list()` 原样保留三次兜底。** 将来接真客户端时直接复用。
- **只实现逐张上传那条路径。** 原实现的「批量上传」是试探性的；
  逐张是确定能用的那条，Jarvis 直接只做它（少一层猜测）。
- **3 个工具**：`album_list` / `album_upload` / `album_status`。
  `album_status` 报告当前客户端是真的还是兜底的 —— 排查
  「为什么它说上传不了」时第一个该看的东西。
- **图片引用改成参数。** 原插件从 `event.get_messages()` 里扒四种消息段；
  Jarvis 工具的参数是 JSON，所以接受 `image_refs: string[]`，
  也认 `{"file": ...}` / `{"url": ...}` / `{"path": ...}` 这种 dict
  （与原 `_extract_files_from_chain` 的优先级一致）。
- **明确指定相册名但找不到时返回错误 + 可用列表**，不静默换成第一个相册 ——
  这条与原 `_resolve_album` 一致。

## 缺什么

| 缺口 | 原因 |
| --- | --- |
| `AlbumClient` 的真实实现 | 需要 NapCat 的 `get_qun_album_list` / `upload_image_to_qun_album`，Jarvis 没有 NapCat |
| 引用消息 / 合并转发里的图片提取 | 那是消息链对象的能力，Jarvis 工具只拿到 JSON 参数 |

## 配置

```toml
[config.group_album]
default_album_name = ""   # 用户不指定相册名时优先用它；留空 = 该群第一个相册
```

> 注意：这是**嵌套表**，`_load_config()` 特意保留子表（别的插件会把 dict 值过滤掉）。

## 怎么接真客户端

```python
from main import AlbumClient, GroupAlbumPlugin

class MyAlbumClient:              # 只要满足协议
    name = "my-napcat"
    def list_albums(self, group_id): ...
    def upload(self, group_id, album_id, album_name, files): ...
    def resolve_image(self, ref): ...

plugin = GroupAlbumPlugin(config={}, client=MyAlbumClient())
```

业务代码（挑相册、逐张、重试、汇总）一行都不用改。

## 测试

54 条。`python -m unittest plugins.group_album.test_main`

**不发任何网络请求。** 三类覆盖：

1. 纯函数：NapCat 返回形状的 8 种解包、相册挑选的 6 条规则、ref 收集去重；
2. 兜底客户端：每个方法都必须明确报「缺哪个 action」，且满足 Protocol；
3. 假客户端：内存实现跑通「列表 → 挑相册 → 逐张上传 → 部分失败」完整业务链 ——
   证明业务是完整的，缺的只是平台实现。
