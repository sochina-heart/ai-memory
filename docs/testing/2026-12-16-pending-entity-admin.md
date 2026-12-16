# 实体别名、合并、无主实体

图谱页和 `GET /dashboard/entities`、`POST /dashboard/entities/alias|merge|orphan`。不写 pytest。图库查询是固定语句，不接受调用方传入的 Cypher。

- [ ] 别名和规范名去掉空白后不能为空，最长 200。两者归一化后相同则拒绝。同名别名再次保存只更新规范名和 `updated_at`。
- [ ] 别名写入 SQLite，不改 Qdrant，也不改后续 `add_episode` 的正文。
- [ ] 合并要求两个不同的实体 uuid。任一不存在时不改图。
- [ ] 合并把源实体指出和指入的 `RELATES_TO` 复制到目标后再删掉旧边。两端都是源或目标的边不复制，随源实体一起被 `DETACH DELETE` 清掉。
- [ ] 指向源实体的 `MENTIONS` 改指到目标。四条语句在同一个事务里，任一条失败则图保持原样，也不写 `entity_merge`。
- [ ] 成功后把源名称记成目标名称的别名（两边名称相同则不记），并把最多 20 条 `fact` 写入 `entity_merge`。
- [ ] 无主实体是没有 `RELATES_TO`、也没有指向它的 `MENTIONS` 的 `Entity`。删除只对仍满足这个条件的 uuid 生效，否则返回 `entity is not an orphan`。
- [ ] 图库未配置或连不上时，列表仍返回已有别名和合并记录，并用 `note` 说明图不可用。孤儿列表为空。
- [ ] 页面：先在图上选中实体，再填目标 uuid 才能合并。保存别名、删除无主实体后刷新这份列表。
