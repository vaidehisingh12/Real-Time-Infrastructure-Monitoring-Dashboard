"""The dashboard builds and draws from whatever store it's given. Phase 0
had the UI at 0% coverage; this at least proves it renders real pipeline
output."""

import logging

from netmon.pipeline import simulated
from netmon.storage.memory import MemoryStore
from netmon.ui.app import make_app


def test_app_draws_a_series_with_its_alerts(caplog):
    caplog.set_level(logging.ERROR)
    store = MemoryStore()
    simulated(0.05, store)  # just over an hour of the fleet
    store.open_alert("ewma", "R1", "cpu_5s", "", store.frame().ts.iloc[-1], 5.0, 60)
    app = make_app(store, "test")
    draw = next(iter(app.callback_map.values()))["callback"].__wrapped__
    fig = draw("R1", "cpu_5s")
    names = [t.name for t in fig.data]
    assert names == ["cpu_5s", "score cpu_5s", "alert cpu_5s"]
