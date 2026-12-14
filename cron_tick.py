"""Alvin's ToDo List online: the timed jobs (cPanel > Cron Jobs runs this every few minutes).

It makes the repeating tasks, marks missed tasks at midnight, sends reminders and runs the events
scan, the same things the Mac app does every minute while it is open.
"""
import fcntl, os, sys, time

os.environ["TZ"] = os.environ.get("TODO_TZ", "Africa/Nairobi")
time.tzset()
os.environ["TODO_WEB"] = "1"
os.environ.setdefault("TODO_DATA_DIR", os.path.join(os.path.expanduser("~"), "todo-data"))
os.makedirs(os.environ["TODO_DATA_DIR"], mode=0o700, exist_ok=True)

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)

# only one round at a time (an events scan can take a few minutes)
lock = open(os.path.join(os.environ["TODO_DATA_DIR"], "cron.lock"), "w")
try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError: sys.exit(0)

import app as todo   # noqa: E402

todo.web_start()
todo.tick(sync_scan=True)
