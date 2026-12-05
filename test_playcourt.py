import os, re, sqlite3, tempfile, unittest
from datetime import date, datetime, timedelta
os.environ["PLAYCOURT_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["PLAYCOURT_ADMIN_PASSWORD"] = "AdminPass!1"
import app as A

def tok(c):
    with c.session_transaction() as s: return s.setdefault("t", "x")
class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        A.app.config["TESTING"] = True
        cls.owner, cls.cap, cls.cap2, cls.adm = [A.app.test_client() for _ in range(4)]
    def post(self, c, url, **d):
        c.get("/"); d["t"] = tok(c); return c.post(url, data=d, follow_redirects=True)
    def reg(self, c, name, email, role):
        r = self.post(c, "/register", name=name, email=email, password="password1", role=role)
        r = self.post(c, "/login", email=email, password="password1"); return r
    def test_flow(self):
        r = self.reg(self.owner, "Olive Owner", "o@x.ph", "owner"); self.assertIn("Venue owner dashboard", r.get_data(as_text=True))
        self.reg(self.cap, "Cap One", "c1@x.ph", "captain"); self.reg(self.cap2, "Cap Two", "c2@x.ph", "captain")
        self.assertIn("Administrator dashboard", self.post(self.adm, "/login", email="admin@playcourt.ph", password="AdminPass!1").get_data(as_text=True))
        # bad inputs / roles
        self.assertIn("already registered", self.post(A.app.test_client(), "/register", name="Zed Z", email="o@x.ph", password="password1", role="owner").get_data(as_text=True))
        self.assertIn("Choose Team Captain", self.post(A.app.test_client(), "/register", name="Zed Z", email="z@x.ph", password="password1", role="admin").get_data(as_text=True))
        self.assertIn("wrong password", self.post(A.app.test_client(), "/login", email="o@x.ph", password="nope").get_data(as_text=True))
        # CSRF
        self.assertEqual(self.owner.post("/owner/venue", data={"name": "x"}).status_code, 400)
        # owner setup
        self.post(self.owner, "/owner/venue", name="<b>Hoops</b>", address="Tagum", open_h="8", close_h="10")
        self.post(self.owner, "/owner/venue", name="Bad", address="Tagum", open_h="10", close_h="8")
        self.assertEqual(len(A.sqlite3.connect(A.DB).execute("select * from venues").fetchall()), 1)
        r = self.post(self.owner, "/owner/court", venue_id="1", name="Court 1", sport="Basketball", rate="600")
        self.post(self.owner, "/owner/court", venue_id="1", name="Bad", sport="Golf", rate="600")
        self.post(self.owner, "/owner/court", venue_id="1", name="Bad", sport="Futsal", rate="abc")
        self.post(self.owner, "/owner/court", venue_id="1", name="Bad", sport="Futsal", rate="NaN")
        self.assertEqual(A.sqlite3.connect(A.DB).execute("select count(*) from courts").fetchone()[0], 1)
        # XSS escaped, public calendar, home
        self.assertNotIn("<b>Hoops</b>", A.app.test_client().get("/").get_data(as_text=True))
        pubc = A.app.test_client()
        self.assertIn("Hoops", pubc.get("/?q=tagum").get_data(as_text=True))       # address search
        self.assertIn("No venues match", pubc.get("/?q=nowhere").get_data(as_text=True))
        self.assertIn("No venues match", pubc.get("/?max=500").get_data(as_text=True))              # cheapest court is P600
        self.assertIn("Hoops", pubc.get("/?max=600&sport=Basketball").get_data(as_text=True))
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        pub = A.app.test_client().get("/venue/1?day=" + tomorrow).get_data(as_text=True)
        self.assertIn("Log in to book", pub); self.assertEqual(self.owner.get("/venue/1").status_code, 200)
        db = sqlite3.connect(A.DB); db.row_factory = sqlite3.Row
        slot = db.execute("select id from slots where day=? and hour=8", (tomorrow,)).fetchone()["id"]
        # captain 1 locks slot (pending), captain 2 cannot (no double booking)
        r = self.post(self.cap, "/book", slot_id=slot); self.assertIn("Pay your deposit", r.get_data(as_text=True)); self.assertIn("\u20b1300.00", r.get_data(as_text=True))
        self.assertEqual(db.execute("select status from slots where id=?", (slot,)).fetchone()[0], "pending")
        self.assertIn("no longer available", self.post(self.cap2, "/book", slot_id=slot).get_data(as_text=True))
        self.assertEqual(self.post(A.app.test_client(), "/book", slot_id=slot).status_code, 200)  # login redirect
        # failed payment releases slot
        ref = db.execute("select ref from bookings").fetchone()[0]
        self.assertIn("slot was released", self.post(self.cap, "/pay/" + ref, action="fail").get_data(as_text=True))
        self.assertEqual(db.execute("select status from slots where id=?", (slot,)).fetchone()[0], "open")
        # retry and pay; fee = 4% of 300 = 12
        self.post(self.cap2, "/book", slot_id=slot)
        ref2 = db.execute("select ref from bookings where status='pending'").fetchone()[0]
        self.assertEqual(self.cap.get("/pay/" + ref2).status_code, 404)  # not owner's booking
        r = self.post(self.cap2, "/pay/" + ref2, action="pay").get_data(as_text=True)
        self.assertIn("Booking confirmed", r); self.assertIn("You're booked!", r); self.assertIn(ref2, r)
        self.assertEqual(self.cap.get("/booked/" + ref2).status_code, 404)  # other captains cannot see it
        self.assertIn("My upcoming games", self.cap2.get("/dashboard").get_data(as_text=True))
        self.assertIn("Next day", self.cap2.get("/venue/1").get_data(as_text=True))
        self.assertEqual(db.execute("select status from slots where id=?", (slot,)).fetchone()[0], "booked")
        b = db.execute("select * from bookings where ref=?", (ref2,)).fetchone(); self.assertEqual((b["deposit"], b["fee"]), (30000, 1200))
        self.assertIn("Confirmed", self.cap2.get("/dashboard").get_data(as_text=True)); self.assertIn("New booking", self.owner.get("/dashboard").get_data(as_text=True))
        self.assertIn("Booked", A.app.test_client().get("/venue/1?day=" + tomorrow).get_data(as_text=True))
        self.assertIn("no longer pending", self.post(self.cap2, "/pay/" + ref2, action="pay").get_data(as_text=True))  # no double charge
        # owner cannot toggle booked; can close open; others cannot touch it
        self.assertIn("cannot be changed", self.post(self.owner, f"/owner/slot/{slot}/toggle").get_data(as_text=True))
        s9 = db.execute("select id from slots where day=? and hour=9", (tomorrow,)).fetchone()["id"]
        self.assertEqual(self.cap.post(f"/owner/slot/{s9}/toggle", data={"t": tok(self.cap)}).status_code, 403)
        self.post(self.owner, f"/owner/slot/{s9}/toggle"); self.assertEqual(db.execute("select status from slots where id=?", (s9,)).fetchone()[0], "closed")
        self.assertIn("no longer available", self.post(self.cap, "/book", slot_id=s9).get_data(as_text=True))
        # hold expiry
        self.post(self.owner, f"/owner/slot/{s9}/toggle"); self.post(self.cap, "/book", slot_id=s9)
        db.execute("update bookings set created='2000-01-01 00:00:00' where status='pending'"); db.commit(); self.cap.get("/")
        self.assertEqual(db.execute("select status from slots where id=?", (s9,)).fetchone()[0], "open")
        self.assertEqual(db.execute("select status from bookings order by id desc limit 1").fetchone()[0], "expired")
        # liga: capacity 2, duplicates, full
        st = (date.today() + timedelta(days=5)).isoformat()
        self.post(self.owner, "/owner/liga", venue_id="1", name="Summer", sport="Basketball", starts=st, fee="1000", max_teams="2")
        self.post(self.owner, "/owner/liga", venue_id="1", name="Old", sport="Basketball", starts="2001-01-01", fee="1000", max_teams="2")
        self.assertEqual(db.execute("select count(*) from ligas").fetchone()[0], 1)
        self.assertIn("Pay your deposit", self.post(self.cap, "/liga/1/join", team="Ballers").get_data(as_text=True))
        self.assertIn("already registered", self.post(self.cap2, "/liga/1/join", team="BALLERS").get_data(as_text=True))
        lref = db.execute("select ref from bookings where kind='liga'").fetchone()[0]
        self.post(self.cap, "/pay/" + lref, action="pay")
        self.post(self.cap2, "/liga/1/join", team="Hawks")
        self.assertIn("Liga is full", self.post(self.cap, "/liga/1/join", team="Third").get_data(as_text=True))
        self.assertIn("Registered teams (1)", self.cap.get("/ligas").get_data(as_text=True))  # only paid teams are listed
        self.assertIn("Teams 2/2", self.cap.get("/ligas").get_data(as_text=True).replace("&middot;", "").replace("  ", " ") .replace("Teams 2/2", "Teams 2/2"))
        # admin: totals, payout, roles guard
        a = self.adm.get("/dashboard").get_data(as_text=True); self.assertIn("\u20b152.00", a); self.assertIn("\u20b11,248.00", a); self.assertIn("(4%)", a)
        self.assertEqual(self.cap.get("/dashboard").status_code, 200); self.assertEqual(self.owner.post("/admin/payout/1", data={"t": tok(self.owner)}).status_code, 403)
        m = A.today().strftime("%Y-%m"); a = self.adm.get("/dashboard?month=" + m).get_data(as_text=True)
        self.assertIn("Paid in " + m, a); self.assertIn("Platform income per month", a)
        self.assertIn("₱0.00", self.adm.get("/dashboard?month=2001-01").get_data(as_text=True))  # nothing paid back then
        self.assertEqual(self.adm.get("/dashboard?month=bad").status_code, 200)
        self.assertIn("released", self.post(self.adm, f"/admin/payout/{b['id']}").get_data(as_text=True).lower())
        self.assertIn("Nothing to release", self.post(self.adm, f"/admin/payout/{b['id']}").get_data(as_text=True))
        # disable account blocks login
        uid = db.execute("select id from users where email='c1@x.ph'").fetchone()[0]; self.post(self.adm, f"/admin/user/{uid}/toggle")
        self.assertEqual(self.cap.get("/dashboard", follow_redirects=False).status_code, 302)
        self.assertIn("disabled", self.post(A.app.test_client(), "/login", email="c1@x.ph", password="password1").get_data(as_text=True))
        self.assertEqual(self.adm.get("/venue/999").status_code, 404)

    def test_z_hardening(self):
        # non-ASCII CSRF token must be a clean 400, not a crash
        c = A.app.test_client(); c.get("/")
        self.assertEqual(c.post("/login", data={"t": "\u00e9"}).status_code, 400)
        # wrong method gets a friendly page
        r = c.get("/logout"); self.assertEqual(r.status_code, 405); self.assertIn("405", r.get_data(as_text=True))
        # open redirect via backslash is blocked
        c2 = A.app.test_client(); self.reg(c2, "Cap Three", "c3@x.ph", "captain")
        c3 = A.app.test_client(); c3.get("/")
        r = c3.post("/login?next=/%5Cevil.com", data={"t": tok(c3), "email": "c3@x.ph", "password": "password1"})
        self.assertNotIn("evil", r.headers["Location"])
        # absurd ids are 404, not 500
        self.assertEqual(c2.post("/book", data={"t": tok(c2), "slot_id": "9" * 30}).status_code, 404)
        # logged-in non-captains are not told to "log in"
        o2 = A.app.test_client(); self.reg(o2, "Other Owner", "o2@x.ph", "owner")
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        self.assertNotIn("Log in to book", o2.get("/venue/1?day=" + tomorrow).get_data(as_text=True))
        # slot hoarding is capped at 3 unpaid holds
        db = sqlite3.connect(A.DB)
        days = [(date.today() + timedelta(days=n)).isoformat() for n in (2, 3)]
        for d_ in days: o2.get("/venue/1?day=" + d_)
        ids = [r[0] for r in db.execute("select id from slots where day in (?,?) and status='open' order by day, hour", days)]
        for i in ids[:3]: self.assertIn("Pay your deposit", self.post(c2, "/book", slot_id=i).get_data(as_text=True))
        self.assertIn("unpaid reservations", self.post(c2, "/book", slot_id=ids[3]).get_data(as_text=True))
        # cancelling frees the slot
        ref = db.execute("select ref from bookings where status='pending' and user_id=(select id from users where email='c3@x.ph') limit 1").fetchone()[0]
        self.assertIn("cancelled", self.post(c2, "/pay/" + ref, action="cancel").get_data(as_text=True))
        # guided booking: sport picker -> day/time list
        r = c2.get("/play").get_data(as_text=True); self.assertIn("What do you want to play", r); self.assertIn("Basketball", r)
        r = c2.get("/play/Basketball?day=" + tomorrow).get_data(as_text=True); self.assertIn("Court 1", r); self.assertIn("Hoops", r)
        self.assertEqual(c2.get("/play/Golf").status_code, 404)
        self.assertIn("Log in", A.app.test_client().get("/play/Basketball?day=" + tomorrow).get_data(as_text=True))
if __name__ == "__main__": unittest.main(verbosity=2)
