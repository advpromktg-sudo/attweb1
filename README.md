# Attendance website

The teacher chooses one of two ways each time:

- **Dynamic QR:** each QR code stays on the screen for 7 seconds, then the next one replaces it. Students scan it, choose their name, and press Mark Attendance.
- **Geo location:** one permanent QR code. Students turn on GPS, scan it, choose department, section and name, and are marked only if their phone is in the classroom.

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

It prints the address. This uses the same data as the online site if the link is the same. Phones share GPS and the camera only with an https site, so test phones on the Vercel address.

## 4. Use it

1. **Batches, Create batch:** enter the college name, batch name and year of passing, and upload the students as Excel or CSV. The popup shows the format and has an Excel file to download. Each student needs first name, last name, department, section, email, college registration no and phone no. RHN ID is optional. Uploading a student whose registration no is already in the batch updates that student, so this is also how to add the new details to students saved earlier. Email, RHN ID and phone no are shown only to logged in teachers.
2. **Open the batch, Take attendance:** enter the course, choose **Dynamic QR** or **Geo location**, and press Start Attendance. Attendance stays open until you press "Close now", unless you set a closing time.

### Dynamic QR

1. Start attendance and put the screen on the projector. Each code is shown for 7 seconds with a countdown, and the next one appears at once.
2. Students open `https://YOUR-PROJECT.vercel.app/student`, press **Scan QR code** and point at the screen. There is no password.
3. After one good scan the phone is in. The code can change any number of times, and the student can still choose their name and press **Mark Attendance**. This access ends after 60 minutes, or when you close attendance.
4. The browser remembers the name. Next time it is already chosen.

### Geo location

1. Stand in the classroom. The page finds its location fresh every time you choose this option, and you can add the classroom's name. Check the range and start. Each batch has one QR code for each teacher and it never changes, so you can print it. It works only while Geo location attendance is open.
2. **If you use a laptop:** laptops have no GPS and are often wrong by hundreds of metres. Start attendance from your phone, or start on the laptop, then open the running class on your phone and press "Use this device's location instead".
3. The range is 10 to 10000 metres and is the exact limit. If students in the room are refused, raise it, because indoor GPS is often off by 10 to 30 m.

In both, fix mistakes with "Mark present" or "Mark absent". All downloads are Excel files.

### FN, AN and the attendance report

Choose **FN** or **AN** each time you start attendance. It is already chosen from the clock (AN from 1 PM), and you can change it.

The batch's **Attendance report** opens on the newest date and has one column for each class of that day, titled with the date and session, such as `02-01-2027 FN`. If two classes have the same date and session, the course is added to the title. Choose another date or **All dates** at the top. The Excel file has the same columns as the page. Teachers see the classes they took. The admin sees the classes of every teacher.

## What stops cheating, and what does not

| Trick | What happens |
|---|---|
| Sending a photo of the QR code to a friend | The QR code is permanent, so the photo works while attendance is open, but the friend fails the GPS check outside the range. |
| Marking attendance from outside | The server measures the distance and refuses. |
| One phone marking several friends | Refused for that class. |
| Clearing cookies or using a private window to mark a friend | Works after a good scan or inside the range, but the teacher sees "Different phone from last time" if the friend has marked before. |
| Dynamic QR: sending a photo of the code | The code is dead 10 seconds after it appears (7 on the screen and 3 for slow internet), so the photo is usually too late. |
| Dynamic QR: showing the screen to a friend on a live video call | **Not stopped.** Dynamic QR does not check location. Compare the live count with the people in the room. |
| Choosing a friend's name | There is no password, so a name alone proves nothing. One phone can mark only one student in a class, and the teacher sees "Different phone from last time" or "Phone used by another student before". |
| A fake GPS app | **Not stopped.** A website cannot detect it. With a permanent QR code this also works from home, so close attendance after class. Compare the live count with the number of people in the room. |

## Settings (environment variables)

| Name | Default | Meaning |
|---|---|---|
| `MONGODB_URI` | none, required | MongoDB Atlas link |
| `QR_SECONDS` | 7 | How long each dynamic QR code stays on the screen |
| `QR_GRACE_SECONDS` | 3 | How long a code is still accepted after it leaves the screen, for scans that arrive late. 0 is strictest. |
| `ACCESS_MINUTES` | 60 | How long a student who scanned can still press Mark Attendance |
| `BASE_URL` | the site's Vercel address | Public https address used in the QR code |
| `APP_TZ` | Asia/Kolkata | Time zone |
| `SECRET_KEY` | made once and kept in the database | Signs logins and QR codes |

The older `QR_ROTATE_SECONDS` and `QR_VALID_SECONDS` are no longer used. Delete them from Vercel if you added them.

Never put `MONGODB_URI` in the code or on GitHub. Anyone who has it can read and change all attendance.

## When 500 or more students mark together

Each student needs only 3 database commands from scan to "Successfully Marked". The QR code is checked without the database, and every copy of the site keeps the open class (3 seconds) and the student list (15 seconds) in memory. So after "Close now", a phone may still be accepted for up to 3 seconds.

If the site or the database is busy, the student's page tries again by itself. Tell students to keep the page open and not to reload it.

The database plan sets the speed:

| Atlas plan | Limit | 500 students, all in the same second |
|---|---|---|
| Free | 100 operations a second | everybody is marked in about 15 seconds (measured with a simulated limit) |
| Flex | 500 operations a second | about 3 to 4 seconds (calculated) |

Atlas Free also allows only 0.5 GB and 500 connections, and pauses after 30 days without use. Keep the database in Mumbai, because the site runs in Vercel's Mumbai region.

## Tests

The tests need a MongoDB server. They make a new database for each test and remove it afterwards.

`pip install pytest`, set `MONGODB_TEST_URI`, then `python -m pytest`

The QR reader in `public/static/jsQR.js` is [jsQR](https://github.com/cozmo/jsQR), Apache License 2.0.
