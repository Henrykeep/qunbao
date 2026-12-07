import app


def test_urgent_ranks_with_at_me():
    s = {}
    k = app._sort_key(s)
    base = dict(done=0, pinned=0, at_me=0, source="QQ", chat="g", first_ts=1, due="")
    a = dict(base, title="a")
    b = dict(base, title="b", urgency="high")
    assert k(b) < k(a)
