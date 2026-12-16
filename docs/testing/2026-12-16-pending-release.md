# 自动发布

`scripts/release.py` 在 `master` 上改版本、写变更、打 tag、推送并创建 Gitee Release。不写 pytest。不部署。

- [ ] `changelog` 和 `prepare --dry-run` 在任何分支都只打印，不改 `pyproject.toml`、不改 `CHANGELOG.md`、不提交。
- [ ] 自最近的 `v*` tag 以来的提交按 `feat` / `fix` / `docs` / 其他分组。`perf` 归入功能。`chore: 发布 vX.Y.Z` 不写进变更。没有这类前缀的标题归入其他。
- [ ] 不在 `master` 上，或工作区不干净时，`prepare` 和 `publish` 退出且不打 tag、不推送。
- [ ] `prepare patch` 把 `0.0.1` 收成 `0.0.2`，`minor` 收成 `0.1.0`，`major` 收成 `1.0.0`。新的一节插在 `CHANGELOG.md` 标题下面，旧的 `v0.0.1` 还在。本地提交说明是 `chore: 发布 vX.Y.Z`。
- [ ] 没有新提交，或同名 tag 已存在时，`prepare` 不改版本。
- [ ] `publish` 要求 HEAD 就是这条发布提交，并且 `CHANGELOG.md` 有对应的 `## vX.Y.Z`。然后创建附注 tag，`git push origin master` 和 `git push origin <tag>`，不使用 `--force`。
- [ ] 没有 `GITEE_TOKEN` 时，在打 tag 和推送之前退出。token 不出现在命令输出里。
- [ ] Gitee Release 的 tag、标题和正文对应该版本，目标分支是 `master`。接口失败时 tag 留着，`publish --release-only` 只补 Release、不再推一次。
- [ ] `origin` 不是 `gitee.com/<owner>/<repo>` 时拒绝发布。
