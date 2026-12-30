import os
import threading
import secrets
import logging
import math
import time
import flask
from flask import Flask, render_template, redirect, request, url_for, Response, jsonify, current_app
# import flask_login
import cv2
import numpy as np
import base64
from datetime import datetime, timedelta
import pprint
import yaml
from ws_monitor.subscriber import Subscriber, format_age, format_bytes

# a nice reference can be found at : https://blog.miguelgrinberg.com/post/flask-video-streaming-revisited

# start with: gunicorn --bind 0.0.0.0:9422 adarl.utils.dbg.web_video_streamer_app:app

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

CONFIG_ENV_VAR = "WSMONITOR_WEB_CONFIG"
DEFAULT_CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "ws_monitor")
DEFAULT_WEB_CONFIG_PATH = os.path.join(DEFAULT_CONFIG_DIR, "web_config.yaml")
SECRET_KEY_ENV_VAR = "WSMONITOR_FLASK_SECRET_KEY"


def load_web_config(config_path: str) -> dict:
  if not os.path.isfile(config_path):
    logger.info(f"web_config: no config file found at {config_path}, using defaults")
    return {}
  try:
    with open(config_path, "r", encoding="utf-8") as config_file:
      return yaml.safe_load(config_file) or {}
  except (OSError, yaml.YAMLError) as exc:
    logger.warning(f"web_config: failed to load {config_path}: {exc}")
    return {}


def build_user_alias_lookup(alias_section) -> dict[str, str]:
  lookup: dict[str, str] = {}
  if not isinstance(alias_section, dict):
    return lookup
  for canonical, aliases in alias_section.items():
    if not isinstance(canonical, str):
      continue
    if aliases is None:
      normalized_aliases: list[str] = []
    elif isinstance(aliases, str):
      normalized_aliases = [aliases]
    elif isinstance(aliases, (list, tuple, set)):
      normalized_aliases = [alias for alias in aliases if isinstance(alias, str)]
    else:
      continue
    for alias in normalized_aliases:
      lookup[alias] = canonical
    lookup.setdefault(canonical, canonical)
  return lookup


def build_gpu_groups(groups_section) -> dict[str, list[str]]:
  groups: dict[str, list[str]] = {}
  if not isinstance(groups_section, dict):
    return groups
  for group, patterns in groups_section.items():
    if isinstance(patterns, str):
      patterns = [patterns]
    if isinstance(group, str) and isinstance(patterns, (list, tuple)):
      groups[group] = [p for p in patterns if isinstance(p, str)]
  return groups


def get_flask_secret_key() -> str:
  secret = os.environ.get(SECRET_KEY_ENV_VAR)
  if secret:
    return secret
  secret = secrets.token_hex(32)
  logger.warning(f"flask_secret: generated ephemeral key because {SECRET_KEY_ENV_VAR} is unset")
  return secret


WEB_CONFIG_PATH = os.environ.get(CONFIG_ENV_VAR, DEFAULT_WEB_CONFIG_PATH)
logger.info(f"web_config: reading config from {WEB_CONFIG_PATH}")
WEB_CONFIG = load_web_config(WEB_CONFIG_PATH)
USER_ALIAS_LOOKUP = build_user_alias_lookup(WEB_CONFIG.get("user_aliases", {}))
GPU_GROUPS = build_gpu_groups(WEB_CONFIG.get("gpu_groups", {}))
DEFAULT_DATA_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "ws_monitor", "data")
DATA_DIR = WEB_CONFIG.get("data_dir", DEFAULT_DATA_DIR)
SERVER_BOOT_ID = secrets.token_hex(8)

app = Flask(__name__)
app.secret_key = get_flask_secret_key()
app.demo_anonymizer = None  # a DemoAnonymizer when running with --demo
_resource_requests : list[dict] = []
_global_stats_cache_lock = threading.Lock()
_global_stats_cache_ttl_sec = 1.0
_global_stats_cache = {"timestamp": 0.0, "payload": ""}

def demo_text(text: str) -> str:
  """Anonymizes text in demo mode. Anything padded with spaces must go through this before
  being padded, since fake names don't have the same length as the real ones."""
  anonymizer = current_app.demo_anonymizer
  return text if anonymizer is None else anonymizer.anonymize(text)

@app.url_value_preprocessor
def demo_prepare_request(endpoint, values):
  anonymizer = current_app.demo_anonymizer
  if anonymizer is None:
    return
  subscriber = current_app.subscriber
  # Real people first, so that they're the ones getting the fake names if the list runs out
  people = subscriber.get_activity_usernames() | set(USER_ALIAS_LOOKUP) | set(USER_ALIAS_LOOKUP.values())
  anonymizer.update(hostnames=subscriber.get_ws_names(), usernames=people, ips=subscriber.get_known_ips())
  anonymizer.update(hostnames=[], usernames=subscriber.get_known_usernames(), ips=[])
  # Links on demo pages carry fake workstation names; map them back before the view runs
  if values and "wsname" in values:
    values["wsname"] = anonymizer.unmask(values["wsname"])

@app.after_request
def demo_anonymize(response):
  if current_app.demo_anonymizer is None or response.direct_passthrough or response.mimetype not in ("text/html", "text/plain", "application/json"):
    return response
  response.set_data(demo_text(response.get_data(as_text=True)))
  return response

@app.route('/index_old')
def index():
   newline  = "\n"
   css_url = url_for('static', filename='no_style.css')
   return f'''
<!DOCTYPE html>
<html>
<head>
  <meta http-equiv="refresh" content="1" />
  <link rel="stylesheet" href="{css_url}">
  <title>Workstations Status</title>
</head>  
<body>
 <h1>Workstations Status</h1>
{current_app.subscriber.get_stats_recap_table()}
</body>
</html>'''

@app.errorhandler(404)
def page_not_found(e):
    return "Page not found", 404

@app.route("/")
def index2():
    # This will render templates/index.html
    notice = WEB_CONFIG.get("notice_html", "")
    return render_template("index.html", notice=notice)

@app.route("/global_stats")
def global_stats():
    now = time.monotonic()
    with _global_stats_cache_lock:
      cache_age = now - _global_stats_cache["timestamp"]
      if cache_age >= _global_stats_cache_ttl_sec:
        logger.debug(f"Refreshing global stats cache (age {cache_age:.2f}s)")
        _global_stats_cache["payload"] = render_template("stats_table.html", rows=stats_table_rows())
        _global_stats_cache["timestamp"] = now
      stats = _global_stats_cache["payload"]
    return Response(stats, mimetype="text/html")

def stats_table_rows() -> list[dict[str, str]]:
  """The cells of the main page's table, one row per workstation. Those not known are a dash."""
  def text(value) -> str:
    if value is None or value == "???" or (isinstance(value, float) and math.isnan(value)):
      return "–"
    if isinstance(value, list):
      return ", ".join(value)
    return str(value).translate(str.maketrans("", "", "[]'"))  # with several GPUs it's a list, already as text
  def percent(ratio, decimals=1) -> str:
    return "–" if ratio is None or math.isnan(ratio) else f"{ratio*100:.{decimals}f}%"
  def check(slurm, key) -> str:
    return ("✓" if slurm[key] else "✗") if isinstance(slurm, dict) else "–"
  rows = []
  for stats in current_app.subscriber.get_stats_recap_dictlist():
    disk_ratio = stats.get("disk_usage_ratio", float("nan"))
    rows.append({"hostname": stats["hostname"],
                 "age": format_age(stats["age"]),
                 "status": stats["status"].strip(),
                 "slurm_node": check(stats.get("slurm"), "is_node"),
                 "slurm_job": check(stats.get("slurm"), "has_job"),
                 "ip": text(stats.get("ip")),
                 "cpu": text(stats.get("CPU")),
                 "ram": text(stats.get("RAM")),
                 "gpu": text(stats.get("GPU")),
                 "vram": text(stats.get("VRAM")),
                 "disk": percent(disk_ratio, decimals=2),
                 "disk_class": "disk-full" if disk_ratio > 0.99 else "disk-almost-full" if disk_ratio > 0.95 else "",
                 "top_mem_user": text(stats.get("top_mem_user")),
                 "top_vram_users": text(stats.get("top_vram_users")),
                 "daily_load": percent(stats.get("daily_load")),
                 "weekly_load": percent(stats.get("weekly_load")),
                 "active_users": text(stats.get("active_users"))})
  return rows

@app.route("/user_usage_percent_<int:duration_sec>")
def user_usage_percent(duration_sec):
  usage_minutes = current_app.subscriber.get_total_usage_minutes(since_seconds_ago=duration_sec)
  return Response(format_usage_percent(usage_minutes, duration_sec), mimetype="text/plain")


@app.route("/current_usage")
def current_usage():
  """Who is using the workstations right now, on the same scale as the usage lists: 100% per workstation,
  and for how long they've been using at least that many."""
  current = current_app.subscriber.get_current_usage()
  # A workstation in use for the whole of a one-minute period counts as one minute: n workstations give n×100%
  usage = format_usage_percent(current["workstations_by_user"], 60, current["active_minutes_by_user"])
  return jsonify({"usage": usage, "in_use": current["in_use"], "online": current["online"]})


@app.route("/gpu_group_usage")
def gpu_group_usage():
  """Weekly and daily usage share split by GPU group, one entry per group."""
  now = datetime.now()
  periods = {period: (now - timedelta(seconds=duration_sec), now) for period, duration_sec in (("weekly", 604800), ("daily", 86400))}
  breakdowns = {period: current_app.subscriber.get_usage_breakdown(*period_range, by_gpu_group=True)
                for period, period_range in periods.items()}
  groups = []
  for group in sorted_gpu_groups(set(breakdowns["weekly"]) | set(breakdowns["daily"])):
    entries = [breakdown[group] for breakdown in breakdowns.values() if group in breakdown]
    entry = gpu_group_entry(group, entries)
    for period, period_range in periods.items():
      entry[period] = usage_summary(breakdowns[period].get(group), *period_range)
    groups.append(entry)
  return jsonify(groups)


def sorted_gpu_groups(groups) -> list[str]:
  """Configured groups first, in config order, then the other models, then the not yet known ones."""
  order = list(GPU_GROUPS)
  return sorted(groups, key=lambda group: (order.index(group) if group in order else len(order), group == "Unknown GPU", group))


def gpu_group_entry(group: str, breakdown_entries: list[dict]) -> dict:
  """The group's workstations and GPU count (None if any workstation's GPUs are unknown), from its
  get_usage_breakdown entries of one or more periods."""
  gpus_by_ws = {}
  for breakdown_entry in breakdown_entries:
    gpus_by_ws.update(breakdown_entry["workstations"])
  gpu_counts = [gpus_by_ws[ws] for ws in sorted(gpus_by_ws)]
  return {"group": group, "workstations": [demo_text(ws) for ws in sorted(gpus_by_ws)],
          "gpu_count": None if None in gpu_counts else sum(gpu_counts)}


def usage_summary(breakdown_entry: dict | None, from_dt: datetime, to_dt: datetime) -> dict:
  """Average utilization (the active share of the monitored workstation time), capacity (the monitored
  workstation time as a percentage of the period, i.e. the most a share could reach given the workstations
  monitored) and per-user usage text of a get_usage_breakdown entry, None if nothing was monitored."""
  duration_sec = int((to_dt - from_dt).total_seconds())
  if breakdown_entry is None or duration_sec <= 0:
    return {"ratio": None, "capacity_percent": 0.0, "usage": ""}
  return {"ratio": breakdown_entry["active"] / breakdown_entry["monitored"],
          "capacity_percent": breakdown_entry["monitored"] * 60 / duration_sec * 100,
          "usage": format_usage_percent(breakdown_entry["user_minutes"], duration_sec)}


def calendar_period(kind: str, offset: int, now: datetime) -> tuple[datetime, datetime, str]:
  """Start, end and label of the calendar day, week (Monday to Sunday) or month that is
  offset periods away from the one containing now (0 for the current one, -1 for the one before)."""
  today = now.replace(hour=0, minute=0, second=0, microsecond=0)
  if kind == "day":
    start = today + timedelta(days=offset)
    return start, start + timedelta(days=1), start.strftime("%a %d %b %Y")
  if kind == "week":
    start = today - timedelta(days=today.weekday()) + timedelta(weeks=offset)
    end = start + timedelta(weeks=1)
    return start, end, f"{start.strftime('%a %d %b')} – {(end - timedelta(days=1)).strftime('%a %d %b %Y')}"
  if kind == "month":
    months = today.year*12 + today.month - 1 + offset
    start = datetime(months // 12, months % 12 + 1, 1)
    end = datetime((months+1) // 12, (months+1) % 12 + 1, 1)
    return start, end, start.strftime("%B %Y")
  raise ValueError(f"unknown period kind '{kind}'")


@app.route("/usage")
def usage_page():
  return render_template("usage.html")


@app.route("/usage_period/<kind>/<int(signed=True):offset>")
def usage_period(kind, offset):
  """Usage share over a calendar period, overall and split by GPU group. A period still in
  progress is measured up to now, so its percentages are relative to the time elapsed so far."""
  if kind not in ("day", "week", "month") or offset > 0:
    return jsonify({"error": "kind must be day, week or month, offset 0 or negative"}), 400
  now = datetime.now()
  start, end, label = calendar_period(kind, offset, now)
  end = min(end, now)
  overall = current_app.subscriber.get_usage_breakdown(start, end).get(None)
  by_group = current_app.subscriber.get_usage_breakdown(start, end, by_gpu_group=True)
  result = {"label": label, "in_progress": offset == 0, **usage_summary(overall, start, end)}
  result["groups"] = [{**gpu_group_entry(group, [by_group[group]]), **usage_summary(by_group[group], start, end)}
                      for group in sorted_gpu_groups(by_group)]
  return jsonify(result)


HEATMAP_COLUMNS = {"day": 30, "week": 26}

@app.route("/usage_heatmap/<kind>/<int(signed=True):offset>")
def usage_heatmap(kind, offset):
  """Each user's usage share in a row of calendar periods, oldest first, around the one offset periods
  back: the HEATMAP_COLUMNS[kind] days or weeks ending with it, or the months of its year. A period in
  progress is measured up to now; periods still to come are empty, with future set."""
  if kind not in ("day", "week", "month") or offset > 0:
    return jsonify({"error": "kind must be day, week or month, offset 0 or negative"}), 400
  now = datetime.now()
  if kind == "month":
    month = calendar_period(kind, offset, now)[0].month
    column_offsets = list(range(offset - (month - 1), offset + (12 - month) + 1))
  else:
    column_offsets = list(range(offset - (HEATMAP_COLUMNS[kind] - 1), offset + 1))
  columns = []
  minutes_by_user_and_column: dict[str, list[int]] = {}
  n_columns = len(column_offsets)
  for i, column_offset in enumerate(column_offsets):
    start, end, label = calendar_period(kind, column_offset, now)
    end = min(end, now)
    columns.append({"label": label, "short": short_period_label(kind, start), "in_progress": column_offset == 0,
                    "future": column_offset > 0, "selected": column_offset == offset,
                    "duration_sec": max(0, int((end - start).total_seconds()))})
    entry = current_app.subscriber.get_usage_breakdown(start, end).get(None)
    for user, minutes in (entry["user_minutes"] if entry else {}).items():
      minutes_by_user_and_column.setdefault(user, [0]*n_columns)[i] = minutes
  rows = [{"user": demo_text(user),
           "percents": [minutes*60 / column["duration_sec"] * 100 if column["duration_sec"] > 0 else 0
                        for minutes, column in zip(minutes_list, columns)]}
          for user, minutes_list in sorted(minutes_by_user_and_column.items(), key=lambda item: sum(item[1]), reverse=True)]
  rows = [row for row in rows if max(row["percents"]) >= 0.1]
  return jsonify({"columns": columns, "rows": rows})


def short_period_label(kind: str, start: datetime) -> str:
  """A column heading for a heatmap: day of the month, the week's Monday, or the month's name. Weeks
  name the month only on the first week starting in it, so narrow columns stay readable."""
  if kind == "day":
    return start.strftime("%d")
  if kind == "week":
    return start.strftime("%d %b") if start.day <= 7 else start.strftime("%d")
  return start.strftime("%b")


def format_minutes(minutes: int) -> str:
  if minutes < 60:
    return f"{minutes}m"
  if minutes < 60*24:
    return f"{minutes//60}h {minutes%60:02d}m"
  return f"{minutes//(60*24)}d {minutes//60%24}h"


def format_usage_percent(usage_minutes: dict[str, int], duration_sec: int, active_minutes: dict[str, int | None] = {}) -> str:
  """One row per user, as a percentage of the period, where 100% is one workstation used throughout,
  followed by for how long it's been so for the users in active_minutes."""
  total_minutes = duration_sec // 60
  usage_percent = {user: (minutes / total_minutes) * 100 for user, minutes in usage_minutes.items() if total_minutes > 0}
  usage_percent = {k: v for k, v in usage_percent.items() if v >= 0.1}
  sorted_usage = sorted(((demo_text(user), percent, active_minutes.get(user)) for user, percent in usage_percent.items()), key=lambda item: item[1], reverse=True)

  if not sorted_usage:
    usage_percent_text = ""
  else:
    max_name_len = max(len(user) for user, _, _ in sorted_usage)
    rows = []
    for user, percent, minutes in sorted_usage:

      
      if percent > 300:
          color = "🟪" #"🫠"
      elif percent > 200:
          color = "🟥" #"😡"
      elif percent > 100:
          color = "🟨" #"😐"
      elif percent > 50:
          color = "🟩" #"🙂"
      else:
          color = "⬜" #"🙃"
      active_for = "" if minutes is None else f"  for {format_minutes(minutes)}"
      rows.append(f"{color} {user.ljust(max_name_len)}  {percent:6.2f}%{active_for}")
    usage_percent_text = "\n".join(rows)
  return usage_percent_text


@app.route("/total_usage_ratio_<int:duration_sec>")
def total_usage_ratio(duration_sec):
  ratio = current_app.subscriber.get_total_usage_ratio(since_seconds_ago=duration_sec)
  if math.isnan(ratio):
    ratio_payload = None
  else:
    ratio_payload = ratio
  return jsonify({"ratio": ratio_payload, "duration_sec": duration_sec})


@app.route("/request_resources", methods=["POST"])
def request_resources():
  payload = request.get_json(silent=True) or {}
  user = (payload.get("user") or "anonymous").strip() or "anonymous"
  now = datetime.now()
  timestamp = datetime.strftime(now, "%H:%M:%S")
  entry = {"user": user, "timestamp": timestamp, "datetime": now}
  _resource_requests.append(entry)
  if len(_resource_requests) > 10:
    del _resource_requests[:-10]
  logger.info(f"Resource request received from {user} at {timestamp}")
  return jsonify({"status": "ok"})

@app.route("/request_resources", methods=["GET"])
def list_resource_requests():
  reqs_no_old = []
  now = datetime.now()
  for r in _resource_requests:
    delta = now - r["datetime"]
    if delta.total_seconds() <= 3600:
      reqs_no_old.append(r)
  _resource_requests.clear()
  _resource_requests.extend(reqs_no_old)
  reqs = [{"user": r["user"], "timestamp": r["timestamp"]} for r in reversed(_resource_requests)]
  return jsonify(list(reversed(reqs)))


@app.route("/server_boot_id")
def server_boot_id():
  return jsonify({"boot_id": SERVER_BOOT_ID})

@app.route("/<wsname>/weekimage_history_<date_yyyymmdd>")
def ws_weekimage_history_page(wsname, date_yyyymmdd):
  img = current_app.subscriber.get_activity_img(wsname, date = datetime.strptime(date_yyyymmdd, "%Y%m%d").date())
  if img is None:
    return f"{wsname} not found"
  data = np.array(cv2.imencode('.png', img)[1]).tobytes()
  return Response(data,
                  mimetype='image/png')

@app.route("/<wsname>/weekimage")
def ws_weekimage_page(wsname):
  img = current_app.subscriber.get_activity_img(wsname)
  if img is None:
    return f"{wsname} not found"
  data = np.array(cv2.imencode('.png', img)[1]).tobytes()
  return Response(data,
                  mimetype='image/png')

def get_page_foot():
  links = [f'<a href="/{wsname}">{wsname}</a>' for wsname in current_app.subscriber.get_ws_names()]
  return f"""
<br>
{'<br> '.join(links)}
<br>
<br>
<a href="/">Home</a>"""

@app.route("/<wsname>/users")
def ws_weekuserimage_page(wsname):
  imgs : dict[str,np.ndarray] | None = current_app.subscriber.get_user_activity_images(wsname)
  if imgs is None:
    return f"{wsname} not found"
  
  user_images = {}
  for username, img in imgs.items():
      success, encoded = cv2.imencode('.png', img)
      if success:
          b64_data = base64.b64encode(encoded.tobytes()).decode('utf-8')
          user_images[username] = b64_data
      else:
          user_images[username] = None

  return render_template("ws_users.html",
                        wsname=wsname,
                        user_images=user_images,
                        ws_names=current_app.subscriber.get_ws_names())


@app.route("/<wsname>/recap")
def ws_details_page(wsname):
  def cell(text, css_class=""):
    return {"text": text, "class": css_class}
  def usage_class(ratio):
    return "usage-high" if ratio > 0.9 else "usage-mid" if ratio > 0.5 else "usage-low" if ratio < 0.05 else ""
  def monitored_class(ratio):
    return "usage-high" if ratio < 0.99 else ""
  def pct(ratio, css_class_for=usage_class):
    if math.isnan(ratio):
      return cell("–")
    return cell(f"{ratio*100:.0f}%", css_class_for(ratio))
  week_table = None
  week_rows = current_app.subscriber.get_week_recap(wsname)
  if week_rows is not None:
    users = list(week_rows[0]["user_ratios"])
    week_table = {"users": users,
                  "rows": [[cell(row["date"].strftime("%a %Y-%m-%d")), pct(row["active_ratio"]), pct(row["monitored_ratio"], monitored_class),
                            *(pct(row["user_ratios"][u]) for u in users)] for row in week_rows]}

  disk_users = current_app.subscriber.get_disk_usage_by_user(wsname)
  disk_usage_text = None
  disk_usage_time = None
  if disk_users is not None:
    rows = sorted(((demo_text(user), used) for user, used in disk_users["used_bytes_by_user"].items()), key=lambda item: item[1], reverse=True)
    name_width = max((len(user) for user, _ in rows), default=0)
    total = disk_users.get("total_bytes")  # absent from older publishers
    disk_usage_text = "\n".join(f"{user.ljust(name_width)}  {format_bytes(used):>10}" + (f"  {used/total*100:5.1f}%" if total else "")
                                for user, used in rows)
    disk_usage_time = datetime.fromtimestamp(disk_users["timestamp"]).strftime("%Y-%m-%d %H:%M")

  disk_stats = current_app.subscriber.get_disk_stats(wsname)
  disk_total_text = None
  if disk_stats is not None:
    total = disk_stats["disk_total_size"]
    used = total - disk_stats["disk_free_size"]  # same basis as the main page's disk %
    disk_total_text = (f"{format_bytes(used)} used of {format_bytes(total)} ({disk_stats['disk_usage_ratio']*100:.1f}%), "
                       f"{format_bytes(disk_stats['disk_free_size'])} free")

  return render_template("ws_details.html",
                        disk_total_text=disk_total_text,
                        wsname=wsname,
                        week_table=week_table,
                        disk_usage_text=disk_usage_text,
                        disk_usage_time=disk_usage_time,
                        publisher_version=current_app.subscriber.get_publisher_version(wsname),
                        ws_names=current_app.subscriber.get_ws_names())


with app.app_context():
  app.subscriber = Subscriber(user_alias_lookup=USER_ALIAS_LOOKUP, gpu_groups=GPU_GROUPS, data_folder=DATA_DIR, autostart=False)

def main():
  import argparse
  ap = argparse.ArgumentParser()
  ap.add_argument("--dev-server", action="store_true",
                   help="Serve with Flask's built-in dev server instead of gunicorn. Not recommended outside development.")
  ap.add_argument("--port", type=int, default=9423, help="Port to listen on.")
  ap.add_argument("--workers", type=int, default=1, help="Number of gunicorn workers (only used without --dev-server).")
  ap.add_argument("--install-service", action="store_true",
                   help="Install and enable a systemd --user service that runs this server on boot, then exit.")
  ap.add_argument("--demo", action="store_true",
                   help="Replace workstation names, usernames and IPs with made-up ones in every page, e.g. to record a demo.")
  args = ap.parse_args()

  if args.demo:
    from ws_monitor.demo import DemoAnonymizer
    app.demo_anonymizer = DemoAnonymizer()
    logger.info("Demo mode: workstation names, usernames and IPs are replaced with made-up ones")

  if args.install_service:
    import shlex
    import shutil
    import sys
    from ws_monitor.service_install import install_user_service
    exec_parts = [shutil.which("wsmon-server") or sys.argv[0], "--port", str(args.port)]
    if args.dev_server:
      exec_parts.append("--dev-server")
    else:
      exec_parts += ["--workers", str(args.workers)]
    if args.demo:
      exec_parts.append("--demo")
    install_user_service(service_name="wsmonitor-server",
                          description="WSMonitor Web Server",
                          exec_start=shlex.join(exec_parts))
    return

  if not args.dev_server:
    from gunicorn.app.base import BaseApplication

    def post_fork(server, worker):
        # `app.subscriber` was already built once at module-import time, in the master,
        # before main() (and thus this whole function) ever runs - gunicorn's own
        # preload_app setting doesn't change that, since our load() below just
        # returns the already-existing `app`, it never re-imports anything. Left
        # alone, every worker - including a replacement spawned after a crash or
        # timeout - would inherit that one frozen master-time snapshot via fork(),
        # rather than picking up from current disk state. Reloading it fresh here,
        # in the worker, after every fork, is what actually fixes that: a respawn
        # then loses at most one save interval instead of everything recorded since
        # the server was first started.
        app.subscriber.reload(autostart=True)

    class GunicornApp(BaseApplication):
      def load_config(self):
        self.cfg.set("bind", f"0.0.0.0:{args.port}")
        self.cfg.set("workers", 1)  # only one process can hold the ZMQ socket
        self.cfg.set("worker_class", "gthread")  # with a single thread, a client that connects but sends nothing blocks all others
        self.cfg.set("threads", 32)  # a silent client holds one for up to 5 seconds
        self.cfg.set("post_fork", post_fork)
      def load(self):
        return app
    GunicornApp().run()
  else:
    app.subscriber._start_receiver()
    app.run(debug=False, host="0.0.0.0", port=args.port)

if __name__ == '__main__':
  main()
