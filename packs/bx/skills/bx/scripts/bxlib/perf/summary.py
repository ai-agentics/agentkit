"""Compact performance summary formatter."""
from __future__ import annotations

from typing import Any


def format_lh_summary(lhr: dict[str, Any], mode: str, preset: str, report_path: str, extra_note: str = "") -> tuple[str, dict[str, Any]]:
    perf_raw = ((lhr.get("categories") or {}).get("performance") or {}).get("score")
    score = round(perf_raw * 100) if isinstance(perf_raw, (int, float)) else None
    audits = lhr.get("audits") or {}
    metrics = {k: (audits.get(aid) or {}).get("displayValue", "n/a") for k, aid in (
        ("FCP", "first-contentful-paint"), ("LCP", "largest-contentful-paint"),
        ("TBT", "total-blocking-time"), ("CLS", "cumulative-layout-shift"), ("SI", "speed-index"))}
    opps, insights = [], []
    for aid, a in audits.items():
        sc, det, msav = a.get("score"), a.get("details") or {}, a.get("metricSavings") or {}
        if aid.endswith("-insight") and sc is not None and sc < 1:
            insights.append(f"{a.get('title', aid)}" + (f" ({a['displayValue']})" if a.get("displayValue") else ""))
        ms = det.get("overallSavingsMs") or max([v for v in msav.values() if isinstance(v, (int, float))] or [0])
        by = det.get("overallSavingsBytes") or (det.get("debugData") or {}).get("wastedBytes") or 0
        if (sc is not None and sc < 1) and (ms > 0 or by > 0):
            opps.append((ms if ms > 0 else by / 1024.0, f"{a.get('title', aid)} ({int(ms)} ms)" if ms > 0 else f"{a.get('title', aid)} ({int(by)} bytes)"))
    opps.sort(key=lambda x: x[0], reverse=True)
    mode_str = f"{mode} {extra_note}".strip() if extra_note else mode
    lines = [f"mode={mode_str} preset={preset} score={score if score is not None else 'n/a'}",
             "metrics: " + " ".join(f"{k}={v}" for k, v in metrics.items())]
    if opps: lines.append("opportunities: " + "; ".join(x[1] for x in opps[:5]))
    if insights: lines.append("failed_insights: " + "; ".join(insights[:8]))
    lines.append(f"report: {report_path}")
    return "\n".join(lines[:30]), {"score": score, "metrics": metrics, "opportunities": [x[1] for x in opps[:5]], "failed_insights": insights, "report": report_path}
