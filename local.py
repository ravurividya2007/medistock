from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
items = []

@app.get("/")
def home():
    return render_template("index.html")

@app.get("/dashboard")
def dashboard():
    return render_template("dashboard.html")

@app.route("/api/medicines", methods=["GET", "POST"])
def medicines():
    if request.method == "POST":
        new_id = max((m["id"] for m in items), default=0) + 1
        items.append({**request.get_json(), "id": new_id})
    return jsonify(items)

@app.route("/api/medicines/<int:i>", methods=["PUT", "DELETE"])
def one(i):
    if request.method == "PUT":
        for m in items:
            if m["id"] == i:
                m.update(request.get_json())
    else:
        items[:] = [m for m in items if m["id"] != i]
    return jsonify(items)

if __name__ == "__main__":
    app.run(debug=True)