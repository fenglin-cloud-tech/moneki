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
| 回归测试 | `test_cjk_tokenizer_emits_bigrams`（基线：`['外卖订单'] != ['外卖','卖订','订单']`）与 `test_retrieval_finds_gold_document_for_natural_chinese_query`（基线：第一名 `score == 0.0`，且 KB-013 不在结果里）。 |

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
