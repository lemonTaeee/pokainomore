import calendar
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math
import os

from flask import (
    Flask,
    Response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
import numpy as np
from sklearn.linear_model import LinearRegression
from sqlalchemy.engine.url import make_url
from werkzeug.security import check_password_hash, generate_password_hash

# ----------------------------------------------------------------------
# MALAYSIA TIMEZONE
# ----------------------------------------------------------------------
MYT = timezone(timedelta(hours=8))


# ----------------------------------------------------------------------
# FLASK APPLICATION CONFIGURATION
# ----------------------------------------------------------------------
app = Flask(__name__)


# ----------------------------------------------------------------------
# DATABASE CONFIGURATION & ENGINE OPTIONS
# ----------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is not set.")

# Force IPv4 Pooler host to use port 6543 if set to 5432
if "pooler.supabase.com:5432" in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace(
        "pooler.supabase.com:5432", "pooler.supabase.com:6543"
    )

# Ensure SQLAlchemy uses the psycopg2 driver
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgres://", "postgresql+psycopg2://", 1
    )
elif DATABASE_URL.startswith(
    "postgresql://"
) and not DATABASE_URL.startswith("postgresql+"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgresql://", "postgresql+psycopg2://", 1
    )

# Ensure SSL mode is explicitly required
if "sslmode=" not in DATABASE_URL:
    separator = "&" if "?" in DATABASE_URL else "?"
    DATABASE_URL += f"{separator}sslmode=require"

# Display database connection details without exposing credentials
try:
    db_url = make_url(DATABASE_URL)
    print(
        "Database target: "
        f"host={db_url.host}, "
        f"port={db_url.port}, "
        f"username={db_url.username}, "
        f"database={db_url.database}",
        flush=True,
    )
except Exception as e:
    print(f"Database URL parsing note: {e}", flush=True)

# Configure SQLAlchemy
app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = (
    os.environ.get("SECRET_KEY") or os.urandom(24).hex()
)

# Re-verify DB connections and recycle idle connections to avoid timeout drops
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 300,
    "pool_timeout": 30,
}

db = SQLAlchemy(app)


# ----------------------------------------------------------------------
# DATABASE MODELS
# ----------------------------------------------------------------------
class Student(db.Model):
    __tablename__ = "student"

    student_id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(256), nullable=False)

    transactions = db.relationship(
        "Transaction", backref="student", lazy=True, cascade="all, delete-orphan"
    )

    budgets = db.relationship(
        "Budget", backref="student", lazy=True, cascade="all, delete-orphan"
    )


class Transaction(db.Model):
    __tablename__ = "transaction"

    transaction_id = db.Column(db.Integer, primary_key=True)

    student_id = db.Column(
        db.Integer, db.ForeignKey("student.student_id"), nullable=False
    )

    amount = db.Column(db.Float, nullable=False)
    description = db.Column(db.String(200), nullable=True)

    transaction_type = db.Column(db.String(50), default="Expense")

    created_at = db.Column(
        db.String(50),
        default=lambda: datetime.now(MYT).strftime("%Y-%m-%d %H:%M:%S"),
    )


class Budget(db.Model):
    __tablename__ = "budget"

    budget_id = db.Column(db.Integer, primary_key=True)

    student_id = db.Column(
        db.Integer, db.ForeignKey("student.student_id"), nullable=False
    )

    total_budget = db.Column(db.Float, nullable=False, default=500.0)

    month = db.Column(
        db.String(20),
        default=lambda: datetime.now(MYT).strftime("%B %Y"),
    )


# ----------------------------------------------------------------------
# HELPER FUNCTIONS & MACHINE LEARNING PREDICTION ENGINE
# ----------------------------------------------------------------------
def get_current_student():
    """Retrieves current logged in student from session."""
    student_id = session.get("student_id")
    if not student_id:
        return None
    return Student.query.get(student_id)


def predict_pokai_ml(
    transactions, total_budget, remaining_balance, now, total_days_in_month, days_left_in_month
):
    """
    Trains a scikit-learn LinearRegression model on the student's daily
    balance trajectory to predict the exact Pokai (zero-balance) date.
    """
    expense_txs = [t for t in transactions if t.transaction_type != "Income"]

    # Case 1: Already out of funds
    if remaining_balance <= 0:
        total_spent = sum(t.amount for t in expense_txs)
        return {
            "days_until_pokai": 0,
            "pokai_date_str": "Already Pokai!",
            "pokai_status": "danger",
            "avg_daily_spend": round(total_spent, 2),
        }

    # Case 2: No expenses recorded yet
    if not expense_txs:
        return {
            "days_until_pokai": days_left_in_month,
            "pokai_date_str": "Safe for now",
            "pokai_status": "safe",
            "avg_daily_spend": 0.0,
        }

    # Parse transaction dates and determine active tracking window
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

    # Aggregate net cash-flow per active day index (1 .. active_days)
    daily_net = defaultdict(float)
    for tx_date, change in parsed_txs:
        day_idx = max(1, (tx_date - first_tx_date).days + 1)
        daily_net[day_idx] += change

    # Build time-series arrays: Day 0 = initial budget, Day 1..N = daily balances
    day_indices = [0]
    balance_history = [float(total_budget)]
    running_bal = float(total_budget)

    for d in range(1, active_days + 1):
        running_bal += daily_net[d]
        day_indices.append(d)
        balance_history.append(running_bal)

    # Reshape into 2D feature matrix X and 1D target vector y for scikit-learn
    X = np.array(day_indices, dtype=float).reshape(-1, 1)
    y = np.array(balance_history, dtype=float)

    # Fit Ordinary Least Squares Linear Regression model
    lr_model = LinearRegression()
    lr_model.fit(X, y)

    slope = float(lr_model.coef_[0])          # Daily rate of balance change (RM/day)
    intercept = float(lr_model.intercept_)    # Fitted starting balance (RM)

    # If slope >= 0 (income exceeds expenses), balance is not depleting
    if slope >= 0:
        total_spent = sum(t.amount for t in expense_txs)
        return {
            "days_until_pokai": days_left_in_month,
            "pokai_date_str": "Safe for now",
            "pokai_status": "safe",
            "avg_daily_spend": round(total_spent / active_days, 2),
        }

    # Solve fitted linear equation (0 = slope * x_zero + intercept) for zero-balance day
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


# ----------------------------------------------------------------------
# AUTHENTICATION ROUTES
# ----------------------------------------------------------------------
@app.route("/")
@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("student_id"):
        return redirect(url_for("show_dashboard"))

    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        student = Student.query.filter_by(username=username).first()

        if student and check_password_hash(student.password, password):
            session["student_id"] = student.student_id
            return redirect(url_for("show_dashboard"))
        else:
            return render_template(
                "login.html", error="Invalid username or password."
            )

    return render_template("login.html")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        confirm_password = request.form.get("confirm_password")

        if password != confirm_password:
            return render_template(
                "signup.html", error="Passwords do not match."
            )

        existing_user = Student.query.filter_by(username=username).first()

        if existing_user:
            return render_template(
                "signup.html", error="Username already taken."
            )

        hashed_password = generate_password_hash(password, method="scrypt")

        new_student = Student(username=username, password=hashed_password)

        db.session.add(new_student)
        db.session.commit()

        default_budget = Budget(
            student_id=new_student.student_id, total_budget=500.00
        )

        db.session.add(default_budget)
        db.session.commit()

        return redirect(url_for("login"))

    return render_template("signup.html")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        new_password = request.form.get("new_password") or request.form.get(
            "password", ""
        )
        confirm_password = request.form.get("confirm_password")

        if confirm_password is not None and new_password != confirm_password:
            return render_template(
                "forgot_password.html", error="Passwords do not match."
            )

        student = Student.query.filter_by(username=username).first()

        if not student:
            return render_template(
                "forgot_password.html", error="Username not found."
            )

        student.password = generate_password_hash(
            new_password, method="scrypt"
        )
        db.session.commit()

        return redirect(url_for("login"))

    return render_template("forgot_password.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ----------------------------------------------------------------------
# BUDGET & DASHBOARD ROUTES (CLEAN SESSION-BASED URLS)
# ----------------------------------------------------------------------
@app.route("/set-budget", methods=["POST"])
def set_budget():
    student = get_current_student()
    if not student:
        return redirect(url_for("login"))

    student_id = student.student_id

    try:
        new_amount = float(request.form.get("total_budget", 500.0))
    except (TypeError, ValueError):
        new_amount = 500.0

    student_budget = Budget.query.filter_by(student_id=student_id).first()

    if student_budget:
        student_budget.total_budget = new_amount
    else:
        student_budget = Budget(
            student_id=student_id, total_budget=new_amount
        )
        db.session.add(student_budget)

    db.session.commit()
    return redirect(url_for("show_dashboard"))


@app.route("/dashboard")
def show_dashboard():
    student = get_current_student()
    if not student:
        return redirect(url_for("login"))

    student_id = student.student_id
    now = datetime.now(MYT)

    student_budget = Budget.query.filter_by(student_id=student_id).first()
    total_budget = (
        student_budget.total_budget if student_budget else 500.00
    )

    current_month_str = now.strftime("%Y-%m")

    all_transactions = (
        Transaction.query.filter_by(student_id=student_id)
        .order_by(Transaction.created_at.asc())
        .all()
    )

    transactions = [
        t
        for t in all_transactions
        if t.created_at and t.created_at.startswith(current_month_str)
    ]

    total_spent = sum(
        t.amount for t in transactions if t.transaction_type != "Income"
    )

    total_income = sum(
        t.amount for t in transactions if t.transaction_type == "Income"
    )

    effective_budget = total_budget + total_income
    remaining_balance = effective_budget - total_spent

    budget_left_pct = (
        max(0, min(100, round((remaining_balance / effective_budget) * 100)))
        if effective_budget > 0
        else 0
    )

    sorted_txs = []
    for tx in transactions:
        try:
            tx_dt = datetime.strptime(tx.created_at, "%Y-%m-%d %H:%M:%S")
        except Exception:
            tx_dt = now

        change = (
            tx.amount if tx.transaction_type == "Income" else -tx.amount
        )
        sorted_txs.append((tx_dt, change))

    sorted_txs.sort(key=lambda item: item[0])

    daily_balances = {}
    running_balance = total_budget

    for tx_dt, change in sorted_txs:
        running_balance += change
        date_label = tx_dt.strftime("%b %d")
        daily_balances[date_label] = round(running_balance, 2)

    chart_labels = [f"{now.strftime('%b')} 01"]
    chart_values = [total_budget]

    for label, val in daily_balances.items():
        if label == chart_labels[0]:
            chart_values[0] = val
        else:
            chart_labels.append(label)
            chart_values.append(val)

    _, total_days_in_month = calendar.monthrange(now.year, now.month)
    days_passed = now.day
    days_left_in_month = max(1, total_days_in_month - days_passed + 1)

    recommended_daily_limit = (
        max(0.0, remaining_balance / days_left_in_month)
        if remaining_balance > 0
        else 0.0
    )

    # Run scikit-learn Linear Regression prediction
    ml_result = predict_pokai_ml(
        transactions=transactions,
        total_budget=total_budget,
        remaining_balance=remaining_balance,
        now=now,
        total_days_in_month=total_days_in_month,
        days_left_in_month=days_left_in_month,
    )

    highest_expense = None
    lowest_expense = None
    top_category = None

    expense_txs = [t for t in transactions if t.transaction_type != "Income"]

    if expense_txs:
        sorted_by_amount = sorted(
            expense_txs, key=lambda t: t.amount, reverse=True
        )

        highest_expense = {
            "title": (
                sorted_by_amount[0].description
                or sorted_by_amount[0].transaction_type
            ),
            "amount": float(sorted_by_amount[0].amount),
        }

        lowest_expense = {
            "title": (
                sorted_by_amount[-1].description
                or sorted_by_amount[-1].transaction_type
            ),
            "amount": float(sorted_by_amount[-1].amount),
        }

        category_totals = defaultdict(float)
        for t in expense_txs:
            cat_name = t.transaction_type or t.description or "General"
            category_totals[cat_name] += float(t.amount)

        if category_totals and total_spent > 0:
            top_cat_name = max(category_totals, key=category_totals.get)
            top_cat_amount = category_totals[top_cat_name]
            top_cat_percentage = (top_cat_amount / total_spent) * 100

            top_category = {
                "name": top_cat_name,
                "amount": top_cat_amount,
                "percentage": top_cat_percentage,
            }

    prediction_data = {
        "student_name": student.username,
        "total_budget": total_budget,
        "total_income": total_income,
        "current_spent": total_spent,
        "remaining_budget": remaining_balance,
        "budget_left_pct": budget_left_pct,
        "pokai_date": ml_result["pokai_date_str"],
        "pokai_status": ml_result["pokai_status"],
        "days_left": ml_result["days_until_pokai"],
        "recommended_daily_limit": round(recommended_daily_limit, 2),
        "chart_labels": chart_labels,
        "chart_values": chart_values,
        "current_month_name": now.strftime("%B %Y"),
        "highest_expense": highest_expense,
        "lowest_expense": lowest_expense,
        "top_category": top_category,
        "days_left_in_month": days_left_in_month,
        "avg_daily_spend": ml_result["avg_daily_spend"],
    }

    return render_template(
        "dashboard.html",
        data=prediction_data,
        student=student,
        student_id=student_id,
        active_page="dashboard",
    )


# ----------------------------------------------------------------------
# HISTORY & EXPORT ROUTES
# ----------------------------------------------------------------------
@app.route("/history")
def show_history():
    student = get_current_student()
    if not student:
        return redirect(url_for("login"))

    student_id = student.student_id
    flow_type = request.args.get("flow_type", "").strip()
    category = request.args.get("category", "").strip()
    search_query = request.args.get("search", "").strip()

    query = Transaction.query.filter_by(student_id=student_id)

    if flow_type == "Income":
        query = query.filter(Transaction.transaction_type == "Income")
    elif flow_type == "Expense":
        query = query.filter(Transaction.transaction_type != "Income")

    if category and category != "All":
        query = query.filter(Transaction.transaction_type == category)

    if search_query:
        query = query.filter(
            Transaction.description.ilike(f"%{search_query}%")
        )

    tx_list = query.order_by(Transaction.created_at.desc()).all()

    return render_template(
        "history.html",
        transactions=tx_list,
        student_id=student_id,
        student=student,
        active_page="history",
        selected_flow=flow_type,
        selected_category=category,
        search_query=search_query,
    )


@app.route("/export-csv")
def export_csv():
    student = get_current_student()
    if not student:
        return redirect(url_for("login"))

    student_id = student.student_id
    transactions = (
        Transaction.query.filter_by(student_id=student_id)
        .order_by(Transaction.created_at.desc())
        .all()
    )

    def generate_csv():
        yield "Date & Time,Flow Type,Category,Description,Amount (RM)\n"
        for t in transactions:
            t_type = (
                "Income" if t.transaction_type == "Income" else "Expense"
            )
            category = (
                t.transaction_type
                if t.transaction_type != "Income"
                else "Income / Allowance"
            )
            desc = (t.description or "").replace('"', '""')
            date_str = t.created_at or ""
            yield f'"{date_str}","{t_type}","{category}","{desc}","{t.amount:.2f}"\n'

    filename = f"PokaiNoMore_Transactions_{student.username}.csv"

    return Response(
        generate_csv(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ----------------------------------------------------------------------
# TRANSACTION CREATION ROUTE
# ----------------------------------------------------------------------
@app.route("/add-transaction", methods=["GET", "POST"])
def add_transaction():
    student = get_current_student()
    if not student:
        return redirect(url_for("login"))

    student_id = student.student_id

    if request.method == "POST":
        amount = float(request.form.get("amount", 0))
        description = request.form.get("description")
        flow_type = request.form.get("flow_type", "Expense")

        transaction_type = (
            "Income"
            if flow_type == "Income"
            else request.form.get("transaction_type", "General")
        )

        new_tx = Transaction(
            student_id=student_id,
            amount=amount,
            description=description,
            transaction_type=transaction_type,
        )

        db.session.add(new_tx)
        db.session.commit()

        return redirect(url_for("show_dashboard"))

    now = datetime.now(MYT)
    _, total_days_in_month = calendar.monthrange(now.year, now.month)
    days_passed = now.day
    days_left_in_month = max(1, total_days_in_month - days_passed + 1)

    student_budget = Budget.query.filter_by(student_id=student_id).first()
    total_budget = (
        student_budget.total_budget if student_budget else 500.00
    )

    current_month_str = now.strftime("%Y-%m")
    all_transactions = Transaction.query.filter_by(
        student_id=student_id
    ).all()

    transactions = [
        t
        for t in all_transactions
        if t.created_at and t.created_at.startswith(current_month_str)
    ]

    total_spent = sum(
        t.amount for t in transactions if t.transaction_type != "Income"
    )
    total_income = sum(
        t.amount for t in transactions if t.transaction_type == "Income"
    )

    remaining_balance = (total_budget + total_income) - total_spent

    ml_result = predict_pokai_ml(
        transactions=transactions,
        total_budget=total_budget,
        remaining_balance=remaining_balance,
        now=now,
        total_days_in_month=total_days_in_month,
        days_left_in_month=days_left_in_month,
    )

    transaction_data = {
        "remaining_budget": round(remaining_balance, 2),
        "days_left_in_month": days_left_in_month,
        "avg_daily_spend": ml_result["avg_daily_spend"],
        "days_left": ml_result["days_until_pokai"],
    }

    return render_template(
        "add_transaction.html",
        student=student,
        student_id=student_id,
        active_page="add_transaction",
        data=transaction_data,
        remaining_budget=transaction_data["remaining_budget"],
        days_left_in_month=transaction_data["days_left_in_month"],
        avg_daily_spend=transaction_data["avg_daily_spend"],
        days_left=transaction_data["days_left"],
    )


# ----------------------------------------------------------------------
# LEGACY REDIRECT HANDLERS (URL Clean-up)
# ----------------------------------------------------------------------
@app.route("/dashboard/<int:student_id>")
def legacy_dashboard(student_id):
    session["student_id"] = student_id
    return redirect(url_for("show_dashboard"))


@app.route("/add-transaction/<int:student_id>", methods=["GET", "POST"])
def legacy_add_transaction(student_id):
    session["student_id"] = student_id
    if request.method == "POST":
        return add_transaction()
    return redirect(url_for("add_transaction"))


@app.route("/history/<int:student_id>")
def legacy_history(student_id):
    session["student_id"] = student_id
    return redirect(url_for("show_history", **request.args))


@app.route("/set-budget/<int:student_id>", methods=["POST"])
def legacy_set_budget(student_id):
    session["student_id"] = student_id
    return set_budget()


@app.route("/export-csv/<int:student_id>")
def legacy_export_csv(student_id):
    session["student_id"] = student_id
    return redirect(url_for("export_csv"))


# ----------------------------------------------------------------------
# DATABASE INITIALIZATION
# ----------------------------------------------------------------------
with app.app_context():
    try:
        db.create_all()
        print("--> Database synchronized successfully!", flush=True)
    except Exception as e:
        print(f"--> Database Notice: {e}", flush=True)


# ----------------------------------------------------------------------
# RUN APPLICATION
# ----------------------------------------------------------------------
if __name__ == "__main__":
    app.run(debug=True, port=5000)