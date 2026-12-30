# Attendance website

The teacher shows a QR code in class. Students turn on GPS, scan it, choose department, section and name, and are marked present only if their phone is in the classroom.

It runs on Vercel and keeps all data in MongoDB Atlas.

## 1. Make the MongoDB Atlas database

1. Sign in at https://cloud.mongodb.com and create a **Free** cluster. Choose Mumbai as the region if it is offered, otherwise Singapore.
2. **Database Access:** add a user with "Read and write to any database". Use a long password with only letters and numbers.
3. **Network Access:** add `0.0.0.0/0`. Vercel has no fixed address, so Atlas must allow all of them. The password is then the only lock, so keep it long and private.
4. **Connect, Drivers:** copy the link. Put your real password in place of `<db_password>`, and add `attendance` after the `/`:

   ```
   mongodb+srv://USER:PASSWORD@cluster0.xxxxx.mongodb.net/attendance?retryWrites=true&w=majority
   ```

## 2. Put it on Vercel

Install Node.js from https://nodejs.org, then in PowerShell, inside this folder:

```powershell
npx vercel@latest login
npx vercel@latest
```

Accept the suggested answers. The first deployment shows "The site is not ready yet", which is expected.

In the Vercel dashboard open the project, then **Settings, Environment Variables**, and add this for Production:

| Name | Value |
|---|---|
| `MONGODB_URI` | The link from step 1 |

Deploy again so that the site sees it:

```powershell
npx vercel@latest --prod
```

Open the `https://YOUR-PROJECT.vercel.app` address **straight away** and create the admin. Until you do, anyone who opens the site can create it. After that, the page is closed. The admin logs in with the password only, so choose a long one.

Instead of the commands, you can put this folder in a **private** GitHub repository and import it at https://vercel.com/new. Add the variable on that page before you press Deploy.

### If something is wrong

| You see | Do this |
|---|---|
| "The database link is missing" | Add `MONGODB_URI`, then deploy again. |
| "The database did not answer" | Allow `0.0.0.0/0` in Atlas Network Access, and resume the cluster if it is paused. |
| "Atlas refused the login" | Fix the username or password inside `MONGODB_URI`. |
| Students see a Vercel login page | Open the site by its short `YOUR-PROJECT.vercel.app` address. In Settings, Deployment Protection, do not protect all deployments. |

## 3. Run it on your own computer (optional)

PowerShell:

```powershell
py -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
$env:MONGODB_URI = "your Atlas link"
venv\Scripts\python app.py
```

Linux: use `python3 -m venv venv`, `venv/bin/python` and `export MONGODB_URI='your Atlas link'`.

It prints the address. This uses the same data as the online site if the link is the same. Phones share GPS only with an https site, so test phones on the Vercel address.

## 4. Use it

1. **Batches, Create batch:** enter the college name, batch name and year of passing, and upload the students as Excel or CSV. The popup shows the format and has a file to download.
2. **Open the batch, Take attendance:** the page finds your location by itself. Enter the subject, check the range, and start. Put the QR code on the projector.
3. **If you use a laptop:** laptops have no GPS and are often wrong by hundreds of metres. Either save the room once from your phone under **Classrooms** and choose it, or open the running class on your phone and press "Use this device's location instead".
4. The range is 10 to 10000 metres and is the exact limit. If students in the room are refused, raise it, because indoor GPS is often off by 10 to 30 m.
5. Fix mistakes with "Mark present" or "Mark absent". Past classes and percentages are in the batch's attendance report.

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
| `MONGODB_URI` | none, required | MongoDB Atlas link |
| `BASE_URL` | the site's Vercel address | Public https address used in the QR code |
| `APP_TZ` | Asia/Kolkata | Time zone |
| `SECRET_KEY` | made once and kept in the database | Signs logins and QR codes |

Never put `MONGODB_URI` in the code or on GitHub. Anyone who has it can read and change all attendance.

## Limits of the free plans

Atlas Free allows 0.5 GB and 100 operations a second, and pauses after 30 days without use. If a very large batch scans in the same second, some students may wait a few seconds.

## Tests

The tests need a MongoDB server. They make a new database for each test and remove it afterwards.

`pip install pytest`, set `MONGODB_TEST_URI`, then `python -m pytest`
