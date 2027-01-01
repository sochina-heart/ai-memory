# 记忆库去重与修复清单（2026-12-31）

数据来源：NAS `ai-memory-v5`，`memory_health_report`（2026-12-31 19:18 +08）、`memory_list` 全量 4527 条、`eval-recall-report.json`（12-31 15:13）、`fact-audit/latest.json`（12-31 15:44）。

> P0 脱敏失效 9 条已在 2026-12-31 处理完。`memory_update` 现在会在改正文后清除陈旧的 `pointer_missing`。其余合并、冲突决定、跨项目去重、过时记忆和 scope 迁移仍需逐项确认后才执行。

## 一、P0 脱敏失效（9 条）

正文含 `[REDACTED:*]` 但无 `secret_ref`，检索到也无法还原，建议按条选择「补 `secret_ref`」或「删除」。

| # | id | project | 正文摘要 | 建议 |
|---|---|---|---|---|
| 1 | `0d206583-863c-44dd-9ad4-452a10b30aed` | — | 飞书表格「项目清单」URL 被脱敏 | 补 secret_ref（飞书链接）或删除 |
| 2 | `c01528b2-84e1-40a0-951b-fd049d34b7c7` | — | RustDesk 服务端公钥被脱敏 | 补 secret_ref 或删除 |
| 3 | `e042f6d7-6d4c-4ff9-8e9a-0f5640f03457` | workbuddy | PG 15 连接串 userinfo 被脱敏 | 补 secret_ref 或改写为「见 1Password」 |
| 4 | `dd7e4b11-dbb4-4a50-8d51-d9932083a393` | workbuddy | Windows OpenSSH 密码存放位置被脱敏 | 补 secret_ref 或改写为一般性说明 |
| 5 | `008f40ea-901d-48a0-b860-6c8dd1088a0e` | demo | docker 组 / sudo 方式被脱敏 | 删除或改写（不依赖密钥） |
| 6 | `eb476d39-046c-49da-b281-81a740c9c2f0` | db-change-list | 明文密码位置描述被脱敏 | 改写正文，保留「哪些服务硬编码」结论 |
| 7 | `53b13974-0513-45cf-a610-38047626dd1b` | workbuddy | `ssh [REDACTED:...]` 免交互登录 | 补 secret_ref 或删除命令部分 |
| 8 | `f8dfa5ab-dacf-4b8e-9e37-497a6344a05e` | 172.31.19.20:8088/lcjsj/diag-pub | 测试环境账号口令被脱敏 | 删除或补 secret_ref |
| 9 | `069e78e0-4aa2-4923-82ef-1ac539d2544e` | gitee.com/heart-sochina-persion/ai-memory | NAS systemd 服务清单中服务名被脱敏 | 改写为服务名列表或补 secret_ref |

## P0 执行记录（2026-12-31）

P0 脱敏失效 9 条已处理完（旧 id 全部删除，无残留 `[REDACTED:*]` 标记或 `pointer_missing`）：

| 处理 | 旧 id | 新 id / 说明 |
|---|---|---|
| 重建 | `0d206583-863c-44dd-9ad4-452a10b30aed` | `6f02cf74-5521-467e-80d2-9ec2ce58ee0a`（去掉已失效的飞书 URL） |
| 重建 | `e042f6d7-6d4c-4ff9-8e9a-0f5640f03457` | `77ab2c09-4ae8-4291-b09f-adc80c5eeedd`（去掉 userinfo） |
| 重建 | `dd7e4b11-dbb4-4a50-8d51-d9932083a393` | `62eea57a-5209-4a70-9394-fc553b5d5186` |
| 重建 | `008f40ea-901d-48a0-b860-6c8dd1088a0e` | `a0a61df0-7533-463f-850a-b0e4a9b24c05` |
| 重建 | `eb476d39-046c-49da-b281-81a740c9c2f0` | `464661ec-b424-4af2-92cf-1aa456be7ee7` |
| 重建 | `069e78e0-4aa2-4923-82ef-1ac539d2544e` | `151b4d08-dc80-4d41-9ee9-b2eda7d9d17d`（按 NAS 实际启用服务改写） |
| 删除 | `c01528b2-84e1-40a0-951b-fd049d34b7c7`（RustDesk 公钥） | 关键值已丢失，无残余信息 |
| 删除 | `53b13974-0513-45cf-a610-38047626dd1b`（远程 SSH） | 关键值已丢失，无残余信息 |
| 删除 | `f8dfa5ab-dacf-4b8e-9e37-497a6344a05e`（测试环境口令） | 全为凭据占位，无残余信息 |

说明：当时重建是因为 `memory_update` 还不会清除旧的 `pointer_missing` 元数据。该缺陷已在 2026-12-31 修复并部署：重写正文且不再需要指针时会删掉该标记。刷新后另有 3 条新写入/误报（正文含 `[REDACTED:` 字样或占位凭据写法）被计数，已同样改写重建。2026-12-31 13:43 UTC 强制刷新 `memory_health_report`：`secret_without_ref` = 0。

## 二、P0 完全重复（2 组）

冲突扫描已标记，但 `drop_id=null` 未处理。

| 保留 | 删除候选 | 内容 |
|---|---|---|
| `89651fa4-fb02-4cbd-a309-7cb95dfa78bd` | `7365eea1-0a0d-4b4e-9afd-24fcab55ad66`（比对后确认重复） | 「验证 ai-memory 改动时不要跑全量测试…」文本完全相同 |
| `6f3b389c-31b9-4d92-b366-4199ec0316e9` | `759e0456-42ea-47b4-8c6b-f35975e34a9a`（比对后确认重复） | 「新机器加入 ZeroTier 网络 6dc146d2030e14a9…」文本完全相同 |

**改动前先全量比对两两正文确认保留哪条**（上表保留项仅按 id 字典序暂定）。

### 冲突建议核对（2 组）

| 建议 | 结论 | 动作 |
|---|---|---|
| `6b3618f9-5a51-47c8-b10a-f52dbdc9bbb7` ↔ `f3e9994d-48d0-4229-bb86-6294cd2ba662` | **误报**：前者是「NAS 软件安装目录强制规则」，后者是「soft-readme 部署记录格式」，主题不同 | 驳回该 duplicate 建议，勿删 |
| `c88321b1-489d-450c-bc76-960acf7c711f` ↔ `2b65d34e-4aa9-44b8-9ea8-f6dc1a3e76bd` | **真重复**：后者是前者的压缩版 | 保留信息更全的 `c88321b1`，删除 `2b65d34e`（其含旧路径 G:/ai-memory 也应清理） |

## 三、P1 跨项目重复簇：「多机共用同一个 ai-memory 库」（纯重复 16 条）

同一规则被 hook 反复吸收到多个 project，建议只保留 global 一条（推荐 `83ad9794`，措辞最完整），其余删除：

```
83ad9794-c6db-411d-923d-27c6e4b3f198  (global, 保留)
08422b79-1ac9-4181-8880-6f961df138b7  workdir
2ad98156-24b6-438b-a223-d112ca65302e  workdir
cf8e4dc2-91df-40e0-b339-bea868ca5e11  work
d7ea878a-10ac-4a5f-af67-1585d87a698f  ol_sh_boyuan
dc5149b5-6cae-4d86-9523-145c51a1ae2e  demo
eabbb932-f884-4220-9b81-44d1083867d2  token-saver
2a51d858-d085-4105-b96b-05bb63736933  sochina-skills
bffb0183-25cf-4f97-b4c9-f60df0dc2619  ai-memory
2ea28261-328e-4752-a869-efec1a4d898c  github token-saver
995d43cf-c268-479a-a802-c41984aafaf8  implement-xc
9d97b182-a9d6-4120-90db-e7e615a881e3  soft
2d31693a-609c-4027-b6ad-950fafc63e24  demo
88291f8f-f764-477b-a760-4c9734e6dfbd  diag-pub
895351ef-76be-40bf-872b-9a41d550bc71  ai-memory
ccfb7f1d-27ba-436a-af2e-7e1717bf8774  global（写的是旧集合 ai-memory-v4）
```

混在长文里的同类片段（`1da4a65c`、`91aaa934`、`a3be457e`、`c46274a3`、`493ece4f`、`59a30148`、`49ecf7f3`、`27a45188`、`be800238`、`9af9f7aa`）建议只删句子里的重复规则，不整条删。

## 四、P1 近似重复组（相似度 ≥ 0.5，共 7 组）

| 相似度 | ids | 说明 / 建议 |
|---|---|---|
| 1.0 | `89651fa4…` / `7365eea1…` | 见 P0 完全重复 |
| 1.0 | `6f3b389c…` / `759e0456…` | 见 P0 完全重复 |
| 0.69 ×6 | 见第三节 | 多机共用库规则 |
| 0.68 | `a439117e-9360-4ffc-9de8-1c60ef063ece` / `a8d73d8f-8462-4ba6-bd3f-c6b04a10ef24` | mapShow 的 `com.inspur.ibiz.**.dao` 取数路径，合并为一条 |
| 0.62 | `6af06576-7706-446b-9138-23707dee2420` / `97616ac1-55e8-415f-b99a-61e968d18b35` | Debian 13 访问 Gitee 报 400 的 gotcha，合并为一条 |
| 0.56 | `329311dc-c3ea-46ce-9c55-948aed262037` / `9b181f48-d399-4452-8691-d82db43dd223` | HighGo 迁移副本过期，合并并保留日期 |
| 0.54 ×3 | `80fb4001-a8b4-476a-8790-06f6289ede66` / `80cbff30-f7d7-425d-a494-dd3c92f09115` / `7f6e6f0e-775d-445b-aa64-d0ed544c6621` | 同为「ai-memory 开发分支 dev、PR 目标 master」等仓库事实（前缀相同但内容不同，**非重复，勿删**；可确认是否补标签） |

其余 13 组相似度 < 0.5，仅为共享前缀的不同事实（如 mapShow 不同配置项、不同 release 记录），**不是重复**，不处理。

## 五、P1 疑似过时记忆

| id | 正文摘要 | 原因 |
|---|---|---|
| `eeff4892-b550-41c2-b713-1d9310bbb322` | 评测回归自动化在 docs/plans/new-features.md 暂不做（12-18） | 与 12-31 现状矛盾：eval-recall 已定时运行且有心跳 |
| `c3fea307-8896-48fc-bc43-3c52a9824b01` | 评测回归列为暂缓项（12-16） | 同上 |
| `78b38427-abad-41e4-9253-1fe3ddf61482` | 明确不做定时 eval-recall.py / 仪表盘 recall@5（12-16） | 同上 |
| `17c4c411-cde4-4416-9344-d8247ff29b4b` | 评测回归自动化暂不开发（12-16） | 同上 |
| `ccfb7f1d-27ba-436a-af2e-7e1717bf8774` | 提及 Qdrant 集合 ai-memory-v4 | 集合已升级为 v5 |

建议对前 4 条用 `memory_feedback(id, verdict="wrong")` 降权，或用一条新 decision 通过 `supersedes` 覆盖；`ccfb7f1d` 直接删除。

## 六、P2 scope 清理（约 933 条）

使用非项目 slug 作为 project 的记忆，建议按主题迁移到真实 project 或 global（`memory_migrate_project`），或确认保留：

| project | 条数 | 主要类型 | 建议 |
|---|---|---|---|
| `workbuddy` | 473 | fact 176 / gotcha 144 / workflow 74 / decision 37 | 确认是否为真实仓库，否则拆到各真实项目或 global |
| `workdir` | 243 | fact 64 / decision 52 / gotcha 49 / workflow 43 | 多为通用工作流/偏好，建议迁 global 或对应项目 |
| `demo` | 131 | fact 46 / gotcha 44 | 疑似临时测试项目，逐条判断或归档 |
| `soft` | 86 | gotcha 29 / fact 29 | 软件安装类，建议归到对应项目或 global |

## 七、global_without_project 处理记录（2026-12-31）

585 → 560。迁移了 25 条明确属于单一项目的全局记忆（旧全局条目已删除；其中 4 条命中目标项目已有重复，自动 dedupe）：

| 目标项目 | 条数 | 示例 |
|---|---|---|
| `gitee.com/heart-sochina-persion/ai-memory` | 14 | 分支/更新流程、NAS .env 重启、备份、tests 踩坑、cli/linux/mem0 启动器 |
| `gitee.com/heart-sochina-persion/sochina-skills` | 5 | 安装器分发/备份、dry-run 安装流程 |
| `172.31.19.20:8088/lcjsj/diag-pub` | 5 | 多 SVN 仓库字段、快照重算、乱序部署提醒 |
| `gitee.com/heart-sochina-persion/common-scripts` | 1 | tmux 封装脚本约定 |

### 第二批迁移（2026-12-31 13:50 UTC）

再迁移 15 条明确项目归属的 global 记忆（2 条命中项目已有重复，自动 dedupe）：

| 目标项目 | 条数 | 内容 |
|---|---|---|
| `gitee.com/heart-sochina-persion/ai-memory` | 5 | 仓库分支/同步规则、`.workbuddy/` 忽略、Web 前端仓库 |
| `db-change-list` | 5 | LCJSJ-LCKF 大小写账号、USERS 表空间、Oracle 连字符引号 |
| `172.31.19.20:8088/svnold/inspur_spare` | 5 | inspur-base/task/bridge/front 模块职责与部署依赖 |

刷新后计数：`global_without_project` = 545，其余各建议项均为 0。剩余项经复核均为跨项目通用偏好/工作流、工具（Jpom/rtk/magpie/mem0 历史运维）或机器/NAS/ZeroTier 环境事实，保留 global。

### 全局记忆归并（2026-12-31 13:53 UTC）

对剩余 global 做重复/子集归并：4 条保留条目合并补充正文，删除 20 条重复或已被包含的条目（覆盖 MISE 环境变量 4→1、diag 测试仓库 3→1、NAS 数据盘路径 3→1、soft-readme 清单 2→1，以及 Git credential helper、Gitee SSH 配置、Garnet bind、CodeBuddy WSL 代理、Gitee HTTPS 400、moon 降级、rtk-proxy、Windows SSH 密码 helper、systemd 关闭图形界面、dbx DDL 规则等重复项）。

刷新后 `global_without_project` = 525（active global 477 + 报告口径历史点 48），其余建议项均为 0。剩余条目均为互不重复的通用偏好/工作流/工具与机器环境事实，继续归并需要改写语义而非去重，暂不处理。

### 归并后重复复验与补清理（2026-12-31 13:55 UTC）

复验发现上一轮基于片段相似度未覆盖“短条目被长条目完整包含”的子集重复，补充清理 22 条（其中 `MISE_INSTALL_PATH` 先并入 MISE 汇总条目再删原条目）。保留 2 条被长条目包含的短条目（`cd78a91a`、`8974f016`），因为它们是 `eval-questions.json` 的 gold 题面指向，删除会破坏评测基线。

最终复验结果：
- `active global = 455`，`global_without_project = 503`（455 active + 48 报告口径历史点）
- 归一化全文重复：0 组
- 子集包含对：仅 2 组，均为上述 gold 保护项
- 高相似对（Jaccard ≥ 0.45）：仅 `172.31.19.18 ndc` vs `172.31.19.17 mapshow` 一对不同主机条目（非重复）
- 22 条待删条目均已 `memory_list` 不可见；`secret_without_ref` / `orphan_fact` / `cold` / `expired` 均为 0

### eval 题面同步与包含关系清零（2026-12-31 22:02 +08）

- 更新 `data/eval-questions.json`（已备份 `.bak-20261231-215659` 等）：`cd78a91a → 626b4c41`、`8974f016 → 4d356be6`，并顺带修正先前迁移导致的 2 条失效 gold（`ea2c425b → f87d8fec`、`07eb6892 → 3b781dce`）。
- 删除被替代的 2 条短记忆；最终 active global 453，`global_without_project` = 501，子集包含对 = 0。
- 重跑 `scripts/eval-recall.py run`：recall@5 0.9598、top1 0.7889、gold_invalid 1（原基线 0.9648 / 0.794 / 1）；唯一新增未命中为指向长 summary 的 `4d356be6` 题，属消除包含关系的代价。

剩余 501 条保留 global：绝大多数是跨项目偏好、工作流、机器/NAS/ZeroTier 环境事实，以及含义宽泛的通用规则，属于 advice-only，不需要也不应强行归属项目。另报告计数与 `memory_list` active global（453）相差 48，来自健康报告全点扫描口径（含 inactive/历史点），不计入迁移。

## 八、执行顺序建议

1. 先处理 P0 9 条脱敏失效（补 `secret_ref` 或删除），确认无凭证含义残留。
2. 确认并删除 2 组完全重复；驳回 1 组误报冲突；合并 1 组真重复冲突。
3. 收敛「多机共用库」16 条为 1 条 global。
4. 合并 3 组高相似近似重复（0.68 / 0.62 / 0.56）；处理 5 条过时记忆。
5. 最后做 scope 迁移（933 条），建议按 project 分批确认，不一次性自动迁移。

## 未列入本清单

- 3017 条无 `confidence`、3056 条 `cite_count=0`：属于历史数据统计口径，不逐条修。
- 今日新增 507 条（477 条 hook 自动吸收）：建议观察后续日增量，若持续 >300/天再排查 hook 吸收阈值。
- 待审核队列 0、蒸馏队列 0、图队列积压 0，无需处理。
