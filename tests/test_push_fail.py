import importlib, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "digest"))


def test_push_fail_streak(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app
    app.kv_set("push_fail", "")
    app.push_track(False); app.push_track(False)
    assert app.push_fail_count() == 0
    app.push_track(False)
    assert app.push_fail_count() == 3
    app.push_track(True)
    assert app.push_fail_count() == 0
