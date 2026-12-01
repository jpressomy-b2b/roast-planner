# Jpresso Roast Planner (Version 1)

Green bean in -> starting roast profile out (charge, targets, heat + fan steps in the machine's own units).

- Engine: `roast_planner.py` - same engine as the Claude skill `roast-profile` (~/.claude/skills/roast-profile).
  This repo's copy is the one the app runs. If you change one, copy it to the other.
- Machines: `machines/*.json` (all library files are UNCALIBRATED starting points).
  "Describe my own roaster" on the page saves the user's machine in their browser (localStorage).
- Private: set env `ACCESS_KEY` on Render; open `https://<service>/?key=<ACCESS_KEY>` once (cookie, 90 days).

Run locally:   python app.py      -> http://127.0.0.1:8790
Render:        build `pip install -r requirements.txt`, start `gunicorn app:app`, env ACCESS_KEY.
