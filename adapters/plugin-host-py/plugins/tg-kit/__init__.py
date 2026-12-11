"""让 `python -m unittest discover -s plugins` 能递归进插件目录（含带 `-` 的目录名）。

没有这个文件时 discover 不把插件目录当包，一条用例都找不到；
带连字符的目录名本身不是合法标识符，但 unittest 用 importlib 按路径加载，
实测有 `__init__.py` 就能收集（`Ran 19 tests`）。
宿主 loader 用 `spec_from_file_location` 按文件路径 import，不看这个文件。
"""