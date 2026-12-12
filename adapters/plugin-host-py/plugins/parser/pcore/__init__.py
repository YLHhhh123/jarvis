"""``parser`` 插件的内部包。

# 为什么叫 ``pcore`` 而不是 ``core``

宿主的 loader 用 ``spec_from_file_location`` 给**入口模块**一个唯一名字，
但插件目录会被临时塞进 ``sys.path``，于是插件里 ``import core.models`` 这样的
绝对导入会落到 ``sys.modules["core"]`` —— 那是**进程级共享**的名字。两个插件
各有一个 ``core/`` 就必然串味（先加载的那个赢，后加载的静默拿到别人的模块）。

所以这里的内部包用带前缀的名字：``pcore`` / ``platforms``。同理，内部模块
名也不要叫 ``models`` / ``utils`` 这种大路货。

# 目录

| 模块 | 职责 |
| --- | --- |
| ``models`` | ``ParseResult`` / ``Media`` / ``Author`` 数据模型 |
| ``net`` | ``urllib`` 封装（超时、Cookie、gzip、重定向开关） |
| ``registry`` | 平台注册表 + 长关键词优先匹配 |
| ``context`` | ``ParseContext``：一次解析的现场（http / 配置 / 缓存） |
| ``cache`` | 结果缓存（TTL + LRU，纯内存） |
| ``fetch`` | 平台无关的取数原语（JSON / HTML / 正则抽 JSON） |
| ``textutil`` | 文本与 URL 的小工具（去标签、抽 URL、补全协议） |
"""

__all__: list[str] = []
