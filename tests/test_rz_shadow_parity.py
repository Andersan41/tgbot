from scripts.compare_rz_shadow import compare, assess


def test_full_outer_join_and_ticks():
    x=dict(id="a",side="LONG",fill="108.00",net_r="1.0015")
    y=dict(x,id="b")
    assert compare([x],[dict(x,net_r="1.00150001")])["status"]=="PASS"
    for change in ({"fill":"108.01"},{"side":"SHORT"},{"net_r":None},{"net_r":"1.001500011"}):
        assert compare([x],[dict(x,**change)])["status"]=="FAIL"
    assert compare([x],[y])["differences"]=={"a":["missing_replay"],"b":["missing_shadow"]}
    assert compare([x,x],[x])["differences"]=={"a":["duplicate"]}


def test_admission_window_is_per_profile():
    x=dict(config_hash="abc",decision_utc="2026-01-01T12:00:00Z",
           status="RESOLVED",outcome={"net_r":"1.2"})
    data=[dict(x,id=str(i)) for i in range(100)]
    w=dict(start="2026-01-01T00:00:00Z",end="2026-01-29T00:00:00Z",as_of="2026-02-04T00:00:00Z")
    report=assess(data,data,{"config_hash":"abc"},w)
    assert report["resolved"]==100 and "IMMATURE" in report["reasons"]
    assert report["status"]=="BLOCKED" and report["live_allowed"] is False
