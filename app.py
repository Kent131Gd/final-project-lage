"""PlayCourt: Local Sports Venue & Liga Booking (Flask + SQLite).

Run:  pip install flask   ->   python app.py [--demo]   ->   http://127.0.0.1:5000
Admin login is created on first run (see console). Set PLAYCOURT_ADMIN_PASSWORD to choose it.
Env: PLAYCOURT_DB, PLAYCOURT_FEE_PCT (3-5, default 4), SECRET_KEY, PLAYCOURT_TZ_HOURS (default 8 = Philippines),
     PLAYCOURT_HTTPS=1 (secure cookies), HOST, PORT.
"""
import os, re, secrets, sqlite3, sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from flask import Flask, g, request, session, redirect, url_for, flash, render_template, abort
from jinja2 import DictLoader
from markupsafe import Markup
from werkzeug.security import generate_password_hash, check_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("PLAYCOURT_DB", os.path.join(HERE, "playcourt.db"))
def _pct():
    try: p = float(os.environ.get("PLAYCOURT_FEE_PCT", "4"))
    except ValueError: p = 4.0
    return 4.0 if p != p else min(5.0, max(3.0, p))
FEE_PCT = _pct()  # platform fee, 3-5%
TZ = timezone(timedelta(hours=float(os.environ.get("PLAYCOURT_TZ_HOURS", "8"))))  # server clock may be UTC; venues are in PH time
MAX_HOLDS = 3      # unpaid reservations one captain may hold at once (stops slot hoarding)
DEPOSIT_PCT = 50   # non-refundable deposit = 50% of the slot rate
HOLD_MIN = 10      # minutes a pending slot stays locked
SPORTS = ["Basketball", "Badminton", "Futsal", "Pickleball"]
TS = "%Y-%m-%d %H:%M:%S"
ICON = {"Basketball": "\U0001F3C0", "Badminton": "\U0001F3F8", "Futsal": "\u26BD", "Pickleball": "\U0001F3D3"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
  pw TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN('captain','owner','admin')), active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS venues(id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL, address TEXT NOT NULL, open_h INTEGER NOT NULL, close_h INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS courts(id INTEGER PRIMARY KEY, venue_id INTEGER NOT NULL REFERENCES venues(id),
  name TEXT NOT NULL, sport TEXT NOT NULL, rate INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS slots(id INTEGER PRIMARY KEY, court_id INTEGER NOT NULL REFERENCES courts(id),
  day TEXT NOT NULL, hour INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN('open','pending','booked','closed')), UNIQUE(court_id,day,hour));
CREATE TABLE IF NOT EXISTS ligas(id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(id),
  venue_id INTEGER NOT NULL REFERENCES venues(id), name TEXT NOT NULL, sport TEXT NOT NULL,
  starts TEXT NOT NULL, fee INTEGER NOT NULL, max_teams INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL REFERENCES users(id), owner_id INTEGER NOT NULL REFERENCES users(id),
  venue_id INTEGER NOT NULL REFERENCES venues(id), kind TEXT NOT NULL CHECK(kind IN('court','liga')),
  slot_id INTEGER REFERENCES slots(id), liga_id INTEGER REFERENCES ligas(id), team TEXT, label TEXT NOT NULL,
  deposit INTEGER NOT NULL, fee INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
  CHECK(status IN('pending','paid','failed','expired')), created TEXT NOT NULL, paid_at TEXT, payout_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_slot ON bookings(slot_id)
  WHERE slot_id IS NOT NULL AND status IN('pending','paid');
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, msg TEXT NOT NULL, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bk_user ON bookings(user_id);
CREATE INDEX IF NOT EXISTS bk_owner ON bookings(owner_id);
CREATE INDEX IF NOT EXISTS bk_liga ON bookings(liga_id, status);
CREATE INDEX IF NOT EXISTS bk_hold ON bookings(status, created);
CREATE INDEX IF NOT EXISTS sl_day ON slots(day);
CREATE INDEX IF NOT EXISTS nt_user ON notes(user_id, id);
"""

# ---------------------------------------------------------------- helpers
def local_now(): return datetime.now(TZ).replace(tzinfo=None)
def today(): return local_now().date()
def now(): return local_now().strftime(TS)
def peso(c): return "\u20b1{:,.2f}".format((c or 0) / 100)
def hl(h):
    h = h % 24 if h != 24 else 0
    return "%d:00 %s" % (h % 12 or 12, "AM" if h < 12 else "PM")
def toint(x):
    try: v = int(str(x).strip())
    except (TypeError, ValueError): return None
    return v if abs(v) < 2**31 else None   # keeps absurd ids away from SQLite (OverflowError -> 500)
def cents(x):
    x = str(x).strip().replace(",", "")
    if len(x) > 20: return None
    try: d = Decimal(x)
    except InvalidOperation: return None
    if not d.is_finite(): return None
    c = int((d * 100).to_integral_value())
    return c if 100 <= c <= 10_000_000 else None   # P1 - P100,000
def past(day, hour): return datetime.strptime(day, "%Y-%m-%d") + timedelta(hours=hour) <= local_now()
def split_fee(dep):
    fee = int((Decimal(dep) * Decimal(str(FEE_PCT)) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)); return fee, dep - fee

app = Flask(__name__)
MODEL_REL = "models/tickleballs.glb"        # lives in static/models/ so Flask serves it at /static/models/tickleballs.glb
def model_path(): return os.path.join(app.static_folder, MODEL_REL)
def csp(nonce, three_d=False):
    """Strict policy everywhere. Only /showcase may also load <model-viewer> from Google's CDN and fetch the GLB model."""
    if not three_d: return "default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-%s'; form-action 'self'; base-uri 'none'" % nonce
    return ("default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-%s' https://ajax.googleapis.com; img-src 'self' data: blob:; "
            "connect-src 'self' data: blob:; worker-src blob:; form-action 'self'; base-uri 'none'" % nonce)
def _secret():
    if os.environ.get("SECRET_KEY"): return os.environ["SECRET_KEY"]
    p = os.path.join(HERE, ".secret")
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # owner-only, race-safe
        with os.fdopen(fd, "w") as f: f.write(secrets.token_hex(32))
    except FileExistsError: pass
    with open(p) as f: return f.read().strip()
app.config.update(SECRET_KEY=_secret(), SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=os.environ.get("PLAYCOURT_HTTPS") == "1",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=7), MAX_CONTENT_LENGTH=64 * 1024,
                  SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=30))

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, timeout=15, isolation_level=None)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db
def q(sql, *a): return db().execute(sql, a).fetchall()
def one(sql, *a): return db().execute(sql, a).fetchone()
def ex(sql, *a): return db().execute(sql, a)
@contextmanager
def tx():
    d = db(); d.execute("BEGIN IMMEDIATE")
    try: yield d
    except BaseException: d.execute("ROLLBACK"); raise
    else: d.execute("COMMIT")
@app.teardown_appcontext
def _close(_):
    d = g.pop("db", None)
    if d: d.close()

def release(b, status):
    """Release a pending hold (slot -> open, booking -> failed/expired)."""
    with tx() as d:
        if d.execute("UPDATE bookings SET status=? WHERE id=? AND status='pending'", (status, b["id"])).rowcount and b["slot_id"]:
            d.execute("UPDATE slots SET status='open' WHERE id=? AND status='pending'", (b["slot_id"],))
def expire():
    cut = (local_now() - timedelta(minutes=HOLD_MIN)).strftime(TS)
    for b in q("SELECT id,slot_id FROM bookings WHERE status='pending' AND created<?", cut): release(b, "expired")

def ensure_slots(v, day):
    n = one("SELECT (SELECT COUNT(*) FROM courts WHERE venue_id=?) * ? ", v["id"], v["close_h"] - v["open_h"])[0]
    have = one("SELECT COUNT(*) FROM slots s JOIN courts c ON c.id=s.court_id WHERE c.venue_id=? AND s.day=? AND s.hour>=? AND s.hour<?",
               v["id"], day, v["open_h"], v["close_h"])[0]
    if have >= n: return      # GET requests only take the write lock when slots are actually missing
    with tx() as d:
        for c in d.execute("SELECT id FROM courts WHERE venue_id=?", (v["id"],)).fetchall():
            for h in range(v["open_h"], v["close_h"]):
                d.execute("INSERT OR IGNORE INTO slots(court_id,day,hour) VALUES(?,?,?)", (c["id"], day, h))

def note(d, uid, msg): d.execute("INSERT INTO notes(user_id,msg,created) VALUES(?,?,?)", (uid, msg, now()))

def settle(b, ok):
    """Flowchart Fig. 3: payment success -> save + calendar BOOKED + confirmations; failure -> slot OPEN."""
    with tx() as d:
        if d.execute("UPDATE bookings SET status=?, paid_at=? WHERE id=? AND status='pending'",
                     ("paid" if ok else "failed", now() if ok else None, b["id"])).rowcount != 1:
            return False
        if b["slot_id"]: d.execute("UPDATE slots SET status=? WHERE id=?", ("booked" if ok else "open", b["slot_id"]))
        if ok:
            cap = d.execute("SELECT name FROM users WHERE id=?", (b["user_id"],)).fetchone()["name"]
            note(d, b["user_id"], "Confirmed %s: %s. Deposit %s paid (non-refundable)." % (b["ref"], b["label"], peso(b["deposit"])))
            note(d, b["owner_id"], "New booking %s from %s: %s. You will receive %s." % (b["ref"], cap, b["label"], peso(b["deposit"] - b["fee"])))
    return True

# ---------------------------------------------------------------- auth plumbing
FAILS = {}
DUMMY_HASH = generate_password_hash("not-a-real-password")   # equalises timing so unknown emails cannot be probed
def prune_fails():
    if len(FAILS) > 2000:   # the lockout table must not grow forever
        cut = datetime.now() - timedelta(minutes=5)
        for k in [k for k, v in FAILS.items() if not v or v[-1] < cut]: FAILS.pop(k, None)
def safe_next(n):
    ok = n.startswith("/") and not n.startswith("//") and not any(c in n for c in "\\\r\n")   # "/\\evil.com" is an open redirect in browsers
    return n if ok else url_for("dash")
@app.before_request
def _pre():
    if request.endpoint == "static": g.user = None; return   # model/static downloads need no session or database
    session.setdefault("t", secrets.token_hex(16))
    g.user = None
    g.nonce = secrets.token_urlsafe(16)   # per-request nonce so only our inline script may run
    if session.get("uid"):
        u = one("SELECT * FROM users WHERE id=? AND active=1", session["uid"])
        if u: g.user = u
        else: session.pop("uid", None)
    if request.method == "POST" and not secrets.compare_digest(request.form.get("t", "").encode(), session["t"].encode()): abort(400)
    expire()
@app.after_request
def _sec(r):
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                      "Content-Security-Policy": csp(g.get("nonce", ""), request.endpoint == "showcase")})
    if g.get("user"): r.headers["Cache-Control"] = "no-store"   # never cache logged-in pages
    return r
@app.context_processor
def _ctx():
    return dict(user=g.get("user"), nonce=g.get("nonce", ""), HAS3D=os.path.isfile(model_path()), csrf=lambda: Markup('<input type="hidden" name="t" value="%s">' % session.get("t", "")),
                peso=peso, hl=hl, SPORTS=SPORTS, ICON=ICON, DEPOSIT=DEPOSIT_PCT, HOLD=HOLD_MIN, FEE="%g" % FEE_PCT, today=today().isoformat())
app.add_template_filter(peso, "peso")

def need(*roles):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            if not g.user:
                flash("Please log in first.", "err"); return redirect(url_for("login", next=request.path))
            if roles and g.user["role"] not in roles: abort(403)
            return f(*a, **k)
        return w
    return deco
ERR = {400: "The form expired. Go back, refresh and try again.", 403: "You do not have access to this page.", 404: "We could not find that page.",
       405: "That action is not allowed here.", 413: "That request was too large.", 500: "Something went wrong on our side. Please try again.",
       503: "The database is busy. Please try again in a moment."}
def _err(e):
    code = getattr(e, "code", None) or 500
    return render_template("err.html", code=code, name=getattr(e, "name", "Error"), msg=ERR.get(code, "Something went wrong.")), code
for _c in (400, 403, 404, 405, 413, 500): app.register_error_handler(_c, _err)
@app.errorhandler(sqlite3.OperationalError)
def _busy(e): return render_template("err.html", code=503, name="Busy", msg=ERR[503]), 503

# ---------------------------------------------------------------- public + auth
@app.get("/")
def home():
    sport = request.args.get("sport"); sport = sport if sport in SPORTS else None
    find = request.args.get("q", "").strip()[:60]; mx = toint(request.args.get("max")); where, a = [], []
    if sport: where.append("c.sport=?"); a.append(sport)
    if find: where.append("(v.name LIKE ? OR v.address LIKE ?)"); a += ["%" + find + "%"] * 2   # name or barangay
    vs = q("SELECT v.*, group_concat(DISTINCT c.sport) sports, MIN(c.rate) low FROM venues v JOIN courts c ON c.venue_id=v.id "
           + ("WHERE " + " AND ".join(where) + " " if where else "") + "GROUP BY v.id "
           + ("HAVING MIN(c.rate)<=? " if mx and mx > 0 else "") + "ORDER BY v.name", *(a + ([mx * 100] if mx and mx > 0 else [])))
    stats = one("SELECT (SELECT COUNT(*) FROM venues) venues, (SELECT COUNT(*) FROM courts) courts, (SELECT COUNT(*) FROM ligas WHERE starts>=?) ligas", today().isoformat())
    return render_template("home.html", venues=vs, sport=sport, stats=stats, find=find, mx=mx if mx and mx > 0 else None)

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        f = request.form; name = f.get("name", "").strip(); email = f.get("email", "").strip().lower()
        pw = f.get("password", ""); confirm = f.get("confirm", ""); role = f.get("role")
        err = ("Enter your full name (2-60 characters)." if not 2 <= len(name) <= 60 else
               "Enter a valid email address." if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 120 else
               "Password must be 8-100 characters." if not 8 <= len(pw) <= 100 else
               "Passwords do not match." if pw != confirm else
               "Choose Team Captain or Venue Owner." if role not in ("captain", "owner") else None)
        if not err:
            try:
                ex("INSERT INTO users(name,email,pw,role) VALUES(?,?,?,?)", name, email, generate_password_hash(pw), role)
                flash("Account created. Please log in.", "ok"); return redirect(url_for("login"))
            except sqlite3.IntegrityError: err = "That email is already registered."
        flash(err, "err")
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower(); key = (email, request.remote_addr)
        prune_fails()
        tries = [t for t in FAILS.get(key, []) if t > datetime.now() - timedelta(minutes=5)]
        u = one("SELECT * FROM users WHERE email=?", email)
        good = check_password_hash(u["pw"] if u else DUMMY_HASH, request.form.get("password", "")) and bool(u and u["active"])
        if len(tries) >= 5: flash("Too many attempts. Try again in 5 minutes.", "err")
        elif good:
            FAILS.pop(key, None); keep = session["t"]; session.clear(); session["t"] = keep; session["uid"] = u["id"]; session.permanent = True
            return redirect(safe_next(request.args.get("next", "")))
        else:
            FAILS[key] = tries + [datetime.now()]
            flash("Account not found, wrong password, or account disabled.", "err")
    return render_template("login.html")

@app.post("/logout")
def logout(): session.clear(); return redirect(url_for("home"))

# ---------------------------------------------------------------- dashboards
def income(owner_id=None, month=None):
    """Income per venue; month ('YYYY-MM') limits it to bookings paid in that month."""
    a = ([month + "%"] if month else []) + ([owner_id] if owner_id else [])
    return q("SELECT v.id, v.name, COUNT(b.id) n, COALESCE(SUM(b.deposit),0) gross, COALESCE(SUM(b.fee),0) fee, "
             "COALESCE(SUM(b.deposit-b.fee),0) net FROM venues v LEFT JOIN bookings b ON b.venue_id=v.id AND b.status='paid' "
             + ("AND b.paid_at LIKE ? " if month else "") + ("WHERE v.owner_id=? " if owner_id else "") + "GROUP BY v.id ORDER BY v.name", *a)
def monthly(owner_id=None):
    """Last 12 months of paid bookings, newest first."""
    return q("SELECT substr(paid_at,1,7) m, COUNT(*) n, SUM(deposit) gross, SUM(fee) fee, SUM(deposit-fee) net FROM bookings "
             "WHERE status='paid'" + (" AND owner_id=?" if owner_id else "") + " GROUP BY m ORDER BY m DESC LIMIT 12", *([owner_id] if owner_id else []))
def get_month():
    m = request.args.get("month", "")
    return m if re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", m) else None

@app.get("/dashboard")
@need()
def dash():
    u = g.user; notes = q("SELECT * FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 8", u["id"]); x = {"month": get_month()}
    if u["role"] == "captain":
        x["bks"] = q("SELECT * FROM bookings WHERE user_id=? ORDER BY id DESC", u["id"])
        t = today().isoformat()
        x["next"] = q("SELECT b.ref, s.day, s.hour, c.name cname, c.sport, v.name vname, v.address FROM bookings b JOIN slots s ON s.id=b.slot_id "
                      "JOIN courts c ON c.id=s.court_id JOIN venues v ON v.id=b.venue_id WHERE b.user_id=? AND b.status='paid' "
                      "AND (s.day>? OR (s.day=? AND s.hour>=?)) ORDER BY s.day, s.hour LIMIT 3", u["id"], t, t, local_now().hour)
    elif u["role"] == "owner":
        x["venues"] = q("SELECT * FROM venues WHERE owner_id=? ORDER BY name", u["id"])
        x["ligas"] = q("SELECT l.*, v.name vname, (SELECT COUNT(*) FROM bookings b WHERE b.liga_id=l.id AND b.status IN('pending','paid')) taken "
                       "FROM ligas l JOIN venues v ON v.id=l.venue_id WHERE l.owner_id=? ORDER BY l.starts", u["id"])
        x["bks"] = q("SELECT b.*, u.name cap FROM bookings b JOIN users u ON u.id=b.user_id WHERE b.owner_id=? ORDER BY b.id DESC", u["id"])
        x["inc"] = income(u["id"], x["month"]); x["mon"] = monthly(u["id"]); x["teams"] = liga_teams([l["id"] for l in x["ligas"]])
    else:
        x["inc"] = income(None, x["month"]); x["mon"] = monthly()
        x["tot"] = one("SELECT COUNT(*) n, COALESCE(SUM(deposit),0) gross, COALESCE(SUM(fee),0) fee, "
                       "COALESCE(SUM(CASE WHEN payout_at IS NULL THEN deposit-fee END),0) due, "
                       "COALESCE(SUM(CASE WHEN payout_at IS NOT NULL THEN deposit-fee END),0) sent FROM bookings WHERE status='paid'")
        x["users"] = q("SELECT * FROM users ORDER BY role, name")
        x["bks"] = q("SELECT b.*, o.name oname FROM bookings b JOIN users o ON o.id=b.owner_id WHERE b.status='paid' ORDER BY b.id DESC")
    return render_template("dash.html", notes=notes, **x)

# ---------------------------------------------------------------- venues, calendar, owner tools
def get_day():
    lo, hi = today(), today() + timedelta(days=30)
    try: d = datetime.strptime(request.args.get("day", ""), "%Y-%m-%d").date()
    except ValueError: d = lo
    return min(max(d, lo), hi), lo, hi
def nav_days(d, lo, hi):
    """Previous / next day links for the calendars (None at the ends of the 30-day window)."""
    return dict(prev=(d - timedelta(days=1)).isoformat() if d > lo else None, next=(d + timedelta(days=1)).isoformat() if d < hi else None)

@app.get("/venue/<int:id>")
def venue(id):
    v = one("SELECT * FROM venues WHERE id=?", id) or abort(404)
    d, lo, hi = get_day(); day = d.isoformat(); ensure_slots(v, day)
    courts = q("SELECT * FROM courts WHERE venue_id=? ORDER BY id", id)
    grid = {c["id"]: {} for c in courts}
    for s in q("SELECT s.* FROM slots s JOIN courts c ON c.id=s.court_id WHERE c.venue_id=? AND s.day=?", id, day):
        grid[s["court_id"]][s["hour"]] = dict(s, past=past(day, s["hour"]))
    mine = bool(g.user and g.user["id"] == v["owner_id"])
    return render_template("venue.html", v=v, day=day, lo=lo.isoformat(), hi=hi.isoformat(), courts=courts,
                           grid=grid, hours=range(v["open_h"], v["close_h"]), mine=mine, **nav_days(d, lo, hi))

@app.get("/showcase")
def showcase():
    """3D pickleball court tour (the GLB model viewed with Google's <model-viewer>)."""
    p = model_path(); ok = os.path.isfile(p)
    return render_template("showcase.html", model=url_for("static", filename=MODEL_REL, v=int(os.path.getmtime(p))) if ok else None,
                           size=round(os.path.getsize(p) / 1e6) if ok else 0)

@app.get("/play")
def play():
    """Step 1 of booking: choose a type of court."""
    rows = {r["sport"]: r for r in q("SELECT sport, COUNT(*) courts, COUNT(DISTINCT venue_id) venues, MIN(rate) low FROM courts GROUP BY sport")}
    return render_template("play.html", rows=rows)

@app.get("/play/<sport>")
def play_sport(sport):
    """Step 2: every venue/court of that sport with its open hours for the chosen day; one click books a slot."""
    if sport not in SPORTS: abort(404)
    d, lo, hi = get_day(); day = d.isoformat(); out = []
    for v in q("SELECT DISTINCT v.* FROM venues v JOIN courts c ON c.venue_id=v.id WHERE c.sport=? ORDER BY v.name", sport):
        ensure_slots(v, day); cl = []
        for c in q("SELECT * FROM courts WHERE venue_id=? AND sport=? ORDER BY id", v["id"], sport):
            sl = [dict(x) for x in q("SELECT * FROM slots WHERE court_id=? AND day=? AND hour>=? AND hour<? ORDER BY hour", c["id"], day, v["open_h"], v["close_h"])]
            sl = [x for x in sl if not past(day, x["hour"])]
            cl.append({"c": c, "slots": sl, "free": sum(1 for x in sl if x["status"] == "open")})
        out.append({"v": v, "courts": cl})
    days = [{"iso": (lo + timedelta(days=i)).isoformat(), "label": "Today" if i == 0 else "Tomorrow" if i == 1 else (lo + timedelta(days=i)).strftime("%a %b %d")} for i in range(7)]
    return render_template("play_sport.html", sport=sport, day=day, lo=lo.isoformat(), hi=hi.isoformat(), days=days, out=out)

def own_venue(vid):
    return one("SELECT * FROM venues WHERE id=? AND owner_id=?", vid, g.user["id"]) or abort(403)

@app.post("/owner/venue")
@need("owner")
def add_venue():
    f = request.form; name, addr = f.get("name", "").strip(), f.get("address", "").strip()
    o, c = toint(f.get("open_h")), toint(f.get("close_h"))
    if not (2 <= len(name) <= 80 and 3 <= len(addr) <= 160): flash("Enter a venue name and address.", "err")
    elif o is None or c is None or not (0 <= o < c <= 24): flash("Opening hour must be before closing hour (0-24).", "err")
    else:
        ex("INSERT INTO venues(owner_id,name,address,open_h,close_h) VALUES(?,?,?,?,?)", g.user["id"], name, addr, o, c)
        flash("Venue added. Now add its courts.", "ok")
    return redirect(url_for("dash"))

@app.post("/owner/court")
@need("owner")
def add_court():
    f = request.form; v = own_venue(toint(f.get("venue_id")) or 0); name = f.get("name", "").strip(); r = cents(f.get("rate"))
    if not 1 <= len(name) <= 40 or f.get("sport") not in SPORTS or r is None: flash("Check the court name, sport and hourly rate (P1-P100,000).", "err")
    else: ex("INSERT INTO courts(venue_id,name,sport,rate) VALUES(?,?,?,?)", v["id"], name, f["sport"], r); flash("Court added.", "ok")
    return redirect(url_for("venue", id=v["id"]))

@app.post("/owner/slot/<int:id>/toggle")
@need("owner")
def toggle_slot(id):
    s = one("SELECT s.*, v.owner_id, v.id vid FROM slots s JOIN courts c ON c.id=s.court_id JOIN venues v ON v.id=c.venue_id WHERE s.id=?", id) or abort(404)
    if s["owner_id"] != g.user["id"]: abort(403)
    if past(s["day"], s["hour"]): flash("That time has already passed.", "err")
    elif s["status"] == "open": ex("UPDATE slots SET status='closed' WHERE id=? AND status='open'", id)
    elif s["status"] == "closed": ex("UPDATE slots SET status='open' WHERE id=? AND status='closed'", id)
    else: flash("Pending or booked slots cannot be changed.", "err")
    return redirect(url_for("venue", id=s["vid"], day=s["day"]))

@app.post("/owner/liga")
@need("owner")
def add_liga():
    f = request.form; v = own_venue(toint(f.get("venue_id")) or 0); name = f.get("name", "").strip()
    fee, m = cents(f.get("fee")), toint(f.get("max_teams")); st = f.get("starts", "")
    try: ok_date = datetime.strptime(st, "%Y-%m-%d").date() >= today()
    except ValueError: ok_date = False
    if not (2 <= len(name) <= 80 and f.get("sport") in SPORTS and fee and m and 2 <= m <= 64 and ok_date):
        flash("Check the liga name, sport, start date (today or later), fee and team limit (2-64).", "err")
    else:
        ex("INSERT INTO ligas(owner_id,venue_id,name,sport,starts,fee,max_teams) VALUES(?,?,?,?,?,?,?)", g.user["id"], v["id"], name, f["sport"], st, fee, m)
        flash("Liga created.", "ok")
    return redirect(url_for("dash"))

# ---------------------------------------------------------------- booking (Fig. 2) and payment (Fig. 3)
def new_ref(): return "PC-" + secrets.token_hex(4).upper()
def holds(d): return d.execute("SELECT COUNT(*) FROM bookings WHERE user_id=? AND status='pending'", (g.user["id"],)).fetchone()[0]

@app.post("/book")
@need("captain")
def book():
    sid = toint(request.form.get("slot_id")) or 0; ref = new_ref()
    with tx() as d:
        s = d.execute("SELECT s.*, c.rate, c.name cname, v.name vname, v.id vid, v.owner_id FROM slots s JOIN courts c ON c.id=s.court_id "
                      "JOIN venues v ON v.id=c.venue_id WHERE s.id=?", (sid,)).fetchone()
        if not s: abort(404)
        back = url_for("venue", id=s["vid"], day=s["day"])
        if past(s["day"], s["hour"]): flash("That time has already passed.", "err"); return redirect(back)
        if holds(d) >= MAX_HOLDS: flash("You already have %d unpaid reservations. Pay or cancel one first." % MAX_HOLDS, "err"); return redirect(url_for("dash"))
        if d.execute("UPDATE slots SET status='pending' WHERE id=? AND status='open'", (sid,)).rowcount != 1:   # atomic lock
            flash("Sorry, that slot is no longer available.", "err"); return redirect(back)
        dep = (s["rate"] * DEPOSIT_PCT + 50) // 100; fee, _ = split_fee(dep)
        d.execute("INSERT INTO bookings(ref,user_id,owner_id,venue_id,kind,slot_id,label,deposit,fee,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (ref, g.user["id"], s["owner_id"], s["vid"], "court", sid, "%s, %s on %s at %s" % (s["vname"], s["cname"], s["day"], hl(s["hour"])), dep, fee, now()))
    return redirect(url_for("pay", ref=ref))

@app.get("/ligas")
def ligas():
    ls = q("SELECT l.*, v.name vname, (SELECT COUNT(*) FROM bookings b WHERE b.liga_id=l.id AND b.status IN('pending','paid')) taken "
           "FROM ligas l JOIN venues v ON v.id=l.venue_id WHERE l.starts>=? ORDER BY l.starts", today().isoformat())
    return render_template("ligas.html", ligas=ls, teams=liga_teams([l["id"] for l in ls]))

def liga_teams(ids):
    """Paid teams per liga, in sign-up order: {liga_id: [team, ...]}."""
    out = {i: [] for i in ids}
    if ids:
        for r in q("SELECT liga_id, team FROM bookings WHERE kind='liga' AND status='paid' AND liga_id IN (%s) ORDER BY paid_at" % ",".join("?" * len(ids)), *ids):
            out[r["liga_id"]].append(r["team"])
    return out

@app.post("/liga/<int:id>/join")
@need("captain")
def join_liga(id):
    team = request.form.get("team", "").strip(); ref = new_ref()
    if not 2 <= len(team) <= 40: flash("Enter a team name (2-40 characters).", "err"); return redirect(url_for("ligas"))
    with tx() as d:
        l = d.execute("SELECT * FROM ligas WHERE id=?", (id,)).fetchone() or abort(404)
        taken = d.execute("SELECT COUNT(*) n FROM bookings WHERE liga_id=? AND status IN('pending','paid')", (id,)).fetchone()["n"]
        dup = d.execute("SELECT 1 FROM bookings WHERE liga_id=? AND status IN('pending','paid') AND lower(team)=lower(?)", (id, team)).fetchone()
        if l["starts"] < today().isoformat(): flash("This liga has already started.", "err"); return redirect(url_for("ligas"))
        if holds(d) >= MAX_HOLDS: flash("You already have %d unpaid reservations. Pay or cancel one first." % MAX_HOLDS, "err"); return redirect(url_for("dash"))
        if taken >= l["max_teams"]: flash("Liga is full.", "err"); return redirect(url_for("ligas"))
        if dup: flash("That team name is already registered in this liga.", "err"); return redirect(url_for("ligas"))
        fee, _ = split_fee(l["fee"])
        d.execute("INSERT INTO bookings(ref,user_id,owner_id,venue_id,kind,liga_id,team,label,deposit,fee,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (ref, g.user["id"], l["owner_id"], l["venue_id"], "liga", id, team, "Liga: %s, team %s" % (l["name"], team), l["fee"], fee, now()))
    return redirect(url_for("pay", ref=ref))

@app.route("/pay/<ref>", methods=["GET", "POST"])
@need("captain")
def pay(ref):
    b = one("SELECT * FROM bookings WHERE ref=? AND user_id=?", ref, g.user["id"]) or abort(404)
    if request.method == "POST":
        act = request.form.get("action")
        if act not in ("pay", "fail", "cancel"): abort(400)
        ok = act == "pay"
        if settle(b, ok): flash("Payment received. Booking confirmed!" if ok else "Payment failed. The slot was released." if act == "fail" else "Reservation cancelled. The slot was released.", "ok" if ok else "err")
        else: flash("This reservation is no longer pending (the %d-minute hold may have expired)." % HOLD_MIN, "err"); ok = False
        return redirect(url_for("booked", ref=ref) if ok else url_for("dash"))
    left = max(0, HOLD_MIN * 60 - int((local_now() - datetime.strptime(b["created"], TS)).total_seconds()))
    return render_template("pay.html", b=b, hold=HOLD_MIN, left=left)

@app.get("/booked/<ref>")
@need("captain")
def booked(ref):
    """Flowchart Fig. 3 end: confirmation the captain can show at the venue."""
    b = one("SELECT b.*, v.name vname, v.address, s.day, s.hour FROM bookings b JOIN venues v ON v.id=b.venue_id "
            "LEFT JOIN slots s ON s.id=b.slot_id WHERE b.ref=? AND b.user_id=?", ref, g.user["id"]) or abort(404)
    if b["status"] != "paid": return redirect(url_for("pay", ref=ref))
    return render_template("booked.html", b=b)

# ---------------------------------------------------------------- admin
@app.post("/admin/user/<int:id>/toggle")
@need("admin")
def toggle_user(id):
    u = one("SELECT * FROM users WHERE id=?", id) or abort(404)
    if u["role"] == "admin": flash("Administrator accounts cannot be disabled here.", "err")
    else: ex("UPDATE users SET active=1-active WHERE id=?", id); flash("Account updated.", "ok")
    return redirect(url_for("dash"))

@app.post("/admin/payout/<int:id>")
@need("admin")
def payout(id):
    with tx() as d:   # release + owner notification succeed or fail together
        n = d.execute("UPDATE bookings SET payout_at=? WHERE id=? AND status='paid' AND payout_at IS NULL", (now(), id)).rowcount
        if n:
            b = d.execute("SELECT * FROM bookings WHERE id=?", (id,)).fetchone()
            note(d, b["owner_id"], "Payout of %s for %s has been released." % (peso(b["deposit"] - b["fee"]), b["ref"]))
    flash("Payout marked as released." if n else "Nothing to release.", "ok" if n else "err")
    return redirect(url_for("dash"))

# ---------------------------------------------------------------- templates
CSS = """:root{--bg:#060a13;--bg2:#0e1526;--ink:#eef3ff;--mut:#9aa6c2;--line:#ffffff1a;--lime:#c6ff3d;--cy:#22d3ee;--vi:#8b5cf6;--pk:#ff3d9a;--or:#ff8a3d;--red:#ff6b7a;--g:#12d18e}
*{box-sizing:border-box}html{color-scheme:dark;scroll-behavior:smooth}
body{margin:0;font:16px/1.55 ui-rounded,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink);min-height:100vh;overflow-x:hidden}
body:before,body:after{content:"";position:fixed;z-index:-1;width:62vmax;height:62vmax;border-radius:50%;filter:blur(100px);opacity:.38;animation:drift 20s ease-in-out infinite alternate;pointer-events:none}
body:before{background:var(--vi);top:-26vmax;left:-18vmax}body:after{background:var(--cy);bottom:-32vmax;right:-22vmax;opacity:.24;animation-delay:-10s}
@keyframes drift{to{transform:translate(9vmax,7vmax) scale(1.18)}}@keyframes rise{from{opacity:0;transform:translateY(22px)}}
@keyframes shine{to{background-position:200% center}}@keyframes bounce{0%,100%{transform:translateY(0) rotate(0)}50%{transform:translateY(-28px) rotate(20deg)}}
@keyframes pulse{0%{box-shadow:0 0 0 0 #c6ff3daa}100%{box-shadow:0 0 0 20px #c6ff3d00}}@keyframes marq{to{transform:translateX(-50%)}}@keyframes blink{50%{opacity:.3}}
@keyframes hop{50%{transform:translateY(-3px) rotate(25deg)}}
@keyframes squash{0%,100%{transform:scaleX(1);opacity:.5}50%{transform:scaleX(.55);opacity:.2}}
a{color:var(--cy)}
header{position:sticky;top:0;z-index:20;display:flex;flex-wrap:wrap;gap:.5rem 1.2rem;align-items:center;justify-content:space-between;padding:.75rem 1.2rem;background:#060a13b8;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.brand{font-weight:900;font-size:1.45rem;letter-spacing:-.5px;text-decoration:none;color:#fff}.brand b{background:linear-gradient(90deg,var(--lime),var(--cy));-webkit-background-clip:text;background-clip:text;color:transparent}.brand i{display:inline-block;font-style:normal;animation:hop 2.4s ease-in-out infinite}
nav{display:flex;flex-wrap:wrap;gap:.4rem 1.1rem;align-items:center}nav a,nav button{color:#cdd8f0;text-decoration:none;background:none;border:0;font:inherit;font-weight:600;cursor:pointer;padding:0;transition:color .2s}nav a:hover,nav button:hover{color:var(--lime)}nav .who{color:var(--mut);font-size:.9rem}
nav a.btn{color:var(--ink);padding:.35rem .95rem}nav a.btn:hover{color:var(--ink)}
main{max-width:1100px;margin:0 auto;padding:1.4rem 1rem 3rem}footer{text-align:center;color:var(--mut);font-size:.85rem;padding:2rem 1rem;border-top:1px solid var(--line)}
h1{font-size:2rem;letter-spacing:-1px;margin:.2rem 0 .6rem;line-height:1.1}h2{margin:2.2rem 0 .8rem;font-size:1.45rem;letter-spacing:-.4px}h3{margin:.2rem 0}.mut,small{color:var(--mut)}
.hero{position:relative;overflow:hidden;border-radius:26px;padding:3.2rem 2rem;margin-bottom:1.2rem;border:1px solid #ffffff26;background:radial-gradient(circle at 85% 20%,#8b5cf655,transparent 45%),radial-gradient(circle at 10% 90%,#22d3ee33,transparent 45%),linear-gradient(135deg,#101a33,#0a1022);animation:rise .7s both}
.hero:after{content:"";position:absolute;inset:0;pointer-events:none;background:repeating-linear-gradient(90deg,#ffffff07 0 1px,transparent 1px 70px),repeating-linear-gradient(0deg,#ffffff07 0 1px,transparent 1px 70px);mask-image:radial-gradient(circle at 70% 40%,#000,transparent 70%);-webkit-mask-image:radial-gradient(circle at 70% 40%,#000,transparent 70%)}
.hero-in{position:relative;z-index:1;max-width:640px}.hero h1{font-size:clamp(2.5rem,7vw,4.6rem);letter-spacing:-2.5px;line-height:1;margin:.9rem 0}
.hero em{font-style:normal;background:linear-gradient(90deg,var(--lime),var(--cy),var(--pk),var(--lime));background-size:200% auto;-webkit-background-clip:text;background-clip:text;color:transparent;animation:shine 5s linear infinite}
.hero p{color:#c4cfe8;font-size:1.12rem;max-width:520px}.eyebrow{display:inline-flex;align-items:center;gap:.5rem;padding:.3rem .85rem;border-radius:99px;background:#ffffff12;border:1px solid var(--line);font-size:.85rem;font-weight:700;color:#dfe8ff}
.eyebrow i{width:.55rem;height:.55rem;border-radius:50%;background:var(--lime);animation:blink 1.3s infinite;box-shadow:0 0 10px var(--lime)}
.cta{display:flex;flex-wrap:wrap;gap:.8rem;margin:1.4rem 0}.pills{display:flex;flex-wrap:wrap;gap:.5rem;list-style:none;padding:0;margin:0}.pills li{padding:.3rem .8rem;border-radius:99px;background:#ffffff10;border:1px solid var(--line);font-size:.88rem;font-weight:600}
.orb{position:absolute;right:6%;top:50%;margin-top:-90px;width:180px;text-align:center;z-index:1}.orb span{display:block;font-size:8rem;line-height:1;animation:bounce 2.2s ease-in-out infinite;filter:drop-shadow(0 18px 30px #ff8a3d66)}.orb s{display:block;height:14px;margin:.6rem 20px 0;border-radius:50%;background:#000;filter:blur(6px);animation:squash 2.2s ease-in-out infinite}
.marq{overflow:hidden;margin:1.2rem 0;border-block:1px solid var(--line);padding:.7rem 0;background:#ffffff08;mask-image:linear-gradient(90deg,transparent,#000 8%,#000 92%,transparent);-webkit-mask-image:linear-gradient(90deg,transparent,#000 8%,#000 92%,transparent)}
.marq div{display:flex;gap:2.5rem;width:max-content;animation:marq 28s linear infinite}.marq span{font-weight:900;letter-spacing:.14em;font-size:.95rem;color:#cfd9f3;white-space:nowrap}
.btn,button.btn,.go{display:inline-block;background:linear-gradient(135deg,var(--lime),#7dff8a);color:#0a1200;font-weight:800;border:0;border-radius:12px;padding:.6rem 1.2rem;text-decoration:none;cursor:pointer;font:inherit;font-weight:800;box-shadow:0 8px 24px -8px #c6ff3d99;transition:transform .18s,box-shadow .18s,filter .18s}
.btn:hover,.go:hover{transform:translateY(-3px) scale(1.03);box-shadow:0 14px 30px -8px #c6ff3dcc;filter:brightness(1.07)}.btn:active,.go:active{transform:translateY(0) scale(.98)}
.btn.big{padding:.9rem 1.7rem;font-size:1.1rem;border-radius:15px}.pulse{animation:pulse 1.8s infinite}
.btn.ghost{background:#ffffff0f;color:#fff;border:1px solid #ffffff44;box-shadow:none}.btn.ghost:hover{background:#ffffff1f;box-shadow:none}
.btn.dark{background:linear-gradient(135deg,var(--vi),var(--pk));color:#fff;box-shadow:0 8px 24px -8px #8b5cf6cc}.btn.warn{background:#ff6b7a14;color:var(--red);border:1px solid #ff6b7a88;box-shadow:none}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:1.1rem}.card,.box{background:linear-gradient(160deg,#ffffff12,#ffffff06);border:1px solid var(--line);border-radius:18px;padding:1.05rem 1.15rem;color:inherit;text-decoration:none;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}
.cards .card{animation:rise .6s both;transition:transform .25s,border-color .25s,box-shadow .25s}.cards .card:nth-child(2){animation-delay:.08s}.cards .card:nth-child(3){animation-delay:.16s}.cards .card:nth-child(4){animation-delay:.24s}.cards .card:nth-child(n+5){animation-delay:.32s}
a.card:hover{transform:translateY(-8px) rotate(-.4deg);border-color:var(--lime);box-shadow:0 22px 44px -18px #c6ff3d66}.box{margin:.8rem 0}
.vb{height:104px;border-radius:13px;margin-bottom:.9rem;display:flex;align-items:center;justify-content:center;gap:.6rem;font-size:2.6rem;position:relative;overflow:hidden}.vb:after{content:"";position:absolute;inset:0;background:radial-gradient(circle at 20% 0,#fff5,transparent 55%)}
.sp-Basketball{background:linear-gradient(135deg,#ff8a3d,#ff3d9a)}.sp-Badminton{background:linear-gradient(135deg,#22d3ee,#8b5cf6)}.sp-Futsal{background:linear-gradient(135deg,#12d18e,#22d3ee)}.sp-Pickleball{background:linear-gradient(135deg,#c6ff3d,#12d18e)}
.price{color:var(--lime)}.steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:1rem}.num{display:inline-grid;place-items:center;width:2.2rem;height:2.2rem;border-radius:50%;background:linear-gradient(135deg,var(--lime),var(--cy));color:#0a1200;font-weight:900;margin-bottom:.4rem}
.tabs{display:flex;gap:.5rem;flex-wrap:wrap;margin:1rem 0}.tabs a{padding:.4rem 1rem;border-radius:99px;border:1px solid var(--line);background:#ffffff0c;color:var(--ink);text-decoration:none;font-weight:600;transition:all .2s}.tabs a:hover{border-color:var(--lime);transform:translateY(-2px)}.tabs a.on{background:linear-gradient(135deg,var(--lime),#7dff8a);color:#0a1200;border-color:transparent;box-shadow:0 6px 20px -6px #c6ff3d99}
.fl{padding:.75rem 1rem;border-radius:12px;margin:0 0 1rem;font-weight:700;animation:rise .4s both}.fl.ok{background:#12d18e22;color:#5df5bb;border:1px solid #12d18e66}.fl.err{background:#ff6b7a1f;color:#ff9aa5;border:1px solid #ff6b7a66}
form.f{display:grid;gap:.8rem;max-width:440px;padding:1.5rem;background:linear-gradient(160deg,#ffffff14,#ffffff06);border:1px solid var(--line);border-radius:20px}form.inl{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end}label{font-weight:700;font-size:.88rem;display:grid;gap:.3rem;color:#cdd8f0}
input,select{font:inherit;padding:.6rem .75rem;border:1px solid #ffffff2e;border-radius:11px;background:#0a1020;color:var(--ink);min-width:0}input::placeholder{color:#66718c}
input:focus,select:focus,button:focus-visible,a:focus-visible{outline:2px solid var(--lime);outline-offset:2px;box-shadow:0 0 18px #c6ff3d55}
.scroll{overflow-x:auto;background:#ffffff08;border:1px solid var(--line);border-radius:18px}table{border-collapse:collapse;width:100%}th,td{padding:.65rem .8rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;font-size:.93rem}tr:last-child td{border-bottom:0}
th{color:var(--mut);font-weight:800;text-transform:uppercase;font-size:.72rem;letter-spacing:.07em}th small{display:block;font-weight:500;text-transform:none;letter-spacing:0;font-size:.78rem}tbody tr:hover td,.grid tr:hover td{background:#ffffff08}
.grid td,.grid th{text-align:center}.grid th:first-child{text-align:left}
.chip{display:inline-block;min-width:80px;padding:.25rem .65rem;border-radius:99px;font:inherit;font-size:.8rem;font-weight:800;text-align:center;border:1px solid transparent;text-decoration:none;cursor:default}
button.chip,a.chip{cursor:pointer;transition:transform .15s,box-shadow .15s}button.chip:hover,a.chip:hover{transform:scale(1.08);box-shadow:0 0 18px currentColor}
.open{background:#12d18e24;color:#4ff0b2;border-color:#12d18e66}.chip.open:before{content:"";display:inline-block;width:.42rem;height:.42rem;border-radius:50%;background:#4ff0b2;margin-right:.35rem;vertical-align:middle;animation:blink 1.4s infinite}
.pending,.pend{background:#ffc93c1f;color:#ffd666;border-color:#ffc93c66}.booked{background:#ffffff14;color:#aab4cf;border-color:#ffffff22}.paid{background:#12d18e24;color:#4ff0b2;border-color:#12d18e66}
.closed,.expired,.failed{background:#ff6b7a1c;color:#ff9aa5;border-color:#ff6b7a55}.past{background:#ffffff08;color:#667290;border-color:transparent}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.9rem}.stat b{display:block;font-size:1.8rem;letter-spacing:-1px;background:linear-gradient(90deg,var(--lime),var(--cy));-webkit-background-clip:text;background-clip:text;color:transparent}
.slots{display:flex;flex-wrap:wrap;gap:.5rem;margin:.5rem 0 1rem}.slots form{margin:0}.slots .chip{min-width:92px;padding:.4rem .7rem}
.row{display:flex;gap:.6rem;align-items:end;flex-wrap:wrap;margin:.6rem 0}.sm{padding:.3rem .8rem;font-size:.85rem}
.bar{height:9px;border-radius:9px;background:#ffffff14;overflow:hidden;margin:.6rem 0 .9rem}.bar span{display:block;height:100%;border-radius:9px;background:linear-gradient(90deg,var(--lime),var(--cy))}
.vhead{border-radius:20px;padding:1.4rem 1.5rem;margin-bottom:1rem;position:relative;overflow:hidden}.vhead h1,.vhead p{position:relative;z-index:1;color:#fff;text-shadow:0 2px 14px #0007;margin:.2rem 0}.vhead .big{position:absolute;right:1.2rem;top:50%;transform:translateY(-50%);font-size:5rem;opacity:.35}
.auth{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,.9fr);gap:1.6rem;align-items:stretch;animation:rise .5s both}.auth .f{max-width:none}
.auth-side{border-radius:22px;padding:2rem;position:relative;overflow:hidden;color:#fff}.auth-side .big{position:absolute;right:-.5rem;bottom:-1rem;font-size:5rem;opacity:.3;letter-spacing:-.5rem}
.auth-side h2{margin:0 0 1rem;font-size:1.8rem;text-shadow:0 2px 14px #0006}.auth-side ul{list-style:none;padding:0;margin:0;display:grid;gap:.7rem;font-weight:700;position:relative}
.auth-side li{background:#0003;border:1px solid #fff3;border-radius:12px;padding:.6rem .8rem;backdrop-filter:blur(6px)}
.roles{border:0;padding:0;margin:0;display:grid;grid-template-columns:1fr 1fr;gap:.6rem}.roles legend{font-weight:700;font-size:.88rem;color:#cdd8f0;margin-bottom:.3rem}
.role{display:block;cursor:pointer}.role input{position:absolute;opacity:0;pointer-events:none}
.role span{display:grid;gap:.15rem;height:100%;padding:.8rem;border-radius:14px;border:1px solid #ffffff2e;background:#0a1020;font-size:1.5rem;transition:border-color .2s,box-shadow .2s,transform .2s}
.stepper{display:flex;flex-wrap:wrap;gap:.5rem;list-style:none;padding:0;margin:0 0 1.2rem;counter-reset:s}
.stepper li{display:flex;align-items:center;gap:.5rem;padding:.35rem .9rem .35rem .35rem;border-radius:99px;border:1px solid var(--line);background:#ffffff0a;color:var(--mut);font-weight:700;font-size:.88rem}
.stepper i{display:inline-grid;place-items:center;width:1.7rem;height:1.7rem;border-radius:50%;background:#ffffff14;font-style:normal;font-weight:900}
.stepper li.on{color:var(--ink);border-color:var(--lime)}.stepper li.on i{background:linear-gradient(135deg,var(--lime),var(--cy));color:#0a1200}
.stepper li.done{color:#4ff0b2}.stepper li.done i{background:#12d18e33;color:#4ff0b2}
.paygrid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.1fr);gap:1rem;align-items:start}.paygrid .box{margin:0}
.receipt{border-style:dashed;position:relative}.receipt .ref{font:800 1.3rem ui-monospace,Consolas,monospace;letter-spacing:.08em;margin:0 0 .6rem;color:var(--lime)}
.sum{display:grid;grid-template-columns:1fr auto;gap:.45rem 1rem;margin:1rem 0;padding:.9rem 0;border-block:1px dashed var(--line)}.sum dt{color:var(--mut)}.sum dd{margin:0;text-align:right}.sum dd b{font-size:1.3rem}
.hold{height:8px;border-radius:8px;background:#ffffff14;overflow:hidden;margin:.2rem 0 1rem}.hold span{display:block;height:100%;background:linear-gradient(90deg,#ffd666,var(--or));animation:drain linear forwards}
@keyframes drain{to{width:0}}
.paybtns{display:grid;gap:.6rem}.paybtns .btn{width:100%;text-align:center}
.notes{list-style:none;padding:0;margin:.4rem 0 0;display:grid;gap:.4rem}.notes li{display:flex;justify-content:space-between;gap:1rem;padding:.55rem .75rem;border-radius:11px;background:#ffffff08;border-left:3px solid var(--cy)}
.notes small{white-space:nowrap}
.warnfl{background:#ffc93c1a;color:#ffd666;border:1px solid #ffc93c66;margin-top:1rem}.warnfl a{color:#fff}
.panels{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:1rem;margin-top:2rem}.panel h3{margin-bottom:.8rem}.panel .inl label{flex:1 1 140px}
.when{display:inline-block;font-size:.8rem;font-weight:800;padding:.2rem .6rem;border-radius:8px;background:#ffffff12;margin-bottom:.4rem}
.grid th:first-child{position:sticky;left:0;z-index:1;background:#0c1324}
@media(max-width:760px){.paygrid{grid-template-columns:1fr}.notes li{flex-direction:column;gap:.1rem}}
@media(max-width:600px){header nav{flex-wrap:nowrap;overflow-x:auto;width:100%;padding-bottom:.2rem}nav a,nav .who{white-space:nowrap}}
.skip{position:absolute;left:-999px;top:.5rem;z-index:99;background:var(--lime);color:#0a1200;padding:.5rem 1rem;border-radius:10px;font-weight:800}
.skip:focus{left:.5rem}
.owner-cta{display:flex;flex-wrap:wrap;gap:1rem 2rem;align-items:center;justify-content:space-between;margin-top:2.4rem;padding:1.6rem;
  background:radial-gradient(circle at 100% 0,#8b5cf633,transparent 50%),linear-gradient(160deg,#ffffff12,#ffffff06)}
.owner-cta h2{margin:0 0 .4rem}.owner-cta p{margin:0;max-width:560px}
.faq{display:grid;gap:.6rem}.faq details{background:#ffffff0a;border:1px solid var(--line);border-radius:14px;padding:.2rem 1rem;transition:border-color .2s}
.faq details[open]{border-color:#c6ff3d66}.faq summary{cursor:pointer;font-weight:700;padding:.7rem 0;list-style:none}
.faq summary::-webkit-details-marker{display:none}.faq summary:after{content:"+";float:right;color:var(--lime);font-weight:900}
.faq details[open] summary:after{content:"\u2013"}.faq p{margin:0 0 .9rem;color:#c4cfe8}
.legend{display:flex;flex-wrap:wrap;gap:.5rem 1.2rem;list-style:none;padding:0;margin:.8rem 0;font-size:.85rem;color:var(--mut)}.legend .chip{min-width:70px;margin-right:.3rem}
.tip{border-left:3px solid var(--lime);font-size:.92rem}
.teams{margin:0 0 .8rem;font-size:.9rem}.teams summary{cursor:pointer;font-weight:700;color:var(--cy)}.teams ol{margin:.4rem 0 0;padding-left:1.3rem}
.done-pg{max-width:560px;margin:0 auto;text-align:center}.done-pg .receipt{text-align:left}.done-pg .cta{justify-content:center}
.tick{display:inline-grid;place-items:center;width:4rem;height:4rem;margin:0;border-radius:50%;background:#12d18e2a;color:#4ff0b2;font-size:2rem;font-weight:900}
.search label{flex:1 1 200px}
.howliga{display:flex;flex-wrap:wrap;gap:.4rem 1.6rem;padding-left:1.2rem;margin:0 0 1.2rem;color:var(--mut);font-weight:600}
.part{margin:.6rem 0 .1rem;font-size:.8rem;font-weight:800;color:var(--mut);text-transform:uppercase;letter-spacing:.06em}
.empty{text-align:center!important;padding:1.6rem!important;color:var(--mut)}
.role-admin{background:#8b5cf62a;color:#c4b5fd;border-color:#8b5cf666}.role-owner{background:#22d3ee1f;color:#67e8f9;border-color:#22d3ee55}
.role-captain{background:#ff8a3d1f;color:#ffb27a;border-color:#ff8a3d55}
@media print{.noprint,.cta,form{display:none!important}}
@media print{body:before,body:after,header,footer,.stepper,.paybtns,.hold{display:none!important}
  body{background:#fff;color:#000}.box,.receipt{background:none;border-color:#999;color:#000}.mut,small,.sum dt{color:#444}.receipt .ref{color:#000}}
.fnav{justify-content:center;margin-bottom:.6rem}.fnav a{color:#cdd8f0}footer p{margin:0}
.fsm{font-size:.75rem;opacity:.7;margin-top:.3rem!important}
.errpg{text-align:center;padding:2rem 0}.errpg .orb{position:static;margin:0 auto 1rem}.errpg .cta{justify-content:center}.errpg h1{font-size:2.6rem}
.terms{margin:0;font-size:.8rem;color:var(--mut)}.auth-note{position:relative;margin:1.2rem 0 0;font-size:.85rem;opacity:.85}
.role b{font-size:.95rem}.role small{font-size:.78rem;font-weight:500}.role:hover span{transform:translateY(-2px)}
.role input:checked+span{border-color:var(--lime);box-shadow:0 0 0 1px var(--lime),0 10px 26px -12px #c6ff3d99;background:#c6ff3d10}.role input:focus-visible+span{outline:2px solid var(--lime);outline-offset:2px}
@media(max-width:760px){.auth-note{display:none}}
@media(max-width:760px){.auth{grid-template-columns:1fr}.auth-side{order:-1;padding:1.3rem}.auth-side ul{display:none}.auth-side h2{margin:0}}
@media(max-width:600px){.hero{padding:2.2rem 1.2rem}.orb{display:none}}
.pw{position:relative;display:block}.pw input{width:100%;padding-right:4.5rem}
.pwb{position:absolute;right:.5rem;top:50%;transform:translateY(-50%);background:none;border:0;color:var(--cy);font:inherit;font-size:.85rem;font-weight:700;cursor:pointer;padding:.2rem .4rem}
.pwb:hover{color:var(--lime)}
.stage{border-radius:22px;overflow:hidden;border:1px solid #ffffff26;background:radial-gradient(circle at 50% 25%,#1b2a52,#070b14 70%);box-shadow:0 30px 70px -30px #8b5cf6aa}
.stage model-viewer{display:block;width:100%;height:min(72vh,720px);--progress-bar-color:#c6ff3d;--progress-bar-height:5px}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important}}"""

T = {}
T["base.html"] = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#060a13">
<title>{% block t %}PlayCourt{% endblock %} | PlayCourt</title><style>""" + CSS + """</style></head><body>
<a class="skip" href="#main">Skip to content</a>
<header><a class="brand" href="{{ url_for('home') }}"><i>&#127936;</i> Play<b>Court</b></a><nav>
<a href="{{ url_for('play') }}">Book a court</a><a href="{{ url_for('home') }}">Venues</a><a href="{{ url_for('ligas') }}">Ligas</a>{% if HAS3D %}<a href="{{ url_for('showcase') }}">3D Tour</a>{% endif %}
{% if user %}<a href="{{ url_for('dash') }}">{{ 'Admin' if user.role=='admin' else 'Dashboard' }}</a><span class="who">{{ user.name }}</span>
<form method="post" action="{{ url_for('logout') }}" style="display:inline">{{ csrf() }}<button>Log out</button></form>
{% else %}<a href="{{ url_for('login') }}">Log in</a><a class="btn" href="{{ url_for('register') }}">Sign up</a>{% endif %}</nav></header>
<main id="main">{% for c,m in get_flashed_messages(with_categories=true) %}<p class="fl {{ c }}" role="status">{{ m }}</p>{% endfor %}{% block c %}{% endblock %}</main>
<footer><nav class="fnav"><a href="{{ url_for('play') }}">Book a court</a><a href="{{ url_for('home') }}#venues">Venues</a>
<a href="{{ url_for('ligas') }}">Ligas</a>{% if not user %}<a href="{{ url_for('register') }}">List your venue</a>{% endif %}</nav>
<p>&#127942; PlayCourt &middot; Tagum City &middot; Payments run in sandbox (test) mode &middot; Deposits are non-refundable</p>
<p class="fsm">IT Elective 2 final project &middot; Built with Flask and SQLite</p></footer><script nonce="{{ nonce }}">
document.querySelectorAll('.pw .pwb').forEach(function(b){b.addEventListener('click',function(){
var i=b.parentNode.querySelector('input'),s=i.type==='password';i.type=s?'text':'password';
b.textContent=s?'Hide':'Show';b.setAttribute('aria-pressed',s)})});
</script></body></html>"""
T["err.html"] = """{% extends "base.html" %}{% block t %}{{ code }}{% endblock %}{% block c %}<section class="errpg">
<div class="orb" aria-hidden="true"><span>&#127936;</span><s></s></div><p class="eyebrow">Error {{ code }}</p>
<h1>{{ 'Out of bounds!' if code==404 else name }}</h1><p class="mut">{{ msg }}</p>
<p class="cta"><a class="btn" href="{{ url_for('home') }}">Back home</a><a class="btn ghost" href="{{ url_for('play') }}">Book a court</a></p>
{% if code==403 and not user %}<p class="mut"><a href="{{ url_for('login') }}">Log in</a> to continue.</p>{% endif %}</section>{% endblock %}"""
T["home.html"] = """{% extends "base.html" %}{% block c %}
<section class="hero"><div class="hero-in"><span class="eyebrow"><i></i> Tagum City &middot; live court calendars</span>
<h1>Book the court.<br><em>Own the game.</em></h1>
<p>Reserve basketball, badminton, futsal and pickleball courts in seconds and register your team in local ligas. Live calendars, instant slot lock, zero double bookings.</p>
<div class="cta"><a class="btn big pulse" href="{{ url_for('play') }}">Book a court now</a><a class="btn ghost big" href="{{ url_for('ligas') }}">Browse ligas &rarr;</a></div>
<ul class="pills"><li>&#9889; Slot locks instantly</li><li>&#128274; No double bookings</li><li>&#128184; Just a {{ DEPOSIT }}% deposit</li></ul></div>
<div class="orb" aria-hidden="true"><span>&#127936;</span><s></s></div></section>
<div class="marq" aria-hidden="true"><div>{% for i in range(4) %}{% for s in SPORTS %}<span>{{ ICON[s] }} {{ s|upper }}</span>{% endfor %}<span>&#127942; LIGAS</span><span>&#128197; LIVE CALENDARS</span>{% endfor %}</div></div>
<div class="stats"><div class="box stat"><b>{{ stats.venues }}</b><small>Venues</small></div><div class="box stat"><b>{{ stats.courts }}</b><small>Courts</small></div><div class="box stat"><b>{{ stats.ligas }}</b><small>Upcoming ligas</small></div><div class="box stat"><b>{{ HOLD }} min</b><small>Slot hold while you pay</small></div></div>
<h2>How it works</h2><div class="steps"><div class="card"><span class="num">1</span><h3>Pick a court</h3><p class="mut">Filter by sport and check the live calendar.</p></div>
<div class="card"><span class="num">2</span><h3>Lock your slot</h3><p class="mut">Pay a {{ DEPOSIT }}% deposit within {{ HOLD }} minutes and it is yours.</p></div>
<div class="card"><span class="num">3</span><h3>Play!</h3><p class="mut">You and the venue owner both get a confirmation.</p></div></div>
{% if HAS3D %}<a class="card" href="{{ url_for('showcase') }}" style="display:block;margin-top:1.2rem"><h3>&#127955; Explore a pickleball court in 3D</h3><p class="mut" style="margin:.3rem 0 0">Spin around a full 3D court before you book. &rarr;</p></a>{% endif %}
<h2 id="venues">Find a venue</h2>
<div class="tabs"><a class="{{ 'on' if not sport }}" href="{{ url_for('home') }}#venues">&#10024; All</a>{% for s in SPORTS %}<a class="{{ 'on' if s==sport }}" href="{{ url_for('home', sport=s) }}#venues">{{ ICON[s] }} {{ s }}</a>{% endfor %}</div>
<form class="row search" method="get" action="{{ url_for('home') }}#venues">{% if sport %}<input type="hidden" name="sport" value="{{ sport }}">{% endif %}
  <label>Venue or barangay<input type="search" name="q" value="{{ find }}" maxlength="60" placeholder="e.g. Apokon, Visayan Village"></label>
  <label>Max price per hour (PHP)<input type="number" name="max" min="1" value="{{ mx or '' }}" placeholder="Any"></label>
  <button class="go">Search</button>{% if find or mx %}<a href="{{ url_for('home', sport=sport) }}#venues">Clear</a>{% endif %}
</form>
<div class="cards">{% for v in venues %}<a class="card" href="{{ url_for('venue', id=v.id) }}"><div class="vb sp-{{ v.sports.split(',')[0] }}">{% for s in v.sports.split(',') %}<span>{{ ICON[s] }}</span>{% endfor %}</div><h3>{{ v.name }}</h3><p class="mut">&#128205; {{ v.address }}</p><p>{{ v.sports.replace(',', ' / ') }}</p><p><b class="price">from {{ v.low|peso }}/hr</b> &middot; {{ hl(v.open_h) }} to {{ hl(v.close_h) }}</p></a>
{% else %}<p class="mut">{{ 'No venues match your search. Try another barangay or a higher price.' if find or mx else 'No venues listed yet.' }}</p>{% endfor %}</div>
<section class="owner-cta box">
  <div>
    <h2>Own a court in Tagum?</h2>
    <p class="mut">List your venue, set your hourly rates and opening hours, and stop answering
      &ldquo;available pa ba?&rdquo; texts. Deposits are collected for you and paid out by the admin.</p>
  </div>
  {% if not user %}<a class="btn big" href="{{ url_for('register') }}">List your venue</a>
  {% elif user.role == 'owner' %}<a class="btn big" href="{{ url_for('dash') }}">Go to my venues</a>{% endif %}
</section>
<h2>Questions</h2>
<div class="faq">
  <details><summary>How much is the deposit?</summary>
    <p>{{ DEPOSIT }}% of the court's hourly rate. It already includes the {{ FEE }}% PlayCourt service fee.</p></details>
  <details><summary>What happens if I don't pay right away?</summary>
    <p>Your slot is held for {{ HOLD }} minutes. If you don't pay in that time, it goes back on the calendar for other teams.</p></details>
  <details><summary>Can I get my deposit back?</summary>
    <p>No. Deposits are non-refundable. Rescheduling is arranged directly with the venue owner.</p></details>
  <details><summary>How do ligas work?</summary>
    <p>Venue owners open a liga with a fee and a team limit. Team captains register their team and pay the fee to claim a spot.</p></details>
  <details><summary>Is the GCash payment real?</summary>
    <p>Not yet. Payments run in sandbox (test) mode, so no real money is charged.</p></details>
</div>{% endblock %}"""
T["auth_side.html"] = """<aside class="auth-side sp-Basketball" aria-hidden="true">
  <span class="big">{% for s in SPORTS %}{{ ICON[s] }}{% endfor %}</span>
  <h2>Your court, your time.</h2>
  <ul>
    <li>&#9889; Live calendars for every venue</li>
    <li>&#128274; Slots lock the moment you reserve</li>
    <li>&#127942; Join local ligas with one form</li>
    <li>&#128184; Only a {{ DEPOSIT }}% deposit to confirm</li>
  </ul>
  <p class="auth-note">Made for courts in Tagum City.</p>
</aside>"""
T["steps.html"] = """<ol class="stepper" aria-label="Booking steps">{% for t in ['Choose a sport', 'Pick a time', 'Pay the deposit'] %}
<li class="{{ 'done' if loop.index < step else 'on' if loop.index == step }}"><i>{{ '&#10003;'|safe if loop.index < step else loop.index }}</i>{{ t }}</li>{% endfor %}</ol>"""
T["register.html"] = """{% extends "base.html" %}{% block t %}Sign up{% endblock %}{% block c %}
<div class="auth">
  <div class="auth-main">
    <h1>Create your account</h1>
    <p class="mut">Free to join. Pick how you will use PlayCourt.</p>
    <form class="f" method="post">{{ csrf() }}
      <fieldset class="roles"><legend>I am a</legend>
        <label class="role"><input type="radio" name="role" value="captain" checked><span>&#127936;<b>Team captain</b><small>Book courts and join ligas</small></span></label>
        <label class="role"><input type="radio" name="role" value="owner"><span>&#127967;<b>Venue owner</b><small>List courts and manage slots</small></span></label>
      </fieldset>
      <label>Full name<input name="name" required maxlength="60" autocomplete="name" placeholder="Juan Dela Cruz"></label>
      <label>Email<input type="email" name="email" required maxlength="120" autocomplete="email" placeholder="you@email.com"></label>
      <label>Password<span class="pw"><input type="password" name="password" required minlength="8" maxlength="100" autocomplete="new-password" placeholder="At least 8 characters"><button type="button" class="pwb" aria-pressed="false">Show</button></span></label>
      <label>Confirm password<span class="pw"><input type="password" name="confirm" required minlength="8" maxlength="100" autocomplete="new-password" placeholder="Type it again"><button type="button" class="pwb" aria-pressed="false">Show</button></span></label>
      <p class="terms">By signing up you agree that reservation deposits are non-refundable
        and that your details are handled under the Data Privacy Act of 2012.</p>
      <button class="go">Sign up</button>
    </form>
    <p class="mut">Already have an account? <a href="{{ url_for('login') }}">Log in</a></p>
  </div>
  {% include "auth_side.html" %}
</div>{% endblock %}"""
T["login.html"] = """{% extends "base.html" %}{% block t %}Log in{% endblock %}{% block c %}
<div class="auth">
  <div class="auth-main">
    <h1>Welcome back</h1>
    <p class="mut">Log in to book courts, pay deposits and see your history.</p>
    <form class="f" method="post">{{ csrf() }}
      <label>Email<input type="email" name="email" required autocomplete="email" placeholder="you@email.com"></label>
      <label>Password<span class="pw"><input type="password" name="password" required autocomplete="current-password"><button type="button" class="pwb" aria-pressed="false">Show</button></span></label>
      <button class="go">Log in</button>
    </form>
    <p class="mut">No account? <a href="{{ url_for('register') }}">Sign up</a></p>
  </div>
  {% include "auth_side.html" %}
</div>{% endblock %}"""
T["venue.html"] = """{% extends "base.html" %}{% block t %}{{ v.name }}{% endblock %}{% block c %}
<div class="vhead sp-{{ courts[0].sport if courts else 'Basketball' }}"><span class="big">{% for c in courts[:2] %}{{ ICON[c.sport] }}{% endfor %}</span><h1>{{ v.name }}</h1><p>&#128205; {{ v.address }} &middot; open {{ hl(v.open_h) }} to {{ hl(v.close_h) }}{% if mine %} &middot; <b>You own this venue</b>{% endif %}</p></div>
<form class="row" method="get">{% if prev %}<a class="btn ghost sm" href="?day={{ prev }}">&larr; Previous day</a>{% endif %}
<label>Date<input type="date" name="day" value="{{ day }}" min="{{ lo }}" max="{{ hi }}"></label><button class="go">Show calendar</button>
{% if next %}<a class="btn ghost sm" href="?day={{ next }}">Next day &rarr;</a>{% endif %}</form>
<ul class="legend">
  <li><span class="chip open">Open</span> free to book</li>
  <li><span class="chip pending">Pending</span> someone is paying</li>
  <li><span class="chip booked">Booked</span> taken</li>
  <li><span class="chip closed">Closed</span> not available</li>
</ul>
{% if mine %}<p class="box tip">&#128161; Tap an <b>Open</b> slot to close it (for repairs or private games), and a <b>Closed</b> slot to open it again.</p>
{% elif user and user.role == 'captain' %}<p class="box tip">&#128161; Tap <b>Book</b> on a free hour. You will have {{ HOLD }} minutes to pay the deposit.</p>{% endif %}
{% if not courts %}<p class="box">No courts yet.</p>{% else %}<div class="scroll"><table class="grid"><tr><th>Time</th>{% for c in courts %}<th>{{ ICON[c.sport] }} {{ c.name }}<small>{{ c.sport }} &middot; {{ c.rate|peso }}/hr</small></th>{% endfor %}</tr>
{% for h in hours %}<tr><th>{{ hl(h) }}</th>{% for c in courts %}{% set s = grid[c.id][h] %}<td>
{% if s.past %}<span class="chip past">Past</span>
{% elif mine and s.status in ('open','closed') %}<form method="post" action="{{ url_for('toggle_slot', id=s.id) }}">{{ csrf() }}<button class="chip {{ s.status }}" title="Click to {{ 'close' if s.status=='open' else 'open' }}">{{ s.status|capitalize }}</button></form>
{% elif s.status=='open' and user and user.role=='captain' %}<form method="post" action="{{ url_for('book') }}">{{ csrf() }}<input type="hidden" name="slot_id" value="{{ s.id }}"><button class="chip open">Book</button></form>
{% elif s.status=='open' and not user %}<a class="chip open" href="{{ url_for('login', next=request.full_path) }}">Log in to book</a>
{% else %}<span class="chip {{ s.status }}">{{ s.status|capitalize }}</span>{% endif %}</td>{% endfor %}</tr>{% endfor %}</table></div>
<p class="mut">Deposit to reserve a slot: {{ DEPOSIT }}% of the hourly rate (non-refundable). A pending slot is held for {{ HOLD }} minutes.</p>{% endif %}
{% if mine %}<div class="box panel">
<h3>&#10133; Add a court</h3>
<p class="mut">Each court gets its own column on the calendar above.</p>
<form class="inl" method="post" action="{{ url_for('add_court') }}">{{ csrf() }}<input type="hidden" name="venue_id" value="{{ v.id }}">
<label>Name<input name="name" required maxlength="40" placeholder="Court 1"></label><label>Sport<select name="sport">{% for s in SPORTS %}<option>{{ s }}</option>{% endfor %}</select></label>
<label>Rate per hour (PHP)<input name="rate" required inputmode="decimal" placeholder="500"></label><button class="go">Add court</button></form>
</div>{% endif %}{% endblock %}"""
T["ligas.html"] = """{% extends "base.html" %}{% block t %}Ligas{% endblock %}{% block c %}
<div class="vhead sp-Futsal">
  <span class="big">&#127942;</span><h1>Amateur ligas</h1>
  <p>Register your team before the slots fill up. {{ ligas|length }} upcoming liga{{ '' if ligas|length == 1 else 's' }}.</p>
</div>
<ol class="howliga">
  <li>Pick a liga below</li>
  <li>Type your team name</li>
  <li>Pay the registration fee to claim your spot</li>
</ol>
<div class="cards">{% for l in ligas %}<div class="card"><div class="vb sp-{{ l.sport }}">{{ ICON[l.sport] }}</div><span class="when">&#128197; Starts {{ l.starts }}</span>
<h3>{{ l.name }}</h3><p class="mut">{{ l.sport }} &middot; {{ l.vname }} &middot; starts {{ l.starts }}</p>
<p>Registration fee <b class="price">{{ l.fee|peso }}</b> &middot; Teams {{ l.taken }}/{{ l.max_teams }}</p><div class="bar"><span style="width:{{ [100, (l.taken * 100 // l.max_teams)]|min }}%"></span></div>
{% if teams[l.id] %}<details class="teams"><summary>Registered teams ({{ teams[l.id]|length }})</summary>
  <ol>{% for t in teams[l.id] %}<li>{{ t }}</li>{% endfor %}</ol></details>{% endif %}
{% if l.taken < l.max_teams %}<p><span class="chip open">{{ l.max_teams - l.taken }} spot{{ '' if l.max_teams - l.taken == 1 else 's' }} left</span></p>{% endif %}
{% if l.taken>=l.max_teams %}<span class="chip closed">Liga is full</span>{% elif user and user.role=='captain' %}
<form class="inl" method="post" action="{{ url_for('join_liga', id=l.id) }}">{{ csrf() }}<label>Team name<input name="team" required minlength="2" maxlength="40"></label><button class="go">Register team</button></form>
{% elif not user %}<a class="btn dark" href="{{ url_for('login') }}">Log in as captain to register</a>{% endif %}</div>
{% else %}<p class="mut">No upcoming ligas.</p>{% endfor %}</div>{% endblock %}"""
T["pay.html"] = """{% extends "base.html" %}{% block t %}Pay deposit{% endblock %}{% block c %}
{% if b.kind == 'court' %}{% with step=3 %}{% include "steps.html" %}{% endwith %}{% endif %}
<h1>Pay your deposit</h1>
<div class="paygrid">
  <div class="box receipt">
    <p class="mut">Reference</p>
    <p class="ref">{{ b.ref }}</p>
    <h3>{{ b.label }}</h3>
    <dl class="sum">
      <dt>Deposit due now</dt><dd><b>{{ b.deposit|peso }}</b></dd>
      <dt>PlayCourt service fee ({{ FEE }}%)</dt><dd>{{ b.fee|peso }}</dd>
      <dt>Goes to the venue</dt><dd>{{ (b.deposit - b.fee)|peso }}</dd>
    </dl>
    <small>Includes {{ FEE }}% PlayCourt service fee ({{ b.fee|peso }}). Non-refundable.</small>
  </div>
  <div class="box">
  {% if b.status == 'pending' %}
    <p><b>Your slot is held for {{ hold }} minutes.</b> <span class="mut">About {{ (left + 59) // 60 }} min left.</span></p>
    <div class="hold" aria-hidden="true"><span style="width:{{ left * 100 // (hold * 60) }}%;animation-duration:{{ left }}s"></span></div>
    <p><b>GCash (Sandbox)</b>: no real money is charged. Choose a test outcome:</p>
    <form method="post" class="paybtns">{{ csrf() }}
      <button class="btn dark big" name="action" value="pay">Pay {{ b.deposit|peso }} with GCash (test)</button>
      <button class="btn warn" name="action" value="fail">Simulate failed payment</button>
      <button class="btn ghost" name="action" value="cancel">Cancel reservation</button>
    </form>
  {% else %}
    <p>Status: <span class="chip {{ b.status }}">{{ b.status|capitalize }}</span></p>
    <a class="btn" href="{{ url_for('dash') }}">Go to dashboard</a>
  {% endif %}
  </div>
</div>{% endblock %}"""
T["booked.html"] = """{% extends "base.html" %}{% block t %}Booked{% endblock %}{% block c %}
<section class="done-pg">
  <p class="tick" aria-hidden="true">&#10003;</p>
  <h1>You're booked!</h1>
  <p class="mut">We sent a confirmation to you and to the venue owner.</p>
  <div class="box receipt">
    <p class="mut">Reference</p>
    <p class="ref">{{ b.ref }}</p>
    <h3>{{ b.label }}</h3>
    <dl class="sum">
      <dt>Venue</dt><dd>{{ b.vname }}</dd>
      <dt>Address</dt><dd>{{ b.address }}</dd>
      {% if b.day %}<dt>When</dt><dd>{{ b.day }}, {{ hl(b.hour) }} to {{ hl(b.hour + 1) }}</dd>{% endif %}
      {% if b.team %}<dt>Team</dt><dd>{{ b.team }}</dd>{% endif %}
      <dt>Deposit paid</dt><dd><b>{{ b.deposit|peso }}</b></dd>
    </dl>
    <small>Show this reference to the caretaker when you arrive. The deposit is non-refundable.</small>
  </div>
  <p class="cta"><a class="btn" href="{{ url_for('dash') }}">Go to my dashboard</a><a class="btn ghost" href="{{ url_for('play') }}">Book another court</a></p>
</section>{% endblock %}"""
T["dash.html"] = """{% extends "base.html" %}{% block t %}Dashboard{% endblock %}{% block c %}
<p class="eyebrow"><i></i> Hi, {{ user.name.split()[0] }}</p>
<h1>{{ {'captain':'Team captain','owner':'Venue owner','admin':'Administrator'}[user.role] }} dashboard</h1>
{% if notes %}<div class="box">
  <h3>&#128276; Notifications</h3>
  <ul class="notes">{% for n in notes %}
    <li><span>{{ n.msg }}</span><small>{{ n.created }}</small></li>{% endfor %}
  </ul>
</div>{% endif %}
{% macro bk(rows, who) %}<div class="scroll"><table><tr><th>Ref</th><th>Booking</th>{% if who %}<th>{{ who }}</th>{% endif %}<th>Status</th><th>Deposit</th><th>Fee</th><th>To owner</th>{% if user.role=='admin' %}<th>Payout</th>{% endif %}</tr>
{% for b in rows %}<tr><td>{{ b.ref }}</td><td>{{ b.label }}</td>{% if who %}<td>{{ b.cap if user.role=='owner' else b.oname }}</td>{% endif %}<td><span class="chip {{ b.status }}">{{ b.status|capitalize }}</span>{% if b.status=='pending' and user.role=='captain' %} <a href="{{ url_for('pay', ref=b.ref) }}">Pay</a>{% endif %}</td>
<td>{{ b.deposit|peso }}</td><td>{{ b.fee|peso }}</td><td>{{ (b.deposit-b.fee)|peso }}</td>
{% if user.role=='admin' %}<td>{% if b.payout_at %}Released {{ b.payout_at }}{% else %}<form method="post" action="{{ url_for('payout', id=b.id) }}">{{ csrf() }}<button class="go sm">Mark released</button></form>{% endif %}</td>{% endif %}</tr>
{% else %}<tr><td colspan="9" class="empty">
  <b>Nothing here yet.</b>
  {% if user.role == 'captain' %}<br><a href="{{ url_for('play') }}">Book your first court &rarr;</a>{% endif %}
</td></tr>{% endfor %}</table></div>{% endmacro %}
{% macro report() %}<form class="row noprint" method="get"><label>Month<input type="month" name="month" value="{{ month or '' }}"></label>
<button class="go sm">Filter</button>{% if month %}<a href="{{ url_for('dash') }}">Show all time</a>{% endif %}<small>Tip: press Ctrl+P to print this report.</small></form>
<p class="mut">{{ 'Paid in ' ~ month if month else 'All time' }}</p>{% endmacro %}
{% macro monm(rows) %}<div class="scroll"><table><tr><th>Month</th><th>Paid bookings</th><th>Gross</th><th>Service fee</th><th>Net to owners</th></tr>
{% for r in rows %}<tr><td><a href="{{ url_for('dash', month=r.m) }}">{{ r.m }}</a></td><td>{{ r.n }}</td><td>{{ r.gross|peso }}</td><td>{{ r.fee|peso }}</td><td>{{ r.net|peso }}</td></tr>
{% else %}<tr><td colspan="5" class="empty">No paid bookings yet.</td></tr>{% endfor %}</table></div>{% endmacro %}
{% macro incm(rows) %}<div class="scroll"><table><tr><th>Venue</th><th>Paid bookings</th><th>Gross</th><th>Service fee</th><th>Net to owner</th></tr>
{% for r in rows %}<tr><td>{{ r.name }}</td><td>{{ r.n }}</td><td>{{ r.gross|peso }}</td><td>{{ r.fee|peso }}</td><td>{{ r.net|peso }}</td></tr>{% else %}<tr><td colspan="5" class="mut">No venues.</td></tr>{% endfor %}</table></div>{% endmacro %}
{% if user.role=='captain' %}
{% set paid = bks|selectattr('status', 'equalto', 'paid')|list %}{% set pend = bks|selectattr('status', 'equalto', 'pending')|list %}
<div class="stats">
  <div class="box stat"><small>Total bookings</small><b>{{ bks|length }}</b></div>
  <div class="box stat"><small>Confirmed</small><b>{{ paid|length }}</b></div>
  <div class="box stat"><small>Waiting for payment</small><b>{{ pend|length }}</b></div>
  <div class="box stat"><small>Deposits paid</small><b>{{ paid|sum(attribute='deposit')|peso }}</b></div>
</div>
{% if next %}<h2>My upcoming games</h2><div class="cards">{% for n in next %}
<a class="card" href="{{ url_for('booked', ref=n.ref) }}"><span class="when">&#128197; {{ 'Today' if n.day == today else n.day }} &middot; {{ hl(n.hour) }}</span>
<h3>{{ ICON[n.sport] }} {{ n.vname }}</h3><p class="mut">{{ n.cname }} &middot; {{ n.address }}</p><small>Ref {{ n.ref }}</small></a>{% endfor %}</div>{% endif %}
{% if pend %}<p class="fl warnfl">&#9203; You have {{ pend|length }} unpaid reservation{{ '' if pend|length == 1 else 's' }}.
  Pay within {{ HOLD }} minutes or the slot goes back on the calendar. <a href="{{ url_for('pay', ref=pend[0].ref) }}">Pay now &rarr;</a></p>{% endif %}
<p class="cta"><a class="btn" href="{{ url_for('play') }}">Book a court</a> <a class="btn dark" href="{{ url_for('ligas') }}">Join a liga</a></p>
<h2>Booking history</h2>{{ bk(bks, none) }}
{% elif user.role=='owner' %}
<h2>Income</h2>{{ report() }}{{ incm(inc) }}<h2>Per month</h2>{{ monm(mon) }}<h2>My venues</h2><div class="cards">{% for v in venues %}<a class="card" href="{{ url_for('venue', id=v.id) }}"><h3>{{ v.name }}</h3><p class="mut">{{ v.address }}</p><p>Manage courts and slots</p></a>{% else %}<p class="mut">Add your first venue below.</p>{% endfor %}</div>
<div class="panels"><div class="box panel"><h3>&#127967; Add venue</h3><form class="inl" method="post" action="{{ url_for('add_venue') }}">{{ csrf() }}<label>Name<input name="name" required maxlength="80"></label><label>Address<input name="address" required maxlength="160"></label>
<label>Opens (0-23)<input type="number" name="open_h" min="0" max="23" value="8" required></label><label>Closes (1-24)<input type="number" name="close_h" min="1" max="24" value="22" required></label><button class="go">Add venue</button></form></div>
{% if venues %}<div class="box panel"><h3>&#127942; Create liga</h3><form class="inl" method="post" action="{{ url_for('add_liga') }}">{{ csrf() }}<label>Venue<select name="venue_id">{% for v in venues %}<option value="{{ v.id }}">{{ v.name }}</option>{% endfor %}</select></label>
<label>Name<input name="name" required maxlength="80"></label><label>Sport<select name="sport">{% for s in SPORTS %}<option>{{ s }}</option>{% endfor %}</select></label><label>Start date<input type="date" name="starts" min="{{ today }}" required></label>
<label>Fee per team (PHP)<input name="fee" required inputmode="decimal"></label><label>Team limit<input type="number" name="max_teams" min="2" max="64" value="8" required></label><button class="go">Create liga</button></form></div>{% endif %}</div>
{% if venues %}<h2>My ligas</h2><div class="scroll"><table><tr><th>Liga</th><th>Sport</th><th>Venue</th><th>Starts</th><th>Fee</th><th>Teams</th></tr>{% for l in ligas %}<tr><td>{{ l.name }}</td><td>{{ l.sport }}</td><td>{{ l.vname }}</td><td>{{ l.starts }}</td><td>{{ l.fee|peso }}</td><td>{{ l.taken }}/{{ l.max_teams }}
  {% if teams[l.id] %}<small>{{ teams[l.id]|join(', ') }}</small>{% endif %}</td></tr>{% else %}<tr><td colspan="6" class="mut">None yet.</td></tr>{% endfor %}</table></div>{% endif %}
<h2>Bookings</h2>{{ bk(bks, 'Captain') }}
{% else %}
<div class="stats"><div class="box stat"><small>Paid transactions</small><b>{{ tot.n }}</b></div><div class="box stat"><small>Gross deposits</small><b>{{ tot.gross|peso }}</b></div><div class="box stat"><small>Platform fees ({{ FEE }}%)</small><b>{{ tot.fee|peso }}</b></div>
<div class="box stat"><small>Owner payouts due</small><b>{{ tot.due|peso }}</b></div><div class="box stat"><small>Payouts released</small><b>{{ tot.sent|peso }}</b></div></div>
<h2>Income per venue</h2>{{ report() }}{{ incm(inc) }}<h2>Platform income per month</h2>{{ monm(mon) }}<h2>Payouts</h2>{{ bk(bks, 'Owner') }}
<h2>User accounts</h2><div class="scroll"><table><tr><th>Name</th><th>Email</th><th>Role</th><th>Status</th><th></th></tr>{% for u in users %}<tr><td>{{ u.name }}</td><td>{{ u.email }}</td><td><span class="chip role-{{ u.role }}">{{ u.role|capitalize }}</span></td>
<td><span class="chip {{ 'paid' if u.active else 'closed' }}">{{ 'Active' if u.active else 'Disabled' }}</span></td>
<td>{% if u.role!='admin' %}<form method="post" action="{{ url_for('toggle_user', id=u.id) }}">{{ csrf() }}<button class="go sm">{{ 'Disable' if u.active else 'Enable' }}</button></form>{% endif %}</td></tr>{% endfor %}</table></div>{% endif %}{% endblock %}"""
T["play.html"] = """{% extends "base.html" %}{% block t %}Book a court{% endblock %}{% block c %}
{% with step=1 %}{% include "steps.html" %}{% endwith %}
<h1>&#127942; What do you want to play?</h1><p class="mut">Step 1 of 3 &middot; choose a type of court. Next you will pick a day and a time.</p>
<div class="cards">{% for s in SPORTS %}{% set r = rows.get(s) %}{% if r %}<a class="card" href="{{ url_for('play_sport', sport=s) }}"><div class="vb sp-{{ s }}">{{ ICON[s] }}</div><h3>{{ s }}</h3>
<p class="mut">{{ r.courts }} court{{ '' if r.courts==1 else 's' }} in {{ r.venues }} venue{{ '' if r.venues==1 else 's' }}</p><p><b class="price">from {{ r.low|peso }}/hr</b></p><span class="btn sm">Choose {{ s }} &rarr;</span></a>
{% else %}<div class="card" style="opacity:.55"><div class="vb sp-{{ s }}">{{ ICON[s] }}</div><h3>{{ s }}</h3><p class="mut">No courts listed yet.</p></div>{% endif %}{% endfor %}</div>{% endblock %}"""
T["play_sport.html"] = """{% extends "base.html" %}{% block t %}Book {{ sport }}{% endblock %}{% block c %}
{% with step=2 %}{% include "steps.html" %}{% endwith %}
<div class="vhead sp-{{ sport }}"><span class="big">{{ ICON[sport] }}</span><h1>{{ sport }} courts</h1><p>Step 2 of 3 &middot; pick a day, then click a time to reserve it.</p></div>
{% if not user %}<p class="box">&#128274; <a href="{{ url_for('login', next=request.full_path) }}">Log in</a> or <a href="{{ url_for('register') }}">sign up as a Team Captain</a> to book. You can browse times first.</p>
{% elif user.role!='captain' %}<p class="box">You are logged in as a <b>{{ user.role }}</b>. Only <b>Team Captain</b> accounts can book courts. Sign up with another email as a Team Captain.</p>{% endif %}
<div class="tabs">{% for d in days %}<a class="{{ 'on' if d.iso==day }}" href="{{ url_for('play_sport', sport=sport, day=d.iso) }}">{{ d.label }}</a>{% endfor %}</div>
<form class="row" method="get"><label>Other date<input type="date" name="day" value="{{ day }}" min="{{ lo }}" max="{{ hi }}"></label><button class="go sm">Go</button></form>
{% for o in out %}<div class="box"><h2 style="margin-top:0">{{ o.v.name }}</h2><p class="mut">&#128205; {{ o.v.address }} &middot; open {{ hl(o.v.open_h) }} to {{ hl(o.v.close_h) }}</p>
{% for k in o.courts %}<h3>{{ ICON[sport] }} {{ k.c.name }} <small>&middot; {{ k.c.rate|peso }}/hr &middot; deposit {{ ((k.c.rate*DEPOSIT+50)//100)|peso }}</small></h3>
{% if k.slots %}{% for part, lo_h, hi_h in [('&#127749; Morning', 0, 12), ('&#9728;&#65039; Afternoon', 12, 17), ('&#127769; Evening', 17, 24)] %}
{% set ps = k.slots|selectattr('hour', 'ge', lo_h)|selectattr('hour', 'lt', hi_h)|list %}{% if ps %}
<p class="part">{{ part|safe }}</p><div class="slots">{% for s in ps %}{% if s.status=='open' and user and user.role=='captain' %}<form method="post" action="{{ url_for('book') }}">{{ csrf() }}<input type="hidden" name="slot_id" value="{{ s.id }}"><button class="chip open" title="Reserve {{ hl(s.hour) }}">{{ hl(s.hour) }}</button></form>
{% elif s.status=='open' and not user %}<a class="chip open" href="{{ url_for('login', next=request.full_path) }}">{{ hl(s.hour) }}</a>
{% elif s.status=='open' %}<span class="chip open">{{ hl(s.hour) }}</span>{% else %}<span class="chip {{ s.status }}" title="{{ s.status|capitalize }}">{{ hl(s.hour) }}</span>{% endif %}{% endfor %}</div>
{% endif %}{% endfor %}
{% if not k.free %}<p class="mut">Fully booked for this day. Try another date.</p>{% endif %}{% else %}<p class="mut">No more times left today. Try another date.</p>{% endif %}{% endfor %}</div>
{% else %}<p class="box mut">No {{ sport }} courts have been added yet. Venue owners can add them from their dashboard.</p>{% endfor %}
<p class="mut">Green = open, yellow = someone is paying, grey = booked. A {{ DEPOSIT }}% non-refundable deposit confirms your slot, held for {{ HOLD }} minutes while you pay.</p>
<p><a href="{{ url_for('play') }}">&larr; Choose a different sport</a></p>{% endblock %}"""
T["showcase.html"] = """{% extends "base.html" %}{% block t %}3D court tour{% endblock %}{% block c %}
<div class="vhead sp-Pickleball"><span class="big">&#127955;</span><h1>3D court tour</h1><p>Drag to rotate &middot; scroll or pinch to zoom &middot; right-click or two fingers to pan</p></div>
{% if model %}<div class="stage"><model-viewer src="{{ model }}" alt="3D model of a pickleball court" camera-controls auto-rotate auto-rotate-delay="1500" touch-action="pan-y" environment-image="neutral" exposure="0.8" shadow-intensity="1" loading="eager">
<noscript><p style="padding:2rem">Turn on JavaScript to view the 3D court.</p></noscript></model-viewer></div>
<p class="mut">This detailed scene is about {{ size }} MB and loads once, so Wi-Fi is best. It needs a browser with WebGL.</p>
<div class="cta"><a class="btn big" href="{{ url_for('play_sport', sport='Pickleball') }}">Book a pickleball court</a><a class="btn ghost big" href="{{ url_for('home') }}">Back to venues</a></div>
<script type="module" nonce="{{ nonce }}" src="https://ajax.googleapis.com/ajax/libs/model-viewer/3.5.0/model-viewer.min.js"></script>
{% else %}<p class="box mut">The 3D model is not installed. Put <b>tickleballs.glb</b> in <b>static/models/</b> and redeploy.</p>{% endif %}{% endblock %}"""
app.jinja_loader = DictLoader(T)

# ---------------------------------------------------------------- bootstrap
def init(demo=False):
    c = sqlite3.connect(DB); c.execute("PRAGMA journal_mode=WAL"); c.executescript(SCHEMA)
    if not c.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
        pw = os.environ.get("PLAYCOURT_ADMIN_PASSWORD") or secrets.token_urlsafe(9)
        c.execute("INSERT INTO users(name,email,pw,role) VALUES('Administrator','admin@playcourt.ph',?,'admin')", (generate_password_hash(pw),))
        print("\n  Admin login -> admin@playcourt.ph / %s\n" % pw)
    if demo and not c.execute("SELECT 1 FROM users WHERE email='owner@demo.ph'").fetchone():
        h = lambda p: generate_password_hash(p)
        c.execute("INSERT INTO users(name,email,pw,role) VALUES('Demo Owner','owner@demo.ph',?,'owner'),('Demo Captain','captain@demo.ph',?,'captain')", (h("demo1234"), h("demo1234")))
        oid = c.execute("SELECT id FROM users WHERE email='owner@demo.ph'").fetchone()[0]
        vid = c.execute("INSERT INTO venues(owner_id,name,address,open_h,close_h) VALUES(?,?,?,?,?)", (oid, "Tagum Hoops Center", "Apokon Road, Tagum City", 8, 22)).lastrowid
        c.executemany("INSERT INTO courts(venue_id,name,sport,rate) VALUES(?,?,?,?)", [(vid, "Court A", "Basketball", 60000), (vid, "Court B", "Pickleball", 40000)])
        c.execute("INSERT INTO ligas(owner_id,venue_id,name,sport,starts,fee,max_teams) VALUES(?,?,?,?,?,?,?)",
                  (oid, vid, "Tagum Summer Liga", "Basketball", (today() + timedelta(days=21)).isoformat(), 150000, 8))
        print("  Demo logins (password demo1234): owner@demo.ph, captain@demo.ph\n")
    c.commit(); c.close()

init(demo="--demo" in sys.argv)
if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")), debug=False)
