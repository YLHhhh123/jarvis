"""让 `python -m unittest discover -s plugins` 能递归进插件目录。

没有这个文件时 discover 不把插件目录当包，一条用例都找不到
（实测：加之前 Ran 0 tests，加之后能正常收集）。
宿主 loader 用 `spec_from_file_location` 按文件路径 import，
不看这个文件，加了不影响插件加载。
"""
