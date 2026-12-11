"""回归测试：每个用例对应 DEBUG_LOG.md 里的一条根因。

这些用例在修复前应当是红的，修复后转绿；数字来自 KB-001 的口径，
不依赖本仓库的具体数据量（构造合成数据或用“索引里的实际文档数”比较）。
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

from kbqa.cleaning import build_clean_db, clean_rows
from kbqa.config import load_settings
from kbqa.index import build_index, content_key
from kbqa.loader import load_knowledge_base
from kbqa.retriever import Retriever
from kbqa.tokenizer import tokenize
from kbqa.tools import DataTools


def _row(order_id, day, store_id, product_id, qty, amount, payment="现金"):
    return {
        "order_id": order_id,
        "date": day,
        "store_id": store_id,
        "product_id": product_id,
        "qty": qty,
        "amount": amount,
        "payment": payment,
    }


def test_duplicate_rows_are_matched_on_all_seven_fields():
    """KB-001 §3.6：同订单不同商品要保留，只有七字段完全相同才去重。"""
    rows = [
        _row("A1", "2026-06-01", "S01", "P01", "1", "10.00"),
        _row("A1", "2026-06-01", "S01", "P02", "2", "20.00"),  # 同一订单的第二个商品
        _row("A1", "2026-06-01", "S01", "P01", "1", "10.00"),  # 真重复
    ]
    kept, report = clean_rows(rows, {"S01"}, {"P01", "P02"})

    assert report.kept_rows == 2
    assert report.removed["6_duplicate_row"] == 1


def _build_source_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE stores (store_id TEXT, store_name TEXT, category TEXT, district TEXT);
            CREATE TABLE products (product_id TEXT, product_name TEXT,
                                   product_category TEXT, unit_price REAL);
            CREATE TABLE sales (order_id TEXT, date TEXT, store_id TEXT, product_id TEXT,
                                qty TEXT, amount TEXT, payment TEXT);
            """
        )
        conn.execute("INSERT INTO stores VALUES ('S01','一店','轻食','徐汇')")
        conn.execute("INSERT INTO products VALUES ('P01','牛肉poke','轻食',30.0)")
        conn.execute("INSERT INTO products VALUES ('P02','三文鱼poke','轻食',20.0)")
        conn.executemany(
            "INSERT INTO sales VALUES (?,?,?,?,?,?,?)",
            [
                ("A1", "2026-06-01", "S01", "P01", "1", "10.00", "现金"),
                ("A1", "2026-06-01", "S01", "P02", "2", "20.00", "现金"),
                ("B1", "2026-06-02", "S01", "P01", "1", "-5.00", "现金"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_metrics_follow_kb001_refund_orders_and_qty(tmp_path):
    """KB-001 §4：净营业额含退款、订单数去重、销量扣退款、客单价除以订单数。"""
    source = tmp_path / "pos.db"
    target = tmp_path / "clean.db"
    _build_source_db(source)
    build_clean_db(source, target)

    tools = DataTools(target)
    try:
        result = tools.query_metrics("2026-06-01", "2026-06-02")
    finally:
        tools.close()

    assert result["net_revenue"] == 25.00  # 30 销售 - 5 退款
    assert result["refund_amount"] == 5.00
    assert result["orders"] == 1  # 退款行不算订单，两行销售同属 A1
    assert result["qty"] == 2  # 1 + 2 - 1
    assert result["aov"] == 25.00  # 25 / 1


def test_cjk_tokenizer_emits_bigrams():
    """中文没有空格，必须切二元组，否则 BM25 永远命不中。"""
    assert tokenize("外卖订单") == ["外卖", "卖订", "订单"]
    assert "退款" in tokenize("退款政策")
    assert tokenize("牛肉poke") == ["牛肉", "poke"]


def test_loader_reads_txt_and_html(tmp_path):
    """交接文档声称 md/txt/html 都支持，索引必须真的收下后两种。"""
    (tmp_path / "KB-901_note.txt").write_text(
        "标题：营业时间调整\n周五营业到 23:00。", encoding="utf-8"
    )
    (tmp_path / "KB-902_faq.html").write_text(
        "<html><head><title>FAQ</title><script>bad()</script></head>"
        "<body><h2>发票怎么开？</h2><p>在前台登记。</p></body></html>",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("没有 KB 编号的说明文件", encoding="utf-8")

    documents, _ = load_knowledge_base(tmp_path)
    ids = {document.doc_id for document in documents}
    assert ids == {"KB-901", "KB-902"}

    faq = next(document for document in documents if document.doc_id == "KB-902")
    assert "发票怎么开" in faq.text
    assert "bad()" not in faq.text


def test_index_keeps_every_chunk_of_a_document(tmp_path):
    """一篇文档可能有多个片段，不能按 doc_id 去重成一段。"""
    body = "# 标题\n\n" + "\n\n".join("第%d段。%s" % (i, "内容" * 40) for i in range(6))
    (tmp_path / "KB-903_multi.md").write_text(body, encoding="utf-8")

    index = build_index(tmp_path)
    assert len(index.docs_meta) == 1
    assert len(index.chunks) > 1


def test_content_key_changes_when_kb_content_changes(tmp_path):
    """缓存键必须包含知识库内容，否则换库后仍读旧缓存。"""
    document = tmp_path / "KB-904.md"
    document.write_text("第一版", encoding="utf-8")
    first = content_key(tmp_path)
    document.write_text("第二版", encoding="utf-8")
    second = content_key(tmp_path)
    assert first != second


def test_retrieval_finds_gold_document_for_natural_chinese_query(tmp_path):
    """端到端检索：中文问句必须真的命中，而不是靠补位出现。"""
    (tmp_path / "KB-013_退款政策.md").write_text(
        "---\ntitle: 退款政策\nstatus: 现行\neffective_from: 2025-10-01\n---\n\n"
        "# 退款政策\n\n外卖订单在 24 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    index = build_index(tmp_path)
    retriever = Retriever(index, date(2026, 9, 1))

    result = retriever.search("外卖订单多久内可以申请退款", top_k=5)
    assert result.hits[0].score > 0
    assert result.hits[0].doc_id == "KB-013"


def test_health_kb_docs_counts_indexed_documents(client):
    """契约 §1：kb_docs 是进入索引的文档数，不是目录文件数。"""
    documents, _ = load_knowledge_base(load_settings().kb_dir)
    body = client.get("/api/health").json()
    assert body["kb_docs"] == len(documents)
