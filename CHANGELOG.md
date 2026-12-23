# 变更

## 未发布 — 2026-12-23

- 管理界面新增主题切换：深空极光（默认）、苹果清透、海洋蓝调、翡翠轻商务、护眼豆沙绿、GitHub 浅色、暗夜霓虹共 7 套，导航壳 / 工作区 / 光晕统一走 CSS 变量，切换写 `html[data-theme]`，选择持久化到 `localStorage` 的 `ai-memory.theme`。入口在导航栏的主题选择器（顶栏布局在顶栏右侧，侧栏布局在侧栏底部）。
- `scripts/deploy-frontend.sh` 新增可选 `SSH_CONFIG`，传给 ssh/scp 的 `-F`（如 `SSH_CONFIG=/dev/null` 可绕过本机异常的系统 ssh_config）；同步更新中英文 README 与运维文档。
- 管理界面视觉收敛：7 套主题改为完整语义变量体系（底色 / 文字 / 强调 / 状态 / 导航壳 / 圆角 / 阴影），每套主题独立配色与质感；标题区改为纯色标题 + 记忆卡片徽记 + 主题色分隔线，指标卡与卡片去掉彩色渐变顶条和粉彩底，改为平底与语义细线；按钮、标签、提示条、表格、表单、分页、弹窗与滚动条全部随主题变量切换。
- 校准按钮与筛选控件尺寸：自绘下拉跟随主题圆角与 36px 控件高度，筛选条内下拉与日期框按同级宽度对齐；按钮增加最小宽度，检索页第一行网格重排（刷新不再挤成窄条）；标签多时单行横向滚动，分段控件选中态在暗夜主题下改用对比色文字。
- 前端重新部署到 NAS 正式环境（8443 nginx 的 `ai-memory-web`，产物 `index-D0nWSD35.js` + `index-Bb4KNDnf.css`，备份 `index.html.bak-20261223-161451`），入口 HTTP 200；同步中英文 README 与运维文档。
- 补齐英文版 `docs/guides/usage.en.md` 与 `docs/operations/operations.en.md`（与中文版逐节对应、互相链接），`README.en.md` 的正文引用与文档索引优先指向英文版并保留中文版入口。

## 未发布 — 2026-12-22

- 管理界面重做：深色玻璃导航 + 浅色工作区，导航支持左侧、顶部、左侧+顶部三种布局，选择写入 `localStorage`；顶部布局的模块改为悬停/点击展开的垂直下拉，登录入口移到侧栏底部（顶部布局时在顶栏右侧）。
- 全站页面增加标题区与统一视觉：渐变标题、指标卡、胶囊标签页、卡片/表格/筛选面板和空状态统一圆角与阴影；智能诊断、记忆管理、检索、维护和配置页全部同步。
- 记录列表改为单行展示，超长内容省略并提供「查看」详情；智能诊断新增诊断明细 tab，答案评测与诊断条目分开；模型配置表重新分配列宽，修复维度、类型等短值被挤成省略号的问题。
- 时间显示统一为 `YYYY-MM-DD HH:mm`，兼容后端的 `2026-12-22 00:07:43` 与 ISO `2026-12-22T00:07:43+08:00`，清除界面上的 `T` 和斜杠日期。
- 按钮体系改为 Element 风格：实色主按钮、白底描边默认按钮、语义色成功/警告/危险，表格行内使用浅色描边；统一 36px / 30px 高度、8px / 7px 圆角和焦点态。
- 同步 README 中英双语的导航、登录位置、页面结构与前端发布说明。

## 未发布 — 2026-12-21

- 修复答案级评测引用解析：`citations` 接受模型返回的 1-based 序号 / `[n]` 并映射回命中 id，提示词明确要求写 `id=` 后的字符串；新增对应单测。
- 重排成功后只调整 RRF 前 `AI_MEMORY_ONNX_RERANK_TOP_N` 条，其余候选保留原 RRF 顺序继续进入 MMR 池；`TOP_N < limit` 时仍能补足请求条数。
- 冲突建议支持浏览归档报告（`GET /dashboard/conflict-review?report=<归档文件名>`），归档建议可按 `suggestion_id` 决策；已确认的 `supersede` / `stale` 可 `decision=revoked` 撤回，恢复失效侧字段、保留侧 `supersedes` 与 BM25 缓存，并记 `conflict_revoke` 审计。
- 查询改写评测与产品路径对齐：只在首次空页、`note=no_relevant_match` 或缺口阈值命中时改写，改写检索为空/失败/超时回退原查询；`multi` 按 RRF 融合并截断。报告 `meta` 记录 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank`、`rerank_provider`，召回与答案级评测也记录这四个检索开关；查询改写定时题数默认改为 200，满题时跑完全部弃答题。
- 新增评测回归门禁 `app/eval_regression.py`：`eval_recall` / `eval_answer` / `rewrite_eval` / `brief_eval` 完成后与上一份报告或 `data/eval-guard/baselines.json` 对比，阈值可由 `AI_MEMORY_EVAL_GUARD_*` 调整；超阈值写 `data/eval-guard/latest.json`、健康报告 `eval_guard`，触发 `eval_regression` 告警和 `ai_memory_eval_regressions_total{eval}` 指标。
- 评测回归门禁增加配置可比性判断：`eval_recall` / `eval_answer` / `rewrite_eval` 比较前校验四个检索开关，任一侧缺失或不同时跳过比较（`compared=false`、`skip_reason=config_missing|config_mismatch`）且不告警，健康报告 `eval_guard` 带 `compatible` / `skip_reason`。
- 统一后台 LLM 调用观测 `app/llm_observe.py`：按 task 记录 `ok` / `empty` / `error` / `timeout`、耗时、token（`OpenAICompatLLM.generate_with_usage`）与回退，`/metrics` 增 `ai_memory_llm_*`，`memory_health` 增 `llm`；`ai_diagnostics.chat` 与后台直调补齐任务名。
- 新增仓库内 Semgrep 规则 `.semgrep/rules.yml`（SSRF `urlopen`、动态 SQL、弱哈希）并在 CI 的 Ruff format 与 Pytest 之间运行。
- 新增定时任务「注入评测」（`AI_MEMORY_INJECTION_EVAL` / `AI_MEMORY_INJECTION_EVAL_INTERVAL`）和「智能诊断 → 注入评测」的立即运行按钮，读写同一份 `data/injection/` 报告；`GET/POST /dashboard/injection-eval`。
- 缺口聚类新增 `AI_MEMORY_GAP_CLUSTER_DRAFT`（默认关闭）与 `POST /dashboard/gap-clusters/draft|revoke`：人工把簇建议转为 `source=gap_cluster` 的暂存候选记忆并进入审核队列，采纳前不进默认检索/brief，撤回删除暂存点并记审计。
- 补齐上述能力及相关回归的测试用例，并清理 `docs/testing/` 已完成待生成清单（当前无待生成项）。

## 未发布 — 2026-12-20

- 修复答案级评测执行记录里的「未命中」统计：按 `queries - retrieved` 计算并写入 `stats.retrieval_misses`。
- 定时任务按优先级错峰：新增 `app/schedule_plan.py`，间隔类任务在配置间隔外叠加固定错峰；定时任务页 `next_at` 按优先级做分钟级去重，`cadence` 标「错峰 +N 分钟」，到期判断、维护 tick 与页面共用同一偏移；日终总结和每日备份仍按固定钟点。
- 审核页「可合并」新增「AI 预审」：调用当前对话模型对存量近重候选逐对给出合并 / 忽略 / 需人工建议和理由，只写 `data/dedupe/` 报告与页面展示；核心槽和受保护记忆不会被建议失效，仍需人工确认，不自动合并、不物理删除。
- `POST /dashboard/dedupe-candidates` 新增 `action=pre_review` 后台启动预审；`GET` 返回 `pre_review` 快照、运行历史和定时状态。
- 新增定时任务「近重 AI 预审」：默认关闭，可在定时任务页修改开关与间隔（`AI_MEMORY_DEDUPE_REVIEW_INTERVAL`），无待审候选时不调用模型；审核页「预审记录」和定时任务页可查看最近运行日志。
- 存量近重 85 对待审已按预审结果处理完：合并 78 对、驳回 7 对，待审清零（合并只标失效，不物理删除）。
- 定时任务页「调整」改为任务详情窗口：可切换定时开关、修改参数，并新增「执行记录」页；执行日志改为只写 `data/<任务英文名>/<自增编号>.json`（每个任务保留最新 2000 份），不再重复写 SQLite 的 `schedule_run`；新增 `GET /dashboard/schedules/logs` 和 `GET /dashboard/schedules/log`。
- 同步客户端集成文档：Linux / Windows 都补齐 `UserPromptSubmit` 通道、Grok 的 `SessionStart` 顶层 `systemMessage`，以及 Claude / CodeBuddy / Codex / Grok 的最新事件表。
- 系统设置移除「召回测评」tab：召回测评只保留「定时任务 → 召回测评」的开关、参数、立即运行和执行记录，结果改从 `/dashboard/eval-recall` 接口读取；定时任务页去掉「最近一次」列和调整弹窗里的「最近一次」区块。
- 定时任务执行记录的「时间」改为完整年月日 + 时分；「审核归档」补上「下次」运行时间（按 5 分钟清扫间隔估算，TTL 关闭时不显示）。
- 仪表盘新增「智能诊断」：答案级评测（冻结题面检索后作答 + 裁判，附来源 id 和诊断）、检索缺口聚类（读 `retrieval_gap`，可回退规则分组）、冲突与失效建议（待审近重 + 跨层相近对，人工确认后才可标失效）。三项默认关闭，写 `data/eval-answer/`、`data/gap-clusters/`、`data/conflicts/`；新增 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review` 和 `POST /dashboard/conflict-review/decide`，定时任务页新增同名开关与执行记录。

## v0.0.1 — 2026-12-15

开源首个版本。
