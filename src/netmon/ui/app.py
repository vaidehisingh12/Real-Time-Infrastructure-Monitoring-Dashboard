"""Dash front end: pick a node and a metric, see the series with anomalies
marked, and the alert list underneath.

Until the Phase 1 simulator exists this runs on fixture replay
(netmon.collectors.replay). Every number on screen is synthetic.
"""

from pathlib import Path

import plotly.graph_objects as go
from dash import Dash, Input, Output, dash_table, dcc, html

from netmon.collectors.replay import build_history
from netmon.collectors.ssh_poller import load_config
from netmon.detection.zscore import detect, detect_all
from netmon.storage.memory import MemoryStore

CONFIG = Path(__file__).resolve().parents[3] / "config" / "nodes.yaml"


def make_app(store, interval_s):
    df = store.frame()
    alerts = detect_all(df)
    nodes = sorted(df.node.unique())
    metrics = sorted(df.metric.unique())

    app = Dash(__name__, title="netmon")
    app.layout = html.Div(style={"fontFamily": "sans-serif", "maxWidth": "1100px", "margin": "auto"}, children=[
        html.H2("netmon"),
        html.P(f"Polled over SSH every {interval_s}s. Showing fixture replay data, not live devices."),
        html.Div(style={"display": "flex", "gap": "12px"}, children=[
            dcc.Dropdown(nodes, nodes[0], id="node", clearable=False, style={"width": "200px"}),
            dcc.Dropdown(metrics, "cpu_5s" if "cpu_5s" in metrics else metrics[0],
                         id="metric", clearable=False, style={"width": "260px"}),
        ]),
        dcc.Graph(id="series"),
        html.H4(f"Alerts ({len(alerts)})"),
        dash_table.DataTable(
            data=alerts.astype(str).to_dict("records"),
            columns=[{"name": c, "id": c} for c in alerts.columns],
            page_size=15, sort_action="native", filter_action="native",
        ),
    ])

    @app.callback(Output("series", "figure"), Input("node", "value"), Input("metric", "value"))
    def draw(node, metric):
        sel = df[(df.node == node) & (df.metric == metric)]
        fig = go.Figure()
        for label, grp in sel.groupby("label"):
            s = grp.set_index("ts")["value"].astype(float).sort_index()
            fig.add_trace(go.Scatter(x=s.index, y=s.values, mode="lines", name=label or metric))
            hits = detect(s)
            if not hits.empty:
                fig.add_trace(go.Scatter(
                    x=hits.ts, y=hits.value, mode="markers", name=f"anomaly {label}".strip(),
                    marker={"size": 9, "color": ["#c0392b" if v == "critical" else "#e67e22" for v in hits.severity]},
                ))
        fig.update_layout(margin={"t": 20}, xaxis_title="time (UTC)", yaxis_title=metric)
        return fig

    return app


def main():
    interval, nodes = load_config(CONFIG)
    store = MemoryStore()
    store.append(build_history(nodes, interval_s=interval))
    make_app(store, interval).run(debug=False)


if __name__ == "__main__":
    main()
