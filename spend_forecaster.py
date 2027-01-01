"""ML Time-Series Spend Forecasting for aiCFO.

Tiered approach so it works on both small college-demo datasets and larger ledgers:
- < 3 months  : Weighted Moving Average
- 3-11 months : Linear Trend (OLS via numpy.polyfit) + expanding residual band
- >= 12 months: Holt-Winters Exponential Smoothing (if statsmodels is installed) else OLS trend
Includes optional IQR outlier filtering and holdout MAE/MAPE evaluation.
"""

from datetime import date
from typing import Any, Optional

from dateutil.relativedelta import relativedelta
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import Expense, User


def _get_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == str(username).strip().lower()).first()


def _filter_iqr_outliers(values: np.ndarray) -> tuple[np.ndarray, int]:
    """Identify outliers above Q3 + 1.5 * IQR (only when >= 4 invoices exist)."""
    if len(values) < 4:
        return np.ones(len(values), dtype=bool), 0
    q1, q3 = np.percentile(values, [25, 75])
    iqr = q3 - q1
    if iqr <= 0:
        return np.ones(len(values), dtype=bool), 0
    upper_fence = q3 + 1.5 * iqr
    keep_mask = values <= upper_fence
    removed = int((~keep_mask).sum())
    # Never wipe out almost everything
    if keep_mask.sum() < 2:
        return np.ones(len(values), dtype=bool), 0
    return keep_mask, removed


def _fit_forecast(
    y: np.ndarray,
    horizon: int,
) -> tuple[np.ndarray, list[float], str]:
    n = len(y)
    if n == 0:
        return np.zeros(horizon), [0.0] * horizon, "No Data"

    if n < 3:
        weights = np.array([0.4, 0.6]) if n == 2 else np.array([1.0])
        level = float(np.sum(y[-len(weights):] * weights))
        preds = np.full(horizon, max(0.0, level))
        sigma = max(level * 0.20, 500.0)
        method = "Weighted Moving Average"
    elif n >= 12:
        try:
            from statsmodels.tsa.holtwinters import ExponentialSmoothing

            model = ExponentialSmoothing(
                y,
                trend="add",
                seasonal="add",
                seasonal_periods=12,
                initialization_method="estimated",
            ).fit(optimized=True)
            preds = np.maximum(0.0, np.asarray(model.forecast(horizon), dtype=float))
            resid = y - np.asarray(model.fittedvalues, dtype=float)
            sigma = max(float(np.std(resid, ddof=1)), float(np.mean(y) * 0.10))
            method = "Holt-Winters Exponential Smoothing"
        except Exception:
            x = np.arange(n, dtype=float)
            slope, intercept = np.polyfit(x, y, 1)
            fitted = slope * x + intercept
            sigma = max(float(np.std(y - fitted, ddof=1)), float(np.mean(y) * 0.10))
            x_future = np.arange(n, n + horizon, dtype=float)
            preds = np.maximum(0.0, slope * x_future + intercept)
            method = "Linear Trend (OLS)"
    else:
        x = np.arange(n, dtype=float)
        slope, intercept = np.polyfit(x, y, 1)
        fitted = slope * x + intercept
        sigma = max(float(np.std(y - fitted, ddof=1)), float(np.mean(y) * 0.10))
        x_future = np.arange(n, n + horizon, dtype=float)
        preds = np.maximum(0.0, slope * x_future + intercept)
        method = "Linear Trend (OLS)"

    bands = [float(sigma * np.sqrt(i + 1) * 1.28) for i in range(horizon)]
    return preds, bands, method


def compute_spend_forecast(
    username: str,
    db: Session,
    horizon: int = 3,
    category: Optional[str] = None,
    exclude_outliers: bool = True,
) -> dict[str, Any]:
    """Compute monthly spend forecast + confidence bands + holdout accuracy + Plotly HTML."""
    horizon = max(1, min(int(horizon or 3), 12))
    user = _get_user(db, username)
    if not user:
        return {"has_data": False, "message": "User not found.", "chart_html": ""}

    q = db.query(Expense.invoice_date, Expense.expense_category, Expense.grand_total).filter(
        Expense.user_id == user.id,
        Expense.invoice_date.isnot(None),
        Expense.grand_total.isnot(None),
    )
    all_cats = sorted(
        {
            r[0]
            for r in db.query(Expense.expense_category)
            .filter(Expense.user_id == user.id, Expense.expense_category.isnot(None))
            .distinct()
            .all()
            if r[0]
        }
    )

    if category and category.strip().lower() not in {"all", ""}:
        q = q.filter(Expense.expense_category == category.strip())

    rows = q.all()
    if not rows:
        return {
            "has_data": False,
            "categories": all_cats,
            "selected_category": category or "all",
            "message": "Not enough dated expenses to generate a forecast yet.",
            "chart_html": "<p style='text-align:center;color:#8B9682;padding:36px 12px;'>Add dated invoices to unlock ML spend forecasting.</p>",
        }

    df = pd.DataFrame(
        [
            {
                "date": r[0],
                "category": r[1] or "General",
                "amount": float(r[2] or 0.0),
            }
            for r in rows
            if float(r[2] or 0.0) > 0
        ]
    )
    if df.empty:
        return {
            "has_data": False,
            "categories": all_cats,
            "selected_category": category or "all",
            "message": "No positive expense totals found for forecasting.",
            "chart_html": "<p style='text-align:center;color:#8B9682;padding:36px 12px;'>No positive expense values found.</p>",
        }

    outliers_removed = 0
    if exclude_outliers and len(df) >= 4:
        keep_mask, outliers_removed = _filter_iqr_outliers(df["amount"].values)
        df = df[keep_mask].copy()

    df["period"] = df["date"].apply(lambda d: date(d.year, d.month, 1))
    monthly = df.groupby("period", as_index=False)["amount"].sum().sort_values("period").reset_index(drop=True)

    y = monthly["amount"].astype(float).values
    periods = list(monthly["period"])

    # Forecast next `horizon` months from the latest observed month
    preds, bands, method = _fit_forecast(y, horizon)
    last_period = periods[-1]
    future_periods = [last_period + relativedelta(months=i) for i in range(1, horizon + 1)]

    # Holdout evaluation on last observed month when enough history exists
    metrics: dict[str, Optional[float]] = {"mae": None, "mape": None}
    if len(y) >= 4:
        holdout_pred, _, _ = _fit_forecast(y[:-1], 1)
        actual_last = float(y[-1])
        mae = abs(actual_last - float(holdout_pred[0]))
        metrics["mae"] = round(mae, 2)
        if actual_last > 0:
            metrics["mape"] = round((mae / actual_last) * 100.0, 1)

    history_out = [
        {"period": p.strftime("%Y-%m"), "label": p.strftime("%b %Y"), "amount": round(float(v), 2)}
        for p, v in zip(periods, y)
    ]
    forecast_out = [
        {
            "period": fp.strftime("%Y-%m"),
            "label": fp.strftime("%b %Y"),
            "predicted": round(float(preds[i]), 2),
            "lower": round(max(0.0, float(preds[i] - bands[i])), 2),
            "upper": round(float(preds[i] + bands[i]), 2),
        }
        for i, fp in enumerate(future_periods)
    ]

    # Build Plotly figure
    hist_labels = [h["label"] for h in history_out]
    hist_vals = [h["amount"] for h in history_out]
    fc_labels = [f["label"] for f in forecast_out]
    fc_vals = [f["predicted"] for f in forecast_out]
    fc_lower = [f["lower"] for f in forecast_out]
    fc_upper = [f["upper"] for f in forecast_out]

    # Anchor forecast line at the last historical point so the curve connects smoothly
    conn_labels = [hist_labels[-1]] + fc_labels
    conn_vals = [hist_vals[-1]] + fc_vals
    conn_lower = [hist_vals[-1]] + fc_lower
    conn_upper = [hist_vals[-1]] + fc_upper

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=conn_labels,
            y=conn_upper,
            mode="lines",
            line=dict(width=0),
            showlegend=False,
            hoverinfo="skip",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=conn_labels,
            y=conn_lower,
            mode="lines",
            line=dict(width=0),
            fill="tonexty",
            fillcolor="rgba(169, 130, 47, 0.16)",
            name="Forecast Band (~80% CI)",
            hoverinfo="skip",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=hist_labels,
            y=hist_vals,
            mode="lines+markers",
            name="Actual Monthly Spend",
            line=dict(color="#20402F", width=3),
            marker=dict(size=7, color="#20402F"),
            hovertemplate="<b>%{x}</b><br>Actual: ₹%{y:,.2f}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=conn_labels,
            y=conn_vals,
            mode="lines+markers",
            name=f"Predicted ({method})",
            line=dict(color="#A9822F", width=2.5, dash="dash"),
            marker=dict(size=8, symbol="diamond", color="#A9822F"),
            hovertemplate="<b>%{x}</b><br>Forecast: ₹%{y:,.2f}<extra></extra>",
        )
    )

    cat_title = f" — {category}" if category and category.lower() != "all" else ""
    fig.update_layout(
        title=f"{horizon}-Month Spend Forecast{cat_title}",
        xaxis_title="Month",
        yaxis_title="Amount (₹)",
        hovermode="x unified",
        margin=dict(t=48, b=20, l=20, r=20),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        plot_bgcolor="#FBFAF2",
        paper_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Work Sans, sans-serif", color="#20301F"),
    )

    avg_predicted = round(float(np.mean(preds)), 2) if len(preds) else 0.0
    total_predicted = round(float(np.sum(preds)), 2) if len(preds) else 0.0

    return {
        "has_data": True,
        "method": method,
        "horizon": horizon,
        "selected_category": category or "all",
        "categories": all_cats,
        "exclude_outliers": exclude_outliers,
        "outliers_removed": outliers_removed,
        "months_analyzed": len(history_out),
        "avg_monthly_forecast": avg_predicted,
        "total_forecast": total_predicted,
        "metrics": metrics,
        "history": history_out,
        "forecast": forecast_out,
        "chart_html": fig.to_html(full_html=False, include_plotlyjs=False),
    }
