"""Attendance website: a rotating QR code plus a GPS check against the classroom.

Run:  python app.py
"""
import csv
import hashlib
import hmac
import io
import math
import os
import re
import secrets
import sqlite3
import time
import zipfile
from datetime import datetime
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

import segno
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

HERE = Path(__file__).resolve().parent
QR_SECONDS = 15          # the QR code changes this often
TICKET_SECONDS = 300     # time a student has to finish the page after scanning
MIN_RANGE_M, MAX_RANGE_M = 10, 10000
MAX_ACCURACY_M = 50      # a GPS fix vaguer than this is refused (see accuracy_limit)
MIN_PASSWORD = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS teacher(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
  pw TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS room(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, lat REAL NOT NULL, lng REAL NOT NULL,
  radius INTEGER NOT NULL, created_by INTEGER REFERENCES teacher(id));
CREATE TABLE IF NOT EXISTS batch(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_by INTEGER REFERENCES teacher(id));
CREATE TABLE IF NOT EXISTS student(
  id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
  roll TEXT NOT NULL, name TEXT NOT NULL, dept TEXT NOT NULL, section TEXT NOT NULL,
  UNIQUE(batch_id, roll));
CREATE TABLE IF NOT EXISTS klass(
  id INTEGER PRIMARY KEY, teacher_id INTEGER NOT NULL REFERENCES teacher(id),
  batch_id INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
  subject TEXT NOT NULL, dept TEXT NOT NULL, section TEXT NOT NULL,
  room_name TEXT NOT NULL, lat REAL NOT NULL, lng REAL NOT NULL, radius INTEGER NOT NULL,
  opened_at INTEGER NOT NULL, closes_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS mark(
  id INTEGER PRIMARY KEY, klass_id INTEGER NOT NULL REFERENCES klass(id) ON DELETE CASCADE,
  student_id INTEGER NOT NULL REFERENCES student(id) ON DELETE CASCADE,
  device TEXT, distance INTEGER, accuracy INTEGER, flag TEXT NOT NULL DEFAULT '',
  marked_at INTEGER NOT NULL, UNIQUE(klass_id, student_id), UNIQUE(klass_id, device));
"""


def distance_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return 2 * 6371000 * math.asin(min(1, math.sqrt(a)))


def accuracy_limit(radius):
    """Worst GPS error accepted. A wide range can live with a vaguer fix."""
    return max(MAX_ACCURACY_M, radius / 4)


def csv_safe(value):
    """Stop Excel from running a cell that starts like a formula."""
    s = str(value)
    return "'" + s if s[:1] in "=+-@\t\r" and s else s


def text_rows(text):
    """Rows from comma separated text or an Excel paste (tabs)."""
    return csv.reader(io.StringIO(text), delimiter="\t" if "\t" in text else ",")


def excel_rows(data):
    """Rows from the first sheet of an .xlsx file. Raises ValueError if it cannot be read."""
    from openpyxl import load_workbook

    def cell(v):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return "" if v is None else str(v)

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > 50 * 1024 * 1024:
                raise ValueError("too large")
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return [[cell(v) for v in row] for row in book.worksheets[0].iter_rows(max_col=4, values_only=True)]
    except Exception as e:      # openpyxl raises many different errors for damaged files
        raise ValueError("unreadable Excel file") from e


def parse_students(table):
    """Good rows of roll, name, dept, section, and the line numbers of bad ones."""
    rows, errors = [], []
    for n, row in enumerate(table, 1):
        cells = [" ".join(c.split()) for c in row]
        if not any(cells):
            continue
        if n == 1 and cells[0].lower().startswith("roll"):
            continue
        cells = cells[:4]
        if len(cells) < 4 or not all(cells) or max(map(len, cells)) > 80:
            errors.append(n)
            continue
        rows.append((cells[0].upper(), cells[1], cells[2].upper(), cells[3].upper()))
    return rows, errors


def create_app(data_dir=None):
    data = Path(data_dir or os.environ.get("DATA_DIR") or HERE / "data")
    data.mkdir(parents=True, exist_ok=True)
    db_path = data / "attendance.db"

    def saved_secret(name, make):
        path = data / name
        if not path.exists():
            path.write_text(make())
            try:
                path.chmod(0o600)
            except OSError:
                pass
        return path.read_text().strip()

    app = Flask(__name__)
    base_url = os.environ.get("BASE_URL", "").rstrip("/")
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or saved_secret("secret.key", lambda: secrets.token_hex(32)),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=base_url.startswith("https://"),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0)
    tz = ZoneInfo(os.environ.get("APP_TZ", "Asia/Kolkata"))
    setup_code = saved_secret("setup_code.txt", lambda: secrets.token_hex(4))
    app.config["SETUP_CODE"] = setup_code
    tickets = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="student-ticket")
    failures = {}
    dummy_hash = generate_password_hash(secrets.token_hex(8))

    with sqlite3.connect(db_path) as con:
        con.executescript(SCHEMA)
    con.close()

    # ---------- helpers ----------
    def db():
        if "db" not in g:
            g.db = sqlite3.connect(db_path, timeout=15)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys=ON")
        return g.db

    def rows(sql, *args):
        return db().execute(sql, args).fetchall()

    def one(sql, *args):
        return db().execute(sql, args).fetchone()

    def run(sql, *args):
        with db():
            return db().execute(sql, args)

    @app.teardown_appcontext
    def close_db(_):
        con = g.pop("db", None)
        if con:
            con.close()

    def local(ts, fmt="%d %b %Y, %I:%M %p"):
        return datetime.fromtimestamp(ts, tz).strftime(fmt)

    app.jinja_env.filters["local"] = local

    @app.before_request
    def load_user():
        g.user = one("SELECT * FROM teacher WHERE id=?", session["uid"]) if "uid" in session else None
        # The student POST is protected by its signed ticket instead.
        if request.method == "POST" and request.endpoint != "student_mark":
            sent = request.form.get("csrf", "")
            if not hmac.compare_digest(sent.encode(), session.get("csrf", "-").encode()):
                abort(400, "This page was open too long. Go back, refresh and try again.")

    @app.context_processor
    def inject():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return {"user": g.get("user"), "csrf": session["csrf"]}

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "geolocation=(self), camera=(), microphone=()"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(e):
        return render_template("message.html", title="That did not work", text=e.description), e.code

    def teacher_only(view):
        @wraps(view)
        def wrapped(*a, **k):
            if not g.user:
                return redirect(url_for("login"))
            return view(*a, **k)
        return wrapped

    def field(name, limit=80):
        value = " ".join(request.form.get(name, "").split())
        if len(value) > limit:
            abort(400, f"The {name} is too long.")
        return value

    def number(raw, low, high):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if low <= value <= high else None

    def owned(row):
        if not row:
            abort(404)
        if not (g.user["is_admin"] or row["created_by"] == g.user["id"]):
            abort(403, "Only the teacher who created this, or the admin, can remove it.")
        return row

    # ---------- accounts ----------
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if one("SELECT 1 FROM teacher"):
            return redirect(url_for("login"))
        if request.method == "POST":
            name, pw = field("name"), request.form.get("password", "")
            if throttled("setup"):
                flash("Too many wrong tries. Wait 15 minutes.")
            elif not hmac.compare_digest(field("code").encode(), setup_code.encode()):
                failed("setup")
                flash("The setup code is wrong. It is in data/setup_code.txt.")
            elif not name or len(pw) < MIN_PASSWORD:
                flash(f"Enter a name and a password of at least {MIN_PASSWORD} characters.")
            else:
                cur = run("INSERT INTO teacher(name,email,pw,is_admin) VALUES(?,'admin',?,1)",
                          name, generate_password_hash(pw))
                session.clear()
                session["uid"] = cur.lastrowid
                return redirect(url_for("home"))
        return render_template("setup.html")

    def _key(who):
        return (request.remote_addr, who)

    def throttled(who):
        recent = [t for t in failures.get(_key(who), []) if t > time.time() - 900]
        failures[_key(who)] = recent
        return len(recent) >= 8

    def failed(who):
        if len(failures) > 5000:
            failures.clear()
        failures.setdefault(_key(who), []).append(time.time())

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not one("SELECT 1 FROM teacher"):
            return redirect(url_for("setup"))
        if request.method == "POST":
            # No email means the admin, who logs in with the password alone.
            email = field("email", 120).lower()
            if throttled(email):
                flash("Too many wrong tries. Wait 15 minutes.")
                return render_template("login.html", by_email=bool(email)), 429
            row = (one("SELECT * FROM teacher WHERE email=?", email) if email
                   else one("SELECT * FROM teacher WHERE is_admin=1 ORDER BY id"))
            ok = check_password_hash(row["pw"] if row else dummy_hash, request.form.get("password", ""))
            if row and ok:
                session.clear()
                session["uid"] = row["id"]
                return redirect(url_for("home"))
            failed(email)
            flash("Email or password is wrong." if email else "The admin password is wrong.")
            return render_template("login.html", by_email=bool(email))
        return render_template("login.html", by_email="teacher" in request.args)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/account", methods=["GET", "POST"])
    @teacher_only
    def account():
        if request.method == "POST":
            action = request.form.get("action")
            pw = request.form.get("password", "")
            if len(pw) < MIN_PASSWORD:
                flash(f"Use a password of at least {MIN_PASSWORD} characters.")
            elif action == "password":
                if check_password_hash(g.user["pw"], request.form.get("current", "")):
                    run("UPDATE teacher SET pw=? WHERE id=?", generate_password_hash(pw), g.user["id"])
                    flash("Password changed.")
                else:
                    flash("Your current password is wrong.")
            elif action == "add":
                if not g.user["is_admin"]:
                    abort(403, "Only the admin can add teachers.")
                name, email = field("name"), field("email", 120).lower()
                if not name or "@" not in email:
                    flash("Enter the teacher's name and email.")
                else:
                    try:
                        run("INSERT INTO teacher(name,email,pw) VALUES(?,?,?)",
                            name, email, generate_password_hash(pw))
                        flash(f"{name} can now log in.")
                    except sqlite3.IntegrityError:
                        flash("That email already has an account.")
            return redirect(url_for("account"))
        return render_template("account.html", teachers=rows("SELECT * FROM teacher ORDER BY name"))

    # ---------- classrooms ----------
    @app.route("/rooms", methods=["GET", "POST"])
    @teacher_only
    def rooms():
        if request.method == "POST":
            name = field("name")
            lat = number(request.form.get("lat"), -90, 90)
            lng = number(request.form.get("lng"), -180, 180)
            radius = number(request.form.get("radius"), MIN_RANGE_M, MAX_RANGE_M)
            if not name or None in (lat, lng, radius):
                flash(f"Enter a name, a location and a range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
            else:
                try:
                    run("INSERT INTO room(name,lat,lng,radius,created_by) VALUES(?,?,?,?,?)",
                        name, lat, lng, int(radius), g.user["id"])
                    flash(f"{name} saved.")
                except sqlite3.IntegrityError:
                    flash("A classroom with that name already exists.")
            return redirect(url_for("rooms"))
        return render_template("rooms.html", rooms=rows("SELECT * FROM room ORDER BY name"))

    @app.post("/rooms/<int:rid>/delete")
    @teacher_only
    def room_delete(rid):
        owned(one("SELECT * FROM room WHERE id=?", rid))
        run("DELETE FROM room WHERE id=?", rid)
        flash("Classroom removed. Past attendance is kept.")
        return redirect(url_for("rooms"))

    # ---------- batches and students ----------
    @app.route("/batches", methods=["GET", "POST"])
    @teacher_only
    def batches():
        if request.method == "POST":
            name = field("name")
            if not name:
                flash("Enter a batch name.")
                return redirect(url_for("batches"))
            try:
                cur = run("INSERT INTO batch(name,created_by) VALUES(?,?)", name, g.user["id"])
            except sqlite3.IntegrityError:
                flash("A batch with that name already exists.")
                return redirect(url_for("batches"))
            return redirect(url_for("batch", bid=cur.lastrowid))
        return render_template("batches.html", batches=rows(
            "SELECT b.*, count(s.id) n FROM batch b LEFT JOIN student s ON s.batch_id=b.id "
            "GROUP BY b.id ORDER BY b.name"))

    def get_batch(bid):
        return one("SELECT * FROM batch WHERE id=?", bid) or abort(404)

    @app.route("/batches/<int:bid>", methods=["GET", "POST"])
    @teacher_only
    def batch(bid):
        b = get_batch(bid)
        if request.method == "POST":
            table = text_rows(request.form.get("students", ""))
            upload = request.files.get("file")
            if upload and upload.filename:
                data, problem = upload.read(), None
                try:
                    if upload.filename.lower().endswith(".xls"):
                        problem = "This is an old .xls file. In Excel choose Save As, Excel Workbook (.xlsx)."
                    elif data[:2] == b"PK":
                        table = excel_rows(data)
                    else:
                        table = text_rows(data.decode("utf-8-sig"))
                except ImportError:
                    problem = "Excel support is not installed. Run: python -m pip install -r requirements.txt"
                except UnicodeDecodeError:
                    problem = "This file could not be read. Save it as .xlsx or CSV UTF-8 in Excel and try again."
                except ValueError:
                    problem = "This Excel file could not be read. Save it again as .xlsx, without a password."
                if problem:
                    flash(problem)
                    return redirect(url_for("batch", bid=bid))
            good, bad = parse_students(table)
            with db():
                db().executemany(
                    "INSERT INTO student(batch_id,roll,name,dept,section) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(batch_id,roll) DO UPDATE SET name=excluded.name, "
                    "dept=excluded.dept, section=excluded.section", [(bid, *r) for r in good])
            flash(f"{len(good)} students saved.")
            if bad:
                flash("These lines need roll no, name, dept and section: "
                      + ", ".join(map(str, bad[:20])))
            return redirect(url_for("batch", bid=bid))
        return render_template("batch.html", b=b, students=rows(
            "SELECT * FROM student WHERE batch_id=? ORDER BY dept,section,roll", bid))

    @app.post("/batches/<int:bid>/delete")
    @teacher_only
    def batch_delete(bid):
        owned(get_batch(bid))
        run("DELETE FROM batch WHERE id=?", bid)
        flash("Batch removed.")
        return redirect(url_for("batches"))

    @app.post("/students/<int:sid>/delete")
    @teacher_only
    def student_delete(sid):
        s = one("SELECT * FROM student WHERE id=?", sid) or abort(404)
        owned(get_batch(s["batch_id"]))
        run("DELETE FROM student WHERE id=?", sid)
        flash(f"{s['name']} removed.")
        return redirect(url_for("batch", bid=s["batch_id"]))

    # ---------- taking attendance ----------
    IN_CLASS = ("s.batch_id=k.batch_id AND (k.dept='' OR s.dept=k.dept) "
                "AND (k.section='' OR s.section=k.section)")

    @app.route("/", methods=["GET", "POST"])
    @teacher_only
    def home():
        if request.method == "POST":
            room = one("SELECT * FROM room WHERE id=?", request.form.get("room", type=int))
            b = one("SELECT * FROM batch WHERE id=?", request.form.get("batch", type=int))
            minutes = number(request.form.get("minutes"), 1, 120)
            subject = field("subject")
            radius = number(request.form.get("radius") or (room and room["radius"]),
                            MIN_RANGE_M, MAX_RANGE_M)
            if not (room and b and minutes and subject):
                flash("Choose a batch, a classroom, a subject and 1 to 120 minutes.")
                return redirect(url_for("home"))
            if radius is None:
                flash(f"Enter a location range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
                return redirect(url_for("home"))
            if not one("SELECT 1 FROM student WHERE batch_id=?", b["id"]):
                flash("That batch has no students yet. Add them under Batches.")
                return redirect(url_for("home"))
            now = int(time.time())
            # Empty dept and section mean the whole batch. Older classes may name one section.
            cur = run("INSERT INTO klass(teacher_id,batch_id,subject,dept,section,room_name,lat,lng,radius,"
                      "opened_at,closes_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      g.user["id"], b["id"], subject, "", "", room["name"], room["lat"],
                      room["lng"], int(radius), now, now + int(minutes * 60))
            return redirect(url_for("klass", kid=cur.lastrowid))
        recent = rows(
            f"SELECT k.*, b.name batch, (SELECT count(*) FROM mark m WHERE m.klass_id=k.id) present, "
            f"(SELECT count(*) FROM student s WHERE {IN_CLASS}) total FROM klass k "
            f"JOIN batch b ON b.id=k.batch_id WHERE teacher_id=? ORDER BY opened_at DESC LIMIT 30",
            g.user["id"])
        return render_template("home.html", rooms=rows("SELECT * FROM room ORDER BY name"),
                               batches=rows("SELECT * FROM batch ORDER BY name"),
                               has_students=one("SELECT 1 FROM student"), recent=recent, now=time.time())

    def my_klass(kid):
        return one("SELECT k.*, b.name batch FROM klass k JOIN batch b ON b.id=k.batch_id "
                   "WHERE k.id=? AND teacher_id=?", kid, g.user["id"]) or abort(404)

    def roster(kid):
        return rows(f"SELECT s.*, m.marked_at, m.distance, m.accuracy, m.flag, m.device FROM klass k "
                    f"JOIN student s ON {IN_CLASS} LEFT JOIN mark m ON m.klass_id=k.id AND m.student_id=s.id "
                    f"WHERE k.id=? ORDER BY s.dept, s.section, s.roll", kid)

    def how(r):
        if not r["marked_at"]:
            return ""
        return f"{r['distance']} m away" if r["device"] else "Marked by teacher"

    def qr_token(k, window):
        # The range is part of the code, so changing it makes a new QR and stops the old one.
        msg = f"{k['id']}.{window}.{k['radius']}".encode()
        sig = hmac.new(app.config["SECRET_KEY"].encode(), b"qr." + msg, hashlib.sha256)
        return sig.hexdigest()[:20]

    @app.get("/class/<int:kid>")
    @teacher_only
    def klass(kid):
        k = my_klass(kid)
        host = request.host.split(":")[0]
        bad_link = not base_url and (host in ("localhost", "127.0.0.1") or not request.is_secure)
        return render_template("klass.html", k=k, roster=roster(kid), how=how,
                               is_open=k["closes_at"] > time.time(), bad_link=bad_link)

    @app.get("/class/<int:kid>/live")
    @teacher_only
    def klass_live(kid):
        k, now = my_klass(kid), time.time()
        out = {"left": max(0, int(k["closes_at"] - now)), "marks": {
            r["id"]: {"at": local(r["marked_at"], "%I:%M %p"), "how": how(r), "flag": r["flag"]}
            for r in roster(kid) if r["marked_at"]}}
        if out["left"]:
            link = (base_url or request.url_root.rstrip("/")) + url_for(
                "student_page", kid=kid, t=qr_token(k, int(now // QR_SECONDS)))
            out["link"] = link
            out["qr"] = segno.make(link, error="l", micro=False).svg_inline(scale=8, border=3, omitsize=True)
        return jsonify(out)

    @app.post("/class/<int:kid>/time")
    @teacher_only
    def klass_time(kid):
        k, now = my_klass(kid), int(time.time())
        closes = now if request.form.get("action") == "close" else max(now, k["closes_at"]) + 300
        run("UPDATE klass SET closes_at=? WHERE id=?", closes, kid)
        return redirect(url_for("klass", kid=kid))

    @app.post("/class/<int:kid>/range")
    @teacher_only
    def klass_range(kid):
        my_klass(kid)
        radius = number(request.form.get("radius"), MIN_RANGE_M, MAX_RANGE_M)
        if radius is None:
            flash(f"Enter a location range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
        else:
            run("UPDATE klass SET radius=? WHERE id=?", int(radius), kid)
            flash(f"New QR code ready. Students must be within {int(radius)} m.")
        return redirect(url_for("klass", kid=kid))

    @app.post("/class/<int:kid>/toggle/<int:sid>")
    @teacher_only
    def klass_toggle(kid, sid):
        my_klass(kid)
        if sid not in {r["id"] for r in roster(kid)}:
            abort(404)
        if request.form.get("to") == "present":
            run("INSERT OR IGNORE INTO mark(klass_id,student_id,marked_at) VALUES(?,?,?)",
                kid, sid, int(time.time()))
        else:
            run("DELETE FROM mark WHERE klass_id=? AND student_id=?", kid, sid)
        return redirect(url_for("klass", kid=kid) + f"#s{sid}")

    @app.post("/class/<int:kid>/delete")
    @teacher_only
    def klass_delete(kid):
        my_klass(kid)
        run("DELETE FROM klass WHERE id=?", kid)
        flash("Class removed.")
        return redirect(url_for("home"))

    def csv_file(name, header, lines):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([csv_safe(c) for c in header])
        w.writerows([csv_safe(c) for c in line] for line in lines)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})

    @app.get("/class/<int:kid>/csv")
    @teacher_only
    def klass_csv(kid):
        k = my_klass(kid)
        return csv_file(f"{k['subject']}_{local(k['opened_at'], '%Y-%m-%d_%H%M')}",
                        ["Roll no", "Name", "Dept", "Section", "Status", "Time", "How", "Check"],
                        [[r["roll"], r["name"], r["dept"], r["section"],
                          "Present" if r["marked_at"] else "Absent",
                          local(r["marked_at"]) if r["marked_at"] else "", how(r), r["flag"] or ""]
                         for r in roster(kid)])

    @app.get("/batches/<int:bid>/report")
    @teacher_only
    def report(bid):
        b, subject = get_batch(bid), request.args.get("subject", "")
        data = rows(
            f"SELECT s.*, count(k.id) held, count(m.id) present FROM student s "
            f"LEFT JOIN klass k ON {IN_CLASS} AND k.teacher_id=? AND (?='' OR k.subject=?) "
            f"LEFT JOIN mark m ON m.klass_id=k.id AND m.student_id=s.id "
            f"WHERE s.batch_id=? GROUP BY s.id ORDER BY s.dept, s.section, s.roll",
            g.user["id"], subject, subject, bid)
        lines = [dict(r, pct=round(100 * r["present"] / r["held"]) if r["held"] else None) for r in data]
        if request.args.get("format") == "csv":
            return csv_file(f"{b['name']}_{subject or 'all'}_report",
                            ["Roll no", "Name", "Dept", "Section", "Classes held", "Present", "Percent"],
                            [[r["roll"], r["name"], r["dept"], r["section"], r["held"], r["present"],
                              "" if r["pct"] is None else r["pct"]] for r in lines])
        subjects = [r["subject"] for r in rows(
            "SELECT DISTINCT subject FROM klass WHERE batch_id=? AND teacher_id=? ORDER BY subject",
            bid, g.user["id"])]
        return render_template("report.html", b=b, lines=lines, subject=subject, subjects=subjects)

    # ---------- student side ----------
    @app.get("/a/<int:kid>")
    def student_page(kid):
        k = one("SELECT * FROM klass WHERE id=?", kid)
        window = int(time.time() // QR_SECONDS)
        token = request.args.get("t", "").encode()
        fresh = k and any(hmac.compare_digest(token, qr_token(k, w).encode()) for w in (window, window - 1))
        if not fresh:
            return render_template("message.html", title="Scan the QR code again",
                                   text="This code has expired. Scan the one on the classroom screen now."), 410
        if k["closes_at"] <= time.time():
            return render_template("message.html", title="Attendance is closed",
                                   text="Ask your teacher to add you."), 410
        students = [{"id": r["id"], "name": r["name"], "roll": r["roll"], "dept": r["dept"],
                     "section": r["section"]} for r in roster(kid)]
        resp = app.make_response(render_template("student.html", k=k, students=students,
                                                 ticket=tickets.dumps(kid)))
        if not valid_device(request.cookies.get("device")):
            resp.set_cookie("device", secrets.token_hex(16), max_age=400 * 86400, httponly=True,
                            samesite="Lax", secure=request.is_secure or base_url.startswith("https://"))
        return resp

    def valid_device(d):
        return bool(d and re.fullmatch(r"[0-9a-f]{32}", d))

    @app.post("/a/<int:kid>")
    def student_mark(kid):
        def no(text, code=400):
            return jsonify(ok=False, text=text), code

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return no("Something went wrong. Scan the QR code again.")
        try:
            if tickets.loads(str(body.get("ticket", "")), max_age=TICKET_SECONDS) != kid:
                raise BadSignature("other class")
        except BadSignature:
            return no("You took too long. Scan the QR code again.", 410)
        k = one("SELECT * FROM klass WHERE id=?", kid)
        if not k or k["closes_at"] <= time.time():
            return no("Attendance is closed. Ask your teacher to add you.", 410)
        device = request.cookies.get("device")
        if not valid_device(device):
            return no("Turn on cookies in your browser, then scan the QR code again.")
        student = next((r for r in roster(kid) if r["id"] == body.get("student")), None)
        if not student:
            return no("Choose your department, section and name.")
        lat, lng = number(body.get("lat"), -90, 90), number(body.get("lng"), -180, 180)
        acc = number(body.get("accuracy"), 0, 1e7)
        if None in (lat, lng, acc):
            return no("Your location did not arrive. Turn on GPS and try again.")
        if acc > accuracy_limit(k["radius"]):
            return no(f"Your GPS is only accurate to {round(acc)} m. Turn on precise location, "
                      "move near a window and try again.", 422)
        away = distance_m(k["lat"], k["lng"], lat, lng)
        if away > k["radius"]:
            return no(f"You are about {round(away)} m from {k['room_name']}. "
                      f"The allowed range is {k['radius']} m. Your GPS is accurate to {round(acc)} m.", 403)
        if student["marked_at"]:
            if student["device"] == device:
                return jsonify(ok=True, text=f"{student['name']}, you were already marked present.")
            return no(f"{student['name']} is already marked present. If that was not you, "
                      "tell your teacher.", 409)
        if one("SELECT 1 FROM mark WHERE klass_id=? AND device=?", kid, device):
            return no("This phone already marked another student in this class.", 409)
        flag = ""
        if one("SELECT 1 FROM mark WHERE device=? AND student_id<>?", device, student["id"]):
            flag = "Phone used by another student before"
        elif (one("SELECT 1 FROM mark WHERE student_id=? AND device IS NOT NULL", student["id"])
              and not one("SELECT 1 FROM mark WHERE student_id=? AND device=?", student["id"], device)):
            flag = "Different phone from last time"
        try:
            run("INSERT INTO mark(klass_id,student_id,device,distance,accuracy,flag,marked_at) "
                "VALUES(?,?,?,?,?,?,?)", kid, student["id"], device, round(away), round(acc),
                flag, int(time.time()))
        except sqlite3.IntegrityError:
            return no("Attendance was already recorded for this student or phone.", 409)
        return jsonify(ok=True, text=f"{student['name']}, you are marked present.")

    return app


if __name__ == "__main__":
    from waitress import serve
    application = create_app()
    port = int(os.environ.get("PORT", 8000))
    print(f"Open http://localhost:{port}")
    print(f"Setup code for the first account: {application.config['SETUP_CODE']}")
    # Keep X-Forwarded-Proto so links are https behind a tunnel or host proxy.
    serve(application, host=os.environ.get("HOST", "127.0.0.1"), port=port, threads=8,
          clear_untrusted_proxy_headers=False)
