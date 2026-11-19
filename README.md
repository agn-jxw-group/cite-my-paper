# cite-my-paper

独立的 arXiv 研究动态与引用机会助手。宽松发现科学联系，只给配置用户发送日报，不联系论文作者。报告、贡献卡和联系草稿统一使用英文。

当前本地实验已安装并配置凭据，可直接运行命令；以下首次安装步骤适用于新机器。

## 安装与本地实验

Python 3.11+，推荐使用 [uv](https://docs.astral.sh/uv/)：

```bash
uv sync --extra dev
cp -n .env.example .env
chmod 600 .env
```

编辑 `.env`，填写以下三项。已有 shell 环境变量优先于 `.env`，程序不会输出这些值。

```dotenv
USTC_LLM_API_KEY='your-key'
USTC_MAIL='your-address@ustc.edu.cn'
USTC_MAIL_SMTP_PASSWORD='your-client-specific-password'
```

密码应使用 USTC 邮箱「设置 → 安全设置 → 客户端专用密码」生成的密码。只发邮件需要 SMTP，不需要 IMAP，也不会读取你的邮箱。

```bash
uv run cite-my-paper doctor
uv run cite-my-paper doctor --network
```

`--network` 列出 API 可用模型 ID 并检测 arXiv。可以复制 `config.example.json` 为 `config.local.json`，在 `llm.model` 填写准确 ID；当前默认明确固定为 `deepseek-flash`（USTC 映射为 V4.1 Flash），避免因别名排序选择旧 V4。显式留空时从 API 返回的 DeepSeek Flash 模型中优先选含 `4.1` 的 ID，选中 ID 记录到运行报告。若没有匹配项则要求显式配置。切换模型会使分析缓存失效。USTC 默认直连（`llm.use_proxy=false`），arXiv 仍使用系统代理；其他提供商需要代理时可开启。默认 `llm.thinking=false`，避免长时间推理延迟。

当前实验库的四篇文章已放在 `library/LRD/` 与 `library/accretion-disk/`。新用户自行添加：

```text
library/<topic>/<paper-name>/paper.md
library/<topic>/<paper-name>/meta.json    # 可选：title, doi, ids, authors, year, directions
library/<topic>/<paper-name>/images/     # 可选：原 Markdown 附件
```

```bash
uv run cite-my-paper library build
# Reanalyze original papers without reusing generated contribution cards:
uv run cite-my-paper library build --fresh
uv run cite-my-paper run --date 2026-11-12
uv run cite-my-paper run --from 2026-11-09 --to 2026-11-15
uv run cite-my-paper run --date 2026-11-12 --topic accretion-disk
```

日期范围包含首尾，以 API **UTC 提交／更新日期** 为准，不是 arXiv 公告日期。修订稿通过按更新时间倒序回查分类列表获取，不把排序字段误用作日期检索字段。目标日期查询的是 API 当前返回的版本，历史回放不重建当时所有旧版本。当前本地配置只覆盖 `astro-ph.GA`、`astro-ph.HE`、`astro-ph.CO` 及修订稿。跨列文章只要包含任一所选分类就纳入，并按 arXiv ID 去重。通用程序默认仍可用 `astro-ph.*` 扫描全部子类。

每篇本地文章完整阅读后生成英文贡献卡；方向由顶层目录决定。一个原件可在 `meta.json` 添加 `"directions": ["LRD", "accretion-disk"]`，同时归入多个方向，无须复制原文。目录名必须在整个库中唯一。

每个方向有 API 生成的汇总卡，下分子主题。每个叶子最多 12 篇，每个汇总节点最多 8 个子节点，超过后继续分层。来源清单保证每篇自有文章至少出现在一个叶子；无法归类的进入 `Other contributions`。此清单保证程序没有遗漏输入文章，并不代表科学语义判断一定正确。

每篇新摘要都交给 API 判断全部方向的汇总卡。匹配／不确定的方向继续检查子主题；不确定定位会展开整个分支，已匹配方向的未归类文章总会检查。选中子主题的**全部贡献卡**分批比较，默认每批 6 张。BM25 只排序，不截断；20 篇相关文章会全部检查，而不是只查前 6 篇。通用统计或仪器重合不自动构成科学联系，宽松保留物理比较、专门方法、分歧和不确定候选。

相关或不确定的候选只获取官方 HTML，不下载 PDF。科学正文先分块提取可复用证据，再与各批贡献卡比较；只有需要核对时回访指定原文片段。参考文献由程序对每篇自有文章独立检查。图注、公式、表格可读，但纯图像内容未提供给模型，可能遗漏信息。

每次最多尝试 30 篇不同版本的新文章全文，跨方向只算一次。按方向轮流处理，超额或失败留在队列；无每日 token 硬上限。HTML 缺失保留为摘要候选、引用未知；批次缺 ID 则标为未完成，下次补跑。每个方向的主推荐仅包含该方向比较完成的文章；其他方向或批次未完成时，详情仍明确标明。分数用于排序，不是概率。

贡献卡同时生成 `index/cards/*.json` 和便于阅读的英文 `.md`；方向汇总的可读入口是 `index/directions/index.md`。将现有中文卡通过 API 翻译为英文（保留原件）可运行 `uv run cite-my-paper library translate`，不必重读全文。

## 查看结果与发邮件

报告默认显示具体科学联系，全文审查后被排除的条目放在折叠的 `Excluded after review (audit)` 中，CSV/JSON 保留全部记录。历史中文报告不自动覆盖；语言和筛选提示词版本变化会使后续运行重新判断。

邮件正文使用单独的精简模板，按方向各最多 5 篇，每篇仅显示标题、链接、一句完整推荐理由及简短状态；完整证据、联系人和草稿放在 `cite-my-paper-full-report.html` 附件里。HTML 正文使用内联样式，另有同样精简的纯文本版本；浏览器预览不代表已在真实邮箱客户端验证。

主要结果是命令最后显示的 `output/runs/<run-id>/report.html`。同目录还有：

- `report.md`：完整报告的 Markdown 版本。
- `email.html`、`email.txt`：实际邮件的精简正文及纯文本备用版本。
- `email-summary.json`：邮件中各方向的条目和简短理由。
- `ranking.csv`：全部比较结果，不仅各方向的前五篇。
- `selections.json`：每个方向的主推荐及 contact / reading / already-cited 标签。
- `direction-snapshots.json`、`authored-cards.json`：本次冻结的方向树、贡献来源、覆盖清单和文章卡。
- `work.jsonl`：本次路由、比较、全文提取等任务的完成／缓存／重试记录。
- `queue.jsonl`：本次所有新文章的待处理状态与筛选覆盖记录。
- `analyses/*.json`：逐篇相关性、证据、引用匹配与联系人。
- `drafts/*.txt`：英文联系草稿，供你人工修改后自行使用。
- `discovered.jsonl`、`screening.jsonl`：发现与初筛记录。
- `run.json`：日期、配置、模型、分阶段 token 用量、各方向同步和待处理数量。
- `delivery.json`、`errors.jsonl`：投递状态和失败记录。

引用状态：`cited` 为标识符／标题匹配，`not_found` 为抽取出的参考文献内未找到，`unknown` 为不可核实或作者年份存在歧义。`not_found` 不保证参考文献解析完美。证据的 `verified` 表示引文是否能在提取文本中逐字定位。

公开联系人只展示论文内的 name、email、affiliation；找到公开邮箱不等于确认通讯作者。所有联系草稿都需要人工核对。

```bash
uv run cite-my-paper mail test
uv run cite-my-paper run --date 2026-11-12 --send-email
uv run cite-my-paper run --daily
```

手动分析不默认发送；每日模式默认发送到 `USTC_MAIL`。`email.allowed_recipients` 非空时使用该固定列表。论文作者邮箱仅写入正文，无法改变实际投递地址。

每日模式扫描至昨天的完整 UTC 日期，并从成功发现位置重叠回查三天。首次查七天；处理所有积压候选。相同内容成功投递后不重复提醒；修订、引用变化或全文补齐会重新出现。

邮件失败不丢失报告；若投递可能已被服务器接受，则标记 `unknown`，不会自动再次投递同一报告。检查邮箱后再决定是否通过新的手动运行发送。日报发送失败时，下一次每日运行会重新展示尚未成功通知的研究。

## 配置

`config.local.json` 优先于示例文件；两者不合并，缺省字段使用程序默认值。常用配置：

```json
{
  "llm": {"model": "YOUR_EXACT_MODEL_ID", "batch_size": 16},
  "arxiv": {"categories": ["astro-ph.*"], "include_revisions": true},
  "limits": {"max_fulltext_reviews_per_run": 30},
  "retrieval": {"card_batch_size": 6, "leaf_size": 12, "children_per_node": 8},
  "report": {"max_contact_recommendations": 5, "per_direction": {"LRD": 5, "accretion-disk": 5}},
  "email": {"enabled": true, "allowed_recipients": []}
}
```

SMTP 默认 `mail.ustc.edu.cn:465`，验证 TLS 证书。`email.enabled=false` 关闭每日自动投递，显式 `--send-email` 仍要求投递。

`cache/llm/` 保存结构化分析，`cache/arxiv/` 保存版本全文，`index/cards/` 保存贡献卡，`state/state.sqlite` 保存队列和进度。每次实际模型响应的用量也追加在 `state/usage.jsonl`，中断不丢失已记录用量。这些目录、原论文库及 `.env` 均不提交 Git。请备份 `library/` 和 `state/`。删除分析缓存会增加 API 调用量。

## 在 5860 上每日运行

不需要 SSH 一直在线。以下使用用户级 systemd，本次安装路径为 `/ssd/astrosoft/repository/cite-my-paper`：

1. 复制代码、`library/`、所需缓存和状态到服务器；不要复制本地 `.venv`，在服务器执行 `uv sync`。
2. 将凭据文件放在 `~/.config/cite-my-paper/env`，权限 `600`；`EnvironmentFile` 使用 `KEY=value` 格式，不写 `export`。
3. 安装用户级服务并启用：

```bash
mkdir -p ~/.config/systemd/user ~/.config/cite-my-paper
cp deploy/cite-my-paper.service deploy/cite-my-paper.timer ~/.config/systemd/user/
chmod 600 ~/.config/cite-my-paper/env
systemctl --user daemon-reload
systemctl --user enable --now cite-my-paper.timer
loginctl enable-linger "$USER"
```

最后一步是否需要管理员权限取决于服务器策略。更改安装路径时同时改 service 中 `WorkingDirectory` 和 `ExecStart`。timer 固定北京时间 08:00；邮件在分析结束后发出。`Persistent=true` 在停机恢复后补触发，程序根据数据库补抓遗漏日期。

```bash
systemctl --user list-timers cite-my-paper.timer
systemctl --user start cite-my-paper.service
journalctl --user -u cite-my-paper.service -n 100
systemctl --user disable --now cite-my-paper.timer
```

服务日志显示处理阶段，不显示凭据。任务最长六小时；被中断时下次从持久化进度继续，已完成模型调用缓存复用。单篇与发现失败在报告中显示；全机断电无法自行发故障邮件，外部存活监测尚未包含。

## 开发与验证

```bash
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

测试不调用真实模型、不发真实邮件。真实日期回放会消耗 API token；报告记录用量，不估算未核实的价格。代码目前以 Linux/macOS 为目标，进程锁使用 `fcntl`。

`warm-corona-case-study-20261115T134327Z` 是开发验证时通过一次临时 Python 调用 `analyze()` 和 `report()` 生成的定向案例，不是 `run --date` 的输出，也不是未来每日流程会自动重复生成的独立任务。

对指定日期范围强制重做摘要初筛和全文分析可使用 `run --from YYYY-MM-DD --to YYYY-MM-DD --fresh`；论文 HTML 缓存仍可复用。完整重建贡献卡并处理日期范围的实验入口为 `uv run python scripts/rerun_window.py --model deepseek-flash --from YYYY-MM-DD --to YYYY-MM-DD`，会存档原贡献卡、记录全部新增 API 响应用量，且不发送邮件。


## 大论文库与运行效率

本地配置：`astro-ph.GA`（星系）、`astro-ph.HE`（高能）、`astro-ph.CO`（宇宙学）。修改 `arxiv.categories` 可永久更改；本次运行临时覆盖可以重复使用参数：

```bash
uv run cite-my-paper run --date 2026-11-12 \
  --category astro-ph.GA --category astro-ph.HE --category astro-ph.CO
```

也支持 `galaxies`、`high-energy`、`cosmology` 别名。`doctor` 显示实际分类。

日常 workflow：

1. 把新／修订自有文章放入 `library/<direction>/<paper>/`；删除文章或修改 `meta.json` 也可以。
2. 运行 `uv run cite-my-paper library build`，只更新变化的文章卡、受影响的子主题和上层汇总。`run` 也会自动同步，无须记住先 build。`--fresh` 强制重算原文卡和汇总。
3. 手动 `run --from ... --to ...`，或定时器调用 `run --daily`。日报按方向分别最多 5 篇，联系机会、阅读兴趣、已引用论文共享这 5 个名额，不强行凑满。`report.per_direction` 可分别调整；旧 `max_contact_recommendations` 现在是每个方向的默认数量。
4. 先看主推荐，再展开其余候选和排除审计。排序先相关性，再联系价值，再证据完整度和更新时间。跨方向文章可以各占一个名额，但全文、详情和合并草稿只生成一份。仅为主推荐并集中有联系价值的文章生成草稿，草稿突出最多三篇最有用的自有贡献；详情保留全部比较。

联系价值 0–4：无具体用途／可选背景／具体比较／直接有用的观测、方法或反例／其当前论证的核心贡献。相关性单独计分，不能用泛方法的重叠抬高联系价值。

方向卡在 `index/directions/<direction-hash>/versions/*.md`；`status.json` 显示方向名和状态，`active.json` 指向当前版本。每次先完整写出版本，再原子切换指针。失败方向暂停，不拿旧卡冒充已同步；其他方向继续运行。重试同一命令即可恢复。

`state/work/*.json` 持久保存每个 API 工作单元状态。新增／修改／删除文章只影响对应方向；内容不变的节点复用缓存。每次运行保存独立快照，历史报告保留。库变化不会自动重读窗口外已完成的全部历史论文，未完成队列继续补跑；需要重查旧日期可手动指定日期。

LLM 默认 3 路并发，共用每分钟 18 次请求限额，包括 JSON 修复；arXiv 仍单线程、至少间隔 3 秒。JSON 格式修复只发原输出与校验错误。旧 `retrieval.top_k` / `topic_slots` 配置可继续读取，但不再影响候选数量；旧输入字符 benchmark 不适用于这套新流程，也不是成本或召回承诺。

LLM 单次请求默认 `llm.timeout_seconds=120` 秒；超时或传输失败会留作待重试，不在后台连续重发整篇原文。thinking 模式或服务较慢时可提高该值。arXiv 自身的重试与限流策略保持独立。

开发时的小范围真实 API 回归可显式运行 `uv run python scripts/validate_hierarchy.py`：依赖当前实验库及已缓存的三篇样本摘要，仅分析一篇正例全文，不发现整个日期窗口，不发邮件；结果位于 `output/validation/hierarchy-*/`，报告明确标为小样本验证。它不会作为每日任务自动执行。

分层路由和全文证据提取本身也有 API 开销，只有四篇自有文章时未必比直接比较省 token。扩大论文库后的实际收益应以 `usage_by_stage` 的响应 token 记录评估，不能把合成测试当作召回率或成本保证。

邮件理由优先使用全文比较时由 API 同时生成的 `email_reason`（简短完整句，不用省略号，不额外调用模型）；历史分析没有该字段时，保留原理由的第一个完整句子，不按字符硬截断。完整论证仍在附件中。

每篇自有论文还有 API 生成的短描述，组合为 `Chen+2025 (Soft excess broadband UV-X-ray correlations)` 这样的引用标签，保存在 `index/references.json`，按贡献卡变化增量更新。邮件明确点名相关的自有论文；完整报告提供短引用与全文标题／DOI 的对照表。每次运行冻结这些标签到 `authored-references.json`。

## Production selection policy

Daily email contains 0–5 strong matches per direction, never a quota to fill. Defaults: `report.min_main_relevance=3`, `report.min_contact_value=2`. Main recommendations require an explicit `uncertain=false`, a specific scientific connection and a completed review for that direction. Legacy assessments without confidence flags remain in the attachment until reanalysed. Contact drafts additionally require contact value ≥2 on the same strong match and citation status `not_found`; unknown citations remain reading recommendations marked unverified. `selection-audit.json` records exclusion reasons. Broad discovery and full attachment coverage are unchanged.

The production server path is `/ssd/astrosoft/repository/cite-my-paper`. A user systemd timer starts analysis at 08:00 Asia/Shanghai; mail follows after processing, not necessarily at 08:00. `Persistent=true` catches missed activations. Install dependencies using `uv sync --locked --extra dev --python /ssd/astrosoft/miniforge3/bin/python3`; local paper data and caches must be copied separately because they are intentionally excluded from Git.

在已有全局变量的 5860 上，可在交互式 zsh 环境中运行 `.venv/bin/python deploy/install_user_service.py`，从当前 checkout 生成用户级 service/timer 和私有环境文件（含已有代理设置），不会输出凭据，也不会自动启用定时器。确认首次运行及邮件正常后，再执行 `systemctl --user enable --now cite-my-paper.timer`。

## 日报日期、归档与用量

`run --daily` 的邮件主列表只显示前一天 UTC 日期的新稿／修订稿。内部补查窗口和积压任务仍会处理，但不作为主列表的日期范围；旧日期结果单独保存在完整附件的 catch-up 部分。arXiv 抓取失败会显著标为 `Discovery failed`，邮件标题带 `[INCOMPLETE]`，不会表示“没有相关文章”，也不会推进发现水位。HTTP 429 会尊重服务器的 Retry-After；长时间限流会明确延后处理。

每次运行的原始结果保存在 `output/runs/<run-id>/`，不自动清理；`report.html` 之外，还保存 `cite-my-paper_<论文日期>_<run-id>.html`，邮件附件使用这个带日期的名字。`report-artifacts.json` 列出文件名。

每个报告的 `usage.json` 提供本次 token 汇总，完整 HTML 有用量区，邮件末尾显示总数。逐响应明细在 `state/usage.jsonl`。按实际 API 响应发生日（默认北京时间）查询：

```bash
.venv/bin/cite-my-paper usage --date 2026-11-19
.venv/bin/cite-my-paper usage --from 2026-11-01 --to 2026-11-19
.venv/bin/cite-my-paper usage
```

统计包括 JSON 修复；本地缓存命中不新增 API token。网络超时未返回 usage 的请求可能不在账本中，因此这些数字不是账户余额或金额。本地实验与 5860 各自保留账本，不会自动合并。
