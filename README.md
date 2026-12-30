# Attendance website

The teacher shows a QR code in class. Students turn on GPS, scan it, choose department, section and name, and are marked present only if their phone is in the classroom.

Needs Python 3.10 or newer.

## 1. Run it on your computer

Windows (PowerShell, inside this folder):

```powershell
py -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
venv\Scripts\python app.py
```

Kali Linux:

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python app.py
```

Expected output:

```
Open http://localhost:8000
Setup code for the first account: xxxxxxxx
```

Open that address and create the first account with the setup code. This account is the admin. The admin logs in with the password only, so choose a long one. Other teachers, added under Account, log in with email and password.

## 2. Try it with real phones

Phones share GPS only with an **https** site, so `http://192.168.x.x:8000` will not work. A free Cloudflare quick tunnel gives a temporary https link.

1. Install `cloudflared` from https://developers.cloudflare.com/tunnel/downloads/
2. Keep `app.py` running. In a second terminal run:

   ```
   cloudflared tunnel --url http://localhost:8000
   ```
3. It prints a link ending in `trycloudflare.com`. Open **that link** on your laptop too, not localhost, because the QR code uses the address you opened.

The link is public while the command runs and changes each time. Cloudflare says quick tunnels are for testing, not for daily use.

## 3. Use it

1. **Classrooms:** stand in the middle of the room with your phone and tap "Use my current location". Keep still for 20 seconds. You can also paste the numbers from Google Maps. Do this once per room.
2. **Batches:** create a batch and paste the students (roll no, name, dept, section) from Excel, or upload an .xlsx or CSV file.
3. **Classes:** choose the batch, subject and classroom, set the location range, then start. The range can be 10 to 10000 metres and is the exact limit. If students inside the room are refused, raise it, because indoor GPS is often off by 10 to 30 m. Put the QR code on the projector. To change the range during class, type a new number and press "New QR with this range". The old code stops working.
4. Fix mistakes with "Mark present" or "Mark absent". Download the CSV from the class page, or see percentages in the batch report.

## 4. Put it online for daily use

PythonAnywhere has a free plan that keeps the database file. It allows one web app, and unused apps expire after a month, so log in there regularly.

1. Upload this folder to `/home/YOURNAME/attendance-web`.
2. In a Bash console:

   ```bash
   mkvirtualenv --python=/usr/bin/python3.13 attendance
   pip install -r ~/attendance-web/requirements.txt
   ```
3. On the Web tab, add a new web app, choose **Manual Configuration** and the same Python version. Set the virtualenv to `attendance`.
4. Replace the contents of the WSGI configuration file with this, using your own username:

   ```python
   import os, sys
   os.environ["BASE_URL"] = "https://YOURNAME.pythonanywhere.com"
   sys.path.insert(0, "/home/YOURNAME/attendance-web")
   from app import create_app
   application = create_app()
   ```
5. Reload the web app and open the https address. The setup code is in `attendance-web/data/setup_code.txt`.

## What stops cheating, and what does not

| Trick | What happens |
|---|---|
| Sending a photo of the QR code to a friend | The code changes every 15 seconds and stops working within 30. The friend also fails the GPS check. |
| Marking attendance from outside | The server measures the distance and refuses. |
| One phone marking several friends | Refused for that class. |
| Clearing cookies or using a private window to mark a friend | Works if the student is in the room, but the teacher sees "Different phone from last time" if the friend has marked before. |
| A fake GPS app | **Not stopped.** A website cannot detect it. Compare the live count with the number of people in the room. |

## Settings (environment variables)

| Name | Default | Meaning |
|---|---|---|
| `BASE_URL` | the address you opened | Public https address used in the QR code |
| `PORT` | 8000 | Port |
| `APP_TZ` | Asia/Kolkata | Time zone |
| `DATA_DIR` | `data` | Where the database is kept |

Back up the `data` folder. It holds all attendance and the site's secret key, so never share or upload it to GitHub.

## Tests

`pip install pytest`, then `python -m pytest`
