"""``platforms`` 包：每个平台一个模块，模块里只放「怎么把 URL 变成 ParseResult」。

# 约定

每个模块暴露一个 ``register(reg: Registry) -> None``，在里面用
``@reg.handle(platform, keyword, pattern)`` 注册处理器。处理器签名统一：

    def _parse_xxx(match: Match, ctx: ParseContext) -> ParseResult

注意**参数顺序是 ``(match, ctx)``** —— 与原来 ``(self, searched)`` 的差别是
**显式传 ctx**：原实现靠 ``self.session`` / ``self.cfg`` 拿环境，这里全部从
``ctx`` 走，处理器因此是纯函数（可以脱离插件实例单测）。

# 平台清单与端口

| 模块 | 平台 | 取数方式 | 原插件对应 |
| --- | --- | --- | --- |
| ``bilibili`` | B站 | 官方 web API（view / dynamic / opus / live） | ``core/parsers/bilibili/`` |
| ``douyin`` | 抖音 | iesdouyin 分享页内嵌 JSON | ``core/parsers/douyin/`` |
| ``tiktok`` | TikTok | oEmbed + 页面内嵌 JSON | ``core/parsers/tiktok.py`` |
| ``weibo`` | 微博 | m.weibo.cn status/show API | ``core/parsers/weibo.py`` |
| ``xhs`` | 小红书 | 页面内嵌 ``__INITIAL_STATE__`` | ``core/parsers/xhs.py`` |
| ``kuaishou`` | 快手 | 短链跳转 + 页面内嵌 JSON | ``core/parsers/kuaishou.py`` |
| ``youtube`` | 油管 | oEmbed（标题/作者/封面） | ``core/parsers/youtube.py`` |
| ``zhihu`` | 知乎 | 知乎 API v4 | ``core/parsers/zhihu/`` |
| ``acfun`` | A站 | 页面内嵌 JSON | ``core/parsers/acfun.py`` |
| ``ncm`` | 网易云 | 官方 API | ``core/parsers/ncm.py`` |
| ``generic`` | 网页 | ``<meta>`` / ``og:`` 抓标题摘要 | 无（新增的兜底） |

**明确没搬的平台**（理由见 README）：``twitter`` / ``instagram`` / ``pixiv`` /
``nga`` / ``iwara`` / ``qzone`` / ``xiaoheihe`` / ``allcpp`` / ``shipinhao``
—— 它们要么依赖登录态 + 签名算法，要么抓的是需要浏览器渲染的页面。
"""

__all__: list[str] = []
