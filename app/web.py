"""spudnik web UI and entry point."""
import json
import logging
import os
import re
import threading
import time

from flask import Flask, flash, jsonify, redirect, render_template, request, url_for
from waitress import serve

from sorter import FIELDS, Config, Sorter

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
cfg = Config()
sorter = Sorter(cfg)
app = Flask(__name__)
app.secret_key = os.urandom(16)


@app.template_filter("when")
def when(ts):
    if not ts:
        return "never"
    return time.strftime("%d %b %Y %H:%M", time.localtime(float(ts)))


def back_to():
    """Return to the page the Settings window was opened from (main page or History)."""
    ref = request.form.get("back", "")
    return ref if ref.startswith("/history") else url_for("index")


def page_context(**extra):
    """Things every page needs: header, Settings window."""
    return dict(cfg=cfg.summary(), key_set=bool(cfg.tmdb_key), dry_run=cfg.dry_run, fields=FIELDS, conf=cfg,
                last_scan=sorter.store.meta("last_scan"), busy=sorter.run_lock.locked(), **extra)


@app.route("/")
def index():
    items = []
    for r in sorter.store.q("SELECT * FROM items WHERE status IN ('queued','review','ignored') ORDER BY CASE status WHEN 'queued' THEN 0 WHEN 'review' THEN 1 ELSE 2 END, name"):
        d = dict(r)
        d["guess"] = json.loads(r["guess"]) if r["guess"] else {}
        d["candidates"] = json.loads(r["candidates"]) if r["candidates"] else []
        items.append(d)
    known = {r["name"] for r in sorter.store.q("SELECT name FROM items")}
    waiting = [e for e in sorter.entries() if e not in known]
    recent = sorter.store.q("SELECT COUNT(*) n FROM history WHERE ts > ? AND note NOT LIKE 'DRY RUN%'", (time.time() - 86400,), one=True)["n"]
    return render_template("index.html", **page_context(view="main", items=items, waiting=waiting, recent=recent))


HISTORY_PAGE = 100


@app.route("/history")
def history_page():
    q = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    where, args = "", ()
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where = "WHERE source LIKE ? ESCAPE '\\' OR dest LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR note LIKE ? ESCAPE '\\'"
        args = (like,) * 4
    total = sorter.store.q(f"SELECT COUNT(*) n FROM history {where}", args, one=True)["n"]
    pages = max(1, -(-total // HISTORY_PAGE))
    page = min(page, pages)
    rows = sorter.store.q(f"SELECT * FROM history {where} ORDER BY ts DESC LIMIT ? OFFSET ?",
                          args + (HISTORY_PAGE, (page - 1) * HISTORY_PAGE))
    return render_template("index.html", **page_context(view="history", history=rows, q=q, page=page,
                                                        pages=pages, total=total))


@app.post("/settings/dryrun")
def settings_dryrun():
    on = request.form.get("dry_run") == "on"
    if on != cfg.dry_run:
        sorter.set_dry_run(on)
        flash("Dry run is on: Spudnik only shows what it would do." if on else
              "Dry run is off: Spudnik will now rename and move files. Scanning now.")
        if not on:
            sorter.wake.set()
    return redirect(back_to() + "#settings")


@app.get("/api/dirs")
def api_dirs():
    """Folder picker: list the subfolders of a folder inside MEDIA_ROOT."""
    root = cfg.media_root
    req = os.path.realpath(request.args.get("path") or root)
    if req != root and not req.startswith(root + os.sep):
        req = root
    while not os.path.isdir(req) and req != root:   # typed path gone? walk back up to something real
        req = os.path.dirname(req)
    try:
        dirs = sorted((e.name for e in os.scandir(req)
                       if e.is_dir(follow_symlinks=True) and not e.name.startswith(".")),
                      key=str.lower)[:2000]
        error = None
    except OSError as e:
        dirs, error = [], str(e)
    return jsonify(path=req, root=root, parent=None if req == root else os.path.dirname(req),
                   dirs=dirs, writable=os.access(req, os.W_OK), error=error)


@app.post("/settings/general")
def settings_general():
    if request.form.get("action") == "reset":
        kept = cfg.reset()
        flash("Settings reset to defaults (dry run unchanged).")
        for k in kept:
            flash(k)
    else:
        errors = cfg.update(request.form)
        if errors:
            for e in errors:
                flash("Not saved. " + e)
            return redirect(back_to() + "#settings")
        flash("Settings saved. They apply from the next scan.")
    sorter.tmdb.language = cfg.language
    sorter.wake.set()   # restart the wait so a new scan interval takes effect
    return redirect(back_to())   # success closes the Settings window; errors above keep it open


@app.post("/settings/tmdb")
def settings_tmdb():
    key = request.form.get("key", "").strip()
    action = request.form.get("action", "save")
    if action == "save":
        if len(key) < 20:
            flash("That doesn't look like a TMDb key (v3 API key or v4 read access token).")
            return redirect(back_to() + "#settings")
        try:
            cfg.save_key(key)
            sorter.tmdb.key = cfg.tmdb_key
        except OSError as e:
            flash(f"Could not save the key: {e}")
            return redirect(back_to() + "#settings")
    try:
        sorter.tmdb.test()
        flash("TMDb key saved and working." if action == "save" else "TMDb key works.")
        if action == "save":
            sorter.wake.set()
    except Exception as e:  # noqa: BLE001
        msg = "401: TMDb rejected the key" if "401" in str(e) else str(e)
        flash(("Key saved, but the test failed: " if action == "save" else "Test failed: ") + msg)
    return redirect(back_to() + "#settings")


@app.post("/scan")
def scan():
    sorter.wake.set()
    flash("Scan started. Refresh in a moment to see the results.")
    return redirect(url_for("index"))


@app.post("/item/<int:item_id>/search")
def search(item_id):
    row = sorter.store.q("SELECT name FROM items WHERE id=?", (item_id,), one=True)
    if row:
        q = request.form.get("q", "").strip()
        year = request.form.get("year", "").strip()
        try:
            m = re.search(r"(tt\d{7,9})", q)
            if m:                                   # IMDb ID or IMDb link pasted
                found = sorter.tmdb.find_imdb(m.group(1))
                cands = [found] if found else []
            else:
                cands = sorter.tmdb.search(q, int(year) if year.isdigit() else None)
            sorter.store.set_item(row["name"], "review", f"manual search: {q} {year}".strip(),
                                  candidates=cands)
        except Exception as e:  # noqa: BLE001
            flash(f"Search failed: {e}")
    return redirect(url_for("index") + f"#item{item_id}")


@app.post("/item/<int:item_id>/choose")
def choose(item_id):
    try:
        label = sorter.choose(item_id, int(request.form["tmdb_id"]))
        flash(f"Queued: it will be moved to {label} " +
              ("as soon as the current scan reaches it." if sorter.run_lock.locked() else "in a moment."))
    except Exception as e:  # noqa: BLE001
        flash(f"Not queued: {e}")
    return redirect(url_for("index"))


@app.post("/item/<int:item_id>/<action>")
def item_action(item_id, action):
    row = sorter.store.q("SELECT name FROM items WHERE id=?", (item_id,), one=True)
    if row and action == "ignore":
        sorter.store.set_item(row["name"], "ignored", "ignored by you")
        sorter.write_marker(row["name"], "ignored", "ignored in the Spudnik web UI")
    elif row and action == "retry":
        sorter.remove_marker(row["name"])
        sorter.store.q("DELETE FROM items WHERE id=?", (item_id,))
        sorter.wake.set()
    return redirect(url_for("index"))


if __name__ == "__main__":
    threading.Thread(target=sorter.loop, daemon=True).start()
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "5050")))
