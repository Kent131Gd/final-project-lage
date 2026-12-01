"""PlayCourt: Local Sports Venue & Liga Booking (Flask + SQLite).

Run:  pip install flask   ->   python app.py [--demo]   ->   http://127.0.0.1:5000
Admin login is created on first run (see console). Set PLAYCOURT_ADMIN_PASSWORD to choose it.
Env: PLAYCOURT_DB, PLAYCOURT_FEE_PCT (3-5, default 4), SECRET_KEY.
"""
import os, re, secrets, sqlite3, sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from flask import Flask, g, request, session, redirect, url_for, flash, render_template, abort
from jinja2 import DictLoader
from markupsafe import Markup
from werkzeug.security import generate_password_hash, check_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("PLAYCOURT_DB", os.path.join(HERE, "playcourt.db"))
FEE_PCT = min(5.0, max(3.0, float(os.environ.get("PLAYCOURT_FEE_PCT", "4"))))  # platform fee, 3-5%
DEPOSIT_PCT = 50   # non-refundable deposit = 50% of the slot rate
HOLD_MIN = 10      # minutes a pending slot stays locked
SPORTS = ["Basketball", "Badminton", "Futsal", "Pickleball"]
TS = "%Y-%m-%d %H:%M:%S"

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
"""

# ---------------------------------------------------------------- helpers
def now(): return datetime.now().strftime(TS)
def peso(c): return "\u20b1{:,.2f}".format((c or 0) / 100)
def hl(h):
    h = h % 24 if h != 24 else 0
    return "%d:00 %s" % (h % 12 or 12, "AM" if h < 12 else "PM")
def toint(x):
    try: return int(str(x).strip())
    except (TypeError, ValueError): return None
def cents(x):
    try: d = Decimal(str(x).strip().replace(",", ""))
    except InvalidOperation: return None
    if not d.is_finite(): return None
    c = int((d * 100).to_integral_value())
    return c if 100 <= c <= 10_000_000 else None   # P1 - P100,000
def past(day, hour): return datetime.strptime(day, "%Y-%m-%d") + timedelta(hours=hour) <= datetime.now()
def split_fee(dep): fee = round(dep * FEE_PCT / 100); return fee, dep - fee

app = Flask(__name__)
def _secret():
    if os.environ.get("SECRET_KEY"): return os.environ["SECRET_KEY"]
    p = os.path.join(HERE, ".secret")
    if not os.path.exists(p):
        with open(p, "w") as f: f.write(secrets.token_hex(32))
    return open(p).read().strip()
app.config.update(SECRET_KEY=_secret(), SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  MAX_CONTENT_LENGTH=64 * 1024)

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
    cut = (datetime.now() - timedelta(minutes=HOLD_MIN)).strftime(TS)
    for b in q("SELECT id,slot_id FROM bookings WHERE status='pending' AND created<?", cut): release(b, "expired")

def ensure_slots(v, day):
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
@app.before_request
def _pre():
    session.setdefault("t", secrets.token_hex(16))
    g.user = None
    if session.get("uid"):
        u = one("SELECT * FROM users WHERE id=? AND active=1", session["uid"])
        if u: g.user = u
        else: session.pop("uid", None)
    if request.method == "POST" and not secrets.compare_digest(request.form.get("t", ""), session["t"]): abort(400)
    expire()
@app.after_request
def _sec(r):
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"})
    return r
@app.context_processor
def _ctx():
    return dict(user=g.get("user"), csrf=lambda: Markup('<input type="hidden" name="t" value="%s">' % session.get("t", "")),
                peso=peso, hl=hl, SPORTS=SPORTS, FEE="%g" % FEE_PCT, today=date.today().isoformat())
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
@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
def _err(e): return render_template("err.html", e=e), e.code

# ---------------------------------------------------------------- public + auth
@app.get("/")
def home():
    sport = request.args.get("sport"); sport = sport if sport in SPORTS else None
    vs = q("SELECT v.*, group_concat(DISTINCT c.sport) sports, MIN(c.rate) low FROM venues v JOIN courts c ON c.venue_id=v.id "
           + ("WHERE c.sport=? " if sport else "") + "GROUP BY v.id ORDER BY v.name", *([sport] if sport else []))
    return render_template("home.html", venues=vs, sport=sport)

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        f = request.form; name = f.get("name", "").strip(); email = f.get("email", "").strip().lower()
        pw = f.get("password", ""); role = f.get("role")
        err = ("Enter your full name (2-60 characters)." if not 2 <= len(name) <= 60 else
               "Enter a valid email address." if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 120 else
               "Password must be 8-100 characters." if not 8 <= len(pw) <= 100 else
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
        tries = [t for t in FAILS.get(key, []) if t > datetime.now() - timedelta(minutes=5)]
        u = one("SELECT * FROM users WHERE email=?", email)
        if len(tries) >= 5: flash("Too many attempts. Try again in 5 minutes.", "err")
        elif u and u["active"] and check_password_hash(u["pw"], request.form.get("password", "")):
            FAILS.pop(key, None); keep = session["t"]; session.clear(); session["t"] = keep; session["uid"] = u["id"]
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dash"))
        else:
            FAILS[key] = tries + [datetime.now()]
            flash("Account not found, wrong password, or account disabled.", "err")
    return render_template("login.html")

@app.post("/logout")
def logout(): session.clear(); return redirect(url_for("home"))

# ---------------------------------------------------------------- dashboards
def income(owner_id=None):
    return q("SELECT v.id, v.name, COUNT(b.id) n, COALESCE(SUM(b.deposit),0) gross, COALESCE(SUM(b.fee),0) fee, "
             "COALESCE(SUM(b.deposit-b.fee),0) net FROM venues v LEFT JOIN bookings b ON b.venue_id=v.id AND b.status='paid' "
             + ("WHERE v.owner_id=? " if owner_id else "") + "GROUP BY v.id ORDER BY v.name", *([owner_id] if owner_id else []))

@app.get("/dashboard")
@need()
def dash():
    u = g.user; notes = q("SELECT * FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 8", u["id"]); x = {}
    if u["role"] == "captain":
        x["bks"] = q("SELECT * FROM bookings WHERE user_id=? ORDER BY id DESC", u["id"])
    elif u["role"] == "owner":
        x["venues"] = q("SELECT * FROM venues WHERE owner_id=? ORDER BY name", u["id"])
        x["ligas"] = q("SELECT l.*, v.name vname, (SELECT COUNT(*) FROM bookings b WHERE b.liga_id=l.id AND b.status IN('pending','paid')) taken "
                       "FROM ligas l JOIN venues v ON v.id=l.venue_id WHERE l.owner_id=? ORDER BY l.starts", u["id"])
        x["bks"] = q("SELECT b.*, u.name cap FROM bookings b JOIN users u ON u.id=b.user_id WHERE b.owner_id=? ORDER BY b.id DESC", u["id"])
        x["inc"] = income(u["id"])
    else:
        x["inc"] = income()
        x["tot"] = one("SELECT COUNT(*) n, COALESCE(SUM(deposit),0) gross, COALESCE(SUM(fee),0) fee, "
                       "COALESCE(SUM(CASE WHEN payout_at IS NULL THEN deposit-fee END),0) due, "
                       "COALESCE(SUM(CASE WHEN payout_at IS NOT NULL THEN deposit-fee END),0) sent FROM bookings WHERE status='paid'")
        x["users"] = q("SELECT * FROM users ORDER BY role, name")
        x["bks"] = q("SELECT b.*, o.name oname FROM bookings b JOIN users o ON o.id=b.owner_id WHERE b.status='paid' ORDER BY b.id DESC")
    return render_template("dash.html", notes=notes, **x)

# ---------------------------------------------------------------- venues, calendar, owner tools
def get_day():
    lo, hi = date.today(), date.today() + timedelta(days=30)
    try: d = datetime.strptime(request.args.get("day", ""), "%Y-%m-%d").date()
    except ValueError: d = lo
    return min(max(d, lo), hi), lo, hi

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
                           grid=grid, hours=range(v["open_h"], v["close_h"]), mine=mine)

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
    try: ok_date = datetime.strptime(st, "%Y-%m-%d").date() >= date.today()
    except ValueError: ok_date = False
    if not (2 <= len(name) <= 80 and f.get("sport") in SPORTS and fee and m and 2 <= m <= 64 and ok_date):
        flash("Check the liga name, sport, start date (today or later), fee and team limit (2-64).", "err")
    else:
        ex("INSERT INTO ligas(owner_id,venue_id,name,sport,starts,fee,max_teams) VALUES(?,?,?,?,?,?,?)", g.user["id"], v["id"], name, f["sport"], st, fee, m)
        flash("Liga created.", "ok")
    return redirect(url_for("dash"))

# ---------------------------------------------------------------- booking (Fig. 2) and payment (Fig. 3)
def new_ref(): return "PC-" + secrets.token_hex(3).upper()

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
        if d.execute("UPDATE slots SET status='pending' WHERE id=? AND status='open'", (sid,)).rowcount != 1:   # atomic lock
            flash("Sorry, that slot is no longer available.", "err"); return redirect(back)
        dep = round(s["rate"] * DEPOSIT_PCT / 100); fee, _ = split_fee(dep)
        d.execute("INSERT INTO bookings(ref,user_id,owner_id,venue_id,kind,slot_id,label,deposit,fee,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (ref, g.user["id"], s["owner_id"], s["vid"], "court", sid, "%s, %s on %s at %s" % (s["vname"], s["cname"], s["day"], hl(s["hour"])), dep, fee, now()))
    return redirect(url_for("pay", ref=ref))

@app.get("/ligas")
def ligas():
    ls = q("SELECT l.*, v.name vname, (SELECT COUNT(*) FROM bookings b WHERE b.liga_id=l.id AND b.status IN('pending','paid')) taken "
           "FROM ligas l JOIN venues v ON v.id=l.venue_id WHERE l.starts>=? ORDER BY l.starts", date.today().isoformat())
    return render_template("ligas.html", ligas=ls)

@app.post("/liga/<int:id>/join")
@need("captain")
def join_liga(id):
    team = request.form.get("team", "").strip(); ref = new_ref()
    if not 2 <= len(team) <= 40: flash("Enter a team name (2-40 characters).", "err"); return redirect(url_for("ligas"))
    with tx() as d:
        l = d.execute("SELECT * FROM ligas WHERE id=?", (id,)).fetchone() or abort(404)
        taken = d.execute("SELECT COUNT(*) n FROM bookings WHERE liga_id=? AND status IN('pending','paid')", (id,)).fetchone()["n"]
        dup = d.execute("SELECT 1 FROM bookings WHERE liga_id=? AND status IN('pending','paid') AND lower(team)=lower(?)", (id, team)).fetchone()
        if l["starts"] < date.today().isoformat(): flash("This liga has already started.", "err"); return redirect(url_for("ligas"))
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
        if request.form.get("action") not in ("pay", "fail"): abort(400)
        ok = request.form["action"] == "pay"
        if settle(b, ok): flash("Payment received. Booking confirmed!" if ok else "Payment failed. The slot was released.", "ok" if ok else "err")
        else: flash("This reservation is no longer pending (the %d-minute hold may have expired)." % HOLD_MIN, "err")
        return redirect(url_for("dash"))
    return render_template("pay.html", b=b, hold=HOLD_MIN)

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
    n = ex("UPDATE bookings SET payout_at=? WHERE id=? AND status='paid' AND payout_at IS NULL", now(), id).rowcount
    if n:
        b = one("SELECT * FROM bookings WHERE id=?", id)
        with tx() as d: note(d, b["owner_id"], "Payout of %s for %s has been released." % (peso(b["deposit"] - b["fee"]), b["ref"]))
    flash("Payout marked as released." if n else "Nothing to release.", "ok" if n else "err")
    return redirect(url_for("dash"))

# ---------------------------------------------------------------- templates
CSS = """:root{--ink:#10201a;--g:#0f5132;--g2:#157347;--lime:#c6f432;--bg:#f4f7f2;--mut:#5d6b64;--line:#dbe4dc;--red:#b3261e}
*{box-sizing:border-box}body{margin:0;font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{background:var(--ink);display:flex;flex-wrap:wrap;gap:.5rem 1.2rem;align-items:center;justify-content:space-between;padding:.8rem 1.2rem}
.brand{color:#fff;font-weight:800;font-size:1.35rem;text-decoration:none;letter-spacing:-.5px}.brand b{color:var(--lime)}
nav{display:flex;flex-wrap:wrap;gap:.3rem 1rem;align-items:center}nav a,nav button{color:#d7e5dc;text-decoration:none;background:none;border:0;font:inherit;cursor:pointer;padding:0}nav a:hover,nav button:hover{color:var(--lime)}
main{max-width:1050px;margin:0 auto;padding:1.4rem 1rem 3rem}footer{text-align:center;color:var(--mut);font-size:.85rem;padding:1.5rem}
h1{font-size:1.9rem;letter-spacing:-.5px;margin:.2rem 0 .6rem}h2{margin:1.8rem 0 .6rem;font-size:1.3rem}h3{margin:.2rem 0}.mut,small{color:var(--mut)}
.hero{background:linear-gradient(135deg,var(--g),#0a3622);color:#fff;border-radius:18px;padding:2.2rem 1.6rem;margin-bottom:1.2rem}.hero h1{font-size:2.3rem;color:#fff}.hero em{color:var(--lime);font-style:normal}.hero p{max-width:560px;color:#e1ece5}
.btn,button.btn,.go{display:inline-block;background:var(--lime);color:var(--ink);font-weight:700;border:0;border-radius:10px;padding:.55rem 1.1rem;text-decoration:none;cursor:pointer;font-size:1rem}
.btn.ghost{background:transparent;color:#fff;border:2px solid #fff3}.btn.dark,.go{background:var(--g);color:#fff}.btn.warn{background:#fff;color:var(--red);border:1px solid var(--red)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:1rem}.card,.box{background:#fff;border:1px solid var(--line);border-radius:14px;padding:1rem 1.1rem;color:inherit;text-decoration:none}a.card:hover{border-color:var(--g2);transform:translateY(-2px)}
.box{margin:.8rem 0}.tabs{display:flex;gap:.5rem;flex-wrap:wrap;margin:1rem 0}.tabs a{padding:.3rem .9rem;border-radius:99px;border:1px solid var(--line);background:#fff;color:var(--ink);text-decoration:none}.tabs a.on{background:var(--g);color:#fff;border-color:var(--g)}
.fl{padding:.7rem 1rem;border-radius:10px;margin:0 0 1rem;font-weight:600}.fl.ok{background:#dcf5e3;color:#0b5a2a}.fl.err{background:#fde4e2;color:var(--red)}
form.f{display:grid;gap:.7rem;max-width:440px}form.inl{display:flex;flex-wrap:wrap;gap:.5rem;align-items:end}label{font-weight:600;font-size:.9rem;display:grid;gap:.25rem}
input,select{font:inherit;padding:.55rem .7rem;border:1px solid #b9c7bd;border-radius:9px;background:#fff;min-width:0}input:focus,select:focus,button:focus-visible,a:focus-visible{outline:3px solid var(--lime);outline-offset:1px}
.scroll{overflow-x:auto;background:#fff;border:1px solid var(--line);border-radius:14px}table{border-collapse:collapse;width:100%}th,td{padding:.55rem .7rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;font-size:.93rem}th small{display:block;font-weight:400}
.grid td,.grid th{text-align:center}.grid th:first-child{text-align:left}.chip{display:inline-block;min-width:78px;padding:.2rem .6rem;border-radius:99px;font-size:.8rem;font-weight:700;text-align:center}
.open{background:#dcf5e3;color:#0b5a2a}.pending,.pend{background:#fff0c2;color:#7a5600}.booked,.paid{background:#e4e7ea;color:#39424a}.closed,.past,.expired,.failed{background:#f3e3e2;color:#8a2b25}.past{background:#eee;color:#888}.paid{background:#dcf5e3;color:#0b5a2a}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.8rem}.stat b{display:block;font-size:1.5rem}.row{display:flex;gap:.6rem;align-items:end;flex-wrap:wrap;margin:.6rem 0}.sm{padding:.25rem .7rem;font-size:.85rem}
@media(max-width:560px){.hero h1{font-size:1.7rem}}"""

T = {}
T["base.html"] = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{% block t %}PlayCourt{% endblock %} | PlayCourt</title><style>""" + CSS + """</style></head><body>
<header><a class="brand" href="{{ url_for('home') }}">Play<b>Court</b></a><nav>
<a href="{{ url_for('home') }}">Venues</a><a href="{{ url_for('ligas') }}">Ligas</a>
{% if user %}<a href="{{ url_for('dash') }}">{{ 'Admin' if user.role=='admin' else 'Dashboard' }}</a><span style="color:#8fa89a">{{ user.name }}</span>
<form method="post" action="{{ url_for('logout') }}" style="display:inline">{{ csrf() }}<button>Log out</button></form>
{% else %}<a href="{{ url_for('login') }}">Log in</a><a href="{{ url_for('register') }}">Sign up</a>{% endif %}</nav></header>
<main>{% for c,m in get_flashed_messages(with_categories=true) %}<p class="fl {{ c }}" role="status">{{ m }}</p>{% endfor %}{% block c %}{% endblock %}</main>
<footer>PlayCourt &middot; Tagum City &middot; Payments run in sandbox (test) mode &middot; Deposits are non-refundable</footer></body></html>"""
T["err.html"] = """{% extends "base.html" %}{% block c %}<h1>{{ e.code }} &middot; {{ e.name }}</h1><p>{{ {400:'The form expired. Go back, refresh and try again.',403:'You do not have access to this page.',404:'We could not find that page.'}[e.code] }}</p><a class="btn dark" href="{{ url_for('home') }}">Back home</a>{% endblock %}"""
T["home.html"] = """{% extends "base.html" %}{% block c %}
<section class="hero"><h1>Book the court. <em>Skip the texts.</em></h1><p>Reserve basketball, badminton, futsal and pickleball courts in Tagum City and register your team in local ligas. Live calendars, no double bookings.</p>
<a class="btn" href="{{ url_for('register') }}">Get started</a> <a class="btn ghost" href="{{ url_for('ligas') }}">Browse ligas</a></section>
<div class="tabs"><a class="{{ 'on' if not sport }}" href="{{ url_for('home') }}">All</a>{% for s in SPORTS %}<a class="{{ 'on' if s==sport }}" href="{{ url_for('home', sport=s) }}">{{ s }}</a>{% endfor %}</div>
<div class="cards">{% for v in venues %}<a class="card" href="{{ url_for('venue', id=v.id) }}"><h3>{{ v.name }}</h3><p class="mut">{{ v.address }}</p><p>{{ v.sports.replace(',', ' · ') }}</p><p><b>from {{ v.low|peso }}/hr</b> &middot; {{ hl(v.open_h) }} to {{ hl(v.close_h) }}</p></a>
{% else %}<p class="mut">No venues listed yet.</p>{% endfor %}</div>{% endblock %}"""
T["register.html"] = """{% extends "base.html" %}{% block t %}Sign up{% endblock %}{% block c %}<h1>Create your account</h1>
<form class="f" method="post">{{ csrf() }}<label>Full name<input name="name" required maxlength="60" autocomplete="name"></label>
<label>Email<input type="email" name="email" required maxlength="120" autocomplete="email"></label>
<label>Password (8+ characters)<input type="password" name="password" required minlength="8" maxlength="100" autocomplete="new-password"></label>
<label>I am a<select name="role"><option value="captain">Team captain (book courts, join ligas)</option><option value="owner">Venue owner (manage courts)</option></select></label>
<button class="go">Sign up</button></form>{% endblock %}"""
T["login.html"] = """{% extends "base.html" %}{% block t %}Log in{% endblock %}{% block c %}<h1>Welcome back</h1>
<form class="f" method="post">{{ csrf() }}<label>Email<input type="email" name="email" required autocomplete="email"></label>
<label>Password<input type="password" name="password" required autocomplete="current-password"></label><button class="go">Log in</button></form>
<p class="mut">No account? <a href="{{ url_for('register') }}">Sign up</a></p>{% endblock %}"""
T["venue.html"] = """{% extends "base.html" %}{% block t %}{{ v.name }}{% endblock %}{% block c %}
<h1>{{ v.name }}</h1><p class="mut">{{ v.address }} &middot; open {{ hl(v.open_h) }} to {{ hl(v.close_h) }}{% if mine %} &middot; <b>You own this venue</b>{% endif %}</p>
<form class="row" method="get"><label>Date<input type="date" name="day" value="{{ day }}" min="{{ lo }}" max="{{ hi }}"></label><button class="go">Show calendar</button></form>
<p><span class="chip open">Open</span> <span class="chip pending">Pending</span> <span class="chip booked">Booked</span> <span class="chip closed">Closed</span></p>
{% if not courts %}<p class="box">No courts yet.</p>{% else %}<div class="scroll"><table class="grid"><tr><th>Time</th>{% for c in courts %}<th>{{ c.name }}<small>{{ c.sport }} &middot; {{ c.rate|peso }}/hr</small></th>{% endfor %}</tr>
{% for h in hours %}<tr><th>{{ hl(h) }}</th>{% for c in courts %}{% set s = grid[c.id][h] %}<td>
{% if s.past %}<span class="chip past">Past</span>
{% elif mine and s.status in ('open','closed') %}<form method="post" action="{{ url_for('toggle_slot', id=s.id) }}">{{ csrf() }}<button class="chip {{ s.status }}" title="Click to {{ 'close' if s.status=='open' else 'open' }}">{{ s.status|capitalize }}</button></form>
{% elif s.status=='open' and user and user.role=='captain' %}<form method="post" action="{{ url_for('book') }}">{{ csrf() }}<input type="hidden" name="slot_id" value="{{ s.id }}"><button class="chip open" style="border:0;cursor:pointer">Book</button></form>
{% elif s.status=='open' %}<a class="chip open" href="{{ url_for('login', next=request.full_path) }}">Log in to book</a>
{% else %}<span class="chip {{ s.status }}">{{ s.status|capitalize }}</span>{% endif %}</td>{% endfor %}</tr>{% endfor %}</table></div>
<p class="mut">Deposit to reserve a slot: 50% of the hourly rate (non-refundable). A pending slot is held for 10 minutes.</p>{% endif %}
{% if mine %}<h2>Add a court</h2><form class="inl" method="post" action="{{ url_for('add_court') }}">{{ csrf() }}<input type="hidden" name="venue_id" value="{{ v.id }}">
<label>Name<input name="name" required maxlength="40" placeholder="Court 1"></label><label>Sport<select name="sport">{% for s in SPORTS %}<option>{{ s }}</option>{% endfor %}</select></label>
<label>Rate per hour (PHP)<input name="rate" required inputmode="decimal" placeholder="500"></label><button class="go">Add court</button></form>{% endif %}{% endblock %}"""
T["ligas.html"] = """{% extends "base.html" %}{% block t %}Ligas{% endblock %}{% block c %}<h1>Amateur ligas</h1>
{% for l in ligas %}<div class="box"><h3>{{ l.name }}</h3><p class="mut">{{ l.sport }} &middot; {{ l.vname }} &middot; starts {{ l.starts }}</p>
<p>Registration fee <b>{{ l.fee|peso }}</b> &middot; Teams {{ l.taken }}/{{ l.max_teams }}</p>
{% if l.taken>=l.max_teams %}<span class="chip closed">Liga is full</span>{% elif user and user.role=='captain' %}
<form class="inl" method="post" action="{{ url_for('join_liga', id=l.id) }}">{{ csrf() }}<label>Team name<input name="team" required minlength="2" maxlength="40"></label><button class="go">Register team</button></form>
{% elif not user %}<a class="btn dark" href="{{ url_for('login') }}">Log in as captain to register</a>{% endif %}</div>
{% else %}<p class="mut">No upcoming ligas.</p>{% endfor %}{% endblock %}"""
T["pay.html"] = """{% extends "base.html" %}{% block t %}Pay deposit{% endblock %}{% block c %}<h1>Pay your deposit</h1>
<div class="box"><p><b>{{ b.label }}</b><br><span class="mut">Reference {{ b.ref }}</span></p>
<p>Deposit due now: <b style="font-size:1.4rem">{{ b.deposit|peso }}</b><br><small>Includes {{ FEE }}% PlayCourt service fee ({{ b.fee|peso }}). Non-refundable.</small></p>
{% if b.status=='pending' %}<p class="mut">Your slot is held for {{ hold }} minutes.</p>
<p><b>GCash (Sandbox)</b>: no real money is charged. Choose a test outcome:</p>
<form method="post" class="row">{{ csrf() }}<button class="btn dark" name="action" value="pay">Pay with GCash (test)</button><button class="btn warn" name="action" value="fail">Simulate failed payment</button></form>
{% else %}<p>Status: <span class="chip {{ b.status }}">{{ b.status|capitalize }}</span></p>{% endif %}</div>{% endblock %}"""
T["dash.html"] = """{% extends "base.html" %}{% block t %}Dashboard{% endblock %}{% block c %}
<h1>{{ {'captain':'Team captain','owner':'Venue owner','admin':'Administrator'}[user.role] }} dashboard</h1>
{% if notes %}<div class="box"><h3>Notifications</h3>{% for n in notes %}<p style="margin:.3rem 0">{{ n.msg }} <small>{{ n.created }}</small></p>{% endfor %}</div>{% endif %}
{% macro bk(rows, who) %}<div class="scroll"><table><tr><th>Ref</th><th>Booking</th>{% if who %}<th>{{ who }}</th>{% endif %}<th>Status</th><th>Deposit</th><th>Fee</th><th>To owner</th>{% if user.role=='admin' %}<th>Payout</th>{% endif %}</tr>
{% for b in rows %}<tr><td>{{ b.ref }}</td><td>{{ b.label }}</td>{% if who %}<td>{{ b.cap if user.role=='owner' else b.oname }}</td>{% endif %}<td><span class="chip {{ b.status }}">{{ b.status|capitalize }}</span>{% if b.status=='pending' and user.role=='captain' %} <a href="{{ url_for('pay', ref=b.ref) }}">Pay</a>{% endif %}</td>
<td>{{ b.deposit|peso }}</td><td>{{ b.fee|peso }}</td><td>{{ (b.deposit-b.fee)|peso }}</td>
{% if user.role=='admin' %}<td>{% if b.payout_at %}Released {{ b.payout_at }}{% else %}<form method="post" action="{{ url_for('payout', id=b.id) }}">{{ csrf() }}<button class="go sm">Mark released</button></form>{% endif %}</td>{% endif %}</tr>
{% else %}<tr><td colspan="9" class="mut">Nothing here yet.</td></tr>{% endfor %}</table></div>{% endmacro %}
{% macro incm(rows) %}<div class="scroll"><table><tr><th>Venue</th><th>Paid bookings</th><th>Gross</th><th>Service fee</th><th>Net to owner</th></tr>
{% for r in rows %}<tr><td>{{ r.name }}</td><td>{{ r.n }}</td><td>{{ r.gross|peso }}</td><td>{{ r.fee|peso }}</td><td>{{ r.net|peso }}</td></tr>{% else %}<tr><td colspan="5" class="mut">No venues.</td></tr>{% endfor %}</table></div>{% endmacro %}
{% if user.role=='captain' %}<p><a class="btn dark" href="{{ url_for('home') }}">Book a court</a> <a class="btn dark" href="{{ url_for('ligas') }}">Join a liga</a></p><h2>Booking history</h2>{{ bk(bks, none) }}
{% elif user.role=='owner' %}
<h2>Income</h2>{{ incm(inc) }}<h2>My venues</h2><div class="cards">{% for v in venues %}<a class="card" href="{{ url_for('venue', id=v.id) }}"><h3>{{ v.name }}</h3><p class="mut">{{ v.address }}</p><p>Manage courts and slots</p></a>{% else %}<p class="mut">Add your first venue below.</p>{% endfor %}</div>
<h2>Add venue</h2><form class="inl" method="post" action="{{ url_for('add_venue') }}">{{ csrf() }}<label>Name<input name="name" required maxlength="80"></label><label>Address<input name="address" required maxlength="160"></label>
<label>Opens (0-23)<input type="number" name="open_h" min="0" max="23" value="8" required></label><label>Closes (1-24)<input type="number" name="close_h" min="1" max="24" value="22" required></label><button class="go">Add venue</button></form>
{% if venues %}<h2>Create liga</h2><form class="inl" method="post" action="{{ url_for('add_liga') }}">{{ csrf() }}<label>Venue<select name="venue_id">{% for v in venues %}<option value="{{ v.id }}">{{ v.name }}</option>{% endfor %}</select></label>
<label>Name<input name="name" required maxlength="80"></label><label>Sport<select name="sport">{% for s in SPORTS %}<option>{{ s }}</option>{% endfor %}</select></label><label>Start date<input type="date" name="starts" min="{{ today }}" required></label>
<label>Fee per team (PHP)<input name="fee" required inputmode="decimal"></label><label>Team limit<input type="number" name="max_teams" min="2" max="64" value="8" required></label><button class="go">Create liga</button></form>
<h2>My ligas</h2><div class="scroll"><table><tr><th>Liga</th><th>Sport</th><th>Venue</th><th>Starts</th><th>Fee</th><th>Teams</th></tr>{% for l in ligas %}<tr><td>{{ l.name }}</td><td>{{ l.sport }}</td><td>{{ l.vname }}</td><td>{{ l.starts }}</td><td>{{ l.fee|peso }}</td><td>{{ l.taken }}/{{ l.max_teams }}</td></tr>{% else %}<tr><td colspan="6" class="mut">None yet.</td></tr>{% endfor %}</table></div>{% endif %}
<h2>Bookings</h2>{{ bk(bks, 'Captain') }}
{% else %}
<div class="stats"><div class="box stat"><small>Paid transactions</small><b>{{ tot.n }}</b></div><div class="box stat"><small>Gross deposits</small><b>{{ tot.gross|peso }}</b></div><div class="box stat"><small>Platform fees ({{ FEE }}%)</small><b>{{ tot.fee|peso }}</b></div>
<div class="box stat"><small>Owner payouts due</small><b>{{ tot.due|peso }}</b></div><div class="box stat"><small>Payouts released</small><b>{{ tot.sent|peso }}</b></div></div>
<h2>Income per venue</h2>{{ incm(inc) }}<h2>Payouts</h2>{{ bk(bks, 'Owner') }}
<h2>User accounts</h2><div class="scroll"><table><tr><th>Name</th><th>Email</th><th>Role</th><th>Status</th><th></th></tr>{% for u in users %}<tr><td>{{ u.name }}</td><td>{{ u.email }}</td><td>{{ u.role }}</td><td>{{ 'Active' if u.active else 'Disabled' }}</td>
<td>{% if u.role!='admin' %}<form method="post" action="{{ url_for('toggle_user', id=u.id) }}">{{ csrf() }}<button class="go sm">{{ 'Disable' if u.active else 'Enable' }}</button></form>{% endif %}</td></tr>{% endfor %}</table></div>{% endif %}{% endblock %}"""
app.jinja_loader = DictLoader(T)

# ---------------------------------------------------------------- bootstrap
def init(demo=False):
    c = sqlite3.connect(DB); c.executescript(SCHEMA)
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
                  (oid, vid, "Tagum Summer Liga", "Basketball", (date.today() + timedelta(days=21)).isoformat(), 150000, 8))
        print("  Demo logins (password demo1234): owner@demo.ph, captain@demo.ph\n")
    c.commit(); c.close()

init(demo="--demo" in sys.argv)
if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
