"""Attendance website: a rotating QR code plus a GPS check against the classroom.

All data is in MongoDB. Set MONGODB_URI first. Run on a computer with: python app.py
On Vercel, the variable "app" at the end of this file is the website.
"""
import csv
import hashlib
import hmac
import io
import math
import os
import re
import secrets
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import segno
from markupsafe import Markup, escape
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pymongo import MongoClient, ReturnDocument, UpdateOne
from pymongo.errors import (ConfigurationError, DuplicateKeyError, InvalidURI, OperationFailure,
                            PyMongoError, ServerSelectionTimeoutError)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

TICKET_SECONDS = 3600    # time a student has to finish the page after scanning
NO_END = 4102444800      # closing time (the year 2100) of a class that stays open until the teacher closes it
MIN_RANGE_M, MAX_RANGE_M = 10, 10000
MAX_ACCURACY_M = 100     # a GPS fix vaguer than this is refused (phones indoors often report 35 to 65)
MIN_PASSWORD = 8

# Dynamic QR. Each can be changed with an environment variable of the same name.
QR_ROTATE_SECONDS = float(os.environ.get("QR_ROTATE_SECONDS") or 5)      # a new code this often
QR_VALID_SECONDS = min(float(os.environ.get("QR_VALID_SECONDS") or 3), QR_ROTATE_SECONDS)
ACCESS_MINUTES = float(os.environ.get("ACCESS_MINUTES") or 60)           # how long a scan lets a student in
SCAN_LOGIN_SECONDS = 180                                                 # scanned first: time left to log in
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"                         # no letters that look alike
LOCK_SECONDS = 900       # wrong passwords are counted for this long

BY_CLASS = [("dept", 1), ("section", 1), ("roll", 1)]


class SetupNeeded(Exception):
    """The database cannot be used yet. The message tells the owner what to do."""


class Store:
    """The MongoDB collections, opened on first use so a wrong setting shows a clear page."""

    def __init__(self, uri, name=None):
        self.uri, self.name, self.ready, self.lock = uri, name, False, threading.Lock()

    def open(self):
        with self.lock:
            if self.ready:
                return
            if not self.uri:
                raise SetupNeeded("The database link is missing. Add an environment variable named MONGODB_URI "
                                  "with your MongoDB Atlas link. On Vercel, redeploy after adding it.")
            if "<" in self.uri:
                raise SetupNeeded("MONGODB_URI still has a placeholder such as <db_password>. Replace it, including "
                                  "the < and >, with your database user's real password.")
            try:
                if not self.uri.startswith(("mongodb://", "mongodb+srv://")):
                    raise InvalidURI("must start with mongodb+srv:// or mongodb://")
                client = MongoClient(self.uri, serverSelectionTimeoutMS=8000, maxPoolSize=10)
                db = client[self.name] if self.name else client.get_default_database("attendance")
                self._prepare(db)
            except (InvalidURI, ConfigurationError, ValueError) as e:
                raise SetupNeeded("The MONGODB_URI link is not valid. Copy it again from Atlas: Connect, Drivers. "
                                  "Special characters in the password, such as @ or #, must be URL encoded.") from e
            except ServerSelectionTimeoutError as e:
                raise SetupNeeded("The database did not answer. In Atlas, open Network Access and allow 0.0.0.0/0. "
                                  "Also check that the cluster is not paused.") from e
            except OperationFailure as e:
                raise SetupNeeded("Atlas refused the login. Check the username and password inside MONGODB_URI, "
                                  "and that the database user can read and write.") from e
            self.ready = True

    def _prepare(self, db):
        self.db = db
        for name in ("teacher", "room", "batch", "student", "klass", "mark", "fail", "meta", "counter", "qr", "entry"):
            setattr(self, name, db[name])
        self.teacher.create_index("email", unique=True)
        self.room.create_index("name", unique=True)
        # Batch names used to be unique on their own. Two colleges may now use the same name.
        if "name_1" in self.batch.index_information():
            self.batch.drop_index("name_1")
        self.batch.create_index([("college", 1), ("name", 1), ("yop", 1)], unique=True)
        self.student.create_index([("batch_id", 1), ("roll", 1)], unique=True)
        self.klass.create_index([("teacher_id", 1), ("opened_at", -1)])
        self.student.create_index("roll")
        self.klass.create_index("batch_id")
        # Dynamic QR: "qr" holds the changing codes, "entry" the students who scanned one in time.
        self.qr.create_index("token", unique=True)
        self.qr.create_index("at", expireAfterSeconds=300)
        self.entry.create_index("klass_id")
        self.entry.create_index("student_id")
        self.entry.create_index("expires_at", expireAfterSeconds=0)
        # A mark's _id is "class:student", so a student is counted once. This index allows a phone once.
        self.mark.create_index([("klass_id", 1), ("device", 1)], unique=True,
                               partialFilterExpression={"device": {"$type": "string"}})
        self.mark.create_index("klass_id")
        self.mark.create_index("student_id")
        self.mark.create_index("device")
        self.fail.create_index("key")
        self.fail.create_index("at", expireAfterSeconds=LOCK_SECONDS)

    def saved(self, name, make):
        """A value made once and then shared by every copy of the site."""
        self.meta.update_one({"_id": name}, {"$setOnInsert": {"value": make()}}, upsert=True)
        return self.meta.find_one({"_id": name})["value"]

    def new_ids(self, name, count=1):
        last = self.counter.find_one_and_update({"_id": name}, {"$inc": {"n": count}}, upsert=True,
                                                return_document=ReturnDocument.AFTER)["n"]
        return range(last - count + 1, last + 1)

    def add(self, kind, /, **doc):
        doc["_id"] = self.new_ids(kind)[0]
        getattr(self, kind).insert_one(doc)
        return doc["_id"]


def with_id(doc):
    """Templates and routes use "id" for MongoDB's "_id"."""
    if doc is not None:
        doc["id"] = doc.pop("_id")
    return doc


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


def read_upload(upload):
    """parse_students for an uploaded Excel or CSV file. ValueError carries a message for the teacher."""
    data = upload.read()
    if upload.filename.lower().endswith(".xls"):
        raise ValueError("This is an old .xls file. In Excel choose Save As, Excel Workbook (.xlsx).")
    if data[:2] == b"PK":
        try:
            table = excel_rows(data)
        except ValueError:
            raise ValueError("This Excel file could not be read. Save it again as .xlsx, without a password.")
    else:
        try:
            table = text_rows(data.decode("utf-8-sig"))
        except UnicodeDecodeError:
            raise ValueError("This file could not be read. Save it as .xlsx or CSV UTF-8 in Excel and try again.")
    good, bad = parse_students(table)
    if not good:
        raise ValueError("No students found in that file. The four columns must be roll no, name, dept and section.")
    return good, bad


def public_address():
    """The https address for the QR code, when it is known in advance."""
    if os.environ.get("BASE_URL"):
        return os.environ["BASE_URL"].rstrip("/")
    # Vercel gives every deployment its own private address. Students need the public one.
    if os.environ.get("VERCEL_ENV") == "production" and os.environ.get("VERCEL_PROJECT_PRODUCTION_URL"):
        return "https://" + os.environ["VERCEL_PROJECT_PRODUCTION_URL"]
    return ""


def create_app(uri=None, db_name=None):
    store = Store(uri or os.environ.get("MONGODB_URI", "").strip(), db_name)
    on_vercel = bool(os.environ.get("VERCEL"))
    base_url = public_address()
    app = Flask(__name__, static_folder="public/static", static_url_path="/static")
    app.config.update(
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=on_vercel or base_url.startswith("https://"),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    tz = ZoneInfo(os.environ.get("APP_TZ", "Asia/Kolkata"))
    dummy_hash = generate_password_hash(secrets.token_hex(8))

    def prepare():
        """Connect once, then load the secrets that every copy of the site shares."""
        if app.config.get("SECRET_KEY"):
            return
        store.open()
        app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or store.saved(
            "secret_key", lambda: secrets.token_hex(32))

    app.prepare = prepare
    inner = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0)

    def checked(environ, start_response):
        try:
            prepare()
        except (SetupNeeded, PyMongoError) as e:
            print(f"Database problem: {type(e).__name__}: {e.__cause__ or e}", flush=True)
            text = str(e) if isinstance(e, SetupNeeded) else "The database did not answer. Try again in a minute."
            return Response("<!doctype html><meta name=viewport content='width=device-width'>"
                            f"<title>Site not ready</title><h1>The site is not ready yet</h1><p>{escape(text)}</p>",
                            503, mimetype="text/html")(environ, start_response)
        return inner(environ, start_response)

    app.wsgi_app = checked

    # ---------- helpers ----------
    def tickets():
        return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="student-ticket")

    def find(name, _id):
        return with_id(getattr(store, name).find_one({"_id": _id})) if _id is not None else None

    def listed(cursor):
        return [with_id(d) for d in cursor]

    def local(ts, fmt="%d %b %Y, %I:%M %p"):
        return datetime.fromtimestamp(ts, tz).strftime(fmt)

    app.jinja_env.filters["local"] = local

    @app.before_request
    def load_user():
        g.now, g.user, g.pupil = time.time(), None, None
        if request.endpoint in ("static", "student_page", "student_mark"):
            pass                                        # these never need an account
        elif (request.endpoint or "").startswith("pupil_"):
            s = find("student", session.get("sid"))
            # A new password ends the old logins.
            if s and s.get("pw") and hmac.compare_digest(session.get("spw", "").encode(), s["pw"][-12:].encode()):
                g.pupil = s
        elif "uid" in session:
            g.user = find("teacher", session["uid"])
        # The student POST is protected by its signed ticket instead.
        if request.method == "POST" and request.endpoint != "student_mark":
            sent = request.form.get("csrf", "")
            if not hmac.compare_digest(sent.encode(), session.get("csrf", "-").encode()):
                abort(400, "This page was open too long. Go back, refresh and try again.")

    @app.context_processor
    def inject():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return {"user": g.get("user"), "pupil": g.get("pupil"), "csrf": session["csrf"]}

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(e):
        return render_template("message.html", title="That did not work", text=e.description), e.code

    @app.errorhandler(PyMongoError)
    def db_error(e):
        print(f"Database problem: {type(e).__name__}: {e}", flush=True)
        text = "The database did not answer. Try again in a minute."
        if request.endpoint == "student_mark":
            return jsonify(ok=False, text=text), 503
        return render_template("message.html", title="That did not work", text=text), 503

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
        # Open to anyone until the first account exists, then closed for good.
        if store.teacher.find_one({}, {"_id": 1}):
            return redirect(url_for("login"))
        if request.method == "POST":
            name, pw = field("name"), request.form.get("password", "")
            if not name or len(pw) < MIN_PASSWORD:
                flash(f"Enter a name and a password of at least {MIN_PASSWORD} characters.")
            else:
                try:
                    uid = store.add("teacher", name=name, email="admin", pw=generate_password_hash(pw), is_admin=True)
                except DuplicateKeyError:
                    return redirect(url_for("login"))
                session.clear()
                session["uid"] = uid
                return redirect(url_for("home"))
        return render_template("setup.html")

    # Wrong tries are kept in the database, because Vercel runs several copies of the site.
    def _key(who):
        return f"{request.remote_addr} {who}"

    def throttled(who):
        since = datetime.now(timezone.utc) - timedelta(seconds=LOCK_SECONDS)
        return store.fail.count_documents({"key": _key(who), "at": {"$gt": since}}, limit=8) >= 8

    def failed(who):
        store.fail.insert_one({"key": _key(who), "at": datetime.now(timezone.utc)})

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not store.teacher.find_one({}, {"_id": 1}):
            return redirect(url_for("setup"))
        if request.method == "POST":
            # No email means the admin, who logs in with the password alone.
            email = field("email", 120).lower()
            if throttled(email):
                flash("Too many wrong tries. Wait 15 minutes.")
                return render_template("login.html", by_email=bool(email)), 429
            row = with_id(store.teacher.find_one({"email": email} if email else {"is_admin": True}))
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
        to = "pupil_login" if "sid" in session else "login"
        session.clear()
        return redirect(url_for(to))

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
                    store.teacher.update_one({"_id": g.user["id"]}, {"$set": {"pw": generate_password_hash(pw)}})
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
                        store.add("teacher", name=name, email=email, pw=generate_password_hash(pw), is_admin=False)
                        flash(f"{name} can now log in.")
                    except DuplicateKeyError:
                        flash("That email already has an account.")
            return redirect(url_for("account"))
        return render_template("account.html", teachers=listed(store.teacher.find().sort("name", 1)))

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
                    store.add("room", name=name, lat=lat, lng=lng, radius=int(radius), created_by=g.user["id"])
                    flash(f"{name} saved.")
                except DuplicateKeyError:
                    flash("A classroom with that name already exists.")
            return redirect(url_for("rooms"))
        return render_template("rooms.html", rooms=listed(store.room.find().sort("name", 1)))

    @app.post("/rooms/<int:rid>/delete")
    @teacher_only
    def room_delete(rid):
        owned(find("room", rid))
        store.room.delete_one({"_id": rid})
        flash("Classroom removed. Past attendance is kept.")
        return redirect(url_for("rooms"))

    # ---------- batches and students ----------
    @app.route("/batches", methods=["GET", "POST"])
    @teacher_only
    def batches():
        form, problem = {}, None
        if request.method == "POST":
            form = {"college": field("college", 120), "name": field("name"), "yop": field("yop")}
            upload, good, bad = request.files.get("file"), [], []
            if not (form["college"] and form["name"]):
                problem = "Enter the college name and the batch name."
            elif not re.fullmatch(r"(19|20)[0-9]{2}", form["yop"]):
                problem = "Enter the year of passing as four digits, such as 2028."
            elif upload and upload.filename:
                try:
                    good, bad = read_upload(upload)
                except ValueError as e:
                    problem = str(e)
            if not problem:
                try:
                    bid = store.add("batch", college=form["college"], name=form["name"], yop=int(form["yop"]),
                                    created_by=g.user["id"], created_at=int(time.time()))
                except DuplicateKeyError:
                    problem = "This batch already exists for that college and year."
                else:
                    save_students(bid, good, bad)
                    return redirect(url_for("batches"))
        sizes = batch_sizes()
        found = [dict(b, n=sizes.get(b["id"], 0)) for b in listed(store.batch.find().sort("_id", -1))]
        return render_template("batches.html", batches=found, form=form, problem=problem), 422 if problem else 200

    def batch_sizes():
        return {d["_id"]: d["n"] for d in store.student.aggregate(
            [{"$group": {"_id": "$batch_id", "n": {"$sum": 1}}}])}

    def save_students(bid, good, bad):
        if good:
            ids = store.new_ids("student", len(good))
            store.student.bulk_write([UpdateOne(
                {"batch_id": bid, "roll": roll},
                {"$set": {"name": name, "dept": dept, "section": section}, "$setOnInsert": {"_id": new_id}},
                upsert=True) for new_id, (roll, name, dept, section) in zip(ids, good)])
        flash(f"Batch saved with {len(good)} students." if request.endpoint == "batches"
              else f"{len(good)} students saved.")
        if bad:
            flash("These lines were skipped because they need roll no, name, dept and section: "
                  + ", ".join(map(str, bad[:20])))

    def get_batch(bid):
        return find("batch", bid) or abort(404)

    @app.get("/batches/<int:bid>")
    @teacher_only
    def batch(bid):
        now = int(time.time())
        running = store.klass.find({"batch_id": bid, "teacher_id": g.user["id"], "closes_at": {"$gt": now}})
        return render_template("batch.html", b=get_batch(bid), students=students_of(bid), running=listed(running))

    @app.post("/batches/<int:bid>/students")
    @teacher_only
    def students_add(bid):
        get_batch(bid)
        upload = request.files.get("file")
        if upload and upload.filename:
            try:
                save_students(bid, *read_upload(upload))
            except ValueError as e:
                flash(str(e))
            return redirect(url_for("batch", bid=bid))
        good, _ = parse_students([[field("roll"), field("name"), field("dept"), field("section")]])
        if not good:
            flash("Enter the roll no, name, department and section.")
            return redirect(url_for("batch", bid=bid))
        roll, name, dept, section = good[0]
        try:
            store.add("student", batch_id=bid, roll=roll, name=name, dept=dept, section=section)
            flash(f"{name} added.")
        except DuplicateKeyError:
            flash(f"Roll no {roll} is already in this batch.")
        return redirect(url_for("batch", bid=bid))

    @app.post("/batches/<int:bid>/delete")
    @teacher_only
    def batch_delete(bid):
        owned(get_batch(bid))
        klasses = [k["_id"] for k in store.klass.find({"batch_id": bid}, {"_id": 1})]
        store.mark.delete_many({"klass_id": {"$in": klasses}})
        store.entry.delete_many({"klass_id": {"$in": klasses}})
        store.klass.delete_many({"batch_id": bid})
        store.student.delete_many({"batch_id": bid})
        store.batch.delete_one({"_id": bid})
        flash("Batch removed.")
        return redirect(url_for("batches"))

    @app.post("/students/<int:sid>/delete")
    @teacher_only
    def student_delete(sid):
        s = find("student", sid) or abort(404)
        owned(get_batch(s["batch_id"]))
        store.mark.delete_many({"student_id": sid})
        store.entry.delete_many({"student_id": sid})
        store.student.delete_one({"_id": sid})
        flash(f"{s['name']} removed.")
        return redirect(url_for("batch", bid=s["batch_id"]))

    # ---------- student logins (needed for Dynamic QR) ----------
    def new_code():
        return "".join(secrets.choice(CODE_LETTERS) for _ in range(8))

    def code_hash(code):
        # The codes are random, so a lighter hash is enough and a whole batch stays quick.
        return generate_password_hash(code, method="scrypt:16384:8:1")

    @app.post("/batches/<int:bid>/logins")
    @teacher_only
    def logins_create(bid):
        """Make first passwords and send them once as a CSV. Only their hashes are kept."""
        b = owned(get_batch(bid))
        everyone = request.form.get("all") == "1"
        need = [s for s in students_of(bid) if everyone or not s.get("pw")]
        if not need:
            flash("Every student already has a login. Use Reset login for one student.")
            return redirect(url_for("batch", bid=bid))
        made = [(s, new_code()) for s in need]
        store.student.bulk_write([UpdateOne({"_id": s["id"]}, {"$set": {"pw": code_hash(code)}}) for s, code in made])
        site = (base_url or request.url_root.rstrip("/")) + url_for("pupil_login")
        return csv_file(f"{b['name']}_student_logins", ["Roll no", "Name", "Dept", "Section", "Password", "Login page"],
                        [[s["roll"], s["name"], s["dept"], s["section"], code, site] for s, code in made])

    @app.post("/students/<int:sid>/login")
    @teacher_only
    def login_reset(sid):
        s = find("student", sid) or abort(404)
        owned(get_batch(s["batch_id"]))
        code = new_code()
        store.student.update_one({"_id": sid}, {"$set": {"pw": code_hash(code)}})
        flash(f"New password for {s['name']} ({s['roll']}): {code}")
        return redirect(url_for("batch", bid=s["batch_id"]))

    # ---------- taking attendance ----------
    def students_of(bid):
        return listed(store.student.find({"batch_id": bid}).sort(BY_CLASS))

    @app.get("/")
    @teacher_only
    def home():
        return render_template("home.html")

    def posted_place():
        """The saved classroom that was chosen, or the location this device sent."""
        room = find("room", request.form.get("room", type=int))
        if room:
            return {"room_name": room["name"], "lat": room["lat"], "lng": room["lng"], "accuracy": None}
        lat, lng = number(request.form.get("lat"), -90, 90), number(request.form.get("lng"), -180, 180)
        if None in (lat, lng):
            return None
        acc = number(request.form.get("accuracy"), 0, 1e7)
        return {"room_name": "the classroom", "lat": lat, "lng": lng,
                "accuracy": None if acc is None else round(acc)}

    @app.route("/batches/<int:bid>/take", methods=["GET", "POST"])
    @teacher_only
    def take(bid):
        b = get_batch(bid)
        if not store.student.find_one({"batch_id": bid}, {"_id": 1}):
            flash("Add students to this batch first.")
            return redirect(url_for("batch", bid=bid))
        if request.method == "POST":
            mode, subject = request.form.get("mode"), field("subject")
            timed = request.form.get("minutes", "").strip()
            minutes = number(timed, 1, 1440) if timed else None
            radius, place = number(request.form.get("radius"), MIN_RANGE_M, MAX_RANGE_M), None
            if mode == "geo":
                place = posted_place()
            if mode not in ("dynamic", "geo"):
                flash("Choose Dynamic QR or Geo location.")
            elif not subject or (timed and not minutes):
                flash("Enter a course. The closing time can be empty, or 1 to 1440 minutes.")
            elif mode == "geo" and not place:
                flash("The classroom location is missing. Wait for it to be found, or choose a saved classroom.")
            elif mode == "geo" and radius is None:
                flash(f"Enter a location range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
            else:
                now = int(time.time())
                where = {**place, "radius": int(radius)} if mode == "geo" else {}
                kid = store.add("klass", teacher_id=g.user["id"], batch_id=bid, batch=b["name"], subject=subject,
                                mode=mode, opened_at=now,
                                closes_at=now + int(minutes * 60) if minutes else NO_END, **where)
                close_others(bid, kid)
                return redirect(url_for("klass", kid=kid))
            return redirect(url_for("take", bid=bid))
        no_login = store.student.count_documents({"batch_id": bid, "pw": {"$exists": False}})
        return render_template("take.html", b=b, no_login=no_login, rotate=QR_ROTATE_SECONDS, rooms=listed(store.room.find().sort("name", 1)),
                               subjects=sorted(store.klass.distinct("subject", {"teacher_id": g.user["id"]})))

    def my_klass(kid):
        return with_id(store.klass.find_one({"_id": kid, "teacher_id": g.user["id"]})) or abort(404)

    def marks_of(kid):
        return {m["student_id"]: m for m in store.mark.find({"klass_id": kid}, {"_id": 0})}

    NOT_MARKED = {"marked_at": None, "distance": None, "accuracy": None, "flag": "", "device": None}

    def roster(k):
        marks = marks_of(k["id"])
        return [{**s, **NOT_MARKED, **marks.get(s["id"], {})} for s in students_of(k["batch_id"])]

    def how(r):
        if not r["marked_at"]:
            return ""
        if not r["device"]:
            return "Marked by teacher"
        return "Scanned the changing QR" if r["distance"] is None else f"{r['distance']} m away"

    def is_dynamic(k):
        return k.get("mode") == "dynamic"           # older classes have no mode and used location

    def is_open(k):
        return bool(k) and k["closes_at"] > time.time()

    # ---------- the changing QR code ----------
    # Time is cut into slots of QR_ROTATE_SECONDS. Each slot of a class has its own random token, which
    # works only for the first QR_VALID_SECONDS of the slot. So one code at most is ever accepted.
    def slot_codes(kid, now):
        """The codes for this slot and the next. The teacher's screen shows each one exactly on time."""
        slot = int(now // QR_ROTATE_SECONDS)
        want = {f"{kid}:{n}": n for n in (slot, slot + 1)}
        have = {d["_id"]: d for d in store.qr.find({"_id": {"$in": list(want)}})}
        for key, n in want.items():
            if key not in have:
                have[key] = store.qr.find_one_and_update({"_id": key}, {"$setOnInsert": {
                    "klass_id": kid, "slot": n, "token": secrets.token_urlsafe(16),
                    "at": datetime.now(timezone.utc)}}, upsert=True, return_document=ReturnDocument.AFTER)
        codes = []
        for key, n in want.items():
            link = (base_url or request.url_root.rstrip("/")) + url_for("pupil_enter", token=have[key]["token"])
            codes.append({"id": n, "link": link, "starts_in": round((n * QR_ROTATE_SECONDS - now) * 1000),
                          "qr": segno.make(link, error="l", micro=False).svg_inline(scale=8, border=3, omitsize=True)})
        return codes

    def klass_for_token(token, now):
        """The open class whose current QR code this is, or None if it is old, early or made up."""
        code = store.qr.find_one({"token": token}) if re.fullmatch(r"[\w-]{22}", token) else None
        if not code or not 0 <= now - code["slot"] * QR_ROTATE_SECONDS < QR_VALID_SECONDS:
            return None
        k = find("klass", code["klass_id"])
        return k if is_open(k) and is_dynamic(k) else None

    def qr_sign(bid, uid):
        sig = hmac.new(app.config["SECRET_KEY"].encode(), f"batch-qr.{bid}.{uid}".encode(), hashlib.sha256)
        return sig.hexdigest()[:20]

    def qr_of(bid):
        """This teacher's QR code for a batch. It never changes, so it can be printed."""
        uid = g.user["id"]
        link = (base_url or request.url_root.rstrip("/")) + url_for(
            "student_page", bid=bid, uid=uid, sig=qr_sign(bid, uid))
        return link, segno.make(link, error="m", micro=False).svg_inline(scale=8, border=3, omitsize=True)

    def close_others(bid, kid):
        """One QR code leads to one class, so opening a class closes this teacher's others in the batch."""
        now = int(time.time())
        others = [k["_id"] for k in store.klass.find({"batch_id": bid, "teacher_id": g.user["id"],
                                                      "_id": {"$ne": kid}, "closes_at": {"$gt": now}}, {"_id": 1})]
        if others:
            store.klass.update_many({"_id": {"$in": others}}, {"$set": {"closes_at": now}})
            store.entry.delete_many({"klass_id": {"$in": others}})

    @app.get("/batches/<int:bid>/qr")
    @teacher_only
    def batch_qr(bid):
        b = get_batch(bid)
        link, svg = qr_of(bid)
        return render_template("qr.html", b=b, link=link, svg=Markup(svg), bad_link=bad_address())

    def bad_address():
        host = request.host.split(":")[0]
        return not base_url and (host in ("localhost", "127.0.0.1") or not request.is_secure)

    @app.get("/class/<int:kid>")
    @teacher_only
    def klass(kid):
        k = my_klass(kid)
        return render_template("klass.html", k=k, roster=roster(k), how=how,
                               is_open=is_open(k), dynamic=is_dynamic(k), no_end=k["closes_at"] == NO_END,
                               bad_link=bad_address())

    @app.get("/class/<int:kid>/live")
    @teacher_only
    def klass_live(kid):
        k, now = my_klass(kid), time.time()
        out = {"left": max(0, int(k["closes_at"] - now)), "marks": {
            sid: {"at": local(m["marked_at"], "%I:%M %p"), "how": how(m), "flag": m["flag"]}
            for sid, m in marks_of(kid).items()}}
        if out["left"]:
            out["no_end"] = k["closes_at"] == NO_END
            if is_dynamic(k):
                inside = {e["student_id"] for e in store.entry.find({"klass_id": kid}, {"student_id": 1})}
                out["waiting"] = len(inside - set(out["marks"]))
                out["codes"] = slot_codes(kid, time.time())
                out["rotate"], out["valid"] = QR_ROTATE_SECONDS * 1000, QR_VALID_SECONDS * 1000
            else:
                out["link"], out["qr"] = qr_of(k["batch_id"])
        return jsonify(out)

    @app.post("/class/<int:kid>/time")
    @teacher_only
    def klass_time(kid):
        k, now = my_klass(kid), int(time.time())
        action = request.form.get("action")
        if action == "close":
            closes = now
            store.entry.delete_many({"klass_id": kid})      # students who scanned but did not mark are out
        elif action == "open":
            closes = NO_END
            close_others(k["batch_id"], kid)
        else:
            closes = min(max(now, k["closes_at"]) + 300, NO_END)
        store.klass.update_one({"_id": kid}, {"$set": {"closes_at": closes}})
        return redirect(url_for("klass", kid=kid))

    @app.post("/class/<int:kid>/range")
    @teacher_only
    def klass_range(kid):
        if is_dynamic(my_klass(kid)):
            abort(400, "This class does not use location.")
        radius = number(request.form.get("radius"), MIN_RANGE_M, MAX_RANGE_M)
        if radius is None:
            flash(f"Enter a location range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
        else:
            store.klass.update_one({"_id": kid}, {"$set": {"radius": int(radius)}})
            flash(f"Range changed. Students must now be within {int(radius)} m. The QR code is the same.")
        return redirect(url_for("klass", kid=kid))

    @app.post("/class/<int:kid>/place")
    @teacher_only
    def klass_place(kid):
        """Move a running class to where this device is, usually the teacher's phone."""
        if is_dynamic(my_klass(kid)):
            abort(400, "This class does not use location.")
        place = posted_place()
        if place:
            store.klass.update_one({"_id": kid}, {"$set": place})
            flash("Classroom location updated from this device.")
        else:
            flash("The location did not arrive. Try again.")
        return redirect(url_for("klass", kid=kid))

    @app.post("/class/<int:kid>/toggle/<int:sid>")
    @teacher_only
    def klass_toggle(kid, sid):
        k = my_klass(kid)
        if not store.student.find_one({"_id": sid, "batch_id": k["batch_id"]}, {"_id": 1}):
            abort(404)
        if request.form.get("to") == "present":
            store.mark.update_one({"_id": f"{kid}:{sid}"}, {"$setOnInsert": {
                **NOT_MARKED, "klass_id": kid, "student_id": sid, "marked_at": int(time.time())}}, upsert=True)
        else:
            store.mark.delete_one({"_id": f"{kid}:{sid}"})
        return redirect(url_for("klass", kid=kid) + f"#s{sid}")

    @app.post("/class/<int:kid>/delete")
    @teacher_only
    def klass_delete(kid):
        k = my_klass(kid)
        store.mark.delete_many({"klass_id": kid})
        store.entry.delete_many({"klass_id": kid})
        store.klass.delete_one({"_id": kid})
        flash("Class removed.")
        return redirect(url_for("report", bid=k["batch_id"]))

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
                         for r in roster(k)])

    @app.get("/batches/<int:bid>/report")
    @teacher_only
    def report(bid):
        b, subject = get_batch(bid), request.args.get("subject", "")
        mine = {"batch_id": bid, "teacher_id": g.user["id"]}
        taken = listed(store.klass.find({**mine, **({"subject": subject} if subject else {})}).sort("opened_at", -1))
        held = [k["id"] for k in taken]
        present, by_class = {}, {}
        for m in store.mark.find({"klass_id": {"$in": held}}, {"klass_id": 1, "student_id": 1}):
            present[m["student_id"]] = present.get(m["student_id"], 0) + 1
            by_class[m["klass_id"]] = by_class.get(m["klass_id"], 0) + 1
        data = [dict(s, held=len(held), present=present.get(s["id"], 0)) for s in students_of(bid)]
        lines = [dict(r, pct=round(100 * r["present"] / r["held"]) if r["held"] else None) for r in data]
        if request.args.get("format") == "csv":
            return csv_file(f"{b['name']}_{subject or 'all'}_report",
                            ["Roll no", "Name", "Dept", "Section", "Classes held", "Present", "Percent"],
                            [[r["roll"], r["name"], r["dept"], r["section"], r["held"], r["present"],
                              "" if r["pct"] is None else r["pct"]] for r in lines])
        subjects = sorted(store.klass.distinct("subject", mine))
        return render_template("report.html", b=b, lines=lines, subject=subject, subjects=subjects,
                               taken=taken, by_class=by_class, now=time.time())

    # ---------- student side ----------
    @app.get("/q/<int:bid>/<int:uid>/<sig>")
    def student_page(bid, uid, sig):
        """The permanent QR code leads here, and then to the class that is open now."""
        if not hmac.compare_digest(sig.encode(), qr_sign(bid, uid).encode()):
            abort(404)
        k = with_id(store.klass.find_one({"batch_id": bid, "teacher_id": uid, "closes_at": {"$gt": time.time()}},
                                         sort=[("opened_at", -1), ("_id", -1)]))
        if not k:
            return render_template("message.html", title="Attendance is not open now",
                                   text="Wait for your teacher to start it, then scan the same QR code again."), 410
        if is_dynamic(k):
            return render_template("message.html", title="This class uses the changing QR code",
                                   text="Log in, then scan the code on the classroom screen.", student_link=True), 410
        kid = k["id"]
        students = [{"id": r["id"], "name": r["name"], "roll": r["roll"], "dept": r["dept"],
                     "section": r["section"]} for r in students_of(k["batch_id"])]
        resp = app.make_response(render_template("student.html", k=k, students=students,
                                                 ticket=tickets().dumps(kid)))
        return with_device(resp)

    def with_device(resp):
        """Remember this phone, so that it can mark only one student in a class."""
        if not valid_device(request.cookies.get("device")):
            resp.set_cookie("device", secrets.token_hex(16), max_age=400 * 86400, httponly=True,
                            samesite="Lax", secure=request.is_secure or app.config["SESSION_COOKIE_SECURE"])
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
            if tickets().loads(str(body.get("ticket", "")), max_age=TICKET_SECONDS) != kid:
                raise BadSignature("other class")
        except BadSignature:
            return no("This page is too old. Scan the QR code again.", 410)
        k = find("klass", kid)
        if not is_open(k) or is_dynamic(k):
            return no("Attendance is closed. Ask your teacher to add you.", 410)
        device = request.cookies.get("device")
        if not valid_device(device):
            return no("Turn on cookies in your browser, then scan the QR code again.")
        sid = body.get("student")
        student = with_id(store.student.find_one({"_id": sid, "batch_id": k["batch_id"]})) if type(sid) is int else None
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
        text, code = save_mark(k, student, device, distance=round(away), accuracy=round(acc))
        return jsonify(ok=code == 200, text=text), code

    def save_mark(k, student, device, distance=None, accuracy=None):
        """Save attendance once for each student and each phone. Returns a message and an HTTP code."""
        kid, sid = k["id"], student["id"]
        # One query for everything this phone and this student did before.
        past = list(store.mark.find({"$or": [{"device": device}, {"student_id": sid}]},
                                    {"klass_id": 1, "student_id": 1, "device": 1}))
        already = next((m for m in past if m["klass_id"] == kid and m["student_id"] == sid), None)
        if already:
            if already["device"] == device:
                return f"{student['name']}, you were already marked present.", 200
            return (f"{student['name']} is already marked present. If that was not you, "
                    "tell your teacher."), 409
        if any(m["klass_id"] == kid and m["device"] == device for m in past):
            return "This phone already marked another student in this class.", 409
        flag = ""
        phones = {m["device"] for m in past if m["student_id"] == sid and m["device"]}
        if any(m["student_id"] != sid for m in past):
            flag = "Phone used by another student before"
        elif phones and device not in phones:
            flag = "Different phone from last time"
        try:
            store.mark.insert_one({"_id": f"{kid}:{sid}", "klass_id": kid, "student_id": sid, "device": device,
                                   "distance": distance, "accuracy": accuracy, "flag": flag,
                                   "marked_at": int(time.time())})
        except DuplicateKeyError:
            return "Attendance was already recorded for this student or phone.", 409
        return f"{student['name']}, you are marked present.", 200

    # ---------- student side, Dynamic QR ----------
    # The QR code only opens the door. A scan in time creates an "entry" with its own secret token for that
    # student, and from then on the entry is checked, never the QR code.
    def pupil_only(view):
        @wraps(view)
        def wrapped(*a, **k):
            if not g.pupil:
                return redirect(url_for("pupil_login"))
            return view(*a, **k)
        return wrapped

    def token_hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def admit(k):
        """Give the logged in student access to this class. Returns a problem text, or None."""
        if g.pupil["batch_id"] != k["batch_id"]:
            return "This class is for another batch."
        token = secrets.token_urlsafe(32)
        store.entry.replace_one({"_id": f"{k['id']}:{g.pupil['id']}"}, {
            "klass_id": k["id"], "student_id": g.pupil["id"], "token": token_hash(token),
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=ACCESS_MINUTES)}, upsert=True)
        session["entry"] = [k["id"], token]
        return None

    def has_entry(kid):
        held = session.get("entry") or [None, ""]
        if held[0] != kid:
            return False
        e = store.entry.find_one({"_id": f"{kid}:{g.pupil['id']}"})
        return bool(e and hmac.compare_digest(e["token"], token_hash(held[1]))
                    and e["expires_at"].replace(tzinfo=timezone.utc).timestamp() > time.time())

    @app.route("/student/login", methods=["GET", "POST"])
    def pupil_login():
        if request.method == "POST":
            roll, pw = field("roll").upper(), request.form.get("password", "")
            if throttled(f"student {roll}"):
                flash("Too many wrong tries. Wait 15 minutes, or ask your teacher for a new password.")
                return render_template("pupil_login.html"), 429
            # The same roll no can exist in two batches, so the password decides which one it is.
            found = [with_id(s) for s in store.student.find({"roll": roll, "pw": {"$exists": True}}).limit(5)]
            tries = [s for s in found if check_password_hash(s["pw"], pw)]
            if not found:
                check_password_hash(dummy_hash, pw)
            if not tries:
                failed(f"student {roll}")
                flash("Roll no or password is wrong.")
                return with_device(app.make_response(render_template("pupil_login.html")))
            scan = session.get("scan")
            session.clear()
            g.pupil = tries[0]
            session.update(sid=g.pupil["id"], spw=g.pupil["pw"][-12:])
            if scan and g.now - scan[1] < SCAN_LOGIN_SECONDS:
                k = find("klass", scan[0])
                if is_open(k):
                    problem = admit(k)
                    if not problem:
                        return with_device(redirect(url_for("pupil_attend", kid=k["id"])))
                    flash(problem)
            return with_device(redirect(url_for("pupil_home")))
        if g.pupil:
            return redirect(url_for("pupil_home"))
        return with_device(app.make_response(render_template("pupil_login.html", scanned="scan" in session)))

    @app.get("/student")
    @pupil_only
    def pupil_home():
        held = session.get("entry")
        k = find("klass", held[0]) if held else None
        inside = k if is_open(k) and has_entry(k["id"]) else None
        return with_device(app.make_response(render_template(
            "pupil_home.html", b=find("batch", g.pupil["batch_id"]), inside=inside)))

    @app.get("/e/<token>")
    def pupil_enter(token):
        """Where the changing QR code leads when it is scanned with the phone's own camera."""
        k = klass_for_token(token, g.now)
        if not k:
            return render_template("message.html", title="This QR code has expired", student_link=True,
                                   text="Scan the code that is on the classroom screen now."), 410
        if not g.pupil:
            session["scan"] = [k["id"], g.now]
            return redirect(url_for("pupil_login"))
        problem = admit(k)
        if problem:
            return render_template("message.html", title="You cannot enter this class", text=problem), 403
        return redirect(url_for("pupil_attend", kid=k["id"]))

    @app.post("/student/scan")
    def pupil_scan():
        """The same check for the scanner inside the student page."""
        if not g.pupil:
            return jsonify(ok=False, text="Log in again.", url=url_for("pupil_login")), 401
        k = klass_for_token(request.form.get("token", ""), g.now)
        if not k:
            return jsonify(ok=False, text="That code just expired. Keep pointing at the screen."), 410
        problem = admit(k)
        if problem:
            return jsonify(ok=False, text=problem), 403
        return jsonify(ok=True, url=url_for("pupil_attend", kid=k["id"]))

    @app.route("/student/attend/<int:kid>", methods=["GET", "POST"])
    @pupil_only
    def pupil_attend(kid):
        def stop(title, text, code):
            return render_template("message.html", title=title, text=text, student_link=True), code

        k = find("klass", kid)
        if not k or not is_dynamic(k) or k["batch_id"] != g.pupil["batch_id"]:
            return stop("You cannot enter this class", "It is not a class of your batch.", 403)
        mark = store.mark.find_one({"_id": f"{kid}:{g.pupil['id']}"})
        problem = None
        if not mark:
            if not is_open(k):
                return stop("Attendance is closed", "Ask your teacher to add you.", 410)
            if not has_entry(kid):
                return stop("Scan the QR code first", "Scan the code on the classroom screen to enter.", 403)
            if request.method == "POST":
                device = request.cookies.get("device")
                if not valid_device(device):
                    problem = "Turn on cookies in your browser, then try again."
                else:
                    text, code = save_mark(k, g.pupil, device)
                    if code == 200:
                        return redirect(url_for("pupil_attend", kid=kid))
                    problem = text
        elif request.method == "POST":
            problem = "Your attendance was already marked."
        page = render_template("pupil_attend.html", k=k, mark=mark, problem=problem)
        return with_device(app.make_response((page, 409 if problem else 200)))

    @app.route("/student/password", methods=["GET", "POST"])
    @pupil_only
    def pupil_password():
        if request.method == "POST":
            pw = request.form.get("password", "")
            if not check_password_hash(g.pupil["pw"], request.form.get("current", "")):
                flash("Your current password is wrong.")
            elif len(pw) < MIN_PASSWORD:
                flash(f"Use a password of at least {MIN_PASSWORD} characters.")
            else:
                new = generate_password_hash(pw)
                store.student.update_one({"_id": g.pupil["id"]}, {"$set": {"pw": new}})
                session["spw"] = new[-12:]
                flash("Password changed.")
                return redirect(url_for("pupil_home"))
        return render_template("pupil_password.html")

    return app


app = create_app()        # Vercel loads this

if __name__ == "__main__":
    from waitress import serve
    try:
        app.prepare()
    except SetupNeeded as problem:
        raise SystemExit(str(problem))
    port = int(os.environ.get("PORT", 8000))
    print(f"Open http://localhost:{port}")
    # Keep X-Forwarded-Proto so links are https behind a tunnel or host proxy.
    serve(app, host=os.environ.get("HOST", "127.0.0.1"), port=port, threads=8,
          clear_untrusted_proxy_headers=False)
