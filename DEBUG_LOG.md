# DEBUG_LOG

## 0. 复现与结果

环境：Windows，Python 3.9.13。项目声明 Python 3.12；本次没有改语法特性，
所有代码仍兼容 3.12（仅使用标准库 + `fastapi` / `uvicorn` / `httpx` / `pytest`）。

```bash
cd starter
python -m pip install -r requirements.txt
python -m kbqa.rebuild
python -m uvicorn kbqa.server:app --host 127.0.0.1 --port 8000

# 另一个终端，作业包根目录
python eval/run_eval.py --base-url http://127.0.0.1:8000 \
  --questions eval/public_questions.jsonl --out <报告目录>
```

- 初始：**7.00 / 22.00（31.8%）**。
  `health` 快照：`kb_docs=36`、`kb_chunks=25`、`valid_sales_rows=17839`。
- 修复后：**22.00 / 22.00（100%）**。
  `health` 快照：`kb_docs=35`、`kb_chunks=186`、`valid_sales_rows=18168`。

问题不是一处，而且互相遮挡：清洗口径错会让所有指标都不对；分词坏掉时，
即使文档已经正确进索引，检索分数也全是 0；缓存键不感知知识库时，
即使修好加载与切块，服务仍会继续读仓库里那份旧索引。

> 说明：第一轮条目里的文件行号指基线提交 `3af4d5c`；行号在修复后会位移，
> 链接打开的是当前文件。第二轮条目使用修复后的行号。

---

## 1. 清洗：重复行按 `order_id` 去重，误删合法多行订单

| 项 | 内容 |
|---|---|
| 现象 | `N01` 的 `valid_sales_rows=17839`，期望 18168；`M01` 净营业额少 1635、订单数少 7、销量少 72；`/api/data_quality` 显示 `6_duplicate_row=429`。 |
| 假设 | 起初怀疑是金额解析（`¥`、空金额）或退款行处理。用 KB-001 独立重算后发现：按七字段去重只应删除 100 行，429 明显多删，怀疑去重键写错了。 |
| 验证 | 写独立脚本按 KB-001 §2–§4 重算：`removed={'6_duplicate_row': 100}`、`kept=18168`，且 M01–M06 的期望值全部对得上。对照代码发现 `key` 虽然拼了七个字段，判重时却只用了 `order_id`。 |
| 根因 | [cleaning.py](starter/kbqa/cleaning.py#L142-L146)：`if order_id in seen` / `seen.add(order_id)`。同一订单的第二个商品行被当成重复行删掉。 |
| 修复 | commit `064e4fc`：改为 `if key in seen` / `seen.add(key)`。 |
| 回归测试 | `test_duplicate_rows_are_matched_on_all_seven_fields`。在基线 `3af4d5c` 上运行：`AssertionError: assert 1 == 2`，`6_duplicate_row` 被记成 2 而不是 1。 |

---

## 2. 指标：退款金额恒为 0，订单数数的是明细行，销量没扣退款

| 项 | 内容 |
|---|---|
| 现象 | `M01`–`M03` 的 `refund_amount` 全是 0.0；`orders` 偏小、`aov` 偏小；`M06` 的 2026-06-12 净营业额 820，期望 842。 |
| 假设 | 交接文档说“月底数字对不上，差得不多，应该是四舍五入”。但差额 1635 元远大于舍入误差。先按 KB-001 v3 与旧版 v2 的差异核对：v3 明确“退款行计入净营业额”“客单价分母改为有效订单数”。 |
| 验证 | 独立脚本按 KB-001 §4 重算，M01–M06 全部与题库期望一致。SQL 里退款列直接写了常量 `0`，并且 `WHERE is_refund = 0` 把退款行排除；`orders` 用 `COUNT(*)` 数明细；`qty` 只加销售行。 |
| 根因 | [tools.py](starter/kbqa/tools.py#L87-L101)：退款金额硬编码 `0`、`WHERE is_refund = 0`、`COUNT(*)`、`SUM(qty)`。`M06` 的差额来自第 1 条的误删，`daily_metrics` 本身的汇总逻辑在清洗修好后即正确。 |
| 修复 | commit `73657c2`：净营业额含退款；退款金额取退款行金额之和的绝对值；订单数按销售行 `order_id` 去重；销量为销售数量减退款数量；客单价除以有效订单数。 |
| 回归测试 | `test_metrics_follow_kb001_refund_orders_and_qty`。基线上：`AssertionError: assert 10.0 == 25.0`（退款被排除、同订单只算一行）。`M06` 由第 1 条的清洗测试覆盖。 |

---

## 3. 分词：中文按空白切词，BM25 命中率为 0

| 项 | 内容 |
|---|---|
| 现象 | 所有 `/api/retrieve` 请求都返回 5 条，但 `score` 全是 `0.0`，内容是文档顺序补位的片段；R01–R15 大面积失败，且失败的题与“文档是否存在”并不完全对应。 |
| 假设 | 先怀疑索引缓存过期、元数据过滤把文档排除了。直接打印检索响应后看到分数全为 0，说明 BM25 根本没命中任何查询词，问题在查询/文档的 token 层。 |
| 验证 | `POST /api/retrieve {"query":"外卖订单多久内可以申请退款","top_k":5}` 返回的 5 条 `score` 均为 0.0；`tokenize("外卖订单")` 返回 `["外卖订单"]`。中文没有空格，整句成了一个 token，索引里不可能有同样的整句 token。仓库注释里也多次提到“二元组”“单个汉字在二元组索引里不会出现”。 |
| 根因 | [tokenizer.py](starter/kbqa/tokenizer.py#L20-L22)：`return normalise(text).split()`。 |
| 修复 | commit `a9e1dba`：连续汉字切相邻二元组（单字保留单字），英文/数字保留整词；升级 `TOKENIZER_VERSION`。 |
| 回归测试 | `test_cjk_tokenizer_emits_bigrams`（基线：`['外卖订单'] != ['外卖','卖订','订单']`）与 `test_retrieval_finds_gold_document_for_natural_chinese_query`（临时 KB-013 上，基线第一名 `score == 0.0`，只能靠补位出现，断言 `score > 0` 失败）。 |

---

## 4. 知识库加载与切块：txt/html 被过滤，每篇只留一个片段

| 项 | 内容 |
|---|---|
| 现象 | `kb_docs=36`（目录文件数），但检索里 KB-022、KB-061、KB-062 永远不出现；`kb_chunks=25`，而契约示例是 412，实际 35 篇文档不可能只切出 25 段。 |
| 假设 | 交接文档说“md、txt、html 三种格式都支持”，一开始信了；后来直接调用 `load_knowledge_base` 打印 doc_id 集合，发现只有 32 篇，缺的恰好是一份 txt 通知、一份 txt 邮件、一份 html FAQ。另外缓存里每篇文档的 `chunk_id` 都只有一个，怀疑切块后被按文档去重。 |
| 验证 | 基线 `load_knowledge_base(knowledge_base)` 返回 32 篇（35 - 3）；`chunk_documents` 能切出 186 段，但 `build_index` 里 `{chunk.doc_id: chunk}` 的字典键让每篇只保留最后一段。修复后一次重建：35 篇文档、186 个片段。 |
| 根因 | [loader.py](starter/kbqa/loader.py#L13)：`SUPPORTED_SUFFIXES = {".md", ".markdown"}`；[index.py](starter/kbqa/index.py#L161)：`{chunk.doc_id: chunk for chunk in ...}`。 |
| 修复 | commit `8826915`：支持 `.txt` / `.html` / `.htm`；按 `chunk_id` 去重。 |
| 回归测试 | `test_loader_reads_txt_and_html`（基线：`set() == {'KB-901','KB-902'}` 失败）、`test_index_keeps_every_chunk_of_a_document`（基线：`len(chunks) == 1`，断言 `> 1` 失败）。 |

---

## 5. 索引缓存：缓存键只看版本号，知识库变化后仍用旧缓存

| 项 | 内容 |
|---|---|
| 现象 | 仓库提交的 `starter/.cache/index.json` 里只有 25 篇文档，而当前知识库有 35 篇；即使修好加载与切块，直接启动服务仍会读这份旧缓存。 |
| 假设 | 以为 `make rebuild` / `Service.rebuild` 会强制重建索引。检查发现 `Service.__init__` 调用 `rebuild(only_if_missing=True)`，随后 `load_index(..., rebuild=False)`；而 `content_key` 只拼接了三个版本号，知识库内容变化不会改变 key。 |
| 验证 | 两个内容不同的临时知识库目录得到完全相同的 `content_key`（`8651fac3...`）。修复后，同一目录内容一变 key 就变；重建后的 key 为 `9f37de18...`。 |
| 根因 | [index.py](starter/kbqa/index.py#L23-L27)（缓存键）与 [index.py](starter/kbqa/index.py#L174-L187)（`load_index` 命中即返回）。 |
| 修复 | commit `85fed04`：`content_key` 对知识库内每个文件的相对路径与内容做 SHA-256，并升级 `INDEX_VERSION`。 |
| 回归测试 | `test_content_key_changes_when_kb_content_changes`。基线：两个不同内容得到同一个 `8651fac3...`，断言 `first != second` 失败。 |

---

## 6. 健康检查：`kb_docs` 数的是目录文件数

| 项 | 内容 |
|---|---|
| 现象 | `N01` 的 `kb_docs=36`，期望 35。目录里确实有 36 个文件，其中 `knowledge_base/README.md` 没有 `KB-xxx` 编号，不是文档。 |
| 假设 | 起初只想到“多算了 README.md”。修好 txt/html 后重新核对，发现正确口径应完全以索引为准：`docs_meta` 有多少篇就报多少篇，而不是用目录文件数去猜。 |
| 验证 | 修复后 `load_knowledge_base` 返回 35 篇，`/api/health` 的 `kb_docs=35`；目录文件数仍是 36。 |
| 根因 | [service.py](starter/kbqa/service.py#L70)：用 `kb_dir.rglob("*")` 统计所有文件。 |
| 修复 | commit `e1d9e7c`：改为 `len(self.index.docs_meta)`。 |
| 回归测试 | `test_health_kb_docs_counts_indexed_documents`。基线：`assert 36 == 32`（目录 36 个文件，实际只索引了 32 篇）。 |

---

## 7. 验证方式

- 回归测试：
  ```bash
  cd starter
  python -m pytest tests -q
  # 25 passed
  ```
  新增的 8 个用例在基线提交 `3af4d5c` 上全部失败，输出见各条“回归测试”。
- 公开评测：
  ```bash
  python eval/run_eval.py --base-url http://127.0.0.1:8000 \
    --questions eval/public_questions.jsonl
  # 总分 22.00 / 22.00（100.0%）
  ```
- 换库验证：把 `data/` 与 `knowledge_base/` 复制到临时目录，用
  `DATA_DIR=... KB_DIR=... VAR_DIR=... python -m kbqa.rebuild` 重建，
  再从临时目录起服务，确认不依赖仓库内的旧索引。没有修改 `eval/`、`data/`、
  `knowledge_base/` 中的任何文件。

## 8. 假设与取舍

- 系统“今天”保持 `2026-09-01`，未改动。
- 中文分词选择字二元组而不是引入 jieba 等依赖：知识库只有几十篇文档，
  二元组足够，且与代码里已有的“二元组”“单字降权”“单字不会出现在二元组索引”
  等设计一致，不引入新依赖。
- 历史版本（如 KB-002、KB-010、KB-012）仍然只在问“旧口径/以前”时参与检索，
  这是原有设计，本次没有改动。
- 没有接入大模型；本次四个接口本来就不需要 Key。

## 9. AI 用法

- 用到的工具：TraeCode（读写代码、执行 PowerShell/Python）、`pytest`、
  公开评测脚本 `eval/run_eval.py`、SQLite 命令行/`sqlite3` 模块、独立的
  KB-001 重算脚本。
- AI 给过并被我排除的错误诊断：
  1. 一开始把 `kb_docs=36` 只归因于“多算了 README.md”，漏掉了 txt/html 被
     过滤导致的 3 篇文档缺失；后来打印 `load_knowledge_base` 的 doc_id 集合
     （32 篇）才发现。
  2. 一度顺着交接文档的“月底差得不多，应该是四舍五入”去查舍入，独立重算后
     确认差额来自重复行误删和退款口径，不是舍入。
  3. 检索失败时先想给 retriever 调权重/加大 padding，但实测所有 `score=0.0`
     后确认根因在 tokenizer，调权重没有意义。
- 判断依据：每一条都以“独立重算结果 / 接口原始输出 / 基线可复现的红色测试”
  为准，没有只凭 AI 的解释下结论。

---

## 10. 第二轮：金额为 0 的明细被当成有效销售行

| 项 | 内容 |
|---|---|
| 现象 | 构造的数据里混入 `0.00`、`¥0.00`、`0` 三笔金额为 0 的明细后，`valid_sales_rows`、汇总的 `orders`/`qty` 都被抬高；只有这类明细的日期在 `/api/metrics/daily` 里 `orders > 0`、`aov = 0`，而契约要求 `orders = 0`、`aov = null`。 |
| 假设 | 金额解析只区分“空/坏/可解析”，0 被当成正常金额保留了下来。KB-001 §4 明确“销售行 amount > 0、退款行 amount < 0”，0 既不是销售也不是退款，问题应在清洗阶段。 |
| 验证 | 自己建了一个临时 `pos.db`：3 笔 0 金额（三种写法）+ 1 笔 10 元销售 + 1 笔 -5 元退款，调用 `build_clean_db`。修复前 `kept_rows=5`、`valid_sales_rows=5`、`orders=4`、`qty=6`；修复后 `kept_rows=2`、`orders=1`、`qty=0`，只有 0 金额明细的那天 `orders=0`、`aov=null`。用例见 `test_zero_amount_rows_are_not_valid`。 |
| 根因 | [cleaning.py](starter/kbqa/cleaning.py#L122-L133)：金额解析成功后没有检查 `cents == 0`，0 元行被原样写进 `sales_clean`，后续所有汇总都把它当成销售行。 |
| 修复 | commit `a5b7f66`：清洗时把 `cents == 0` 的行单独计入 `2_zero_amount` 并剔除。这样 `valid_sales_rows`、汇总、逐日指标都从同一张干净表出发，不需要在每个 SQL 里重复过滤。 |
| 回归测试 | `test_zero_amount_rows_are_not_valid`。修复前在构造数据上失败：`AssertionError: assert 5 == 2`（`kept_rows`）。 |

---

## 11. 第二轮：doc_id 取了文件头，而不是文件名编号

| 项 | 内容 |
|---|---|
| 现象 | 文件名是 `KB-074_...md`、YAML 头里写 `doc_id: KB-047` 时，`/api/retrieve` 返回的 `doc_id` 是 `KB-047`，而契约 §0 要求返回 `KB-074`。 |
| 假设 | 加载器优先信了文件头里的 `doc_id`。契约开头就写明“`doc_id` 指知识库文件名开头的编号”，所以文件头只能当参考。 |
| 验证 | 临时目录里构造 `KB-074_通知.md`，文件头故意写 `doc_id: KB-047`，调用 `load_knowledge_base`。修复前返回 `['KB-047']`，修复后返回 `['KB-074']`。用例见 `test_doc_id_comes_from_filename_not_front_matter`。 |
| 根因 | [loader.py](starter/kbqa/loader.py#L240-L251)：`doc_id = meta.get("doc_id") or 文件名编号`，把文件头放在第一位。 |
| 修复 | commit `22b3114`：始终取文件名开头的编号；文件头与文件名冲突时保留文件名编号，并写一条告警，方便发现归档错误。 |
| 回归测试 | `test_doc_id_comes_from_filename_not_front_matter`。修复前：`AssertionError: assert ['KB-047'] == ['KB-074']`。 |

---

## 12. 第二轮：检索没有按“当时有效”的版本选

| 项 | 内容 |
|---|---|
| 现象 | 问“2026年5月的时候外卖订单的退款期限是多久”，前 5 条没有 KB-012；问“2026年6月的时候充500送多少”，没有 KB-010；把 KB-013 改成已废止、再加一版新政策后，问“今年7月的时候…”没有 KB-013。 |
| 假设 | `Retriever` 已经会用 `effective_from`/`superseded_by` 过滤，但 `/api/retrieve` 没有规划器，`as_of` 永远取系统今天，于是“当时有效”的旧版本在今天就都被判为已废止。 |
| 验证 | 构造了一个临时知识库：KB-101（2025-10-01 生效，被 KB-102 取代）、KB-102（2026-06-15 生效，被 KB-103 取代）、KB-103（2026-09-01 生效）。修复前问五月只返回 KB-103；修复后五月返回 KB-101、七月返回 KB-102、现在返回 KB-103。又复制了一份真实知识库做验证：把 KB-013 标为已废止并新增 KB-075（2026-09-01 生效；KB-014 已被员工餐制度占用），问七月返回 KB-013，问现在返回 KB-075。用例见 `test_retrieval_selects_version_effective_at_asked_date`。 |
| 根因 | [retriever.py](starter/kbqa/retriever.py#L241-L255)：`search()` 的 `as_of` 缺省直接取 `self.today`，`historical` 只认“以前/旧口径”等词，完全不解析问句里的“2026年5月/今年7月”。 |
| 修复 | commit `31fd7da`：用 `parse_time` 从问句解析过去时间点，作为 `as_of`；明确给了过去日期时不再整体放开“已废止”，而是只保留该时点已生效、且尚未被取代的版本。只给年份（“2025年的时候”）时取该年最后一天。没有具体日期的旧口径问法保持原有行为。 |
| 回归测试 | `test_retrieval_selects_version_effective_at_asked_date`。修复前：`assert 'KB-101' in ['KB-103']` 失败；另外两个日期断言也失败。 |

---

## 13. 第二轮验证

- 回归测试与原有测试：
  ```bash
  cd starter
  python -m pytest tests -q
  # 28 passed（原有 25 个 + 第二轮新增 3 个）
  ```
- 公开评测仍为 **22.00 / 22.00**，第一轮行为没有回归。
- 用真实知识库走 HTTP 复核（请求体按 UTF-8 发送）：
  - “2026年5月的时候外卖订单的退款期限是多久” → 第 1 条 KB-012；
  - “2026年6月的时候充500送多少” → 前 5 条含 KB-010；
  - “现在外卖订单多久内可以退款” → 第 1 条 KB-013。
- 模拟“KB-013 已废止 + 新版本”：复制知识库到临时目录，新增 KB-075（2026-09-01 生效）并把 KB-013 的 `superseded_by` 指向它；问“今年7月的时候…” → 第 1 条 KB-013，问“现在…” → 第 1 条 KB-075。
- 没有修改 `eval/`、`data/`、`knowledge_base/` 中的任何文件；所有构造数据与模拟知识库都在仓库外的临时目录。

---

## 14. 提交后审计

- 检查结果：`git status` 干净；远端 `main` 与本地 HEAD 一致；`eval/`、`data/`、`knowledge_base/` 相对基线无 diff；`pytest` 28 passed；公开评测 22.00 / 22.00；重建索引后缓存无额外差异。
- 本次审计修复：
  1. 索引缓存版本没有覆盖 loader 语义变化：`doc_id` 取值规则属于索引构建逻辑，只改代码不升版本会让旧缓存继续命中。已把 `INDEX_VERSION` 从 `bm25-4` 升到 `bm25-5` 并重建缓存（新 key `36f43c301078`）。
  2. 第一轮根因行号原本是基线 `3af4d5c` 的行号，但链接会打开当前文件；已加说明，避免误读。
  3. `test_retrieval_finds_gold_document_for_natural_chinese_query` 改为临时构造 KB-013，不再依赖样例知识库；这样替换 `knowledge_base/` 后跑测试也不会误报。
  4. README 里“保留原行为”的措辞改为“接口保留，行为复用清洗与检索修复”，避免让人以为聊天链路没有受到影响。
- 保留的判断项：
  - `superseded_by` 缺失或指向不存在的文档时，不会形成版本链，历史检索只能按单篇文档处理；这是数据质量兜底范围，当前不强行猜测版本关系。
  - 历史检索重点覆盖“某年某月/某年”的问法；“截至某日”“从某日起”等更复杂表述沿用 `parse_time` 的现有窗口解析，没有额外扩展。
  - 测试已尽量改成临时构造数据；`test_health_kb_docs_counts_indexed_documents` 仍用“实际加载文档数”做比较，可随知识库替换自适应。
