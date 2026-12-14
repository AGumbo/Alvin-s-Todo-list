# Alvin's ToDo List (online)

A private daily planner: daily tasks, monthly and yearly plans, a review of each week and month,
an events scanner for Kenya, and a Books section with a bookmark, reading streak, yearly goal,
and quotes and notes.

This repository holds the online version, which runs as a Python app in cPanel (for example on
Truehost) on a subdomain such as `https://todo.yourdomain.co.ke`. Setup steps are in
[SETUP ON TRUEHOST.md](SETUP%20ON%20TRUEHOST.md).

## Files

| File | What it is |
| --- | --- |
| `app.py` | The app (Python 3.8 or newer, no extra packages) |
| `index.html`, `styles.css` | The page you see |
| `passenger_wsgi.py` | The start file for cPanel's Setup Python App |
| `cron_tick.py` | The timed jobs (reminders, missed tasks, repeats, events scan), run by a cPanel cron job |

## Your data is not here

Tasks, books, your PIN and your email password are kept in the folder `todo-data` in the
hosting account's home folder, outside the website and outside this repository. `.gitignore`
blocks those files so they cannot be added by mistake. Never upload `todos.db`, `config.json`
or `secret.key` to GitHub.

## Updating

After a new version is pushed here: cPanel → Git Version Control → Manage → Pull or Deploy →
**Update from Remote**, then restart the app in Setup Python App.

Version 1.28.0
