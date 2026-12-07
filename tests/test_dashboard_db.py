"""Dashboard and graph: rendered headlessly with Streamlit's AppTest against the test database."""

import pytest

from tests import scenario as s
from tests.test_engine_db import CLIENT, DB, env  # noqa: F401  (shared fixture)
from tracex import service

pytestmark = pytest.mark.skipif(not DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def live(env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("ETHERSCAN_API_KEY", "test-key")
    monkeypatch.setattr(service, "explorer_client", lambda settings: CLIENT["client"])
    monkeypatch.setattr(service, "refresh_prices", lambda conn: 0)
    return env


def test_graph_reads_left_to_right_with_kinds(live):
    from tracex.config import get_settings
    from tracex.viz import graph_data, graph_html
    conn, _ = live
    t = service.run_trace(conn, get_settings(), [s.T1, s.T2], service.TraceOptions(hops=4))
    g = graph_data(t)
    kinds = {n["id"]: n["kind"] for n in g["nodes"]}
    levels = {n["id"]: n["level"] for n in g["nodes"]}
    assert kinds[s.T1] == "source" and kinds[s.COINBASE1] == "exchange" and kinds[s.CHAINFLIP] == "bridge"
    assert kinds[s.TORNADO100] == "mixer" and kinds[s.DEP1] == "deposit" and kinds[s.H3] == "holding"
    assert levels[s.T1] == 0 and levels[s.COINBASE1] == 3              # money flows left to right
    edge = next(e for e in g["edges"] if e["from"] == s.DEP1 and e["to"] == s.COINBASE1)
    assert edge["label"].startswith("238.90 ETH")
    page = graph_html(t)
    assert "vis-network" in page and page.count("</script>") == 2      # bundled library + graph data, nothing leaks

    back = service.run_trace(conn, get_settings(), [s.DEP1], service.TraceOptions(direction="backward", hops=4))
    lv = {n["id"]: n["level"] for n in graph_data(back)["nodes"]}
    assert lv[s.V1] < lv[s.T1] < lv[s.DEP1]                            # backward: origins on the left


def test_summary_explains_loops(live):
    from tracex.config import get_settings
    conn, _ = live
    t = service.run_trace(conn, get_settings(), [s.T1], service.TraceOptions(hops=3))
    summary = service.summarize(t)
    assert summary["loops"] and set(summary["loops"][0]["wallets"]) == {s.L1, s.L2}
    assert any("came back" in n for n in summary["reading_the_numbers"])


def test_dashboard_runs_a_trace(live):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file("../dashboard/app.py", default_timeout=120)
    at.run()
    assert not at.exception
    assert any("Load the demo case" in b.label for b in at.sidebar.button)
    at.session_state["addresses"] = s.T3
    at.session_state["hops"] = 3
    at.run()
    form_submit = [b for b in at.sidebar.button if b.label == "Run trace"][0]
    form_submit.click().run()
    assert not at.exception, at.exception
    assert any("Key findings" in m.value for m in at.markdown)
    assert [t.label for t in at.tabs][:2] == ["Flow graph", "End points and evidence"]
    assert any("Bybit" in m.value for m in at.markdown)
