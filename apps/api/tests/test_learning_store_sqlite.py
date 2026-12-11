from quantnifty import learning_store as store


def _use_sqlite(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path / "jsonl"))
    monkeypatch.setenv("QUANTNIFTY_SQLITE_PATH", str(tmp_path / "db" / "quantnifty.sqlite3"))


def test_sqlite_round_trip_and_status(monkeypatch, tmp_path):
    _use_sqlite(monkeypatch, tmp_path)
    store.record_snapshot({"timestamp": "2026-12-11T04:00:00+00:00", "spot": 24000})
    store.record_outcome({"trade_id": "T1", "status": "OPEN", "entry_timestamp": "2026-12-11T04:00:00+00:00", "timestamp": "2026-12-11T04:00:00+00:00"})
    assert store.load_snapshots("2026-12-11")[0]["spot"] == 24000
    assert store.load_events("outcomes", "2026-12-11")[0]["trade_id"] == "T1"
    status = store.learning_status()
    assert status["durability"] == "SQLITE" and status["snapshots"] == 1 and status["outcomes"] == 1
    assert not (tmp_path / "jsonl").exists()  # nothing silently written to the JSONL fallback


def test_sqlite_paper_trade_lock_is_exclusive(monkeypatch, tmp_path):
    _use_sqlite(monkeypatch, tmp_path)
    assert store.claim_paper_trade_lock("2026-12-11", "T1") is True
    assert store.claim_paper_trade_lock("2026-12-11", "T2") is False
    assert store.release_paper_trade_lock("2026-12-11", "T2") is False
    store.reconcile_paper_trade_lock("2026-12-11", {"T1"})
    assert store.claim_paper_trade_lock("2026-12-11", "T3") is False
    store.reconcile_paper_trade_lock("2026-12-11", set())
    assert store.claim_paper_trade_lock("2026-12-11", "T3") is True
