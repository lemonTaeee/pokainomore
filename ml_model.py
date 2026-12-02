from collections import defaultdict
from datetime import datetime, timedelta
import math

import numpy as np
from sklearn.linear_model import LinearRegression


def predict_pokai_ml(
    transactions,
    total_budget,
    remaining_balance,
    now,
    total_days_in_month,
    days_left_in_month,
):
    """
    Trains a scikit-learn LinearRegression model on the student's daily
    balance trajectory to predict the exact Pokai (zero-balance) date.
    """
    expense_txs = [t for t in transactions if t.transaction_type != "Income"]

    # 1. Guard: Already out of funds
    if remaining_balance <= 0:
        total_spent = sum(t.amount for t in expense_txs)
        return {
            "days_until_pokai": 0,
            "pokai_date_str": "Already Pokai!",
            "pokai_status": "danger",
            "avg_daily_spend": round(total_spent, 2),
        }

    # 2. Guard: No expenses recorded yet
    if not expense_txs:
        return {
            "days_until_pokai": days_left_in_month,
            "pokai_date_str": "Safe for now",
            "pokai_status": "safe",
            "avg_daily_spend": 0.0,
        }

    # 3. Parse transaction dates and determine active tracking window
    parsed_txs = []
    for tx in transactions:
        try:
            tx_date = datetime.strptime(
                tx.created_at, "%Y-%m-%d %H:%M:%S"
            ).date()
        except Exception:
            tx_date = now.date()
        change = tx.amount if tx.transaction_type == "Income" else -tx.amount
        parsed_txs.append((tx_date, change))

    first_tx_date = min(d for d, _ in parsed_txs)
    active_days = max(1, (now.date() - first_tx_date).days + 1)

    # 4. Aggregate net cash-flow per active day index (1 .. active_days)
    daily_net = defaultdict(float)
    for tx_date, change in parsed_txs:
        day_idx = max(1, (tx_date - first_tx_date).days + 1)
        daily_net[day_idx] += change

    # 5. Build time-series arrays: Day 0 = initial budget, Day 1..N = daily balances
    day_indices = [0]
    balance_history = [float(total_budget)]
    running_bal = float(total_budget)

    for d in range(1, active_days + 1):
        running_bal += daily_net[d]
        day_indices.append(d)
        balance_history.append(running_bal)

    # 6. Reshape into 2D feature matrix X and 1D target vector y for scikit-learn
    X = np.array(day_indices, dtype=float).reshape(-1, 1)
    y = np.array(balance_history, dtype=float)

    # 7. Fit Ordinary Least Squares Linear Regression model
    lr_model = LinearRegression()
    lr_model.fit(X, y)

    slope = float(lr_model.coef_[0])        # Daily rate of balance change (RM/day)
    intercept = float(lr_model.intercept_)  # Fitted starting balance (RM)

    # 8. If slope >= 0 (income exceeds expenses), balance is not depleting
    if slope >= 0:
        total_spent = sum(t.amount for t in expense_txs)
        return {
            "days_until_pokai": days_left_in_month,
            "pokai_date_str": "Safe for now",
            "pokai_status": "safe",
            "avg_daily_spend": round(total_spent / active_days, 2),
        }

    # 9. Solve fitted linear equation (0 = slope * x_zero + intercept) for zero-balance day
    avg_daily_burn = abs(slope)
    x_zero = -intercept / slope
    days_until_pokai = max(1, math.ceil(x_zero - active_days))

    if days_until_pokai > (total_days_in_month - now.day):
        pokai_date_str = f"Safe (Beyond {now.strftime('%b')} {total_days_in_month})"
        pokai_status = "safe"
    else:
        pokai_dt = now + timedelta(days=days_until_pokai)
        pokai_date_str = pokai_dt.strftime("%Y-%m-%d")
        pokai_status = "danger" if days_until_pokai <= 2 else "warning"

    return {
        "days_until_pokai": days_until_pokai,
        "pokai_date_str": pokai_date_str,
        "pokai_status": pokai_status,
        "avg_daily_spend": round(avg_daily_burn, 2),
    }