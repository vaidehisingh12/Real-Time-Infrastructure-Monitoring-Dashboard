"""Dash front end: pick a node and a metric, see the series with its EWMA
score underneath, and the alert list.

Data comes from PostgreSQL when NETMON_PG_DSN is set (fill it with
`python -m netmon.pipeline`). Without it, the app simulates one day of the
fleet in memory at startup, faults included, which takes about 15 seconds.
Either way the alerts shown are the ones the live pipeline raised, not
something recomputed for the screen.
"""

import os

import plotly.graph_objects as go
from dash import Dash, Input, Output, dash_table, dcc, html
from plotly.subplots import make_subplots

from netmon.detection import ewma, profiles


def ewma_scores(values, metric, cfg):
    prof, ew = cfg["metrics"][metric], cfg["ewma"]
    v = profiles.transform(prof["transform"], values)
    return profiles.directional(
        ewma.score(v, ew["alpha"], prof["floor"], ew["warmup_polls"], ew["hold_z"], ew["hold_max"]),
        prof["direction"])


def make_app(store, source):
    cfg = profiles.load()
    df = store.frame()
    al = store.alerts()
    nodes = sorted(df.node.unique())
    metrics = sorted(df.metric.unique())
    thr = cfg["live"]["threshold"]

    table = al.assign(opened_at=al.opened_at.astype(str), closed_at=al.closed_at.astype(str),
                      score=al.score.round(1))
    app = Dash(__name__, title="netmon")
    app.layout = html.Div(style={"fontFamily": "sans-serif", "maxWidth": "1100px", "margin": "auto"}, children=[
        html.H2("netmon"),
        html.P(f"Source: {source}. Detector: EWMA z-score, alert at {thr} "
               f"(chosen in the Phase 2 evaluation)."),
        html.Div(style={"display": "flex", "gap": "12px"}, children=[
            dcc.Dropdown(nodes, nodes[0], id="node", clearable=False, style={"width": "200px"}),
            dcc.Dropdown(metrics, "cpu_5s" if "cpu_5s" in metrics else metrics[0],
                         id="metric", clearable=False, style={"width": "260px"}),
        ]),
        dcc.Graph(id="series"),
        html.H4(f"Alerts ({len(al)})"),
        dash_table.DataTable(
            data=table.to_dict("records"),
            columns=[{"name": c, "id": c} for c in table.columns],
            page_size=15, sort_action="native", filter_action="native",
        ),
    ])

    @app.callback(Output("series", "figure"), Input("node", "value"), Input("metric", "value"))
    def draw(node, metric):
        sel = df[(df.node == node) & (df.metric == metric)]
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.65, 0.35],
                            vertical_spacing=0.06)
        for label, grp in sel.groupby("label"):
            grp = grp.sort_values("ts")
            name = label or metric
            fig.add_trace(go.Scatter(x=grp.ts, y=grp.value, mode="lines", name=name), row=1, col=1)
            if metric in cfg["metrics"]:
                z = ewma_scores(grp.value.to_numpy(dtype=float), metric, cfg)
                fig.add_trace(go.Scatter(x=grp.ts, y=z, mode="lines", name=f"score {name}",
                                         line={"width": 1}), row=2, col=1)
            opened = al[(al.node == node) & (al.metric == metric) & (al.label == label)]
            if not opened.empty:
                fig.add_trace(go.Scatter(
                    x=opened.opened_at, y=opened.value, mode="markers", name=f"alert {name}",
                    marker={"size": 10, "color": "#c0392b", "symbol": "x"}), row=1, col=1)
        fig.add_hline(y=thr, line_dash="dot", line_color="#c0392b", row=2, col=1)
        fig.update_layout(margin={"t": 20}, height=520)
        fig.update_yaxes(title_text=metric, row=1, col=1)
        fig.update_yaxes(title_text="EWMA z", row=2, col=1)
        fig.update_xaxes(title_text="time (UTC)", row=2, col=1)
        return fig

    return app


def main():
    dsn = os.environ.get("NETMON_PG_DSN")
    if dsn:
        from netmon.storage.postgres import PostgresStore
        store, source = PostgresStore(dsn), "PostgreSQL"
    else:
        import logging

        from netmon.pipeline import simulated
        from netmon.storage.memory import MemoryStore
        logging.getLogger("netmon.collectors.ssh_poller").setLevel(logging.ERROR)
        print("NETMON_PG_DSN not set, simulating one day in memory...")
        store, source = MemoryStore(), "one simulated day, in memory (synthetic)"
        simulated(1, store)
    make_app(store, source).run(debug=False)


if __name__ == "__main__":
    main()
