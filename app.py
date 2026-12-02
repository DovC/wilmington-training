from flask import Flask, render_template, request, jsonify
from flask_cors import CORS
from datetime import datetime, date
import json
import os
from dotenv import load_dotenv
import requests
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo(os.getenv('LOCAL_TZ', 'America/New_York'))

# Load environment variables
load_dotenv()

# Initialize Flask app
app = Flask(__name__)
CORS(app)

STRAVA_CLIENT_ID = os.getenv('STRAVA_CLIENT_ID', '')
STRAVA_CLIENT_SECRET = os.getenv('STRAVA_CLIENT_SECRET', '')
STRAVA_REDIRECT_URI = os.getenv('STRAVA_REDIRECT_URI', 'http://localhost:8080/api/strava/callback')
STRAVA_AUTH_URL = 'https://www.strava.com/oauth/authorize'
STRAVA_TOKEN_URL = 'https://www.strava.com/oauth/token'
STRAVA_API_BASE = 'https://www.strava.com/api/v3'

# Try to import Firestore, fallback to local storage if not available
try:
    from google.cloud import firestore
    db = firestore.Client()
    USE_FIRESTORE = True
except Exception as e:
    print(f"Firestore not available, using local storage: {e}")
    USE_FIRESTORE = False
    LOCAL_DATA = {}

# ---------------------------------------------------------------------------
# Passcode lock
# The app is on a public URL, so every page and API call requires a passcode.
# The passcode (hashed) and the session signing key live in Firestore, never in
# this public repo. On first visit after deploy, the app asks you to create one.
# ---------------------------------------------------------------------------
import secrets
from datetime import timedelta
from flask import session, redirect, Response
from werkzeug.security import generate_password_hash, check_password_hash

CONFIG_REF = db.collection('app_config').document('auth') if USE_FIRESTORE else None
MAX_FAILS = 10
LOCKOUT_SEC = 15 * 60

def _auth_config():
    snap = CONFIG_REF.get()
    cfg = snap.to_dict() if snap.exists else {}
    if 'secret_key' not in cfg:
        cfg['secret_key'] = secrets.token_hex(32)
        CONFIG_REF.set(cfg, merge=True)
    return cfg

if USE_FIRESTORE:
    try:
        app.secret_key = _auth_config()['secret_key']
    except Exception as e:
        print(f"Auth config unavailable: {e}")
        app.secret_key = secrets.token_hex(32)
else:
    app.secret_key = os.getenv('FLASK_SECRET_KEY', 'local-dev-only')

app.config.update(
    SESSION_COOKIE_SECURE=USE_FIRESTORE,   # HTTPS in production
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',         # still sent when Strava redirects back
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
)

LOGIN_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wilmington Training</title><script src="https://cdn.tailwindcss.com"></script></head>
<body class="min-h-screen bg-gradient-to-br from-blue-900 to-blue-600 flex items-center justify-center p-6">
<form method="post" action="/login" class="bg-white rounded-2xl shadow-xl p-8 w-full max-w-sm space-y-4">
  <h1 class="text-2xl font-bold text-gray-900">&#127939; Wilmington Training</h1>
  <p class="text-gray-600 text-sm">{intro}</p>
  <input name="passcode" type="password" autocomplete="{ac}" autofocus required minlength="{minlen}"
    placeholder="Passcode" class="w-full border border-gray-300 rounded-lg px-4 py-3 text-lg">
  {confirm}
  {error}
  <button class="w-full bg-blue-600 hover:bg-blue-700 text-white font-semibold rounded-lg py-3">{button}</button>
  <p class="text-xs text-gray-400">This device stays unlocked for a year.</p>
</form></body></html>"""

def _login_page(setup, error=''):
    return LOGIN_PAGE.format(
        intro='Create a passcode to lock your training app. You will enter it once per device.' if setup
              else 'Enter your passcode.',
        ac='new-password' if setup else 'current-password',
        minlen=6 if setup else 1,
        confirm='<input name="confirm" type="password" autocomplete="new-password" required placeholder="Confirm passcode" class="w-full border border-gray-300 rounded-lg px-4 py-3 text-lg">' if setup else '',
        error=f'<p class="text-red-600 text-sm">{error}</p>' if error else '',
        button='Create passcode' if setup else 'Unlock',
    )

@app.before_request
def require_passcode():
    if not USE_FIRESTORE:
        return None  # local development
    if request.path in ('/login', '/api/coach/notes') or session.get('authed'):
        return None
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Locked. Reload the page and enter your passcode.'}), 401
    return redirect('/login')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if not USE_FIRESTORE:
        return redirect('/')
    cfg = _auth_config()
    setup = 'passcode_hash' not in cfg
    if request.method == 'GET':
        return _login_page(setup)
    now = datetime.now().timestamp()
    if cfg.get('locked_until', 0) > now:
        return _login_page(setup, 'Too many tries. Wait 15 minutes and try again.'), 429
    code = request.form.get('passcode', '')
    if setup:
        if len(code) < 6:
            return _login_page(True, 'Use at least 6 characters.'), 400
        if code != request.form.get('confirm', ''):
            return _login_page(True, "Those didn't match. Try again."), 400
        CONFIG_REF.set({'passcode_hash': generate_password_hash(code), 'fails': 0}, merge=True)
    elif check_password_hash(cfg['passcode_hash'], code):
        CONFIG_REF.set({'fails': 0, 'locked_until': 0}, merge=True)
    else:
        fails = cfg.get('fails', 0) + 1
        update = {'fails': fails}
        if fails >= MAX_FAILS:
            update.update({'fails': 0, 'locked_until': now + LOCKOUT_SEC})
        CONFIG_REF.set(update, merge=True)
        return _login_page(False, 'Wrong passcode.'), 401
    session.permanent = True
    session['authed'] = True
    return redirect('/')

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


# Each season's logged workouts live in their own Firestore collection,
# so last season's logs stay intact and don't appear on the new plan.
WORKOUTS_COLLECTION = os.getenv('WORKOUTS_COLLECTION', 'workouts_2027')

# Training plan data structure
TRAINING_PLAN = {
    "race_date": "2027-02-27",
    "goal": "1:46-1:47 (8:05-8:10/mile pace); B goal sub-1:48",
    "race_name": "Wilmington Half Marathon",
    "weeks": [
        {
            "week_num": 1,
            "dates": "Nov 30-Dec 6",
            "total_miles": 23.5,
            "num_runs": 4,
            "phase": "BASE BUILDING",
            "workouts": [
                {"day": "Mon 11/30", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Tue 12/1", "workout": "5 mi Easy + 4 strides", "day_type": "DAY 1", "miles": 5},
                {"day": "Wed 12/2", "workout": "6.5 mi Threshold (2 mi WU + 3x1 mi @ 8:05-8:15 w/ 60s jog + 1 mi CD). Start reps at 8:15", "day_type": "DAY 2", "miles": 6.5},
                {"day": "Thu 12/3", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Fri 12/4", "workout": "4 mi Easy (short, long run tomorrow)", "day_type": "DAY 1", "miles": 4},
                {"day": "Sat 12/5", "workout": "8 mi Long Run Easy", "day_type": "DAY 2", "miles": 8},
                {"day": "Sun 12/6", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0}
            ]
        },
        {
            "week_num": 2,
            "dates": "Dec 7-13",
            "total_miles": 27.5,
            "num_runs": 5,
            "phase": "BASE BUILDING",
            "workouts": [
                {"day": "Mon 12/7", "workout": "4 mi Easy", "day_type": "DAY 1", "miles": 4},
                {"day": "Tue 12/8", "workout": "6.5 mi Intervals (2 mi WU + 6x800m @ 3:41-3:49 w/ 400m jog + 1.5 mi CD)", "day_type": "DAY 2", "miles": 6.5},
                {"day": "Wed 12/9", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Thu 12/10", "workout": "5 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 5},
                {"day": "Fri 12/11", "workout": "3 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 3},
                {"day": "Sat 12/12", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sun 12/13", "workout": "9 mi Long Run Easy", "day_type": "DAY 1", "miles": 9}
            ]
        },
        {
            "week_num": 3,
            "dates": "Dec 14-20",
            "total_miles": 30,
            "num_runs": 5,
            "phase": "BASE BUILDING",
            "workouts": [
                {"day": "Mon 12/14", "workout": "4 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 4},
                {"day": "Tue 12/15", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Wed 12/16", "workout": "7 mi Threshold (2 mi WU + 4x1 mi @ 8:05-8:15 w/ 60s jog + 1 mi CD)", "day_type": "DAY 1", "miles": 7},
                {"day": "Thu 12/17", "workout": "6 mi Easy + 6 strides", "day_type": "DAY 2", "miles": 6},
                {"day": "Fri 12/18", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sat 12/19", "workout": "3 mi Recovery (easy, 9:45+)", "day_type": "DAY 1", "miles": 3},
                {"day": "Sun 12/20", "workout": "10 mi Long Run Easy", "day_type": "DAY 2", "miles": 10}
            ]
        },
        {
            "week_num": 4,
            "dates": "Dec 21-27",
            "total_miles": 25,
            "num_runs": 4,
            "phase": "CUTBACK",
            "workouts": [
                {"day": "Mon 12/21", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Tue 12/22", "workout": "6 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 6},
                {"day": "Wed 12/23", "workout": "6 mi Tempo (2 mi WU + 3 mi continuous @ 8:05-8:15 + 1 mi CD)", "day_type": "DAY 2", "miles": 6},
                {"day": "Thu 12/24", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Fri 12/25", "workout": "4 mi Easy", "day_type": "DAY 1", "miles": 4},
                {"day": "Sat 12/26", "workout": "9 mi Long Run Easy", "day_type": "DAY 2", "miles": 9},
                {"day": "Sun 12/27", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0}
            ]
        },
        {
            "week_num": 5,
            "dates": "Dec 28-Jan 3",
            "total_miles": 33,
            "num_runs": 5,
            "phase": "BUILD",
            "workouts": [
                {"day": "Mon 12/28", "workout": "5 mi Easy", "day_type": "DAY 1", "miles": 5},
                {"day": "Tue 12/29", "workout": "7 mi Intervals (2 mi WU + 5x1K @ 4:36-4:46 w/ 400m jog + 1.5 mi CD)", "day_type": "DAY 2", "miles": 7},
                {"day": "Wed 12/30", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Thu 12/31", "workout": "6 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 6},
                {"day": "Fri 1/1", "workout": "4 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 4},
                {"day": "Sat 1/2", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sun 1/3", "workout": "11 mi Long Run: 9 easy + last 2 @ 8:10-8:15 (HMP)", "day_type": "DAY 1", "miles": 11}
            ]
        },
        {
            "week_num": 6,
            "dates": "Jan 4-10",
            "total_miles": 34.5,
            "num_runs": 5,
            "phase": "BUILD",
            "workouts": [
                {"day": "Mon 1/4", "workout": "4 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 4},
                {"day": "Tue 1/5", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Wed 1/6", "workout": "7.5 mi Threshold (2 mi WU + 2x2 mi @ 8:05-8:15 w/ 2 min jog + 1 mi CD)", "day_type": "DAY 1", "miles": 7.5},
                {"day": "Thu 1/7", "workout": "6 mi Easy", "day_type": "DAY 2", "miles": 6},
                {"day": "Fri 1/8", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sat 1/9", "workout": "5 mi Easy, relaxed", "day_type": "DAY 1", "miles": 5},
                {"day": "Sun 1/10", "workout": "12 mi Long Run: 10 easy + last 2 @ 8:10-8:15 (HMP)", "day_type": "DAY 2", "miles": 12}
            ]
        },
        {
            "week_num": 7,
            "dates": "Jan 11-17",
            "total_miles": 32,
            "num_runs": 4,
            "phase": "BUILD",
            "workouts": [
                {"day": "Mon 1/11", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Tue 1/12", "workout": "7 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 7},
                {"day": "Wed 1/13", "workout": "7 mi 5K Effort Check (2 mi WU + 5K hard on flat route + ~2 mi CD). Sets race pace", "day_type": "DAY 2", "miles": 7},
                {"day": "Thu 1/14", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Fri 1/15", "workout": "5 mi Easy", "day_type": "DAY 1", "miles": 5},
                {"day": "Sat 1/16", "workout": "13 mi Long Run Easy", "day_type": "DAY 2", "miles": 13},
                {"day": "Sun 1/17", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0}
            ]
        },
        {
            "week_num": 8,
            "dates": "Jan 18-24",
            "total_miles": 38,
            "num_runs": 5,
            "phase": "PEAK",
            "workouts": [
                {"day": "Mon 1/18", "workout": "6 mi Easy", "day_type": "DAY 1", "miles": 6},
                {"day": "Tue 1/19", "workout": "8 mi Threshold (2 mi WU + 3x1.5 mi @ 8:05-8:15 w/ 90s jog + 1 mi CD)", "day_type": "DAY 2", "miles": 8},
                {"day": "Wed 1/20", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Thu 1/21", "workout": "7 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 7},
                {"day": "Fri 1/22", "workout": "5 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 5},
                {"day": "Sat 1/23", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sun 1/24", "workout": "12 mi Long Run: 6 easy + 5 @ 8:10-8:15 (HMP) + 1 easy", "day_type": "DAY 1", "miles": 12}
            ]
        },
        {
            "week_num": 9,
            "dates": "Jan 25-31",
            "total_miles": 40,
            "num_runs": 5,
            "phase": "PEAK",
            "workouts": [
                {"day": "Mon 1/25", "workout": "5 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 5},
                {"day": "Tue 1/26", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Wed 1/27", "workout": "8 mi Intervals (2 mi WU + 6x1K @ 4:36-4:46 w/ 400m jog + 1.5 mi CD)", "day_type": "DAY 1", "miles": 8},
                {"day": "Thu 1/28", "workout": "7 mi Easy + 6 strides", "day_type": "DAY 2", "miles": 7},
                {"day": "Fri 1/29", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sat 1/30", "workout": "6 mi Easy, relaxed", "day_type": "DAY 1", "miles": 6},
                {"day": "Sun 1/31", "workout": "14 mi Long Run: 11 easy + last 3 @ 8:10-8:15 (HMP)", "day_type": "DAY 2", "miles": 14}
            ]
        },
        {
            "week_num": 10,
            "dates": "Feb 1-7",
            "total_miles": 35,
            "num_runs": 4,
            "phase": "PEAK",
            "workouts": [
                {"day": "Mon 2/1", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Tue 2/2", "workout": "7 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 7},
                {"day": "Wed 2/3", "workout": "8 mi Race Pace (2 mi WU + 2x2.5 mi @ 8:10-8:15 w/ 3 min jog + 1 mi CD)", "day_type": "DAY 2", "miles": 8},
                {"day": "Thu 2/4", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Fri 2/5", "workout": "5 mi Easy", "day_type": "DAY 1", "miles": 5},
                {"day": "Sat 2/6", "workout": "15 mi Long Run Easy (last 2 @ 8:45-8:55 only if feeling good)", "day_type": "DAY 2", "miles": 15},
                {"day": "Sun 2/7", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0}
            ]
        },
        {
            "week_num": 11,
            "dates": "Feb 8-14",
            "total_miles": 34,
            "num_runs": 5,
            "phase": "TAPER",
            "workouts": [
                {"day": "Mon 2/8", "workout": "5 mi Easy", "day_type": "DAY 1", "miles": 5},
                {"day": "Tue 2/9", "workout": "7 mi Threshold (2 mi WU + 4x1 mi @ 8:05-8:15 w/ 60s jog + 1 mi CD)", "day_type": "DAY 2", "miles": 7},
                {"day": "Wed 2/10", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Thu 2/11", "workout": "6 mi Easy + 6 strides", "day_type": "DAY 1", "miles": 6},
                {"day": "Fri 2/12", "workout": "4 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 4},
                {"day": "Sat 2/13", "workout": "REST (bike 45 min, yoga or strength)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sun 2/14", "workout": "12 mi Long Run RACE REHEARSAL: 5 easy + 6 @ 8:10-8:15 (HMP) + 1 easy. Race gel and shoes", "day_type": "DAY 1", "miles": 12}
            ]
        },
        {
            "week_num": 12,
            "dates": "Feb 15-21",
            "total_miles": 27,
            "num_runs": 5,
            "phase": "TAPER",
            "workouts": [
                {"day": "Mon 2/15", "workout": "4 mi Recovery (easy, 9:45+)", "day_type": "DAY 2", "miles": 4},
                {"day": "Tue 2/16", "workout": "REST (bike or yoga, last strength session)", "day_type": "DAY 3", "miles": 0},
                {"day": "Wed 2/17", "workout": "6 mi Sharpener (2 mi WU + 3x1 mi @ 8:10-8:15 w/ 90s jog + 1 mi CD)", "day_type": "DAY 1", "miles": 6},
                {"day": "Thu 2/18", "workout": "5 mi Easy + 4 strides", "day_type": "DAY 2", "miles": 5},
                {"day": "Fri 2/19", "workout": "REST (bike or yoga)", "day_type": "DAY 3", "miles": 0},
                {"day": "Sat 2/20", "workout": "3 mi Recovery (easy, 9:45+)", "day_type": "DAY 1", "miles": 3},
                {"day": "Sun 2/21", "workout": "9 mi Long Run Easy", "day_type": "DAY 2", "miles": 9}
            ]
        },
        {
            "week_num": 13,
            "dates": "Feb 22-28",
            "total_miles": 23.1,
            "num_runs": 4,
            "phase": "RACE WEEK",
            "workouts": [
                {"day": "Mon 2/22", "workout": "REST (easy spin or yoga)", "day_type": "DAY 3", "miles": 0},
                {"day": "Tue 2/23", "workout": "5 mi Easy (1.5 easy + 2 @ 8:10-8:15 + 1.5 easy)", "day_type": "DAY 1", "miles": 5},
                {"day": "Wed 2/24", "workout": "3 mi Easy + 4 strides", "day_type": "DAY 2", "miles": 3},
                {"day": "Thu 2/25", "workout": "REST (travel / packet pickup)", "day_type": "DAY 3", "miles": 0},
                {"day": "Fri 2/26", "workout": "2 mi Easy Shakeout + 3 strides", "day_type": "DAY 1", "miles": 2},
                {"day": "Sat 2/27", "workout": "RACE DAY! 13.1 miles - WILMINGTON HALF MARATHON. A: 1:46-1:47 (8:05-8:10/mi), B: sub-1:48", "day_type": "RACE", "miles": 13.1},
                {"day": "Sun 2/28", "workout": "REST & CELEBRATE!", "day_type": "REST", "miles": 0}
            ]
        }
    ]
}

# File to store workout completions (fallback)
DATA_FILE = '/tmp/workout_data.json'

def load_workout_data():
    """Load saved workout completion data"""
    if USE_FIRESTORE:
        try:
            workouts_ref = db.collection(WORKOUTS_COLLECTION)
            docs = workouts_ref.stream()
            data = {}
            for doc in docs:
                data[doc.id] = doc.to_dict()
            return data
        except Exception as e:
            print(f"Error loading from Firestore: {e}")
            return {}
    else:
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, 'r') as f:
                    return json.load(f)
            except:
                return {}
        return {}

def save_workout_data(key, data):
    """Save workout completion data"""
    if USE_FIRESTORE:
        try:
            db.collection(WORKOUTS_COLLECTION).document(key).set(data)
            return True
        except Exception as e:
            print(f"Error saving to Firestore: {e}")
            return False
    else:
        all_data = load_workout_data()
        all_data[key] = data
        try:
            with open(DATA_FILE, 'w') as f:
                json.dump(all_data, f, indent=2)
            return True
        except Exception as e:
            print(f"Error saving to file: {e}")
            return False

@app.route('/')
def index():
    """Main page showing the full training plan"""
    # All data now fetched via API endpoints - no template variables needed
    return render_template('index.html')


@app.route('/api/log_workout', methods=['POST'])
def log_workout():
    """Log a workout as completed"""
    data = request.json
    week = data.get('week')
    day = data.get('day')
    completed = data.get('completed', False)
    notes = data.get('notes', '')
    actual_miles = data.get('actual_miles', '')
    actual_pace = data.get('actual_pace', '')
    duration = data.get('duration', '')
    strava_data = data.get('strava_data')
    
    key = f"w{week}_d{day}"
    
    # Check if this is effectively empty (no actual workout data)
    is_empty = (
        not actual_miles or 
        actual_miles.strip() == '' or 
        float(actual_miles) == 0
    ) and not notes.strip()
    
    # If empty, delete the workout record instead of saving
    if is_empty:
        if USE_FIRESTORE:
            try:
                db.collection(WORKOUTS_COLLECTION).document(key).delete()
                return jsonify({'success': True, 'deleted': True, 'message': 'Workout data cleared'})
            except Exception as e:
                print(f"Error deleting workout: {e}")
                return jsonify({'success': False, 'error': 'Failed to delete workout'}), 500
        else:
            all_data = load_workout_data()
            if key in all_data:
                del all_data[key]
                try:
                    with open(DATA_FILE, 'w') as f:
                        json.dump(all_data, f, indent=2)
                    return jsonify({'success': True, 'deleted': True, 'message': 'Workout data cleared'})
                except Exception as e:
                    print(f"Error deleting workout: {e}")
                    return jsonify({'success': False, 'error': 'Failed to delete workout'}), 500
    
    # Load existing data to preserve edit information
    existing_data = load_workout_data()
    if key in existing_data:
        workout_info = existing_data[key]
    else:
        workout_info = {}
    
    # Update with logging data (preserves existing edit data)
    workout_info.update({
        'completed': completed,
        'notes': notes,
        'actual_miles': actual_miles,
        'actual_pace': actual_pace,
        'duration': duration,
        'date_logged': datetime.now().isoformat()
    })
    
    # Add Strava data if present
    if strava_data:
        workout_info['strava_data'] = strava_data
    
    success = save_workout_data(key, workout_info)
    
    if success:
        return jsonify({'success': True, 'data': workout_info})
    else:
        return jsonify({'success': False, 'error': 'Failed to save workout'}), 500

@app.route('/api/edit_workout', methods=['POST'])
def edit_workout():
    """Edit/modify a planned workout"""
    data = request.json
    week = data.get('week')
    day = data.get('day')
    
    # Original workout info
    original_workout = data.get('original_workout')
    original_miles = data.get('original_miles')
    
    # Modified workout info
    modified_workout = data.get('modified_workout')
    modified_miles = data.get('modified_miles')
    modified_type = data.get('modified_type')
    modification_reason = data.get('modification_reason', '')
    
    key = f"w{week}_d{day}"
    
    # Load existing data or create new
    existing_data = load_workout_data()
    if key not in existing_data:
        workout_info = {}
    else:
        workout_info = existing_data[key]
    
    # Update with modification
    workout_info.update({
        'is_modified': True,
        'original_workout': original_workout,
        'original_miles': original_miles,
        'modified_workout': modified_workout,
        'modified_miles': modified_miles,
        'modified_type': modified_type,
        'modification_reason': modification_reason,
        'modified_date': datetime.now().isoformat()
    })
    
    success = save_workout_data(key, workout_info)
    
    if success:
        return jsonify({'success': True, 'data': workout_info})
    else:
        return jsonify({'success': False, 'error': 'Failed to save modification'}), 500

@app.route('/api/revert_workout', methods=['POST'])
def revert_workout():
    """Revert a modified workout back to original"""
    data = request.json
    week = data.get('week')
    day = data.get('day')
    
    key = f"w{week}_d{day}"
    
    # Load existing data
    existing_data = load_workout_data()
    
    if key in existing_data:
        workout_info = existing_data[key]
        # Remove modification flags but keep completion status
        workout_info['is_modified'] = False
        workout_info.pop('modified_workout', None)
        workout_info.pop('modified_miles', None)
        workout_info.pop('modified_type', None)
        workout_info.pop('modification_reason', None)
        workout_info.pop('modified_date', None)
        
        success = save_workout_data(key, workout_info)
        
        if success:
            return jsonify({'success': True, 'data': workout_info})
        else:
            return jsonify({'success': False, 'error': 'Failed to revert'}), 500
    
    return jsonify({'success': False, 'error': 'Workout not found'}), 404

@app.route('/api/get_stats')
def get_stats():
    """Get training statistics"""
    workout_data = load_workout_data()
    
    total_workouts = sum(
        len([w for w in week['workouts'] if w['miles'] > 0])
        for week in TRAINING_PLAN['weeks']
    )
    
    completed_workouts = sum(
        1 for v in workout_data.values() if v.get('completed', False)
    )
    
    total_planned_miles = sum(week['total_miles'] for week in TRAINING_PLAN['weeks'])
    
    # Calculate total completed miles
    completed_miles = 0
    for key, value in workout_data.items():
        if value.get('completed', False):
            actual = value.get('actual_miles', '')
            if actual:
                try:
                    completed_miles += float(actual)
                except:
                    pass
    
    # Calculate weekly breakdown for chart
    weekly_actual_miles = [0] * 13
    for key, value in workout_data.items():
        if value.get('completed', False) and value.get('actual_miles'):
            try:
                # Parse key format: w1_d1 -> week 1
                week_num = int(key.split('_')[0][1:]) - 1  # w1 -> 0, w2 -> 1, etc.
                if 0 <= week_num < 13:
                    weekly_actual_miles[week_num] += float(value['actual_miles'])
            except (ValueError, IndexError):
                pass
    
    # Round weekly miles to 1 decimal place
    weekly_actual_miles = [round(miles, 1) for miles in weekly_actual_miles]
    
    return jsonify({
        'total_workouts': total_workouts,
        'completed_workouts': completed_workouts,
        'completion_percentage': round((completed_workouts / total_workouts * 100), 1) if total_workouts > 0 else 0,
        'total_planned_miles': total_planned_miles,
        'completed_miles': round(completed_miles, 1),
        'weekly_actual_miles': weekly_actual_miles  # NEW: Weekly breakdown for chart
    })

@app.route('/api/get_plan')
def get_plan():
    """Get the full training plan"""
    return jsonify(TRAINING_PLAN)

@app.route('/api/get_workouts')
def get_workouts():
    """Get all workout data from Firestore"""
    workout_data = load_workout_data()
    return jsonify(workout_data)

@app.route('/api/reset_plan', methods=['POST'])
def reset_plan():
    """Reset all workout data (for QA/testing)"""
    try:
        if USE_FIRESTORE:
            # Delete all documents in workouts collection
            workouts_ref = db.collection(WORKOUTS_COLLECTION)
            docs = workouts_ref.stream()
            deleted_count = 0
            for doc in docs:
                doc.reference.delete()
                deleted_count += 1
            return jsonify({
                'success': True,
                'message': f'Reset complete! Deleted {deleted_count} logged workouts.',
                'deleted_count': deleted_count
            })
        else:
            # Clear local storage
            global LOCAL_DATA
            LOCAL_DATA = {}
            return jsonify({
                'success': True,
                'message': 'Reset complete! All data cleared.',
                'deleted_count': 0
            })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

# ============================================================================
# STRAVA INTEGRATION ENDPOINTS
# ============================================================================

def get_valid_strava_token():
    """Get valid Strava access token, refresh if needed"""
    try:
        if not USE_FIRESTORE:
            return None
            
        token_doc = db.collection('strava_tokens').document('user_token').get()
        
        if not token_doc.exists:
            return None
        
        token_data = token_doc.to_dict()
        
        # Check if token is expired (expires_at is Unix timestamp)
        if datetime.now().timestamp() >= token_data.get('expires_at', 0):
            # Token expired, refresh it
            print("Strava token expired, refreshing...")
            refresh_data = {
                'client_id': STRAVA_CLIENT_ID,
                'client_secret': STRAVA_CLIENT_SECRET,
                'grant_type': 'refresh_token',
                'refresh_token': token_data['refresh_token']
            }
            
            response = requests.post(STRAVA_TOKEN_URL, data=refresh_data)
            if response.status_code in (400, 401):
                # Strava rejected the saved login (revoked or stale). Forget it so
                # the app shows "Connect Strava" instead of a false "connected".
                print(f"Strava refresh rejected ({response.status_code}): {response.text}")
                db.collection('strava_tokens').document('user_token').delete()
                return None
            response.raise_for_status()
            new_tokens = response.json()
            
            # Update stored tokens
            db.collection('strava_tokens').document('user_token').update({
                'access_token': new_tokens['access_token'],
                'refresh_token': new_tokens['refresh_token'],
                'expires_at': new_tokens['expires_at'],
                'updated_at': datetime.now().isoformat()
            })
            
            print("Strava token refreshed successfully")
            return new_tokens['access_token']
        
        return token_data['access_token']
    
    except Exception as e:
        print(f"Error getting Strava token: {e}")
        return None

@app.route('/api/strava/authorize')
def strava_authorize():
    """Redirect user to Strava authorization page"""
    if not STRAVA_CLIENT_ID:
        return jsonify({'error': 'Strava not configured. Please set STRAVA_CLIENT_ID in environment.'}), 500
    
    params = {
        'client_id': STRAVA_CLIENT_ID,
        'redirect_uri': STRAVA_REDIRECT_URI,
        'response_type': 'code',
        'scope': 'activity:read_all',
        'approval_prompt': 'auto'
    }
    auth_url = f"{STRAVA_AUTH_URL}?{urlencode(params)}"
    return jsonify({'auth_url': auth_url})

@app.route('/api/strava/callback')
def strava_callback():
    """Handle OAuth callback from Strava"""
    code = request.args.get('code')
    
    if not code:
        return '<html><body><h2>❌ Authorization failed</h2><p>No authorization code received.</p><button onclick="window.close()">Close</button></body></html>'
    
    try:
        # Exchange code for access token
        token_data = {
            'client_id': STRAVA_CLIENT_ID,
            'client_secret': STRAVA_CLIENT_SECRET,
            'code': code,
            'grant_type': 'authorization_code'
        }
        
        response = requests.post(STRAVA_TOKEN_URL, data=token_data)
        response.raise_for_status()
        tokens = response.json()
        
        # Store tokens in Firestore
        if USE_FIRESTORE:
            db.collection('strava_tokens').document('user_token').set({
                'access_token': tokens['access_token'],
                'refresh_token': tokens['refresh_token'],
                'expires_at': tokens['expires_at'],
                'athlete_id': tokens['athlete']['id'],
                'athlete_name': f"{tokens['athlete']['firstname']} {tokens['athlete']['lastname']}",
                'updated_at': datetime.now().isoformat()
            })
        
        # Success page that closes popup
        return '''
        <html>
        <head><title>Strava Authorization</title></head>
        <body style="font-family: Arial; text-align: center; padding: 50px;">
            <h2>✅ Strava Connected Successfully!</h2>
            <p>You can close this window now.</p>
            <script>
                window.opener.postMessage({type: 'strava_auth_success'}, '*');
                setTimeout(() => window.close(), 2000);
            </script>
        </body>
        </html>
        '''
    
    except Exception as e:
        print(f"Error exchanging code for token: {e}")
        return f'<html><body><h2>❌ Authorization Error</h2><p>{str(e)}</p><button onclick="window.close()">Close</button></body></html>'

@app.route('/api/strava/check_auth')
def strava_check_auth():
    """Check if user has authorized Strava"""
    try:
        if not USE_FIRESTORE:
            return jsonify({'authorized': False, 'message': 'Firestore not available'})
        
        token_doc = db.collection('strava_tokens').document('user_token').get()
        if not token_doc.exists:
            return jsonify({'authorized': False})
        token_data = token_doc.to_dict()
        # Only report "connected" if the saved login still works (refreshing it if needed)
        if not get_valid_strava_token():
            return jsonify({'authorized': False})
        return jsonify({
            'authorized': True,
            'athlete_name': token_data.get('athlete_name', 'Unknown')
        })
    except Exception as e:
        print(f"Error checking Strava auth: {e}")
        return jsonify({'authorized': False, 'error': str(e)})

NOTES_COLLECTION = os.getenv('NOTES_COLLECTION', 'strava_notes_2027')
NOTES_SYNC_DAYS = int(os.getenv('NOTES_SYNC_DAYS', '7'))
NOTES_MIN_INTERVAL_SEC = 300  # Strava rate limits: sync at most every 5 minutes

def _parse_feel(text):
    """Pull a 1-5 'Feel' score out of a note, e.g. 'Feel 3' or 'feel: 4'."""
    import re
    m = re.search(r'\bfeel\s*[:=-]?\s*([1-5])\b', text or '', re.IGNORECASE)
    return int(m.group(1)) if m else None

def _load_notes():
    notes = {}
    for doc in db.collection(NOTES_COLLECTION).stream():
        if doc.id == '_meta':
            continue
        d = doc.to_dict()
        notes.setdefault(d['date'], []).append(d)
    return notes

@app.route('/api/strava/notes')
def strava_notes():
    """Sync Strava Private Notes for the last few days, then return all saved notes by date.

    Strava is the source of truth: whatever the private note says now replaces
    the saved copy, so notes added or edited later in the day come through.
    """
    if not USE_FIRESTORE:
        return jsonify({'notes': {}, 'synced': False})
    synced = False
    try:
        meta_ref = db.collection(NOTES_COLLECTION).document('_meta')
        meta = meta_ref.get()
        last = meta.to_dict().get('last_sync', 0) if meta.exists else 0
        force = request.args.get('force') == '1'
        if force or datetime.now().timestamp() - last > NOTES_MIN_INTERVAL_SEC:
            token = get_valid_strava_token()
            if token:
                headers = {'Authorization': f'Bearer {token}'}
                after = int(datetime.now().timestamp()) - NOTES_SYNC_DAYS * 86400
                r = requests.get(f'{STRAVA_API_BASE}/athlete/activities', headers=headers,
                                 params={'after': after, 'per_page': 50})
                r.raise_for_status()
                for a in r.json():
                    # Private notes only come back on the full activity
                    d = requests.get(f"{STRAVA_API_BASE}/activities/{a['id']}", headers=headers)
                    if d.status_code != 200:
                        continue
                    act = d.json()
                    note = (act.get('private_note') or '').strip()
                    ref = db.collection(NOTES_COLLECTION).document(str(a['id']))
                    if note:
                        ref.set({
                            'activity_id': a['id'],
                            'date': a['start_date_local'][:10],
                            'name': a.get('name', ''),
                            'type': a.get('sport_type') or a.get('type', ''),
                            'note': note,
                            'feel': _parse_feel(note),
                            'synced_at': datetime.now().isoformat(),
                        })
                    else:
                        ref.delete()  # note was cleared in Strava
                meta_ref.set({'last_sync': datetime.now().timestamp()})
                synced = True
        return jsonify({'notes': _load_notes(), 'synced': synced})
    except Exception as e:
        print(f"Error syncing Strava notes: {e}")
        try:
            return jsonify({'notes': _load_notes(), 'synced': False, 'error': str(e)})
        except Exception:
            return jsonify({'notes': {}, 'synced': False, 'error': str(e)})

# ---------------------------------------------------------------------------
# Coach access: read-only view of notes and logs for Claude, using a key.
# Only a SHA-256 hash of the key is in this repo. To revoke, change the hash
# (or set COACH_KEY_SHA256 on Cloud Run to override it).
# ---------------------------------------------------------------------------
import hashlib, hmac
COACH_KEY_SHA256 = os.getenv('COACH_KEY_SHA256', 'fd30e4ccd3b168479f22026d189c80b6d057296b5f3364fcbef066531cecefff')

@app.route('/api/coach/notes')
def coach_notes():
    key = request.args.get('key', '')
    if not key or not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), COACH_KEY_SHA256):
        return jsonify({'error': 'Not authorized'}), 401
    # Pull the latest private notes from Strava first
    with app.test_request_context('/api/strava/notes?force=1'):
        notes = strava_notes().get_json().get('notes', {})
    logs = {}
    for key_, v in load_workout_data().items():
        logs[key_] = {k: v.get(k) for k in ('completed', 'actual_miles', 'actual_pace', 'duration', 'notes',
                                            'modified_workout', 'modified_miles', 'modification_reason') if v.get(k)}
    lines = []
    for date in sorted(notes):
        for n in notes[date]:
            feel = f" | Feel {n['feel']}/5" if n.get('feel') else ''
            lines.append(f"{date} | {n.get('type','')} | {n.get('name','')}{feel} | {n['note']}")
    return jsonify({'private_notes_text': '\n'.join(lines), 'private_notes': notes, 'app_logs': logs})

@app.route('/api/strava/activities/<date>')
def get_strava_activities(date):
    """Get Strava activities for a specific date (YYYY-MM-DD)"""
    token = get_valid_strava_token()
    
    if not token:
        return jsonify({'error': 'Not authorized with Strava. Please connect your Strava account first.'}), 401
    
    try:
        # Parse date
        # Use the runner's local day (Eastern), not the server's UTC day,
        # so evening runs land on the right date
        target_date = datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=LOCAL_TZ)
        
        # Get start and end of day (Unix timestamps)
        start_of_day = target_date.replace(hour=0, minute=0, second=0)
        end_of_day = target_date.replace(hour=23, minute=59, second=59)
        
        # Fetch activities from Strava
        headers = {'Authorization': f'Bearer {token}'}
        params = {
            'after': int(start_of_day.timestamp()),
            'before': int(end_of_day.timestamp()),
            'per_page': 20
        }
        
        response = requests.get(
            f'{STRAVA_API_BASE}/athlete/activities',
            headers=headers,
            params=params
        )
        response.raise_for_status()
        activities = response.json()
        
        # Filter to only runs
        runs = [a for a in activities if a['type'] in ['Run', 'VirtualRun']]
        
        # Format for frontend
        formatted_runs = []
        for run in runs:
            distance_miles = run['distance'] / 1609.34
            moving_time_seconds = run['moving_time']
            
            # Calculate pace
            if distance_miles > 0:
                pace_minutes_per_mile = (moving_time_seconds / 60) / distance_miles
                pace_min = int(pace_minutes_per_mile)
                pace_sec = int((pace_minutes_per_mile - pace_min) * 60)
                pace_str = f"{pace_min}:{pace_sec:02d} min/mi"
            else:
                pace_str = "N/A"
            
            # Format duration
            hours = moving_time_seconds // 3600
            minutes = (moving_time_seconds % 3600) // 60
            seconds = moving_time_seconds % 60
            if hours > 0:
                duration_str = f"{hours}:{minutes:02d}:{seconds:02d}"
            else:
                duration_str = f"{minutes}:{seconds:02d}"
            
            formatted_runs.append({
                'id': run['id'],
                'name': run['name'],
                'distance': round(distance_miles, 2),
                'duration': duration_str,
                'pace': pace_str,
                'moving_time': moving_time_seconds,
                'elapsed_time': run['elapsed_time'],
                'total_elevation_gain': round(run['total_elevation_gain'] * 3.28084, 0),
                'start_date': run['start_date'],
                'average_heartrate': run.get('average_heartrate'),
                'max_heartrate': run.get('max_heartrate')
            })
        
        return jsonify({'runs': formatted_runs, 'count': len(formatted_runs)})
    
    except Exception as e:
        print(f"Error fetching Strava activities: {e}")
        return jsonify({'error': f'Failed to fetch activities: {str(e)}'}), 500


if __name__ == '__main__':
    # For Google Cloud Run
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)
