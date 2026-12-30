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
    for name in ("BASE_URL", "SETUP_CODE", "SECRET_KEY", "VERCEL", "VERCEL_ENV"):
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
    r = post(c, "/setup", code=site.config["SETUP_CODE"], name="T", password="longpass1")
    assert r.status_code == 302
    post(c, "/rooms", name="R1", lat=LAT, lng=LNG, radius=40)
    post(c, "/batches", name="2024")
    post(c, "/batches/1", students="Roll,Name,Dept,Section\n1,Anu,CSE,A\n2,Bala,CSE,A\n3,=Cmd(),ECE,B")
    post(c, "/", batch=1, room=1, subject="CN", minutes=10)
    return c


def scan(site, teacher, client=None):
    c = client or site.test_client()
    link = teacher.get("/class/1/live").json["link"]
    html = c.get(link[link.index("/a/"):]).text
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
    ({"lat": LAT + 0.002}, 403), ({"accuracy": 500}, 422), ({"accuracy": 51}, 422), ({"lat": LAT + 45 / 111195, "accuracy": 30}, 403), ({"lat": "nan"}, 400),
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
    def start(radius):
        return post(teacher, "/", batch=1, room=1, subject="CN", minutes=10, radius=radius)
    for bad in ("9", "10001", "nan", "x"):
        assert start(bad).location == "/"
    assert start("10000").location == "/class/2"
    assert 'value="10000"' in teacher.get("/class/2").text
    assert 'value="40"' in teacher.get("/class/1").text    # room default used, other class untouched


def test_new_qr_with_new_range(site, teacher):
    away = LAT + 90 / 111195
    old = teacher.get("/class/1/live").json["link"]
    c, t = scan(site, teacher)
    assert mark(c, t, lat=away).status_code == 403
    post(teacher, "/class/1/range", page="/class/1", radius=5)      # out of limits, ignored
    assert mark(c, t, lat=away).status_code == 403
    post(teacher, "/class/1/range", page="/class/1", radius=100)
    assert c.get(old[old.index("/a/"):]).status_code == 410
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


def upload(c, data, name):
    return c.post("/batches/1", data={"csrf": csrf(c, "/batches/1"), "file": (io.BytesIO(data), name)},
                  follow_redirects=True).text


def test_excel_import(teacher):
    book = Workbook()
    for row in (["Roll no", "Name", "Dept", "Section"], [101.0, "Devi", "cse", "A"], [None] * 4,
                [102, "Ezhil", None, "A"], ["103", " Farah  B ", "ECE", "B", "extra"]):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    html = upload(teacher, out.getvalue(), "s.xlsx")
    assert "2 students saved" in html and "section: 4<" in html
    assert "<td>101</td><td>Devi</td><td>CSE</td>" in html and "Farah B" in html
    assert "1 students saved" in upload(teacher, b"9,Gopi,CSE,A", "s.csv")
    assert "could not be read" in upload(teacher, b"PKjunk", "s.xlsx")
    assert "could not be read" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xlsx")
    assert "old .xls" in upload(teacher, b"\xd0\xcf\x11\xe0", "s.xls")


def test_old_qr_and_old_ticket(site, teacher, monkeypatch):
    link = teacher.get("/class/1/live").json["link"]
    c, t = scan(site, teacher)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 31)
    assert c.get(link[link.index("/a/"):]).status_code == 410
    assert mark(c, t).json["ok"]
    monkeypatch.setattr(time, "time", lambda: real() + 400)
    assert mark(c, t).status_code == 410


def test_ticket_forged_missing_or_closed(site, teacher):
    c, t = scan(site, teacher)
    assert mark(c, t + "x").status_code == 410
    assert c.post("/a/1", data="hi").status_code == 400
    post(teacher, "/class/1/time", page="/class/1", action="close")
    assert mark(c, t).status_code == 410


def test_flags_a_new_phone(site, teacher):
    c, t = scan(site, teacher)
    mark(c, t)
    post(teacher, "/", batch=1, room=1, subject="CN", minutes=10)
    c2 = site.test_client()
    link = teacher.get("/class/2/live").json["link"]
    t2 = re.search(r'data-ticket="([^"]+)"', c2.get(link[link.index("/a/"):]).text).group(1)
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
    post(teacher, "/batches", name="empty")
    assert post(teacher, "/", batch=2, room=1, subject="X", minutes=5).location == "/"
    page = teacher.get("/").text
    assert 'name="dept"' not in page and 'name="section"' not in page
    for student in (1, 3):                              # CSE A and ECE B
        c, t = scan(site, teacher)
        assert mark(c, t, student=student).json["ok"]
    assert set(teacher.get("/class/1/live").json["marks"]) == {"1", "3"}


def test_access(site, teacher):
    anon = site.test_client()
    for p in ("/", "/rooms", "/batches", "/batches/1", "/class/1", "/class/1/live", "/class/1/csv", "/account"):
        assert anon.get(p).status_code == 302
    assert teacher.post("/rooms", data={"name": "x"}).status_code == 400   # no csrf
    post(teacher, "/account", action="add", name="U", email="u@x.in", password="longpass2")
    u = site.test_client()
    post(u, "/login", email="u@x.in", password="longpass2")
    assert u.get("/class/1").status_code == 404
    assert post(u, "/batches/1/delete", page="/batches/1").status_code == 403
    assert post(u, "/account", action="add", name="V", email="v@x.in", password="longpass3").status_code == 403


def test_setup_code_and_login_limit(site):
    c = site.test_client()
    post(c, "/setup", code="bad", name="T", password="longpass1")
    assert c.get("/login").status_code == 302          # still no account
    post(c, "/setup", code=site.config["SETUP_CODE"], name="T", password="longpass1")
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
    assert link.startswith("https://abc.trycloudflare.com/a/1?t=")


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
    page = other.test_client().get(link[link.index("/a/"):])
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


def test_vercel_settings(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "my-att.vercel.app")
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("SETUP_CODE", raising=False)
    assert appmod.public_address() == "https://my-att.vercel.app"
    db = "attendance_test_" + secrets.token_hex(6)
    site = appmod.create_app(URI, db)
    try:
        c = site.test_client()
        kw = {"base_url": "https://my-att.vercel.app"}
        token = re.search(r'name="csrf" value="(\w+)"', c.get("/setup", **kw).text).group(1)
        c.post("/setup", data=dict(csrf=token, code="", name="T", password="longpass1"), **kw)
        assert c.get("/login", **kw).status_code == 302     # no SETUP_CODE set, so nobody can take the site
    finally:
        MongoClient(URI).drop_database(db)
