"""SQLiteEngine 单连接串行化 —— 并发回归测试.

背景（2026-12-24 事故）：引擎全局只用一个 aiosqlite 连接，``transaction()``
用 ``_in_transaction`` 全局标志 + ``BEGIN``，且 ``BEGIN`` 在 try 之外。
board 缓存刷新 / RSS 批量插入 / cron / HTTP 请求并发时，事务会在 await 间隙
交错，产生 ``cannot start a transaction within a transaction``，连接可能永久
停留在事务中，使所有 WAL checkpoint 永久 busy、WAL 涨到 1.28GB，
最终把 ``POST /mcp`` 的限流写库打成 500。

这里用**真 SQLite 文件 + 真 SQLiteEngine** 跑多 Task 并发，不 mock 掉引擎的
锁或事务逻辑，确保串行化确实是行为上的，而不是只在实现里存在。
"""
import asyncio
import os
import tempfile

import pytest

from app.storage.sqlite_engine import SQLiteEngine, _ReentrantAsyncLock


@pytest.fixture
async def engine():
    with tempfile.TemporaryDirectory() as tmpdir:
        e = SQLiteEngine(os.path.join(tmpdir, "test.db"))
        await e.start()           # 会跑 SCHEMA / migrations / compact_log（重入路径）
        await e.execute("CREATE TABLE ser_test (tag TEXT, seq INTEGER)")
        yield e
        await e.stop()


# --- 可重入锁本身 ---------------------------------------------------------

@pytest.mark.asyncio
async def test_reentrant_lock_same_task():
    """同 Task 内重入直接放行，按深度计数，不自我死锁。"""
    lock = _ReentrantAsyncLock()
    async with lock:
        assert lock._depth == 1
        async with lock:
            assert lock._depth == 2
            async with lock:
                assert lock._depth == 3
            assert lock._depth == 2
        assert lock._depth == 1
    assert lock._depth == 0
    assert lock._owner is None


@pytest.mark.asyncio
async def test_reentrant_lock_blocks_other_task():
    """不同 Task 互斥：持锁期间另一 Task 必须等。"""
    lock = _ReentrantAsyncLock()
    order = []

    async def holder():
        async with lock:
            order.append("holder_in")
            await asyncio.sleep(0.03)
            order.append("holder_out")

    async def contender():
        await asyncio.sleep(0.005)
        async with lock:
            order.append("contender_in")

    await asyncio.gather(holder(), contender())
    assert order == ["holder_in", "holder_out", "contender_in"]


# --- 引擎并发行为 ---------------------------------------------------------

@pytest.mark.asyncio
async def test_concurrent_writes_no_error(engine):
    """并发写不会撞出 database is locked / 嵌套事务错误，数据不丢。"""
    async def writer(i):
        await engine.execute("INSERT INTO ser_test VALUES (?, ?)", (f"w{i}", i))
        await engine.fetchone("SELECT count(*) AS n FROM ser_test")
        await engine.put("notes", 0, {"author_id": 1, "title": f"n{i}", "body": ""})

    await asyncio.gather(*(writer(i) for i in range(30)))
    row = await engine.fetchone("SELECT count(*) AS n FROM ser_test")
    assert row["n"] == 30
    notes = await engine.fetchall("SELECT title FROM notes")
    assert len(notes) == 30
    assert engine._in_transaction is False


@pytest.mark.asyncio
async def test_concurrent_transactions_are_serialized(engine):
    """关键回归：多个事务并发时边界不交错，无 BEGIN 冲突。

    每个事务写两条 (tag, 1) / (tag, 2)，中间故意 await 让出。若没有整段
    持锁，第二个 BEGIN 会报 ``cannot start a transaction within a transaction``，
    且各事务的行会互相穿插。
    """
    async def worker(tag):
        async with engine.transaction():
            await engine.execute("INSERT INTO ser_test VALUES (?, ?)", (tag, 1))
            await asyncio.sleep(0)      # 制造 await 间隙
            await engine.execute("INSERT INTO ser_test VALUES (?, ?)", (tag, 2))

    await asyncio.gather(*(worker(f"t{i}") for i in range(12)))

    rows = await engine.fetchall("SELECT tag, seq FROM ser_test ORDER BY rowid")
    assert len(rows) == 24
    # 每个 tag 的两行必须连续且顺序为 1,2
    for i in range(0, len(rows), 2):
        assert rows[i]["tag"] == rows[i + 1]["tag"]
        assert (rows[i]["seq"], rows[i + 1]["seq"]) == (1, 2)
    assert len({r["tag"] for r in rows}) == 12
    assert engine._in_transaction is False


@pytest.mark.asyncio
async def test_transaction_exclusive_against_other_task(engine):
    """事务持锁期间，另一 Task 的读被阻塞到事务结束，证明是整段独占。"""
    order = []
    entered = asyncio.Event()

    async def tx():
        async with engine.transaction():
            await engine.execute("INSERT INTO ser_test VALUES ('tx', 1)")
            entered.set()
            await asyncio.sleep(0.05)
            order.append("tx_end")

    async def reader():
        await entered.wait()
        await engine.fetchone("SELECT count(*) AS n FROM ser_test")
        order.append("read_done")

    await asyncio.gather(tx(), reader())
    assert order == ["tx_end", "read_done"]


@pytest.mark.asyncio
async def test_transaction_exception_rolls_back_and_resets(engine):
    """事务内异常：回滚、标志复位、后续普通写仍可自动 commit。"""
    with pytest.raises(ValueError, match="boom"):
        async with engine.transaction():
            await engine.execute("INSERT INTO ser_test VALUES ('bad', 1)")
            raise ValueError("boom")

    assert engine._in_transaction is False
    row = await engine.fetchone("SELECT count(*) AS n FROM ser_test WHERE tag='bad'")
    assert row["n"] == 0

    await engine.execute("INSERT INTO ser_test VALUES ('after', 1)")
    row = await engine.fetchone("SELECT count(*) AS n FROM ser_test WHERE tag='after'")
    assert row["n"] == 1
    assert engine._db.in_transaction is False


@pytest.mark.asyncio
async def test_begin_failure_does_not_leave_stuck_transaction(engine):
    """BEGIN 失败（旧代码 BEGIN 在 try 外）也必须复位标志并释放锁。"""
    orig_execute = engine._db.execute

    async def fake_execute(sql, params=()):
        if sql == "BEGIN":
            raise RuntimeError("mock BEGIN failure")
        return await orig_execute(sql, params)

    engine._db.execute = fake_execute
    try:
        with pytest.raises(RuntimeError, match="mock BEGIN failure"):
            async with engine.transaction():
                pass
    finally:
        engine._db.execute = orig_execute

    assert engine._in_transaction is False
    assert engine._lock._depth == 0
    # 连接没有被卡在事务中，普通写可继续
    await engine.execute("INSERT INTO ser_test VALUES ('after_begin_fail', 1)")
    row = await engine.fetchone(
        "SELECT count(*) AS n FROM ser_test WHERE tag='after_begin_fail'"
    )
    assert row["n"] == 1


@pytest.mark.asyncio
async def test_nested_transaction_rejected_explicitly(engine):
    """嵌套 transaction() 明确报错而非静默留下卡住的连接。"""
    with pytest.raises(RuntimeError, match="nested transaction"):
        async with engine.transaction():
            async with engine.transaction():
                pass

    assert engine._in_transaction is False
    assert engine._lock._depth == 0
    await engine.execute("INSERT INTO ser_test VALUES ('after_nested', 1)")
    row = await engine.fetchone(
        "SELECT count(*) AS n FROM ser_test WHERE tag='after_nested'"
    )
    assert row["n"] == 1


@pytest.mark.asyncio
async def test_import_entries_reentrancy(engine):
    """import_entries() 在事务内调 put/delete —— 真实重入路径不能死锁。"""
    from app.storage.interface import LogEntry, RaftIndex
    import json

    entries = [
        LogEntry(
            index=RaftIndex(term=0, index=i + 1),
            timestamp=1234567890,
            op="UPDATE",
            table="notes",
            record_id=0,
            data=json.dumps({"author_id": 1, "title": f"imported{i}"}).encode(),
            checksum="",
        )
        for i in range(3)
    ]
    await asyncio.wait_for(engine.import_entries(entries), timeout=10)
    rows = await engine.fetchall("SELECT title FROM notes WHERE title LIKE 'imported%'")
    assert len(rows) == 3
    assert engine._in_transaction is False
