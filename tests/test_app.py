"""Needs a MongoDB server. Set MONGODB_TEST_URI, or run one on this computer."""
import io
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from openpyxl import Workbook, load_workbook
from pymongo import MongoClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod

URI = os.environ.get("MONGODB_TEST_URI", "mongodb://127.0.0.1:27017")
LAT, LNG = 13.0105, 80.2354
HEAD = b"First name,Last name,Dept,Section,Email,RHN ID,College registration no,Phone no\n"


def today(session):
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d-%m-%Y ") + session


def sheet(response):
    assert response.mimetype.endswith("spreadsheetml.sheet") and ".xlsx" in response.headers["Content-Disposition"]
    return [list(row) for row in load_workbook(io.BytesIO(response.data)).active.iter_rows(values_only=True)]


@pytest.fixture
def site(monkeypatch):
    for name in ("BASE_URL", "SECRET_KEY", "VERCEL", "VERCEL_ENV"):
        monkeypatch.delenv(name, raising=False)
    db = "attendance_test_" + secrets.token_hex(6)      # a new database for each test, removed after it
    site = appmod.create_app(URI, db)
    site.prepare()
    yield site
    MongoClient(URI).drop_database(db)


def csrf(c, path):
    return re.search(r'csrf(?:" value)?="(\w+)"', c.get(path).text).group(1)


def post(c, path, page=None, **data):
    return c.post(path, data={"csrf": csrf(c, page or path), **data})


@pytest.fixture
def teacher(site):
    c = site.test_client()
    r = post(c, "/setup", name="T", password="longpass1")
    assert r.status_code == 302
    post(c, "/batches", college="Anna", name="2024", yop="2028")
    upload(c, HEAD + b"Anu,K,CSE,A,Anu@x.in,same,1,98765 43210\nBala,M,CSE,A,bala@x.in,,2,9876543211\n"
           b"=Cmd(),R,ECE,B,cmd@x.in,rhn-3,3,+919876543212", "s.csv")
    start(c)
    return c


def start(c, **data):
    return post(c, "/batches/1/take", **{"mode": "geo", "lat": LAT, "lng": LNG, "room_name": "R1", "subject": "CN", "session": "FN", "minutes": 10, "radius": 40, **data})


def upload(c, data, name):
    return c.post("/batches/1/students", data={"csrf": csrf(c, "/batches/1"), "file": (io.BytesIO(data), name)},
                  follow_redirects=True).text


def scan(site, teacher, client=None):
    c = client or site.test_client()
    link = teacher.get("/class/1/live").json["link"]
    html = c.get(link[link.index("/q/"):]).text
    return c, re.search(r'data-ticket="([^"]+)"', html).group(1)


def mark(c, ticket, student=1, lat=LAT, lng=LNG, accuracy=10):
    return c.post("/a/1", json=dict(ticket=ticket, student=student, lat=lat, lng=lng, accuracy=accuracy))


def test_distance():
    assert appmod.distance_m(0, 0, 0, 1) == pytest.approx(111195, rel=1e-3)


def test_present_inside(site, teacher):
    c, t = scan(site, teacher)
    assert mark(c, t).json["ok"]
    assert teacher.get("/class/1/live").json["marks"]["1"]["how"] == "0 m away"
    assert mark(c, t).json["ok"]                       # same phone, same student: harmless repeat
    assert mark(c, t, student=2).status_code == 409    # same phone, friend
    c2, t2 = scan(site, teacher)
    assert mark(c2, t2).status_code == 409             # other phone, same student


@pytest.mark.parametrize("kw,code", [
    ({"lat": LAT + 0.002}, 403), ({"accuracy": 500}, 422), ({"accuracy": 101}, 422), ({"lat": LAT + 45 / 111195, "accuracy": 30}, 403), ({"lat": "nan"}, 400),
    ({"lat": None}, 400), ({"accuracy": -5}, 400), ({"student": 99}, 400), ({"student": [1]}, 400),
])
def test_refused(site, teacher, kw, code):
    c, t = scan(site, teacher)
    assert mark(c, t, **kw).status_code == code
    assert teacher.get("/class/1/live").json["marks"] == {}


def test_vague_gps_cannot_widen_room(site, teacher):
    c, t = scan(site, teacher)
    assert mark(c, t, lat=LAT + 90 / 111195, accuracy=49).status_code == 403


def test_range_set_when_starting(site, teacher):
    for bad in ("9", "10001", "nan", "x"):
        assert start(teacher, radius=bad).location == "/batches/1/take"
    assert start(teacher, radius="10000").location == "/class/2"
    assert 'value="10000"' in teacher.get("/class/2").text


def test_new_qr_with_new_range(site, teacher):
    away = LAT + 90 / 111195
    old = teacher.get("/class/1/live").json["link"]
    c, t = scan(site, teacher)
    assert mark(c, t, lat=away).status_code == 403
    post(teacher, "/class/1/range", page="/class/1", radius=5)      # out of limits, ignored
    assert mark(c, t, lat=away).status_code == 403
    post(teacher, "/class/1/range", page="/class/1", radius=100)
    assert teacher.get("/class/1/live").json["link"] == old             # the QR code stays the same
    c, t = scan(site, teacher)
    assert mark(c, t, lat=away).json["ok"]
    post(teacher, "/class/1/range", page="/class/1", radius=20)
    c2, t2 = scan(site, teacher)
    assert mark(c2, t2, student=2, lat=away).status_code == 403


def test_range_is_owner_only(site, teacher):
    post(teacher, "/account", action="add", name="U", email="u@x.in", password="longpass2")
    u = site.test_client()
    post(u, "/login", email="u@x.in", password="longpass2")
    assert post(u, "/class/1/range", page="/", radius=500).status_code == 404
    assert 'value="40"' in teacher.get("/class/1").text


def test_wide_range_accepts_vaguer_gps(site, teacher):
    post(teacher, "/class/1/range", page="/class/1", radius=10000)
    c, t = scan(site, teacher)
    assert mark(c, t, accuracy=3000).status_code == 422
    assert mark(c, t, lat=LAT + 10100 / 111195).status_code == 403
    assert mark(c, t, lat=LAT + 9900 / 111195, accuracy=400).json["ok"]


def test_admin_logs_in_without_email(site, teacher):
    post(teacher, "/account", action="add", name="U", email="u@x.in", password="longpass2")
    c = site.test_client()
    assert 'name="email"' not in c.get("/login").text
    assert 'name="email"' in c.get("/login?teacher=1").text
    post(c, "/login", password="longpass2")             # another teacher's password is not enough
    assert c.get("/").status_code == 302
    post(c, "/login", password="longpass1")
    assert "Add a teacher" in c.get("/account").text
    u = site.test_client()
    post(u, "/login", email="u@x.in", password="longpass2")
    assert "Add a teacher" not in u.get("/account").text


def test_excel_import(teacher):
    book = Workbook()
    # The headings decide the columns, so another order and an extra column are fine.
    for row in (["Reg No", "First Name", "Last Name", "Department", "Sec", "Email ID", "Ph.No", "Notes", "RHN ID"],
                [101.0, "Devi", "S", "cse", "A", "Devi@X.in", 9876543210, "hi", "Same as Email"], [None] * 9,
                [102, "Ezhil", "V", None, "A", "e@x.in", "9876543210"], [103, "Gopi", "V", "IT", "A", "nomail", "9876543210"],
                [104, "Hari", "V", "IT", "A", "h@x.in", "12"],
                ["105", " Farah  B ", "N", "ECE", "B", "f@x.in", "+91 98765-43210", None, None]):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    html = upload(teacher, out.getvalue(), "s.xlsx")
    assert "2 students saved" in html and "not valid: 4, 5, 6<" in html
    assert ('<td>101</td><td class="who">Devi S</td><td>CSE</td><td>A</td><td>devi@x.in</td><td>devi@x.in</td>'
            '<td>9876543210</td>') in html
    assert "Farah B N" in html and "+919876543210" in html
    assert "1 students saved" in upload(teacher, b"Gopi,K,CSE,A,g@x.in,,9,9876543210", "s.csv")       # no headings
    assert "no column for: First name, Last name, Email, Phone no" in upload(teacher, b"Roll no,Name,Dept,Section\n9,A,B,C", "s.csv")
    assert "No students found" in upload(teacher, b"hello", "s.csv")
    assert "could not be read" in upload(teacher, b"PKjunk", "s.xlsx")
    assert "could not be read" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xlsx")
    assert "old .xls" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xls")
    ready = teacher.get("/static/student-format.xlsx").data
    assert "2 students saved" in upload(teacher, ready, "student-format.xlsx")
    assert "student-format.csv" not in teacher.get("/batches").text and "CSV</a>" not in teacher.get("/batches/1").text


def test_qr_is_permanent(site, teacher, monkeypatch):
    link = teacher.get("/class/1/live").json["link"]
    path = link[link.index("/q/"):]
    c, t = scan(site, teacher)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 500)
    assert c.get(path).status_code == 200 and mark(c, t).json["ok"]
    monkeypatch.setattr(time, "time", lambda: real() + 700)             # the 10 minutes are over
    assert c.get(path).status_code == 410
    start(teacher, minutes="")                                          # the next class, with no closing time
    monkeypatch.setattr(time, "time", lambda: real() + 20 * 86400)
    live = teacher.get("/class/2/live").json
    assert live["link"] == link and live["no_end"]
    assert 'data-url="/a/2"' in c.get(path).text
    assert "<svg" in teacher.get("/batches/1/qr").text
    monkeypatch.setattr(time, "time", real)
    assert c.get(path[:-1] + ("0" if path[-1] != "0" else "1")).status_code == 404
    assert mark(c, t + "x").status_code == 410


def test_one_open_class_for_each_batch(site, teacher):
    link = teacher.get("/class/1/live").json["link"]
    start(teacher, minutes="")
    assert teacher.get("/class/1/live").json["left"] == 0
    post(teacher, "/class/1/time", page="/class/1", action="open")
    assert teacher.get("/class/2/live").json["left"] == 0
    assert 'data-url="/a/1"' in site.test_client().get(link[link.index("/q/"):]).text


def test_ticket_forged_missing_or_closed(site, teacher):
    c, t = scan(site, teacher)
    assert mark(c, t + "x").status_code == 410
    assert c.post("/a/1", data="hi").status_code == 400
    post(teacher, "/class/1/time", page="/class/1", action="close")
    assert mark(c, t).status_code == 410


def test_flags_a_new_phone(site, teacher):
    c, t = scan(site, teacher)
    mark(c, t)
    start(teacher)
    c2 = site.test_client()
    link = teacher.get("/class/2/live").json["link"]
    t2 = re.search(r'data-ticket="([^"]+)"', c2.get(link[link.index("/q/"):]).text).group(1)
    assert mark(c2, t2).status_code == 410             # ticket belongs to class 2
    r = c2.post("/a/2", json=dict(ticket=t2, student=1, lat=LAT, lng=LNG, accuracy=5))
    assert r.json["ok"]
    assert "Different phone" in teacher.get("/class/2/live").json["marks"]["1"]["flag"]


def test_manual_mark_reports_and_csv(site, teacher):
    post(teacher, "/class/1/toggle/3", page="/class/1", to="present")
    post(teacher, "/class/1/toggle/2", page="/class/1", to="present")
    post(teacher, "/class/1/toggle/2", page="/class/1", to="absent")
    head, *rows = sheet(teacher.get("/class/1/excel"))
    assert head[:9] == ["College registration no", "First name", "Last name", "Dept", "Section", "Email", "RHN ID",
                        "Phone no", today("FN")]
    assert [r[8] for r in rows] == ["Absent", "Absent", "Present"]
    assert rows[0][:8] == ["1", "Anu", "K", "CSE", "A", "anu@x.in", "anu@x.in", "9876543210"]
    cell = load_workbook(io.BytesIO(teacher.get("/class/1/excel").data)).active["B4"]
    assert cell.value == "=Cmd()" and cell.data_type == "s"         # text, not a formula
    assert teacher.get("/class/1/csv").status_code == 404
    assert "100%" in teacher.get("/batches/1/report").text
    assert [r[8:] for r in sheet(teacher.get("/batches/1/report?format=excel&subject=CN"))[1:]] == [
        ["Absent", 1, 0, 0], ["Absent", 1, 0, 0], ["Present", 1, 1, 100]]


def test_report_has_a_column_for_each_class_of_the_day(site, teacher, monkeypatch):
    first = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=1)).replace(hour=9, minute=15, second=0)
    morning = first.timestamp()                                             # the clock only moves forward
    d1, d2 = (f"{first + timedelta(days=n):%d-%m-%Y}" for n in (0, 1))
    day1, day2 = (f"{first + timedelta(days=n):%Y-%m-%d}" for n in (0, 1))
    def at(hours):
        monkeypatch.setattr(time, "time", lambda: morning + hours * 3600)
    def columns(c=teacher, **q):
        return sheet(c.get("/batches/1/report", query_string={"format": "excel", **q}))
    def chosen(hours):
        at(hours)
        return re.search(r'value="(..)" required checked', teacher.get("/batches/1/take").text).group(1)
    post(teacher, "/class/1/delete", page="/class/1")
    assert "No classes yet" in teacher.get("/batches/1/report").text and len(columns()[0]) == 11
    assert chosen(0) == "FN"
    start(teacher, session="FN")
    post(teacher, "/class/2/toggle/1", page="/class/2", to="present")
    assert [chosen(3.7), chosen(3.8)] == ["FN", "AN"]                       # AN from 1 PM
    start(teacher, session="AN", subject="DBMS")
    assert start(teacher, session="").location == "/batches/1/take"
    head, *rows = columns()
    assert head[8:] == [f"{d1} FN", f"{d1} AN", "Classes held", "Present", "Percent"]
    assert rows[0][8:] == ["Present", "Absent", 2, 1, 50]
    at(5); start(teacher, session="FN", subject="OS")                       # two classes in one session
    assert columns()[0][8:11] == [f"{d1} FN CN", f"{d1} FN OS", f"{d1} AN"]
    at(24); start(teacher, session="FN")
    assert columns()[0][8:-3] == [f"{d2} FN"]                          # the newest day by itself
    assert len(columns(day=day1)[0]) == 14 and len(columns(day="all")[0]) == 15
    assert columns(day="all", subject="CN")[0][8:-3] == [f"{d1} FN", f"{d2} FN"]
    page = teacher.get(f"/batches/1/report?day={day1}").text
    assert f"<th>{d1} AN</th>" in page and f"{d2} FN" not in page
    assert "No class for this course" in teacher.get(f"/batches/1/report?day={day2}&subject=OS").text

    post(teacher, "/account", action="add", name="U", email="u@x.in", password="longpass2")
    u = site.test_client()
    post(u, "/login", email="u@x.in", password="longpass2")
    assert len(columns(u)[0]) == 11
    start(u, session="AN", subject="AI")
    assert columns(u, day="all")[0][8:-3] == [f"{d2} AN"]              # a teacher sees only their own
    assert columns()[0][8:-3] == [f"{d2} FN", f"{d2} AN"]         # the admin sees everybody's
    db = MongoClient(URI)[dbname(site)]
    db.klass.update_many({}, {"$unset": {"session": ""}})                   # classes from an earlier version
    assert columns(day=day1, subject="DBMS")[0][8] == f"{d1} AN"


def test_whole_batch_uses_one_qr(site, teacher):
    post(teacher, "/batches", college="Anna", name="empty", yop="2029")
    assert teacher.get("/batches/2/take").location == "/batches/2"
    page = teacher.get("/batches/1/take").text
    assert 'name="dept"' not in page and 'name="section"' not in page
    for student in (1, 3):                              # CSE A and ECE B
        c, t = scan(site, teacher)
        assert mark(c, t, student=student).json["ok"]
    assert set(teacher.get("/class/1/live").json["marks"]) == {"1", "3"}


def test_access(site, teacher):
    anon = site.test_client()
    for p in ("/", "/batches", "/batches/1", "/batches/1/take", "/batches/1/report", "/class/1", "/class/1/live", "/class/1/excel", "/account"):
        assert anon.get(p).status_code == 302
    assert teacher.post("/batches", data={"name": "x"}).status_code == 400   # no csrf
    post(teacher, "/account", action="add", name="U", email="u@x.in", password="longpass2")
    u = site.test_client()
    post(u, "/login", email="u@x.in", password="longpass2")
    assert u.get("/class/1").status_code == 404
    assert post(u, "/batches/1/delete", page="/batches/1").status_code == 403
    assert post(u, "/account", action="add", name="V", email="v@x.in", password="longpass3").status_code == 403


def test_first_account_and_login_limit(site):
    c = site.test_client()
    assert c.get("/login").location == "/setup"
    post(c, "/setup", name="T", password="short")
    assert c.get("/login").location == "/setup"         # still no account
    late = site.test_client()
    token = csrf(late, "/setup")
    post(c, "/setup", name="T", password="longpass1")
    assert late.get("/setup").location == "/login"      # closed after the first account
    late.post("/setup", data=dict(csrf=token, name="X", password="longpass9"))
    assert late.get("/").location == "/login"
    d = site.test_client()
    for _ in range(8):
        post(d, "/login", password="no")
    assert post(d, "/login", password="longpass1").status_code == 429


def test_https_link_behind_proxy(site, teacher):
    c = site.test_client()
    proxy = {"base_url": "http://abc.trycloudflare.com", "headers": {"X-Forwarded-Proto": "https"}}
    token = re.search(r'name="csrf" value="(\w+)"', c.get("/login", **proxy).text).group(1)
    c.post("/login", data=dict(csrf=token, password="longpass1"), **proxy)
    link = c.get("/class/1/live", **proxy).json["link"]
    assert link.startswith("https://abc.trycloudflare.com/q/1/1/")


def test_removing_things_removes_their_marks(site, teacher):
    for student in (1, 2):
        c, t = scan(site, teacher)
        assert mark(c, t, student=student).json["ok"]
    post(teacher, "/students/1/delete", page="/batches/1")
    assert set(teacher.get("/class/1/live").json["marks"]) == {"2"}
    post(teacher, "/batches/1/delete", page="/batches/1")
    assert teacher.get("/class/1").status_code == 404
    assert teacher.get("/").status_code == 200


def test_two_phones_at_once_give_one_mark(site, teacher):
    from concurrent.futures import ThreadPoolExecutor
    phones = [scan(site, teacher) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(pool.map(lambda p: mark(*p).status_code, phones))
    assert codes == [200] + [409] * 7


def test_every_copy_of_the_site_shares_secrets_and_lockout(site, teacher, monkeypatch):
    other = appmod.create_app(URI, dbname(site))
    link = teacher.get("/class/1/live").json["link"]
    page = other.test_client().get(link[link.index("/q/"):])
    assert page.status_code == 200
    for app in [site, other] * 4:
        post(app.test_client(), "/login", password="no")
    assert post(other.test_client(), "/login", password="longpass1").status_code == 429


def dbname(site):
    return next(c.cell_contents.name for c in site.prepare.__closure__ if isinstance(c.cell_contents, appmod.Store))


@pytest.mark.parametrize("uri,hint", [
    ("", "MONGODB_URI"), ("hello", "not valid"), ("mongodb://a:p@ss@h/x", "not valid"),
    ("mongodb+srv://u:<db_password>@c.mongodb.net/", "placeholder"),
])
def test_wrong_database_link_explains_itself(monkeypatch, uri, hint):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    r = appmod.create_app(uri).test_client().get("/")
    assert r.status_code == 503 and hint in r.text


def start_dynamic(c, **data):
    return int(start(c, mode="dynamic", lat="", lng="", radius="", **data).location.rsplit("/", 1)[1])


@pytest.fixture
def clock(monkeypatch):
    """Time that stands still at the start of a QR slot until a test moves it."""
    class Clock:
        now = (int(time.time() // appmod.QR_SECONDS) + 1) * appmod.QR_SECONDS
    monkeypatch.setattr(time, "time", lambda: Clock.now)
    return Clock


def codes(c, kid):
    return [x["link"][x["link"].index("/e/"):] for x in c.get(f"/class/{kid}/live").json["codes"]]


def do_scan(c, path):
    return c.post("/student/scan", data={"csrf": csrf(c, "/student"), "token": path[3:]})


def choose(c, url, sid, **kw):
    return c.post(url, data={"csrf": csrf(c, "/student"), "student": sid}, **kw)


def test_qr_token_life(site, teacher, clock):
    assert appmod.QR_SECONDS == 7
    kid = start_dynamic(teacher)
    c, late = site.test_client(), site.test_client()
    now, following = codes(teacher, kid)[:2]
    assert now != following and codes(teacher, kid)[:2] == [now, following]
    assert do_scan(c, following).status_code == 410        # not its turn yet
    clock.now += 6.9                                        # on the screen for the whole 7 seconds
    assert codes(teacher, kid)[0] == now and do_scan(c, now).json["ok"]
    clock.now += 0.2
    assert codes(teacher, kid)[0] == following and do_scan(c, following).json["ok"]
    clock.now += 2.8                                        # 9.9 seconds: the request came late in a rush
    assert do_scan(c, now).json["ok"]
    clock.now += 0.2                                        # 10.1 seconds
    assert do_scan(late, now).status_code == 410 and late.get(now).status_code == 410
    assert late.get(f"/student/attend/{kid}").status_code == 403
    assert do_scan(late, following).json["ok"]
    assert do_scan(c, "/e/" + "A" * 22).status_code == 410 and do_scan(c, "/e/").status_code == 410


def test_students_in_a_rush_ask_the_database_little(site, teacher, clock):
    """Scan, open the page, mark and see the result: 3 database commands for each student."""
    from pymongo import monitoring

    class Count(monitoring.CommandListener):
        n = 0
        def started(self, event): Count.n += 1
        def succeeded(self, event): pass
        def failed(self, event): pass

    counted = []
    real = appmod.MongoClient
    appmod.MongoClient = lambda *a, **k: real(*a, **k, event_listeners=[Count()])
    try:
        other = appmod.create_app(URI, dbname(site))
        other.prepare()
    finally:
        appmod.MongoClient = real
    assert Count.n <= 3                                     # a new copy of the site starts with little work
    path = codes(teacher, start_dynamic(teacher))[0]
    for sid in (1, 2, 3):
        c, before = other.test_client(), Count.n
        r = choose(c, do_scan(c, path).json["url"], sid, follow_redirects=True)
        assert "Successfully Marked" in r.text
        counted.append(Count.n - before)
    assert counted[1:] == [3, 3]


def test_attendance_by_fetch(site, teacher, clock):
    kid = start_dynamic(teacher)
    c, json = site.test_client(), {"headers": {"Accept": "application/json"}}
    url = do_scan(c, codes(teacher, kid)[0]).json["url"]
    assert choose(c, url, "", **json).json == {"ok": False, "text": "Choose your name."}
    assert choose(c, url, 1, **json).json == {"ok": True, "url": url}
    assert choose(c, url, 1, **json).json["ok"]             # a retry after a lost answer is harmless
    assert choose(c, url, 2, **json).status_code == 409
    for _ in range(2):
        assert "Successfully Marked" in c.get(url).text
    post(teacher, f"/class/{kid}/toggle/1", page="/batches/1", to="absent")
    assert "Choose your name" in c.get(url).text            # the teacher's change is seen


def test_scan_choose_name_mark(site, teacher, clock):
    kid = start_dynamic(teacher)
    c = site.test_client()                                  # nothing but a scan: no account, no password
    url = c.get(codes(teacher, kid)[0]).location
    clock.now += 60                                         # twelve codes later
    page = c.get(url).text
    assert all(x in page for x in ("Anu", "CN", "2024", "Mark Attendance")) and "selected" not in page
    assert teacher.get(f"/class/{kid}/live").json["waiting"] == 1
    assert choose(c, url, "").status_code == 400 and choose(c, url, 999).status_code == 400
    page = choose(c, url, 1, follow_redirects=True).text
    assert "Successfully Marked" in page and "Anu" in page
    assert choose(c, url, 2).status_code == 409             # one phone, one student
    live = teacher.get(f"/class/{kid}/live").json
    assert live["waiting"] == 0 and list(live["marks"]) == ["1"]
    assert live["marks"]["1"]["how"] == "Scanned the changing QR"
    d = site.test_client()                                  # another phone, the same name
    url = do_scan(d, codes(teacher, kid)[0]).json["url"]
    r = choose(d, url, 1)
    assert r.status_code == 409 and "already marked present" in r.text
    assert choose(d, url, 2).status_code == 302


def test_browser_remembers_the_name(site, teacher, clock):
    first = start_dynamic(teacher)
    c = site.test_client()
    choose(c, do_scan(c, codes(teacher, first)[0]).json["url"], 2)
    clock.now += 86400
    second = start_dynamic(teacher)
    url = do_scan(c, codes(teacher, second)[0]).json["url"]
    page = c.get(url).text
    assert re.search(r'<option value="2" selected>', page) and "Welcome back" in page
    assert "Welcome back" in c.get("/student").text
    c.set_cookie("student", "3")                            # a made up cookie shows nobody
    assert "Welcome back" not in c.get("/student").text


def test_geo_remembers_the_name(site, teacher):
    c, t = scan(site, teacher)
    r = c.post("/a/1", json=dict(ticket=t, student=1, lat=LAT, lng=LNG, accuracy=5))
    assert r.status_code == 200
    link = teacher.get("/class/1/live").json["link"]
    assert 'data-last="1"' in c.get(link[link.index("/q/"):]).text


def test_entry_belongs_to_one_phone_and_expires(site, teacher, clock):
    kid = start_dynamic(teacher, minutes="")
    c, other = site.test_client(), site.test_client()
    url = do_scan(c, codes(teacher, kid)[0]).json["url"]
    assert other.get(url).status_code == 403 and choose(other, url, 1).status_code == 403
    other.set_cookie("device", c.get_cookie("device").value)
    assert other.get(url).status_code == 403                # the phone id alone is not enough
    assert c.get(url).status_code == 200
    clock.now += appmod.ACCESS_MINUTES * 60 + 60
    assert c.get(url).status_code == 403 and choose(c, url, 1).status_code == 403


def test_closing_ends_access(site, teacher, clock):
    kid = start_dynamic(teacher)
    c = site.test_client()
    path = codes(teacher, kid)[0]
    url = do_scan(c, path).json["url"]
    post(teacher, f"/class/{kid}/time", page="/batches/1", action="close")
    assert c.get(url).status_code == 410 and choose(c, url, 1).status_code == 410
    assert do_scan(c, path).status_code == 410
    post(teacher, f"/class/{kid}/time", page="/batches/1", action="open")
    assert c.get(url).status_code == 403                    # must scan again


def test_other_batch_name_is_refused(site, teacher, clock):
    post(teacher, "/batches", college="Anna", name="B", yop="2029")
    teacher.post("/batches/2/students", data={"csrf": csrf(teacher, "/batches/2"), "roll": "77", "first": "Out",
                                              "last": "Side", "dept": "IT", "section": "A", "email": "o@x.in",
                                              "phone": "9876543210"})
    kid = start_dynamic(teacher)
    c = site.test_client()
    url = do_scan(c, codes(teacher, kid)[0]).json["url"]
    assert "Out Side (77)" not in c.get(url).text and choose(c, url, 4).status_code == 400


def test_modes_do_not_mix(site, teacher, clock):
    link = teacher.get("/class/1/live").json["link"]
    geo, t = scan(site, teacher)
    assert start(teacher, mode="").location == "/batches/1/take"
    kid = start_dynamic(teacher)
    assert geo.get(link[link.index("/q/"):]).status_code == 410        # the permanent code does not open it
    with site.app_context():
        from itsdangerous import URLSafeTimedSerializer
        forged = URLSafeTimedSerializer(site.config["SECRET_KEY"], salt="student-ticket").dumps(kid)
    assert geo.post(f"/a/{kid}", json=dict(ticket=forged, student=1, lat=LAT, lng=LNG, accuracy=5)).status_code == 410
    assert geo.get("/class/1").status_code == 302 and geo.get("/batches").status_code == 302


def test_vercel_settings(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "my-att.vercel.app")
    monkeypatch.delenv("BASE_URL", raising=False)
    assert appmod.public_address() == "https://my-att.vercel.app"


def test_create_batch_popup(site, teacher):
    def create(name="B2", college="Anna", yop="2029", **more):
        return teacher.post("/batches", data=dict(csrf=csrf(teacher, "/batches"), college=college, name=name, yop=yop, **more))
    for bad in (dict(college=""), dict(name=""), dict(yop="29"), dict(yop="abcd"), dict(name="2024", yop="2028"),
                dict(file=(io.BytesIO(b"PKjunk"), "s.xlsx"))):
        r = create(**bad)
        assert r.status_code == 422 and "data-show" in r.text
    assert teacher.get("/batches").text.count('class="made"') == 1      # nothing half made
    assert create(file=(io.BytesIO(b"Hari,V,IT,C,h@x.in,,7,9876543210\n8,Bad"), "s.csv")).location == "/batches"
    page = teacher.get("/batches").text
    assert "skipped" in page and "Created " in page and page.index("B2") < page.index("2024</strong>")
    new = re.search(r'href="(/batches/[0-9]+)"', page).group(1)
    assert "Hari" in teacher.get(new).text
    assert create(name="2024", college="Other", yop="2028").status_code == 302       # same name, other college


def test_add_and_delete_student(teacher):
    good = dict(first="Devi", last="S", dept="cse", section="a", email="Devi@x.in", roll="r4", phone="98765 43210")
    def add(**d):
        return teacher.post("/batches/1/students", data=dict(csrf=csrf(teacher, "/batches/1"), **{**good, **d}), follow_redirects=True)
    assert "Devi S added" in add(rhn_same="1").text
    assert "<td>R4</td>" in add().text and add().status_code == 422         # the same registration no
    page = add(first="Kept", roll="5", phone="12")
    assert "7 to 15 digits" in page.text and 'value="Kept"' in page.text and "data-show" in page.text
    for bad in (dict(first=""), dict(last=""), dict(email=""), dict(email="x"), dict(phone=""), dict(roll="")):
        assert add(**{"roll": "5", **bad}).status_code == 422
    assert "Devi S added" in add(roll="5").text                             # RHN ID is optional
    row = {r[0]: r for r in sheet(teacher.get("/class/1/excel"))}
    assert row["R4"][6] == "devi@x.in" and not row["5"][6]
    assert "Devi S removed" in teacher.post("/students/4/delete", data={"csrf": csrf(teacher, "/batches/1")},
                                            follow_redirects=True).text


def test_students_cannot_see_contact_details(site, teacher, clock):
    link = teacher.get("/class/1/live").json["link"]
    geo = site.test_client().get(link[link.index("/q/"):]).text
    kid = start_dynamic(teacher)
    c = site.test_client()
    page = c.get(do_scan(c, codes(teacher, kid)[0]).json["url"]).text
    for text in (geo, page):
        assert "Bala M" in text and "x.in" not in text and "98765" not in text and "rhn-3" not in text


def test_students_from_an_earlier_version(site, teacher):
    MongoClient(URI)[dbname(site)].student.insert_one(
        {"_id": 90, "batch_id": 1, "roll": "90", "name": "Old Name", "dept": "CSE", "section": "A"})
    assert "Old Name" in teacher.get("/batches/1").text
    assert ["90", "Old Name", None] == next(r[:3] for r in sheet(teacher.get("/class/1/excel")) if r[0] == "90")


def test_location_from_this_device(site, teacher):
    assert start(teacher, lat="", lng="").location == "/batches/1/take"
    assert start(teacher, room_name="", lat=LAT + 1, lng=LNG, accuracy=900).location == "/class/2"
    assert "only accurate to 900 m" in teacher.get("/class/2").text
    c = site.test_client()
    def scan2():
        link = teacher.get("/class/2/live").json["link"]
        t = re.search(r'data-ticket="([^"]+)"', c.get(link[link.index("/q/"):]).text).group(1)
        return c.post("/a/2", json=dict(ticket=t, student=1, lat=LAT, lng=LNG, accuracy=65))
    assert scan2().status_code == 403
    post(teacher, "/class/2/place", page="/class/2", lat=LAT, lng=LNG, accuracy=8)
    assert scan2().json["ok"]


def test_classroom_is_set_for_each_class(site, teacher):
    assert teacher.get("/rooms").status_code == 404 and "Classrooms" not in teacher.get("/").text
    assert start(teacher, lat="", lng="").location == "/batches/1/take"      # the last class's place is not reused
    c, t = scan(site, teacher)
    assert "from R1" in mark(c, t, lat=LAT + 1).json["text"]
    post(teacher, "/class/1/place", page="/class/1", lat=LAT + 1, lng=LNG, accuracy=8)
    page = teacher.get("/class/1").text
    assert "Location: R1, accurate to 8 m" in page


def test_batches_from_the_first_version_still_work():
    db = "attendance_test_" + secrets.token_hex(6)
    old = MongoClient(URI)[db]
    old.batch.create_index("name", unique=True)
    old.batch.insert_one({"_id": 1, "name": "Old", "created_by": 1})
    old.counter.insert_one({"_id": "batch", "n": 1})
    site = appmod.create_app(URI, db)
    try:
        c = site.test_client()
        post(c, "/setup", name="T", password="longpass1")
        assert "Old" in c.get("/batches").text and "Not set" in c.get("/batches/1").text
        assert post(c, "/batches", college="Anna", name="Old", yop="2028").status_code == 302
    finally:
        MongoClient(URI).drop_database(db)
