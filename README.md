# Moneki 经营看板 + 问答服务（排错作业）

一个给运营用的问答服务：一条线查销售数据库，一条线查公司知识库。
本次工作复现并修复了 `starter/` 中的多处缺陷，完整调试过程见
[DEBUG_LOG.md](DEBUG_LOG.md)。

- 服务代码：`starter/`
- 数据：`data/`（SQLite 与 CSV）
- 知识库：`knowledge_base/`
- 公开评测：`eval/`

## 环境

- Python 3.12（本次在 Python 3.9.13 上也验证过，代码保持 3.12 兼容）
- 依赖：`fastapi`、`uvicorn`、`httpx`、`pytest`，见 `starter/requirements.txt`
- 不需要任何 API Key；未配置大模型时服务走本地模板模式

## 跑起来

在仓库根目录执行。下面给出通用命令；装了 `uv` 的话也可以直接用
`starter/Makefile` 里的 `make setup` / `make rebuild` / `make run` / `make test`。

```bash
cd starter

# 1. 建虚拟环境并装依赖
python3.12 -m venv .venv
# Linux / macOS
.venv/bin/pip install -r requirements.txt
# Windows
# .venv\Scripts\pip install -r requirements.txt

# 2. 从 ../data 与 ../knowledge_base 重建清洗表与检索索引
#    Linux / macOS
.venv/bin/python -m kbqa.rebuild
#    Windows
# .venv\Scripts\python -m kbqa.rebuild

# 3. 启动服务
#    Linux / macOS
.venv/bin/python -m uvicorn kbqa.server:app --host 127.0.0.1 --port 8000
#    Windows
# .venv\Scripts\python -m uvicorn kbqa.server:app --host 127.0.0.1 --port 8000
```

服务默认地址：`http://127.0.0.1:8000`。

### 换一套数据或知识库

```bash
# 重建命令（README 要求提供；环境变量也可直接传给 make）
DATA_DIR=/path/to/data KB_DIR=/path/to/knowledge_base VAR_DIR=/path/to/var \
  python -m kbqa.rebuild
```

`VAR_DIR` 是清洗表 `clean.db` 的输出目录，默认 `starter/var/`。
索引缓存位于 `starter/.cache/index.json`，其缓存键包含知识库每个文件的路径与内容，
知识库变化后会自动重建，不依赖仓库里提交的旧缓存。

## 评测

先启动服务，然后在仓库根目录执行：

```bash
python3 eval/run_eval.py \
  --base-url http://127.0.0.1:8000 \
  --questions eval/public_questions.jsonl
```

本次结果：**22.00 / 22.00（100%）**。初始得分为 **7.00 / 22.00（31.8%）**。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查；`kb_docs` 为实际进入索引的文档数 |
| GET | `/api/metrics/summary` | 区间汇总指标（KB-001 口径） |
| GET | `/api/metrics/daily` | 区间逐日指标 |
| POST | `/api/retrieve` | 纯检索，返回恰好 `top_k` 条 |

另有 `POST /api/chat`、`GET /api/trace/{trace_id}`、`GET /api/data_quality`。
这些接口不是本次评测重点，但会复用上面的清洗与检索修复，行为和指标口径一起生效。

## 本次修复摘要

第一轮：

1. 清洗去重改为按 KB-001 的七个字段判定，不再误删同一订单的不同商品行。
2. 指标按 KB-001 §4 计算：退款计入净营业额、退款金额不再恒为 0、
   订单数按 `order_id` 去重、销量扣退款、客单价除以有效订单数。
3. 中文改为字二元组分词，BM25 不再出现“所有分数为 0”。
4. 知识库加载支持 `.txt` / `.html`，切块按 `chunk_id` 保留一篇文档的多个片段。
5. 索引缓存键纳入知识库内容，换库后自动重建。
6. `/api/health` 的 `kb_docs` 改为统计实际进入索引的文档。

第二轮：

7. 金额为 0 的明细在清洗阶段剔除：按 KB-001 §4，销售行是 `amount > 0`、
   退款行是 `amount < 0`，0 元行既不是销售也不是退款，不再计入
   `valid_sales_rows`、订单数、销量或逐日客单价。
8. `doc_id` 一律以知识库文件名开头的编号为准，文件头里的 `doc_id` 只作参考；
   两者冲突时保留文件名编号并记录告警。
9. 检索按问句里的时间点选取当时有效的版本：从“2026年5月”“今年7月”这类
   说法解析 `as-of` 日期，再按各版本的生效日期与取代关系判断该用哪一版；
   没有具体日期的“以前/旧口径”问法保持原有行为。

每个问题的现象、假设、验证、根因、修复 commit 与回归测试见
[DEBUG_LOG.md](DEBUG_LOG.md)。

## 测试

```bash
cd starter
python -m pytest tests -q
```

`tests/test_regressions.py` 覆盖第一轮根因，`tests/test_advanced.py` 覆盖第二轮
的 0 元明细、`doc_id` 取值与历史版本检索；共 28 个用例。第一轮用例在基线
`3af4d5c` 上全部失败，第二轮用例在对应修复前也全部失败，修复后全部通过。

## 目录

| 路径 | 内容 |
|---|---|
| `starter/kbqa/` | 服务代码 |
| `starter/tests/` | 冒烟测试与回归测试 |
| `starter/.cache/index.json` | 示例知识库的索引缓存（内容变化时自动失效） |
| `data/` | POS 导出数据（未修改） |
| `knowledge_base/` | 公司文档（未修改） |
| `eval/` | 公开题库与评测脚本（未修改） |
| `docs/API_CONTRACT.md` | API 契约 |
| `DEBUG_LOG.md` | 调试过程 |
