"""
Central configuration for the LinkedIn auto-apply bot.
Edit values here to change search behavior — no need to touch the bot code.
"""

# ---------- Search settings ----------
SEARCH_KEYWORDS = "Python Developer Fresher"
LOCATION = "India"

# Experience level filter (LinkedIn URL param `f_E`)
#   1 = Internship
#   2 = Entry level
#   3 = Associate
#   4 = Mid-Senior
#   5 = Director
#   6 = Executive
EXPERIENCE_LEVELS = "1,2"

# Only show "Easy Apply" jobs (we can only auto-apply to these).
EASY_APPLY_ONLY = True

# Date posted filter (`f_TPR`)
#   r86400   = Past 24 hours
#   r604800  = Past week
#   r2592000 = Past month
#   ""       = Any time
DATE_POSTED = "r604800"

# ---------- Bot behavior ----------
MAX_APPLICATIONS_PER_RUN = 25      # Hard stop to stay under LinkedIn's daily limits
MAX_PAGES_TO_SCAN = 10             # Job listings are paginated (25 per page)
HEADLESS = False                   # Keep False so you can watch / intervene if needed
PAGE_LOAD_TIMEOUT = 60             # Seconds — LinkedIn pages are heavy
SHORT_WAIT = 2                     # Seconds (between small actions)
LONG_WAIT = 5                      # Seconds (after navigation)

# ---------- Easy Apply form defaults ----------
# These are used to auto-fill common questions (years of experience, etc.).
# Tune them to match your real profile.
DEFAULT_ANSWERS = {
    "years_of_experience": "0",    # Fresher
    "phone_number": "7993618615",  # CHANGE to your real phone number
    "salary_expectation": "400000",
    "notice_period": "0",
    "willing_to_relocate": "Yes",
    "default_text": "0",           # Fallback for any unknown numeric question
}

# ---------- Files ----------
APPLIED_JOBS_CSV = "applied_jobs.csv"
LOG_FILE = "bot.log"

# ---------- Chrome ----------
# Leave as None to auto-detect your installed Chrome major version.
# Override only if auto-detect fails (e.g. set to 147 if your Chrome is 147.x.x.x).
CHROME_MAJOR_VERSION: int | None = None

# Persistent Chrome profile folder. Login state (cookies, session) is stored
# here, so after you log in ONCE you stay logged in on every future run —
# no more credential typing or CAPTCHA solving.
CHROME_PROFILE_DIR = "chrome_profile"

