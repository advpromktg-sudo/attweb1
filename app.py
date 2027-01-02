"""Attendance website: a rotating QR code plus a GPS check against the classroom.

All data is in MongoDB. Set MONGODB_URI first. Run on a computer with: python app.py
On Vercel, the variable "app" at the end of this file is the website.
"""
import base64
import csv
import hashlib
import hmac
import io
import math
import os
import re
import secrets
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from zoneinfo import ZoneInfo

import segno
from markupsafe import Markup, escape
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from jinja2.utils import htmlsafe_json_dumps
from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer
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
QR_SECONDS = max(1, float(os.environ.get("QR_SECONDS") or 7))            # each code stays on the screen this long
QR_GRACE_SECONDS = float(os.environ.get("QR_GRACE_SECONDS") or 3)        # for a scan that arrives late in a rush
QR_EARLY_SECONDS = 1     # the teacher's screen may be a moment ahead of the server
QR_AHEAD = 4             # codes sent to the teacher's screen at once, so slow internet never leaves it empty
ACCESS_MINUTES = float(os.environ.get("ACCESS_MINUTES") or 60)           # how long a scan lets a student in

# Each copy of the site keeps what every student needs in memory for a moment, so 500 phones do not
# ask the database for the same thing 500 times.
KLASS_CACHE_SECONDS = 3      # a change made through another copy of the site is seen after this long
STUDENTS_CACHE_SECONDS = 15
SCHEMA = 1               # raise this when Store._prepare changes, so that it runs once more

LOCK_SECONDS = 900       # wrong passwords are counted for this long

BY_CLASS = [("dept", 1), ("section", 1), ("roll", 1)]


class SetupNeeded(Exception):
    """The database cannot be used yet. The message tells the owner what to do."""


class Cache:
    """Values kept in memory for a few seconds. Requests that miss together wait for one database read."""

    def __init__(self):
        self.values, self.gates, self.lock = {}, {}, threading.Lock()

    def get(self, key, seconds, load):
        found = self.values.get(key)
        if found and found[0] > time.monotonic():
            return found[1]
        with self.lock:
            gate = self.gates.setdefault(key, threading.Lock())
        with gate:
            found = self.values.get(key)
            if found and found[0] > time.monotonic():
                return found[1]
            value = load()
            if len(self.values) > 500:
                self.clear()
            self.values[key] = (time.monotonic() + seconds, value)
            return value

    def clear(self):
        with self.lock:
            self.values, self.gates = {}, {}


class Store:
    """The MongoDB collections, opened on first use so a wrong setting shows a clear page."""

    def __init__(self, uri, name=None):
        self.uri, self.name, self.ready, self.lock = uri, name, False, threading.Lock()
        self.problem, self.retry_at = None, 0

    def open(self):
        with self.lock:
            if self.ready:
                return
            if self.problem and time.monotonic() < self.retry_at:
                # Do not make every waiting request try a dead database in turn.
                raise SetupNeeded(str(self.problem)) from self.problem.__cause__
            try:
                self._connect()
            except SetupNeeded as e:
                self.problem, self.retry_at = e, time.monotonic() + 3
                raise
            self.ready = True

    def _connect(self):
        if not self.uri:
            raise SetupNeeded("The database link is missing. Add an environment variable named MONGODB_URI "
                              "with your MongoDB Atlas link. On Vercel, redeploy after adding it.")
        if "<" in self.uri:
            raise SetupNeeded("MONGODB_URI still has a placeholder such as <db_password>. Replace it, including "
                              "the < and >, with your database user's real password.")
        client = None
        try:
            if not self.uri.startswith(("mongodb://", "mongodb+srv://")):
                raise InvalidURI("must start with mongodb+srv:// or mongodb://")
            client = MongoClient(self.uri, serverSelectionTimeoutMS=8000, maxPoolSize=5)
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
        finally:
            if client and sys.exc_info()[0]:
                client.close()

    def _prepare(self, db):
        self.db = db
        for name in ("teacher", "batch", "student", "klass", "mark", "fail", "meta", "counter", "entry"):
            setattr(self, name, db[name])
        # Only the first start after an update does the rest. Vercel may start many copies in a rush.
        if self.meta.find_one({"_id": "schema", "value": SCHEMA}):
            return
        self.teacher.create_index("email", unique=True)
        # Batch names used to be unique on their own. Two colleges may now use the same name.
        if "name_1" in self.batch.index_information():
            self.batch.drop_index("name_1")
        self.batch.create_index([("college", 1), ("name", 1), ("yop", 1)], unique=True)
        self.student.create_index([("batch_id", 1), ("roll", 1)], unique=True)
        self.klass.create_index([("teacher_id", 1), ("opened_at", -1)])
        # Students had passwords in one earlier version.
        self.student.update_many({"pw": {"$exists": True}}, {"$unset": {"pw": ""}})
        self.klass.create_index("batch_id")
        # Dynamic QR: the phones that scanned a code in time. Only the teacher's "not marked yet" count uses it.
        self.entry.create_index("klass_id")
        self.entry.create_index("expires_at", expireAfterSeconds=0)
        # A mark's _id is "class:student", so a student is counted once. This index allows a phone once.
        self.mark.create_index([("klass_id", 1), ("device", 1)], unique=True,
                               partialFilterExpression={"device": {"$type": "string"}})
        self.mark.create_index("klass_id")
        self.mark.create_index("student_id")
        self.mark.create_index("device")
        self.fail.create_index("key")
        self.fail.create_index("at", expireAfterSeconds=LOCK_SECONDS)
        self.meta.update_one({"_id": "schema"}, {"$set": {"value": SCHEMA}}, upsert=True)

    def saved(self, name, make):
        """A value made once and then shared by every copy of the site."""
        if not self.meta.find_one({"_id": name}):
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


@lru_cache(maxsize=64)
def qr_svg(link, error):
    return segno.make(link, error=error, micro=False).svg_inline(scale=8, border=3, omitsize=True)


def distance_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return 2 * 6371000 * math.asin(min(1, math.sqrt(a)))


def accuracy_limit(radius):
    """Worst GPS error accepted. A wide range can live with a vaguer fix."""
    return max(MAX_ACCURACY_M, radius / 4)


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
        return [[cell(v) for v in row] for row in book.worksheets[0].iter_rows(max_col=30, values_only=True)]
    except Exception as e:      # openpyxl raises many different errors for damaged files
        raise ValueError("unreadable Excel file") from e


# The columns of a student file, in order, with other headings that mean the same. "roll" is the college
# registration number. It had that name in the database from the first version.
STUDENT_COLUMNS = {
    "first": ("First name", "firstname"),
    "last": ("Last name", "lastname surname"),
    "dept": ("Dept", "dept department branch"),
    "section": ("Section", "section sec"),
    "email": ("Email", "email emailid emailaddress mail mailid"),
    "rhn": ("RHN ID", "rhnid rhn redhatid"),
    "roll": ("College registration no", "collegeregistrationno collegeregistrationnumber collegeregno registrationno "
             "registrationnumber registerno registernumber regno rollno roll rollnumber"),
    "phone": ("Phone no", "phoneno phno phone phonenumber mobile mobileno mobilenumber contactno"),
}


def clean_student(raw):
    """A student ready to save, or a sentence that says what is wrong."""
    s = {key: " ".join(raw.get(key, "").split()) for key in STUDENT_COLUMNS}
    missing = [STUDENT_COLUMNS[key][0].lower() for key, value in s.items() if not value and key != "rhn"]
    if missing:
        return "Enter the " + ", ".join(missing) + "."
    if max(map(len, s.values())) > 80:
        return "Each detail can have at most 80 letters."
    s["email"] = s["email"].lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s["email"]):
        return "The email is not valid."
    s["phone"] = re.sub(r"[\s().-]", "", s["phone"])
    if not re.fullmatch(r"\+?[0-9]{7,15}", s["phone"]):
        return "The phone no must have 7 to 15 digits."
    if s["rhn"].lower() in ("same", "same as email", "same as email id", s["email"]):
        s["rhn"] = s["email"]
    for key in ("roll", "dept", "section"):
        s[key] = s[key].upper()
    return {**s, "name": f"{s['first']} {s['last']}"}


def parse_students(table):
    """Good students, and the line numbers of bad ones. Columns are found by their headings if there are any."""
    rows, errors, order = [], [], list(STUDENT_COLUMNS)
    for n, row in enumerate(table, 1):
        if not any(c.strip() for c in row):
            continue
        if n == 1:
            heads = [next((key for key, (_, same) in STUDENT_COLUMNS.items()
                           if re.sub(r"[^a-z]", "", c.lower()) in same.split()), None) for c in row]
            if len(set(heads) - {None}) >= 3:
                missing = [label for key, (label, _) in STUDENT_COLUMNS.items() if key not in heads and key != "rhn"]
                if missing:
                    raise ValueError("The file has no column for: " + ", ".join(missing)
                                     + ". Download the Excel format and use its headings.")
                order = heads
                continue
        student = clean_student({key: c for key, c in zip(order, row) if key})
        if isinstance(student, str):
            errors.append(n)
        else:
            rows.append(student)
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
        raise ValueError("No students found in that file. Download the Excel format, fill every column (only RHN ID can be "
                         "empty) and upload it again.")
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
    cache = Cache()
    dummy_hash = lru_cache(lambda: generate_password_hash(secrets.token_hex(8)))    # slow, so made when needed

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
        g.now, g.user = time.time(), None
        # Student pages never need an account.
        if request.endpoint not in ("static", "student_page", "student_mark") and "uid" in session \
                and not (request.endpoint or "").startswith("pupil_"):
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
        return {"user": g.get("user"), "csrf": session["csrf"]}

    @app.after_request
    def headers(resp):
        if request.method == "POST" and g.get("user"):
            cache.clear()           # the teacher may have changed a class or its students
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def wants_json():
        return request.endpoint == "student_mark" or request.accept_mimetypes.best == "application/json"

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(e):
        if wants_json():
            return jsonify(ok=False, text=e.description), e.code
        return render_template("message.html", title="That did not work", text=e.description), e.code

    @app.errorhandler(PyMongoError)
    def db_error(e):
        print(f"Database problem: {type(e).__name__}: {e}", flush=True)
        text = "The database did not answer. Try again in a minute."
        if wants_json():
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
            ok = check_password_hash(row["pw"] if row else dummy_hash(), request.form.get("password", ""))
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
                {"batch_id": bid, "roll": s["roll"]},
                {"$set": {key: value for key, value in s.items() if key != "roll"}, "$setOnInsert": {"_id": new_id}},
                upsert=True) for new_id, s in zip(ids, good)])
        flash(f"Batch saved with {len(good)} students." if request.endpoint == "batches"
              else f"{len(good)} students saved.")
        if bad:
            flash("These lines were skipped because a detail is missing, or the email or phone no is not valid: "
                  + ", ".join(map(str, bad[:20])))

    def get_batch(bid):
        return find("batch", bid) or abort(404)

    @app.get("/batches/<int:bid>")
    @teacher_only
    def batch(bid):
        return show_batch(bid)

    def show_batch(bid, form=None, problem=None):
        now = int(time.time())
        running = store.klass.find({"batch_id": bid, "teacher_id": g.user["id"], "closes_at": {"$gt": now}})
        return render_template("batch.html", b=get_batch(bid), students=students_of(bid), running=listed(running),
                               form=form or {}, problem=problem), 422 if problem else 200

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
        form = {key: request.form.get(key, "") for key in STUDENT_COLUMNS}
        if request.form.get("rhn_same"):
            form["rhn"] = form["email"]
        student = clean_student(form)
        if isinstance(student, str):
            return show_batch(bid, form, student)
        try:
            store.add("student", batch_id=bid, **student)
        except DuplicateKeyError:
            return show_batch(bid, form, f"Registration no {student['roll']} is already in this batch.")
        flash(f"{student['name']} added.")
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
        store.student.delete_one({"_id": sid})
        flash(f"{s['name']} removed.")
        return redirect(url_for("batch", bid=s["batch_id"]))

    # ---------- taking attendance ----------
    def students_of(bid):
        return listed(store.student.find({"batch_id": bid}).sort(BY_CLASS))

    def klass_now(kid):
        """A class as students need it. Do not change the result: it is shared."""
        return cache.get(("klass", kid), KLASS_CACHE_SECONDS, lambda: find("klass", kid))

    def roster_now(bid):
        """The students of a batch with both name lists ready made. Do not change the result: it is shared."""
        def load():
            students = [{key: s[key] for key in ("id", "name", "roll", "dept", "section")} for s in students_of(bid)]
            groups = {}
            for s in sorted(students, key=lambda s: (s["dept"], s["name"].lower())):
                groups.setdefault(s["dept"], []).append(
                    f'<option value="{s["id"]}">{escape(s["name"])} ({escape(s["roll"])})</option>')
            return {"by_id": {s["id"]: s for s in students}, "json": htmlsafe_json_dumps(students),
                    "options": "".join(f'<optgroup label="{escape(dept)}">{"".join(names)}</optgroup>'
                                       for dept, names in groups.items())}
        return cache.get(("students", bid), STUDENTS_CACHE_SECONDS, load)

    def student_in(bid, sid):
        """One student of the batch. Somebody added a moment ago may not be in the list yet."""
        if type(sid) is not int:
            return None
        return roster_now(bid)["by_id"].get(sid) or with_id(store.student.find_one({"_id": sid, "batch_id": bid}))

    @app.get("/")
    @teacher_only
    def home():
        return render_template("home.html")

    def posted_place():
        """The location this device sent, or that the teacher typed."""
        lat, lng = number(request.form.get("lat"), -90, 90), number(request.form.get("lng"), -180, 180)
        if None in (lat, lng):
            return None
        acc = number(request.form.get("accuracy"), 0, 1e7)
        return {"lat": lat, "lng": lng, "accuracy": None if acc is None else round(acc)}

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
            half = request.form.get("session")
            if mode == "geo":
                place = posted_place()
            if mode not in ("dynamic", "geo"):
                flash("Choose Dynamic QR or Geo location.")
            elif half not in SESSIONS:
                flash("Choose FN or AN.")
            elif not subject or (timed and not minutes):
                flash("Enter a course. The closing time can be empty, or 1 to 1440 minutes.")
            elif mode == "geo" and not place:
                flash("The classroom location is missing. Wait for it to be found, or enter it by hand.")
            elif mode == "geo" and radius is None:
                flash(f"Enter a location range from {MIN_RANGE_M} to {MAX_RANGE_M} metres.")
            else:
                now = int(time.time())
                where = {**place, "room_name": field("room_name") or "the classroom", "radius": int(radius)} if mode == "geo" else {}
                kid = store.add("klass", teacher_id=g.user["id"], batch_id=bid, batch=b["name"], subject=subject,
                                mode=mode, session=half, opened_at=now,
                                closes_at=now + int(minutes * 60) if minutes else NO_END, **where)
                close_others(bid, kid)
                return redirect(url_for("klass", kid=kid))
            return redirect(url_for("take", bid=bid))
        return render_template("take.html", b=b, rotate=QR_SECONDS, half=session_of({"opened_at": time.time()}),
                               subjects=sorted(store.klass.distinct("subject", {"teacher_id": g.user["id"]})))

    SESSIONS = ("FN", "AN")         # forenoon and afternoon

    def session_of(k):
        """FN or AN. Classes from before this was asked get it from the time they started."""
        return k.get("session") or ("FN" if int(local(k["opened_at"], "%H")) < 13 else "AN")

    def column_titles(klasses):
        """"02-01-2027 FN" for each class. The course, then the time, is added only to tell two classes apart."""
        titles = [f"{local(k['opened_at'], '%d-%m-%Y')} {session_of(k)}" for k in klasses]
        for more in (lambda k: k["subject"], lambda k: local(k["opened_at"], "%I:%M %p")):
            titles = [f"{t} {more(k)}" if titles.count(t) > 1 else t for t, k in zip(titles, klasses)]
        return titles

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
    # Time is cut into slots of QR_SECONDS, and each slot of a class has its own token. The token is the class
    # number and a signature made with the secret key, so it is checked without asking the database.
    def slot_token(kid, slot):
        sig = hmac.new(app.config["SECRET_KEY"].encode(), f"dynamic-qr.{kid}.{slot}".encode(), hashlib.sha256)
        return base64.urlsafe_b64encode(kid.to_bytes(4, "big") + sig.digest()[:12]).decode().rstrip("=")

    def slot_codes(kid, now):
        """The code for this slot and the next ones. The teacher's screen shows each one exactly on time."""
        first, site, codes = int(now // QR_SECONDS), base_url or request.url_root.rstrip("/"), []
        for slot in range(first, first + QR_AHEAD):
            link = site + url_for("pupil_enter", token=slot_token(kid, slot))
            codes.append({"id": slot, "link": link, "qr": qr_svg(link, "l")})
        return codes

    def klass_for_token(token, now):
        """The open class whose current QR code this is, or None if it is old, early or made up."""
        if not re.fullmatch(r"[\w-]{22}", token, re.ASCII):
            return None
        kid = int.from_bytes(base64.urlsafe_b64decode(token + "==")[:4], "big")
        slots = range(int((now - QR_GRACE_SECONDS) // QR_SECONDS), int((now + QR_EARLY_SECONDS) // QR_SECONDS) + 1)
        if not any(hmac.compare_digest(token, slot_token(kid, slot)) for slot in slots):
            return None
        k = klass_now(kid)
        return k if is_open(k) and is_dynamic(k) else None

    def qr_sign(bid, uid):
        sig = hmac.new(app.config["SECRET_KEY"].encode(), f"batch-qr.{bid}.{uid}".encode(), hashlib.sha256)
        return sig.hexdigest()[:20]

    def qr_of(bid):
        """This teacher's QR code for a batch. It never changes, so it can be printed."""
        uid = g.user["id"]
        link = (base_url or request.url_root.rstrip("/")) + url_for(
            "student_page", bid=bid, uid=uid, sig=qr_sign(bid, uid))
        return link, qr_svg(link, "m")

    def close_others(bid, kid):
        """One QR code leads to one class, so opening a class closes this teacher's others in the batch."""
        now = int(time.time())
        others = [k["_id"] for k in store.klass.find({"batch_id": bid, "teacher_id": g.user["id"],
                                                      "_id": {"$ne": kid}, "closes_at": {"$gt": now}}, {"_id": 1})]
        if others:
            store.klass.update_many({"_id": {"$in": others}}, {"$set": {"closes_at": now}, "$inc": {"round": 1}})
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
        return render_template("klass.html", k=k, title=column_titles([k])[0], roster=roster(k), how=how,
                               is_open=is_open(k), dynamic=is_dynamic(k), no_end=k["closes_at"] == NO_END,
                               bad_link=bad_address())

    @app.get("/class/<int:kid>/live")
    @teacher_only
    def klass_live(kid):
        k, marks, now = my_klass(kid), marks_of(kid), time.time()
        out = {"left": max(0, int(k["closes_at"] - now)), "marks": {
            sid: {"at": local(m["marked_at"], "%I:%M %p"), "how": how(m), "flag": m["flag"]}
            for sid, m in marks.items()}}
        if out["left"]:
            out["no_end"] = k["closes_at"] == NO_END
            if is_dynamic(k):
                inside = {e.get("device") for e in store.entry.find({"klass_id": kid}, {"device": 1})}
                out["waiting"] = len(inside - {m["device"] for m in marks.values()})
                out["codes"], out["rotate"] = slot_codes(kid, time.time()), QR_SECONDS * 1000
                out["now"] = time.time() * 1000
            else:
                out["link"], out["qr"] = qr_of(k["batch_id"])
        return jsonify(out)

    @app.post("/class/<int:kid>/time")
    @teacher_only
    def klass_time(kid):
        k, now = my_klass(kid), int(time.time())
        action, change = request.form.get("action"), {}
        if action == "close":
            closes, change = now, {"$inc": {"round": 1}}
            store.entry.delete_many({"klass_id": kid})      # students who scanned but did not mark are out
        elif action == "open":
            closes = NO_END
            close_others(k["batch_id"], kid)
        else:
            closes = min(max(now, k["closes_at"]) + 300, NO_END)
        store.klass.update_one({"_id": kid}, {"$set": {"closes_at": closes}, **change})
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

    WHO = ["College registration no", "First name", "Last name", "Dept", "Section", "Email", "RHN ID", "Phone no"]

    def who_cells(s):
        # Students saved by an earlier version have one name and no contact details.
        return [s["roll"], s.get("first") or s["name"], s.get("last", ""), s["dept"], s["section"],
                s.get("email", ""), s.get("rhn", ""), s.get("phone", "")]

    def excel_file(name, title, header, lines):
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter

        book = Workbook(write_only=True)
        sheet = book.create_sheet(title)
        sheet.freeze_panes = "A2"
        for n, head in enumerate(header, 1):
            widest = max([len(head)] + [len(str(line[n - 1])) for line in lines])
            sheet.column_dimensions[get_column_letter(n)].width = min(widest, 45) + 3

        def cell(value, bold=False):
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)
            c = WriteOnlyCell(sheet, value)
            if isinstance(value, str):
                c.data_type = "s"           # text that starts with = must not run as a formula
            if bold:
                c.font = Font(bold=True)
            return c

        sheet.append([cell(head, bold=True) for head in header])
        for line in lines:
            sheet.append([cell(value) for value in line])
        out = io.BytesIO()
        book.save(out)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
        return Response(out.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @app.get("/class/<int:kid>/excel")
    @teacher_only
    def klass_excel(kid):
        k = my_klass(kid)
        return excel_file(f"{k['subject']}_{local(k['opened_at'], '%Y-%m-%d')}_{session_of(k)}",
                          "Attendance", WHO + [column_titles([k])[0], "Time", "How", "Check"],
                          [who_cells(r) + ["Present" if r["marked_at"] else "Absent",
                                           local(r["marked_at"]) if r["marked_at"] else "", how(r), r["flag"] or ""]
                           for r in roster(k)])

    @app.get("/batches/<int:bid>/report")
    @teacher_only
    def report(bid):
        """One column for each class. Shows the newest day first, or the chosen day, or all days."""
        b, subject, day = get_batch(bid), request.args.get("subject", ""), request.args.get("day", "")
        scope = {"batch_id": bid} if g.user["is_admin"] else {"batch_id": bid, "teacher_id": g.user["id"]}
        every = [dict(k, day=local(k["opened_at"], "%Y-%m-%d"), session=session_of(k))
                 for k in listed(store.klass.find(scope).sort("opened_at", -1))]
        taken = [k for k in every if not subject or k["subject"] == subject]
        days = list(dict.fromkeys(k["day"] for k in every))
        if not day:
            day = taken[0]["day"] if taken else "all"
        if day != "all":
            taken = [k for k in taken if k["day"] == day]
        taken.sort(key=lambda k: (k["day"], k["session"] != "FN", k["opened_at"]))
        for k, title in zip(taken, column_titles(taken)):
            k["title"] = title
        here, by_class = set(), {}
        for m in store.mark.find({"klass_id": {"$in": [k["id"] for k in taken]}}, {"klass_id": 1, "student_id": 1}):
            here.add((m["klass_id"], m["student_id"]))
            by_class[m["klass_id"]] = by_class.get(m["klass_id"], 0) + 1
        lines = []
        for s in students_of(bid):
            cells = ["Present" if (k["id"], s["id"]) in here else "Absent" for k in taken]
            n = cells.count("Present")
            lines.append(dict(s, cells=cells, held=len(taken), present=n, pct=round(100 * n / len(taken)) if taken else None))
        if request.args.get("format") == "excel":
            return excel_file(f"{b['name']}_{subject or 'all'}_{'all_days' if day == 'all' else day}_report", "Report",
                              WHO + [k["title"] for k in taken] + ["Classes held", "Present", "Percent"],
                              [who_cells(r) + r["cells"] + [r["held"], r["present"], "" if r["pct"] is None else r["pct"]]
                               for r in lines])
        return render_template("report.html", b=b, lines=lines, subject=subject, day=day,
                               days=[(d, f"{d[8:]}-{d[5:7]}-{d[:4]}") for d in days],
                               subjects=sorted({k["subject"] for k in every}),
                               taken=taken, by_class=by_class, now=time.time())

    # ---------- student side ----------
    @app.get("/q/<int:bid>/<int:uid>/<sig>")
    def student_page(bid, uid, sig):
        """The permanent QR code leads here, and then to the class that is open now."""
        if not hmac.compare_digest(sig.encode(), qr_sign(bid, uid).encode()):
            abort(404)
        k = cache.get(("open", bid, uid), KLASS_CACHE_SECONDS, lambda: with_id(store.klass.find_one(
            {"batch_id": bid, "teacher_id": uid, "closes_at": {"$gt": time.time()}},
            sort=[("opened_at", -1), ("_id", -1)])))
        if not is_open(k):
            return render_template("message.html", title="Attendance is not open now",
                                   text="Wait for your teacher to start it, then scan the same QR code again."), 410
        if is_dynamic(k):
            return render_template("message.html", title="This class uses the changing QR code",
                                   text="Scan the code on the classroom screen.", student_link=True), 410
        kid = k["id"]
        resp = app.make_response(render_template("student.html", k=k, students=roster_now(bid)["json"], last=last_student(),
                                                 ticket=tickets().dumps(kid)))
        return with_device(resp)

    def with_device(resp):
        """Remember this phone, so that it can mark only one student in a class."""
        if not valid_device(request.cookies.get("device")):
            set_device(resp, secrets.token_hex(16))
        return resp

    def set_device(resp, device):
        resp.set_cookie("device", device, max_age=400 * 86400, httponly=True, samesite="Lax",
                        secure=request.is_secure or app.config["SESSION_COOKIE_SECURE"])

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
        k = klass_now(kid)
        if not is_open(k) or is_dynamic(k):
            return no("Attendance is closed. Ask your teacher to add you.", 410)
        device = request.cookies.get("device")
        if not valid_device(device):
            return no("Turn on cookies in your browser, then scan the QR code again.")
        student = student_in(k["batch_id"], body.get("student"))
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
        text, code, _ = save_mark(k, student, device, distance=round(away), accuracy=round(acc))
        resp = jsonify(ok=code == 200, text=text)
        return (remember(resp, student) if code == 200 else resp), code

    def names():
        return URLSafeSerializer(app.config["SECRET_KEY"], salt="last-student")

    def remember(resp, student):
        """Keep the chosen name in this browser. It only fills in the name next time and proves nothing."""
        resp.set_cookie("student", names().dumps([student["id"], student["name"], student["roll"]]), max_age=400 * 86400, httponly=True, samesite="Lax",
                        secure=request.is_secure or app.config["SESSION_COOKIE_SECURE"])
        return resp

    def last_student():
        try:
            saved = names().loads(request.cookies.get("student", ""))
        except BadSignature:
            return None
        if type(saved) is int:          # a cookie from an earlier version held only the id
            return find("student", saved)
        return dict(zip(("id", "name", "roll"), saved))

    def save_mark(k, student, device, distance=None, accuracy=None):
        """Save attendance once for each student and each phone. Returns a message, an HTTP code and the time."""
        kid, sid = k["id"], student["id"]
        # One query for everything this phone and this student did before.
        past = list(store.mark.find({"$or": [{"device": device}, {"student_id": sid}]},
                                    {"klass_id": 1, "student_id": 1, "device": 1, "marked_at": 1}))
        already = next((m for m in past if m["klass_id"] == kid and m["student_id"] == sid), None)

        def repeated(m):
            if m["device"] == device:
                return f"{student['name']}, you were already marked present.", 200, m["marked_at"]
            return (f"{student['name']} is already marked present. If that was not you, "
                    "tell your teacher."), 409, None

        if already:
            return repeated(already)
        if any(m["klass_id"] == kid and m["device"] == device for m in past):
            return "This phone already marked another student in this class.", 409, None
        flag = ""
        phones = {m["device"] for m in past if m["student_id"] == sid and m["device"]}
        if any(m["student_id"] != sid for m in past):
            flag = "Phone used by another student before"
        elif phones and device not in phones:
            flag = "Different phone from last time"
        at = int(time.time())
        try:
            store.mark.insert_one({"_id": f"{kid}:{sid}", "klass_id": kid, "student_id": sid, "device": device,
                                   "distance": distance, "accuracy": accuracy, "flag": flag,
                                   "marked_at": at})
        except DuplicateKeyError:
            # Two requests at once. A phone that sent its own request twice is still marked.
            first = store.mark.find_one({"_id": f"{kid}:{sid}"})
            return repeated(first) if first else (
                "This phone already marked another student in this class.", 409, None)
        return f"{student['name']}, you are marked present.", 200, at

    # ---------- student side, Dynamic QR ----------
    # The QR code only opens the door. A scan in time puts an "entry" for this class and this phone in the signed
    # session cookie, and from then on the entry is checked, never the QR code. Students have no password.
    def admit(k, resp):
        """Give this phone access to the class."""
        device = request.cookies.get("device")
        if not valid_device(device):
            device = secrets.token_hex(16)
            set_device(resp, device)
        store.entry.replace_one({"_id": f"{k['id']}:{device}"}, {
            "klass_id": k["id"], "device": device,
            "expires_at": datetime.fromtimestamp(g.now + ACCESS_MINUTES * 60, timezone.utc)}, upsert=True)
        session["entry"] = [k["id"], device, k.get("round", 0), int(g.now)]
        return resp

    def has_entry(k):
        """Closing a class raises its "round", which ends every entry made before."""
        held = session.get("entry") or []
        return (held[:3] == [k["id"], request.cookies.get("device"), k.get("round", 0)] and len(held) == 4
                and held[3] + ACCESS_MINUTES * 60 > time.time())

    def mark_of_phone(kid):
        """What this phone marked. Only a browser that marked in this class needs to ask the database."""
        device = request.cookies.get("device")
        if session.get("marked") != kid:
            return None
        return store.mark.find_one({"klass_id": kid, "device": device}) if valid_device(device) else None

    @app.get("/student")
    def pupil_home():
        held = session.get("entry")
        k = klass_now(held[0]) if held else None
        inside = k if is_open(k) and has_entry(k) and not mark_of_phone(k["id"]) else None
        return with_device(app.make_response(render_template(
            "pupil_home.html", last=last_student(), inside=inside)))

    @app.get("/e/<token>")
    def pupil_enter(token):
        """Where the changing QR code leads when it is scanned with the phone's own camera."""
        k = klass_for_token(token, g.now)
        if not k:
            return render_template("message.html", title="This QR code has expired", student_link=True,
                                   text="Scan the code that is on the classroom screen now."), 410
        return admit(k, redirect(url_for("pupil_attend", kid=k["id"])))

    @app.post("/student/scan")
    def pupil_scan():
        """The same check for the scanner inside the student page."""
        k = klass_for_token(request.form.get("token", ""), g.now)
        if not k:
            return jsonify(ok=False, text="That code just expired. Keep pointing at the screen."), 410
        return admit(k, jsonify(ok=True, url=url_for("pupil_attend", kid=k["id"])))

    @app.route("/student/attend/<int:kid>", methods=["GET", "POST"])
    def pupil_attend(kid):
        def stop(title, text, code):
            if wants_json():
                return jsonify(ok=False, text=text), code
            return render_template("message.html", title=title, text=text, student_link=True), code

        def done():
            url = url_for("pupil_attend", kid=kid)
            return jsonify(ok=True, url=url) if wants_json() else redirect(url)

        k = klass_now(kid)
        if not k or not is_dynamic(k):
            return stop("Scan the QR code first", "Scan the code on the classroom screen to enter.", 403)
        sid = request.form.get("student", type=int)
        just = session.pop("just", None) if request.method == "GET" else None
        # Right after marking, the signed cookie already says so. Later visits ask the database.
        mark = ({"student_id": just[1], "marked_at": just[2]} if just and just[0] == kid else mark_of_phone(kid))
        if mark:
            if request.method == "POST" and sid == mark["student_id"]:
                return done()
            problem = None
            if request.method == "POST":
                problem = "This phone already marked attendance in this class. One phone can mark only one student."
                if wants_json():
                    return jsonify(ok=False, text=problem), 409
            return render_template("pupil_attend.html", k=k, mark=mark, problem=problem,
                                   who=student_in(k["batch_id"], mark["student_id"])), 409 if problem else 200
        if not is_open(k):
            return stop("Attendance is closed", "Ask your teacher to add you.", 410)
        if not has_entry(k):
            return stop("Scan the QR code first", "Scan the code on the classroom screen to enter.", 403)
        problem, code = None, 200
        if request.method == "POST":
            who = student_in(k["batch_id"], sid)
            if not who:
                problem, code = "Choose your name.", 400
            else:
                problem, code, at = save_mark(k, who, request.cookies["device"])
                if code == 200:
                    session["marked"], session["just"] = kid, [kid, sid, at]
                    return remember(done(), who)
            if wants_json():
                return jsonify(ok=False, text=problem), code
        names_list = roster_now(k["batch_id"])
        if request.method == "GET":
            who = names_list["by_id"].get((last_student() or {}).get("id"))
        options = names_list["options"]
        if who:
            options = options.replace(f'value="{who["id"]}"', f'value="{who["id"]}" selected', 1)
        return render_template("pupil_attend.html", k=k, options=Markup(options), who=who, problem=problem), code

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
    serve(app, host=os.environ.get("HOST", "127.0.0.1"), port=port, threads=32,
          clear_untrusted_proxy_headers=False)
