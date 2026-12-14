import csv
import os
import re
import secrets
from datetime import datetime, timedelta

from db import (
    get_session_selections,
    get_week_articles,
    init_db,
    load_historical,
    save_session,
    session_done,
)
from flask import (
    Flask,
    abort,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from ranker import rank

init_db()
_HISTORICAL_CSV = os.environ.get("HISTORICAL_CSV", "model/data/asreview_labels.csv")
if os.path.exists(_HISTORICAL_CSV):
    load_historical(_HISTORICAL_CSV)

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("HTTPS", "false").lower() == "true"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
ACCESS_TOKEN = os.environ["ACCESS_TOKEN"]
WEEKLY_JOB_TOKEN = os.environ["WEEKLY_JOB_TOKEN"]
CSV_PATH = os.environ.get("CSV_PATH", "info/journal-info-comb.csv")

TEMPLATE = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Publications &mdash; {{ date }}</title>
<style>
* { box-sizing: border-box; }
body { font-family: sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1.5rem; color: #111; }
h1 { font-size: 1.4rem; margin-bottom: 0.2rem; }
.subtitle { color: #6b7280; font-size: 0.9rem; margin-bottom: 1.5rem; }
h2 { font-size: 1.05rem; font-weight: 700; margin: 2rem 0 0.5rem;
     padding-bottom: 0.35rem; border-bottom: 2px solid #e5e7eb; }
h2 .count { color: #9ca3af; font-weight: 400; font-size: 0.85rem; margin-left: 0.4rem; }
.article {
  display: grid; grid-template-columns: auto 1fr auto; grid-template-areas: "checkbox body score";
  gap: 0.75rem; align-items: start; padding: 1rem; margin: 0.6rem 0;
  border: 1px solid #e5e7eb; border-radius: 6px; cursor: pointer;
}
.article:has(input:checked) { border-color: #2563eb; background: #eff6ff; }
input[type=checkbox] { grid-area: checkbox; width: 18px; height: 18px; margin-top: 3px; cursor: pointer; }
.body { grid-area: body; min-width: 0; overflow-wrap: break-word; }
.title { font-weight: 600; font-size: 0.97rem; line-height: 1.4; }
.meta { color: #6b7280; font-size: 0.8rem; margin-top: 0.2rem; }
.meta a { color: #2563eb; }
.abstract { color: #374151; font-size: 0.86rem; margin-top: 0.45rem; line-height: 1.5; }
.score { grid-area: score; color: #9ca3af; font-size: 0.75rem; white-space: nowrap; padding-top: 3px; }
.bar { position: sticky; bottom: 0; background: white; border-top: 1px solid #e5e7eb; padding: 0.9rem 0; margin-top: 1rem; display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
button { background: #2563eb; color: white; padding: 0.55rem 1.5rem; border: none; border-radius: 4px; font-size: 0.95rem; cursor: pointer; }
button:hover { background: #1d4ed8; }
.hint { color: #6b7280; font-size: 0.82rem; }
.done-banner { background: #dcfce7; border: 1px solid #bbf7d0; padding: 0.7rem 1rem; border-radius: 4px; margin-bottom: 1rem; font-size: 0.9rem; }
@media (max-width: 600px) {
  body { margin: 1rem auto; padding: 0 1rem; }
  .article { grid-template-columns: auto 1fr; grid-template-areas: "checkbox body" "score score"; padding: 0.85rem; }
  .score { text-align: right; white-space: normal; }
}
</style>
</head>
<body>
<h1>Publications &mdash; {{ date }}</h1>
<p class="subtitle">
  {{ total }} publications in {{ sections|length }} journal groups
  {%- if is_ranked %} &mdash; ranked by predicted relevance within each group{% endif %}
</p>
{% if done %}
<div class="done-banner">
  Selections saved. A summary email with your selected articles and a Zotero RIS file has been sent.
</div>
{% endif %}
<form method="post" action="/week/{{ date }}/select">
<input type="hidden" name="csrf_token" value="{{ csrf_token }}">
{% for group, ranked in sections.items() %}
<h2>{{ group }}<span class="count">{{ ranked|length }}</span></h2>
{% for article, score in ranked %}
<label class="article">
  <input type="checkbox" name="selected" value="{{ article.id }}"
    {% if article.id in selected_ids %}checked{% endif %}
    {% if done %}disabled{% endif %}>
  <div class="body">
    <div class="title">{{ article.title }}</div>
    <div class="meta">
      {{ article.journal_name }}
      {% if article.authors %} &nbsp;|&nbsp; {{ article.authors }}{% endif %}
    </div>
    <div class="meta">
      <a href="https://doi.org/{{ article.doi }}" target="_blank" onclick="event.stopPropagation()">doi.org/{{ article.doi }}</a>
    </div>
    {% if article.abstract %}
    <div class="abstract">
      {{ article.abstract }}
    </div>
    {% endif %}
  </div>
  {% if score is not none %}
  <div class="score">{{ "%.0f"|format(score * 100) }}%</div>
  {% endif %}
</label>
{% endfor %}
{% endfor %}
{% if not done %}
<div class="bar">
  <button type="submit">Save Selections</button>
  <span class="hint">Check articles you want to read or engage with.</span>
</div>
{% endif %}
</form>
</body></html>"""


def journal_group_order():
    with open(CSV_PATH, newline="", encoding="utf-8") as handle:
        groups = [row["group"] for row in csv.DictReader(handle)]
    return list(dict.fromkeys(groups))


def readable(group):
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", group or "Other")


def sections_by_group(ranked):
    sections = {group: [] for group in journal_group_order()}
    for article, score in ranked:
        sections.setdefault(article["journal_group"], []).append((article, score))
    return {readable(group): items for group, items in sections.items() if items}


@app.before_request
def require_auth():
    if request.endpoint in ("static", "run_weekly", "healthz"):
        return
    if session.get("authed"):
        return
    token = request.args.get("token") or request.form.get("token")
    if token and secrets.compare_digest(token, ACCESS_TOKEN):
        session["authed"] = True
        session["csrf_token"] = secrets.token_hex(16)
        return
    abort(401)


@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/")
def index():
    today = datetime.now()
    monday = today - timedelta(days=today.weekday())
    return redirect(url_for("week", date=monday.strftime("%Y-%m-%d")))


@app.route("/week/<date>")
def week(date):
    articles = get_week_articles(date)
    if not articles:
        return f"<p>No articles found for week of {date}.</p>", 404
    ranked = rank(articles)
    done = session_done(date)
    selected_ids = get_session_selections(date) if done else set()
    csrf_token = session.setdefault("csrf_token", secrets.token_hex(16))
    return render_template_string(
        TEMPLATE, sections=sections_by_group(ranked), total=len(ranked),
        is_ranked=ranked[0][1] is not None, date=date, done=done,
        selected_ids=selected_ids, csrf_token=csrf_token
    )


@app.route("/week/<date>/select", methods=["POST"])
def select(date):
    if session.get("csrf_token") != request.form.get("csrf_token"):
        abort(403)
    if session_done(date):
        return redirect(url_for("week", date=date))

    articles = get_week_articles(date)
    all_ids = [a["id"] for a in articles]
    selected_ids = request.form.getlist("selected")
    save_session(date, selected_ids, all_ids)

    selected_set = set(str(i) for i in selected_ids)
    selected_articles = [a for a in articles if str(a["id"]) in selected_set]
    try:
        from emailer import send_selection_email
        send_selection_email(date, selected_articles)
    except Exception as e:
        print(f"Selection email failed: {e}")

    return redirect(url_for("week", date=date))


@app.route("/internal/run-weekly", methods=["POST", "GET"])
def run_weekly():
    token = request.args.get("token", "")
    if not secrets.compare_digest(token, WEEKLY_JOB_TOKEN):
        abort(401)
    from weekly_job import run
    try:
        run()
    except Exception as e:
        print(f"Weekly job failed: {e}")
        return f"error: {e}", 500
    return "ok", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
