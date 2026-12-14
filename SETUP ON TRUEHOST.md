# Alvin's ToDo List online: setup on Truehost (cPanel), using GitHub

This puts your to-do list on a subdomain such as `https://todo.yourdomain.co.ke`, so you can open
it from any phone, tablet or computer. It runs next to your other website and does not touch it.
It takes about 20 minutes.

In these steps:

- `yourdomain.co.ke` is your own domain
- `todo` is the subdomain name (any name you like)
- `USERNAME` is your cPanel username (shown in cPanel under General Information, and in File
  Manager as `/home/USERNAME`)

---

## Step 1: On the Mac, set a PIN and find your data

Online the list is always locked with a PIN, because anyone on the internet can reach the address.

1. Open the app on the Mac → **Manage → PIN lock** and set a PIN of **6 to 12 characters**
   (letters and numbers together are safest, e.g. `kitabu2027`).
2. Stop the Mac app: open it again and choose **Stop server**.
3. In Finder choose **Go → Go to Folder**, paste this and press Enter:
   `~/Library/Application Support/Alvin's ToDo List/`
4. You need three files from there: `todos.db`, `config.json`, `secret.key`. Leave them where they
   are. They stay on the Mac as your backup. **Never put them on GitHub.**

## Step 2: Create the subdomain

1. Log in to cPanel (Truehost client area → your hosting → Login to cPanel).
2. Open **Domains** (older cPanel: **Subdomains**) and create `todo` . `yourdomain.co.ke`.
   Leave the document root as cPanel suggests. Nothing goes in it.

## Step 3: Copy the code from GitHub into your hosting

1. In cPanel open **Git™ Version Control** (in the Files section) → **Create**.
2. Make sure **Clone a Repository** is switched on, and fill in:
   - **Clone URL:** `https://github.com/AGumbo/Alvin-s-Todo-list.git`
   - **Repository Path:** `todo-app`
   - **Repository Name:** `todo-app`
3. Press **Create**. cPanel copies the code into `/home/USERNAME/todo-app`.

## Step 4: Create the Python app

1. In cPanel open **Setup Python App** (Software section) → **Create Application**.
2. Fill in:
   - **Python version:** the highest offered (3.8 or newer is needed; 3.11 is good)
   - **Application root:** `todo-app`
   - **Application URL:** choose `todo.yourdomain.co.ke` and leave the box after it empty
   - **Application startup file:** `passenger_wsgi.py`
   - **Application Entry point:** `application`
3. Press **Create**. No packages need installing.
4. At the top cPanel shows a line like
   `source /home/USERNAME/virtualenv/todo-app/3.11/bin/activate && cd /home/USERNAME/todo-app`.
   Note the part `/home/USERNAME/virtualenv/todo-app/3.11/` (your numbers may differ). You need it
   in Step 7.

## Step 5: Put your data on the hosting

1. Open **File Manager**. You start in your home folder `/home/USERNAME`. Do **not** go into
   `public_html`.
2. Press **+ Folder** and make a folder called `todo-data`.
3. Open `todo-data` and **Upload** the three files from Step 1: `todos.db`, `config.json`,
   `secret.key`.
4. Right-click `todo-data` → **Change Permissions** → `700` (only you).

Starting fresh instead of moving your Mac list? Skip the upload. In `todo-data` press **+ File**,
name it `config.json`, edit it, put in this one line with your own PIN, and save:
`{"pin": "kitabu2027"}`

## Step 6: Turn on HTTPS (needed to stay logged in)

1. cPanel → **SSL/TLS Status** → tick `todo.yourdomain.co.ke` → **Run AutoSSL**.
   (A new subdomain can take up to an hour before its certificate is ready.)
2. **Domains** → switch on **Force HTTPS Redirect** for `todo.yourdomain.co.ke`.
3. **Setup Python App** → press the restart icon next to your app.

Without https the PIN screen comes back after every unlock. That is on purpose: the login is only
kept over a secure connection.

## Step 7: The timed jobs (reminders, missed tasks, repeats, events scan)

1. cPanel → **Cron Jobs**.
2. Common Settings: **Once Per Five Minutes** (or **Once Per Minute** if offered).
3. Command (one line, with YOUR username and the path from Step 4):

   ```
   /home/USERNAME/virtualenv/todo-app/3.11/bin/python /home/USERNAME/todo-app/cron_tick.py >> /home/USERNAME/todo-data/cron.log 2>&1
   ```

4. **Add New Cron Job**. With every five minutes, a reminder can come up to 5 minutes late.

## Step 8: Open it

1. Go to `https://todo.yourdomain.co.ke` and enter your PIN.
2. **Manage → Reminders & email.** Online, reminders come by email only. Use either:
   - **Gmail:** your Gmail address and an App Password (see the help on that page), or
   - **an email account on your Truehost hosting:** under *Other mail providers* use mail server
     `mail.yourdomain.co.ke`, port `465`, and that account's address and password.

   Press **Save**, then **Send a test email**.
3. On your phone or iPad: open the address, then **Share → Add to Home Screen**.

From now on use only the web address, on the Mac too. Keep the Mac app stopped, or you would have
two separate lists and get every reminder twice.

---

## Updating to a new version

1. The new code is put on GitHub (in this repository).
2. cPanel → **Git Version Control** → **Manage** next to `todo-app` → **Pull or Deploy** →
   **Update from Remote**.
3. **Setup Python App** → restart the app.

Your data in `todo-data` is never touched by an update.

## Good to know

- **Security:** 5 wrong PINs lock that device out for 15 minutes. Online the PIN cannot be removed
  and must be 6 to 12 characters.
- **Forgot the PIN:** File Manager → `todo-data/config.json` → Edit, change the `"pin"` line, save,
  then restart the app.
- **Backups:** now and then download `todo-data/todos.db`. *Clear tasks and history* in Manage
  still saves a copy in `todo-data/backups` first.
- **The address shows a cPanel test page ("It works!") instead of the list:** cPanel replaced
  `passenger_wsgi.py` when it made the app. On GitHub open `passenger_wsgi.py` in this repository
  and press the download button (*Download raw file*). In File Manager open `todo-app`, upload that
  file and let it replace the old one, then restart the app.
- **An error page or "Incomplete response":** restart the app in Setup Python App. Still wrong?
  Look at `todo-data/cron.log` and `stderr.log` in `todo-app` (if your cPanel makes one).
