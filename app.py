import csv
import io
import secrets
import time
from datetime import date, datetime, timezone

import boto3
from apscheduler.schedulers.background import BackgroundScheduler
from flask import (Flask, Response, abort, jsonify, redirect,
                   render_template, request, session, url_for)

app = Flask(__name__)
app.secret_key = "CHANGE-ME"

ADMIN_USER = "admin"
ADMIN_PASS = "CHANGE-ME"

REGION = "ap-southeast-2"
ARN = "arn:aws:sns:ap-southeast-2:640906382412:medistock-alerts"
SUPPLIER_ARN = "arn:aws:sns:ap-southeast-2:640906382412:medistock-supplier"
# Link used inside approval emails
BASE_URL = "https://16.179.200.194:5000"

dynamodb = boto3.resource("dynamodb", region_name=REGION)
table = dynamodb.Table("Medicines")
orders_table = dynamodb.Table("Orders")
sns = boto3.client("sns", region_name=REGION)


# ---------- Helpers ----------
def clean(m):
    for k in ("id", "quantity", "reorder"):
        m[k] = int(m[k])
    return m


def scan_all(tbl):
    response = tbl.scan()
    items = response["Items"]
    while "LastEvaluatedKey" in response:
        response = tbl.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
        items += response["Items"]
    return items


def fetch_items():
    items = [clean(m) for m in scan_all(table)]
    items.sort(key=lambda m: m["name"].lower())
    return items


def fetch_orders():
    orders = scan_all(orders_table)
    orders.sort(key=lambda o: o["created"], reverse=True)
    return orders


def notify(subject, message, topic=ARN):
    try:
        sns.publish(TopicArn=topic, Subject=subject[:99], Message=message)
        return True
    except Exception:
        app.logger.exception("Could not send email")
        return False


def alert(m):
    if m["quantity"] <= m["reorder"]:
        notify("MediStock low stock",
               f"{m['name']} ({m['batch']}): {m['quantity']} left")


def days_left(m):
    return (date.fromisoformat(m["expiry"]) - date.today()).days


# ---------- Monthly report ----------
def build_report():
    items = fetch_items()
    low = [m for m in items if m["quantity"] <= m["reorder"]]
    expiring = [m for m in items if 0 <= days_left(m) <= 90]
    expired = [m for m in items if days_left(m) < 0]
    lines = [
        f"MediStock report - {date.today():%d %b %Y}",
        "",
        f"Medicines: {len(items)}",
        f"Total units: {sum(m['quantity'] for m in items)}",
        f"Low or out of stock: {len(low)}",
        f"Expiring within 90 days: {len(expiring)}",
        f"Expired: {len(expired)}",
        "",
    ]
    if low:
        lines.append("LOW STOCK")
        lines += [f"- {m['name']} ({m['batch']}): {m['quantity']} left, "
                  f"reorder level {m['reorder']}" for m in low]
        lines.append("")
    if expiring:
        lines.append("EXPIRING SOON")
        lines += [f"- {m['name']} ({m['batch']}): {m['expiry']}"
                  for m in expiring]
        lines.append("")
    if expired:
        lines.append("EXPIRED")
        lines += [f"- {m['name']} ({m['batch']}): {m['expiry']}"
                  for m in expired]
    return "\n".join(lines)


def send_report():
    return notify("MediStock monthly report", build_report())


# ---------- Reorder with email approval ----------
def create_order_request():
    low = [m for m in fetch_items() if m["quantity"] <= m["reorder"]]
    if not low:
        return "none"
    if any(o["status"] == "pending" for o in fetch_orders()):
        return "pending"
    token = secrets.token_urlsafe(24)
    lines = [{"name": m["name"], "batch": m["batch"],
              "qty": max(1, m["reorder"] * 2 - m["quantity"])} for m in low]
    orders_table.put_item(Item={
        "token": token,
        "status": "pending",
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": lines,
    })
    body = ["These medicines are low on stock. Proposed order:", ""]
    body += [f"- {x['name']} ({x['batch']}): order {x['qty']} units"
             for x in lines]
    body += ["", "Nothing is ordered until you approve.",
             f"Review and approve or reject here: {BASE_URL}/order/{token}"]
    notify("MediStock: approve reorder", "\n".join(body))
    return "sent"


def place_order(order):
    lines = [f"- {x['name']} ({x['batch']}): {x['qty']} units"
             for x in order["items"]]
    text = "\n".join(lines)
    sent = notify("Medicine purchase order",
                  "Please supply these medicines:\n\n" + text,
                  SUPPLIER_ARN)
    if sent:
        notify("MediStock: order placed",
               "Order sent to the supplier:\n\n" + text)
    else:
        notify("MediStock: supplier email failed",
               "Please send this order yourself:\n\n" + text)


# ---------- Login ----------
@app.before_request
def require_login():
    if request.endpoint in ("login", "static", "order_page"):
        return None
    if not session.get("user"):
        if request.path.startswith("/api/"):
            abort(401)
        return redirect(url_for("login"))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        user = request.form.get("username")
        password = request.form.get("password")
        if user == ADMIN_USER and password == ADMIN_PASS:
            session["user"] = user
            return redirect(url_for("dashboard"))
        error = "Wrong username or password"
    return render_template("login.html", error=error)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- Pages ----------
@app.get("/")
def home():
    return render_template("index.html")


@app.get("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.get("/add")
def add_page():
    return render_template("add.html")


@app.get("/alerts")
def alerts_page():
    return render_template("alerts.html")


@app.get("/orders")
def orders_list():
    return render_template("orders.html", orders=fetch_orders())


@app.route("/order/<token>", methods=["GET", "POST"])
def order_page(token):
    order = orders_table.get_item(Key={"token": token}).get("Item")
    if not order:
        abort(404)
    if request.method == "POST" and order["status"] == "pending":
        if request.form.get("action") == "approve":
            order["status"] = "ordered"
            orders_table.put_item(Item=order)
            place_order(order)
        else:
            order["status"] = "rejected"
            orders_table.put_item(Item=order)
        return redirect(url_for("order_page", token=token))
    return render_template("order_confirm.html", order=order)


@app.get("/export")
def export_csv():
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "Barcode", "Batch", "Quantity",
                     "Reorder level", "Expiry"])
    for m in fetch_items():
        writer.writerow([m["name"], m.get("barcode", ""), m["batch"],
                         m["quantity"], m["reorder"], m["expiry"]])
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=medistock.csv"},
    )


# ---------- API ----------
@app.get("/api/medicines")
def get_all():
    return jsonify(fetch_items())


@app.post("/api/medicines")
def add():
    d = request.get_json(silent=True) or {}
    try:
        m = {
            "id": time.time_ns() // 1000000,
            "name": str(d["name"]).strip(),
            "barcode": str(d.get("barcode", "")).strip(),
            "batch": str(d["batch"]).strip(),
            "quantity": int(d["quantity"]),
            "reorder": int(d["reorder"]),
            "expiry": date.fromisoformat(d["expiry"]).isoformat(),
        }
    except (KeyError, TypeError, ValueError):
        abort(400)
    if not m["name"] or not m["batch"]:
        abort(400)
    if m["quantity"] < 0 or m["reorder"] < 0:
        abort(400)
    table.put_item(Item=m)
    alert(m)
    return jsonify(m), 201


@app.put("/api/medicines/<int:i>")
def update(i):
    d = request.get_json(silent=True) or {}
    try:
        q = int(d["quantity"])
    except (KeyError, TypeError, ValueError):
        abort(400)
    if q < 0:
        abort(400)
    result = table.update_item(
        Key={"id": i},
        UpdateExpression="SET quantity = :q",
        ExpressionAttributeValues={":q": q},
        ReturnValues="ALL_NEW",
    )
    m = clean(result["Attributes"])
    alert(m)
    return jsonify(m)


@app.delete("/api/medicines/<int:i>")
def delete(i):
    table.delete_item(Key={"id": i})
    return jsonify(deleted=i)


@app.post("/api/orders/request")
def api_order_request():
    return jsonify(status=create_order_request())


@app.post("/api/report/send")
def api_report_send():
    return jsonify(sent=send_report())


# ---------- Scheduler ----------
def start_scheduler():
    sched = BackgroundScheduler(timezone="Asia/Kolkata")
    sched.add_job(send_report, "cron", day=1, hour=9, id="monthly_report")
    sched.add_job(create_order_request, "cron", hour=9, minute=30,
                  id="daily_reorder_check")
    sched.start()


if __name__ == "__main__":
    app.run(debug=False)
else:
    start_scheduler()