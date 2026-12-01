# PlayCourt: Local Sports Venue & Liga Booking
Python + Flask + SQLite web app for IT Elective 2 (IT5/L).

## Run
    pip install -r requirements.txt
    python app.py --demo        # --demo adds a sample venue, liga and logins
    open http://127.0.0.1:5000
The admin login (admin@playcourt.ph) is created on first run; its password is printed in the console
(or set PLAYCOURT_ADMIN_PASSWORD first). Demo logins (password `demo1234`): owner@demo.ph, captain@demo.ph.

## Test
    python test_playcourt.py

## How it maps to the proposal
- Fig. 1: sign-up/login and role routing (captain / owner / admin). Admin manages accounts, sees fee totals and marks payouts released. Owner manages venues, courts, rates, hours, slots and ligas.
- Fig. 2: public calendar per venue. The slot lock `open -> pending` is atomic (plus a DB unique index), so double bookings are impossible. Ligas enforce the team limit.
- Fig. 3: deposit (50% of the hourly rate, or the liga fee) + service fee (3-5%, `PLAYCOURT_FEE_PCT`, default 4). Success -> slot `booked` + confirmations to captain and owner. Failure or a 10-minute timeout -> slot `open`.
- Money is stored as integer centavos. No refunds, by design.

## Limitation
Payments use a built-in **GCash sandbox simulator**. A live PayMongo sandbox API call is not included.
