"""第二轮进阶问题的回归测试。

三类问题都用临时构造的数据/文档复现，不依赖仓库里的具体编号或日期：
1. 金额为 0 的明细不应进入有效行与指标；
2. doc_id 取文件名开头编号，而不是文件头里的 doc_id；
3. 带“某年某月的时候”的检索，要返回当时生效的版本。
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

from kbqa.cleaning import build_clean_db
from kbqa.index import build_index
from kbqa.loader import load_knowledge_base
from kbqa.retriever import Retriever
from kbqa.tools import DataTools


def _make_source_db(path: Path) -> None:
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
        conn.executemany(
            "INSERT INTO sales VALUES (?,?,?,?,?,?,?)",
            [
                # 三笔金额为 0 的明细，写法各不相同
                ("Z1", "2026-06-01", "S01", "P01", "1", "0.00", "现金"),
                ("Z2", "2026-06-01", "S01", "P01", "2", "¥0.00", "现金"),
                ("Z3", "2026-06-01", "S01", "P01", "3", "0", "微信"),
                # 正常销售与退款
                ("A1", "2026-06-02", "S01", "P01", "1", "10.00", "现金"),
                ("B1", "2026-06-02", "S01", "P01", "1", "-5.00", "现金"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_zero_amount_rows_are_not_valid(tmp_path):
    source = tmp_path / "pos.db"
    target = tmp_path / "clean.db"
    _make_source_db(source)
    report = build_clean_db(source, target)

    assert report.kept_rows == 2  # 只剩 1 条销售 + 1 条退款
    assert report.removed["2_zero_amount"] == 3

    tools = DataTools(target)
    try:
        assert tools.valid_sales_rows() == 2
        summary = tools.query_metrics("2026-06-01", "2026-06-02")
        assert summary["orders"] == 1
        assert summary["qty"] == 0  # 1 销售 - 1 退款
        assert summary["net_revenue"] == 5.00
        assert summary["aov"] == 5.00

        daily = {day["date"]: day for day in tools.daily_metrics("2026-06-01", "2026-06-02")["days"]}
        assert daily["2026-06-01"]["orders"] == 0
        assert daily["2026-06-01"]["aov"] is None
        assert daily["2026-06-02"]["orders"] == 1
    finally:
        tools.close()


def test_doc_id_comes_from_filename_not_front_matter(tmp_path):
    (tmp_path / "KB-074_通知.md").write_text(
        "---\n"
        "doc_id: KB-047\n"
        "title: 调价通知\n"
        "type: 通知\n"
        "effective_from: 2026-08-01\n"
        "---\n\n"
        "# 调价通知\n\n牛肉poke 自 8 月 1 日起调整为 39 元。\n",
        encoding="utf-8",
    )

    documents, _ = load_knowledge_base(tmp_path)
    assert [document.doc_id for document in documents] == ["KB-074"]


def _write_policy(
    directory: Path,
    filename: str,
    doc_id: str,
    effective_from: str,
    status: str,
    body: str,
    superseded_by: str = "",
) -> None:
    superseded = "superseded_by: %s\n" % superseded_by if superseded_by else ""
    (directory / filename).write_text(
        "---\n"
        "doc_id: %s\n"
        "title: 退款政策\n"
        "type: 政策\n"
        "status: %s\n"
        "effective_from: %s\n"
        "%s"
        "---\n\n"
        "# 退款政策\n\n%s\n" % (doc_id, status, effective_from, superseded, body),
        encoding="utf-8",
    )


def test_retrieval_selects_version_effective_at_asked_date(tmp_path):
    _write_policy(
        tmp_path,
        "KB-101_退款政策_v1.md",
        "KB-101",
        "2025-10-01",
        "已废止",
        "外卖订单在 24 小时内可以申请退款，退款期限按旧版执行。",
        superseded_by="KB-102",
    )
    _write_policy(
        tmp_path,
        "KB-102_退款政策_v2.md",
        "KB-102",
        "2026-06-15",
        "已废止",
        "外卖订单在 48 小时内可以申请退款，退款期限按第二版执行。",
        superseded_by="KB-103",
    )
    _write_policy(
        tmp_path,
        "KB-103_退款政策_v3.md",
        "KB-103",
        "2026-09-01",
        "现行",
        "外卖订单在 72 小时内可以申请退款，退款期限按现行版执行。",
    )

    retriever = Retriever(build_index(tmp_path), date(2026, 9, 1))

    def ids(question: str) -> list[str]:
        return [hit.doc_id for hit in retriever.search(question, top_k=5).hits]

    assert "KB-101" in ids("2026年5月的时候外卖订单的退款期限是多久")
    assert "KB-102" in ids("2026年7月的时候外卖订单的退款期限是多久")
    assert "KB-103" in ids("现在外卖订单的退款期限是多久")
