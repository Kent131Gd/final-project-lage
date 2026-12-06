# PlayCourt

Sports court and liga booking (Flask + SQLite) with a 3D pickleball court tour.

## Project layout

```
app.py                      the whole website (Flask)
test_playcourt.py           automated tests  (python -m unittest test_playcourt)
requirements.txt            website dependencies (flask, gunicorn)  <- Render uses this file
requirements-desktop.txt    optional: only for showcase.py
showcase.py                 optional desktop 3D viewer (not used by the website)
static/models/tickleballs.glb   the 3D court, served at /static/models/tickleballs.glb
```

`tickleballs.stl` is the same geometry without textures (78 MB). The website does not need it, so it is ignored by git.

## Run locally

    pip install -r requirements.txt
    python app.py --demo          # then open http://127.0.0.1:5000  and  /showcase

## 3D court tour

The page `/showcase` uses Google's `<model-viewer>` (loaded from ajax.googleapis.com) and the GLB above.
Only that page gets a wider Content-Security-Policy; every other page stays strict.
The model is about 48 MB (1.5 million triangles), so it is a dedicated page and not loaded on the home page.

## Deploy on Render

Build command: `pip install -r requirements.txt`
Start command: `gunicorn app:app --workers 1 --threads 4`
Environment: `SECRET_KEY`, `PLAYCOURT_DB=/var/data/playcourt.db` (with a persistent disk mounted at `/var/data`), `PLAYCOURT_ADMIN_PASSWORD`, `PLAYCOURT_HTTPS=1`.
