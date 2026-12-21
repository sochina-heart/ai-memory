# 记忆标签（tags）

不要在这份清单里写 pytest。落到 `tests/test_memory_tags.py`。解释器用 `.venv/bin/python`。不连 Qdrant，不调嵌入或对话模型。写入和检索用仓库现有的假 Qdrant / 假嵌入；断言只看返回的 payload 和筛选结果。

`memory_add` 接受 `tags`：字符串列表，单个字符串按一项处理；统一去空格、转小写、去重并保持首次出现顺序；空项丢弃；超过 12 个或单个超过 32 字符返回错误。`memory_search` 和 `memory_list` 的 `tags` 是 AND 语义：每一条都必须命中。旧数据没有 `tags` 字段时按空列表处理，不能报错。

落点：`tests/test_memory_tags.py`（2026-12-21 全部通过）。

- [x] `rt._optional_tags("Ops")` 返回 `["ops"]`；`["A", " a ", ""]` 去重后返回 `["a"]`。
- [x] `rt._optional_tags([])` 和 `rt._optional_tags(None)` 都返回 `None`（表示不过滤）。
- [x] 非列表、列表里混入非字符串、超过 12 项、单项超过 32 字符时分别返回错误文本。
- [x] `memory_add(tags=["ops","deploy"])` 写入 Qdrant 的 payload 里 `tags == ["ops","deploy"]`；不传 tags 时 payload 里没有 `tags` 键。
- [x] `memory_add` 的 `tags` 校验失败时返回 `ok=false`，且不写入任何点。
- [x] `memory_update(tags=["new"])` 整体替换 payload 里的 tags；`tags=[]` 清空；不传 `tags` 时 tags 保持不变。
- [x] `memory_update` 只传 `tags` 时不会返回「pass text, category...」参数错误。
- [x] `_payload_item` 对带 tags 的 payload 输出 `tags` 字段；对没有 tags 的旧 payload 不输出该键。
- [x] `memory_search(tags=["ops"])` 只返回含 `ops` 的结果；`tags=["ops","deploy"]` 只返回同时含两个标签的结果。
- [x] `memory_search(tags=[...])` 在 hybrid / semantic / keyword 三种模式下语义一致。
- [x] 过滤后为空时不会返回未打标签的条目充数；keyword 模式给 `note=tag_no_match`。
- [x] `memory_list(tags=["ops"], limit=2)` 的 `total` 按过滤后的集合计算，offset 在过滤后的列表上生效。
- [x] `_PAYLOAD_INDEX_FIELDS` 包含 `tags`，初始化时按 keyword 建索引。
- [x] CLI `ai-memory add --tag ops --tag deploy ...` 把两个标签放进请求体；`ai-memory search --tag ops` 带 `tags` 参数。
- [x] `GET /dashboard/memories?tags=ops,deploy` 把逗号分隔的标签透传给 `memory_list`。
