"""Needs a MongoDB server. Set MONGODB_TEST_URI, or run one on this computer."""
import io
import os
import re
import secrets
import sys
import time
from pathlib import Path

import pytest
from openpyxl import Workbook
from pymongo import MongoClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod

URI = os.environ.get("MONGODB_TEST_URI", "mongodb://127.0.0.1:27017")
LAT, LNG = 13.0105, 80.2354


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
    return re.search(r'name="csrf" value="(\w+)"', c.get(path).text).group(1)


def post(c, path, page=None, **data):
    return c.post(path, data={"csrf": csrf(c, page or path), **data})


@pytest.fixture
def teacher(site):
    c = site.test_client()
    r = post(c, "/setup", name="T", password="longpass1")
    assert r.status_code == 302
    post(c, "/rooms", name="R1", lat=LAT, lng=LNG, radius=40)
    post(c, "/batches", college="Anna", name="2024", yop="2028")
    upload(c, b"Roll,Name,Dept,Section\n1,Anu,CSE,A\n2,Bala,CSE,A\n3,=Cmd(),ECE,B", "s.csv")
    start(c)
    return c


def start(c, **data):
    return post(c, "/batches/1/take", **{"mode": "geo", "room": 1, "subject": "CN", "minutes": 10, "radius": 40, **data})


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
    for row in (["Roll no", "Name", "Dept", "Section"], [101.0, "Devi", "cse", "A"], [None] * 4,
                [102, "Ezhil", None, "A"], ["103", " Farah  B ", "ECE", "B", "extra"]):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    html = upload(teacher, out.getvalue(), "s.xlsx")
    assert "2 students saved" in html and "section: 4<" in html
    assert '<td>101</td><td class="who">Devi</td><td>CSE</td>' in html and "Farah B" in html
    assert "1 students saved" in upload(teacher, b"9,Gopi,CSE,A", "s.csv")
    assert "No students found" in upload(teacher, b"hello", "s.csv")
    assert "could not be read" in upload(teacher, b"PKjunk", "s.xlsx")
    assert "could not be read" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xlsx")
    assert "old .xls" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xls")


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
    text = teacher.get("/class/1/csv").text
    assert "'=Cmd()" in text and text.count("Present") == 1 and text.count("Absent") == 2
    assert "100%" in teacher.get("/batches/1/report").text
    assert teacher.get("/batches/1/report?format=csv&subject=CN").text.count(",1,1,100") == 1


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
    for p in ("/", "/rooms", "/batches", "/batches/1", "/batches/1/take", "/batches/1/report", "/class/1", "/class/1/live", "/class/1/csv", "/account"):
        assert anon.get(p).status_code == 302
    assert teacher.post("/rooms", data={"name": "x"}).status_code == 400   # no csrf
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


PASSWORDS = {}


def start_dynamic(site, c, **data):
    """Give every student a login and start Dynamic QR. Returns the class number."""
    text = c.post("/batches/1/logins", data={"csrf": csrf(c, "/batches/1"), "all": "1"}).text
    PASSWORDS.update((row.split(",")[0], row.split(",")[4]) for row in text.splitlines()[1:])
    return int(start(c, mode="dynamic", room="", radius="", **data).location.rsplit("/", 1)[1])


def pupil(site, roll="1"):
    c = site.test_client()
    r = post(c, "/student/login", roll=roll, password=PASSWORDS[roll])
    assert r.location == "/student"
    return c


@pytest.fixture
def clock(monkeypatch):
    """Time that stands still at the start of a QR slot until a test moves it."""
    class Clock:
        now = (int(time.time() // appmod.QR_ROTATE_SECONDS) + 1) * appmod.QR_ROTATE_SECONDS
    monkeypatch.setattr(time, "time", lambda: Clock.now)
    return Clock


def codes(c, kid):
    return [x["link"][x["link"].index("/e/"):] for x in c.get(f"/class/{kid}/live").json["codes"]]


def do_scan(c, path):
    return c.post("/student/scan", data={"csrf": csrf(c, "/student"), "token": path[3:]})


def test_qr_token_life(site, teacher, clock):
    kid = start_dynamic(site, teacher)
    c = pupil(site)
    now, following = codes(teacher, kid)
    assert now != following and codes(teacher, kid) == [now, following]
    assert do_scan(c, following).status_code == 410        # not its turn yet
    clock.now += 2.9
    assert do_scan(c, now).json["ok"]
    clock.now += 0.2                                        # 3.1 seconds old
    late = pupil(site, "2")
    assert do_scan(late, now).status_code == 410 and late.get(now).status_code == 410
    assert late.get(f"/student/attend/{kid}").status_code == 403
    clock.now += 1.9                                        # 5 seconds: the next code, and only that one
    assert do_scan(late, now).status_code == 410
    assert codes(teacher, kid)[0] == following
    assert do_scan(late, following).json["ok"]
    assert do_scan(c, "/e/" + "A" * 22).status_code == 410 and do_scan(c, "/e/").status_code == 410


def test_entry_survives_new_codes_and_marks_once(site, teacher, clock):
    kid = start_dynamic(site, teacher)
    c = pupil(site)
    url = do_scan(c, codes(teacher, kid)[0]).json["url"]
    clock.now += 60                                         # twelve codes later
    page = c.get(url)
    assert all(x in page.text for x in ("Anu", "CN", "2024", "Mark Attendance"))
    assert teacher.get(f"/class/{kid}/live").json["waiting"] == 1
    assert "Successfully Marked" in c.post(url, data={"csrf": csrf(c, url)}, follow_redirects=True).text
    assert c.post(url, data={"csrf": csrf(c, "/student")}).status_code == 409
    live = teacher.get(f"/class/{kid}/live").json
    assert live["waiting"] == 0 and live["marks"]["1"]["how"] == "Scanned the changing QR"
    d = pupil(site, "2")                                    # a second student on the first one's phone
    d.set_cookie("device", c.get_cookie("device").value)
    url = do_scan(d, codes(teacher, kid)[0]).json["url"]
    assert "This phone already marked" in d.post(url, data={"csrf": csrf(d, url)}).text


def test_entry_is_personal_and_expires(site, teacher, clock):
    kid = start_dynamic(site, teacher, minutes="")
    c = pupil(site)
    url = do_scan(c, codes(teacher, kid)[0]).json["url"]
    assert site.test_client().get(url).location == "/student/login"
    other = pupil(site, "2")
    assert other.get(url).status_code == 403                # logged in, but never scanned
    assert other.post(url, data={"csrf": csrf(other, "/student")}).status_code == 403
    second = pupil(site)                                    # same student elsewhere, without the entry token
    assert second.get(url).status_code == 403
    assert c.get(url).status_code == 200
    clock.now += appmod.ACCESS_MINUTES * 60 + 60
    assert c.get(url).status_code == 403


def test_closing_ends_access(site, teacher, clock):
    kid = start_dynamic(site, teacher)
    c = pupil(site)
    path = codes(teacher, kid)[0]
    url = do_scan(c, path).json["url"]
    post(teacher, f"/class/{kid}/time", page="/batches/1", action="close")
    assert c.get(url).status_code == 410
    assert c.post(url, data={"csrf": csrf(c, "/student")}).status_code == 410
    assert do_scan(c, path).status_code == 410
    post(teacher, f"/class/{kid}/time", page="/batches/1", action="open")
    assert c.get(url).status_code == 403                    # must scan again


def test_other_batch_cannot_enter(site, teacher, clock):
    post(teacher, "/batches", college="Anna", name="B", yop="2029")
    teacher.post("/batches/2/students", data={"csrf": csrf(teacher, "/batches/2"), "roll": "77", "name": "Out",
                                              "dept": "IT", "section": "A"})
    text = teacher.post("/batches/2/logins", data={"csrf": csrf(teacher, "/batches/2")}).text
    PASSWORDS["77"] = text.splitlines()[1].split(",")[4]
    kid = start_dynamic(site, teacher)
    c = pupil(site, "77")
    path = codes(teacher, kid)[0]
    assert do_scan(c, path).status_code == 403 and c.get(path).status_code == 403
    assert c.get(f"/student/attend/{kid}").status_code == 403


def test_scan_first_then_log_in(site, teacher, clock):
    kid = start_dynamic(site, teacher)
    c = site.test_client()
    assert c.get(codes(teacher, kid)[0]).location == "/student/login"
    clock.now += 40
    assert "accepted" in c.get("/student/login").text
    r = post(c, "/student/login", roll="1", password=PASSWORDS["1"])
    assert r.location == f"/student/attend/{kid}" and c.get(r.location).status_code == 200
    late = site.test_client()
    late.get(codes(teacher, kid)[0])
    clock.now += appmod.SCAN_LOGIN_SECONDS + 1
    assert post(late, "/student/login", roll="2", password=PASSWORDS["2"]).location == "/student"


def test_modes_do_not_mix(site, teacher, clock):
    link = teacher.get("/class/1/live").json["link"]
    geo, t = scan(site, teacher)
    assert start(teacher, mode="").location == "/batches/1/take"
    kid = start_dynamic(site, teacher)
    assert geo.get(link[link.index("/q/"):]).status_code == 410        # the permanent code does not open it
    with site.app_context():
        from itsdangerous import URLSafeTimedSerializer
        forged = URLSafeTimedSerializer(site.config["SECRET_KEY"], salt="student-ticket").dumps(kid)
    assert geo.post(f"/a/{kid}", json=dict(ticket=forged, student=1, lat=LAT, lng=LNG, accuracy=5)).status_code == 410
    c = pupil(site)
    assert c.get("/class/1").status_code == 302 and c.get("/batches").status_code == 302    # not a teacher
    assert teacher.get("/student").location == "/student/login"


def test_student_logins(site, teacher):
    start_dynamic(site, teacher)
    c = pupil(site)
    assert "3 of 3 students can log in" in teacher.get("/batches/1").text
    post(c, "/student/password", current=PASSWORDS["1"], password="mynewpass")
    assert c.get("/student").status_code == 200
    page = teacher.post("/students/1/login", data={"csrf": csrf(teacher, "/batches/1")}, follow_redirects=True).text
    assert "New password for Anu" in page
    assert c.get("/student").location == "/student/login"   # the old login ended
    d = site.test_client()
    for _ in range(8):
        post(d, "/student/login", roll="1", password="mynewpass")
    assert post(d, "/student/login", roll="1", password="x").status_code == 429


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
    assert create(file=(io.BytesIO(b"7,Hari,IT,C\n8,Bad"), "s.csv")).location == "/batches"
    page = teacher.get("/batches").text
    assert "skipped" in page and "Created " in page and page.index("B2") < page.index("2024</strong>")
    new = re.search(r'href="(/batches/[0-9]+)"', page).group(1)
    assert "Hari" in teacher.get(new).text
    assert create(name="2024", college="Other", yop="2028").status_code == 302       # same name, other college


def test_add_and_delete_student(teacher):
    def add(**d):
        return teacher.post("/batches/1/students", data=dict(csrf=csrf(teacher, "/batches/1"), **d), follow_redirects=True).text
    assert "Devi added" in add(roll="4", name="Devi", dept="cse", section="a")
    assert "already in this batch" in add(roll="4", name="Other", dept="CSE", section="A")
    assert "Enter the roll no" in add(roll="5", name="", dept="CSE", section="A")
    assert "Devi removed" in teacher.post("/students/4/delete", data={"csrf": csrf(teacher, "/batches/1")},
                                          follow_redirects=True).text


def test_location_from_this_device(site, teacher):
    assert start(teacher, room="", lat="", lng="").location == "/batches/1/take"
    assert start(teacher, room="", lat=LAT + 1, lng=LNG, accuracy=900).location == "/class/2"
    assert "only accurate to 900 m" in teacher.get("/class/2").text
    c = site.test_client()
    def scan2():
        link = teacher.get("/class/2/live").json["link"]
        t = re.search(r'data-ticket="([^"]+)"', c.get(link[link.index("/q/"):]).text).group(1)
        return c.post("/a/2", json=dict(ticket=t, student=1, lat=LAT, lng=LNG, accuracy=65))
    assert scan2().status_code == 403
    post(teacher, "/class/2/place", page="/class/2", lat=LAT, lng=LNG, accuracy=8)
    assert scan2().json["ok"]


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
