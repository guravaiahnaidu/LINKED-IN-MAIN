# LinkedIn Auto-Apply Bot (Java Developer Fresher)

Opens Chrome, logs into LinkedIn, searches for **Java Developer Fresher** jobs
filtered to **Internship + Entry level**, and submits **Easy Apply** applications
one by one. Skips duplicates across runs.

---

## 1. Prerequisites

- **Python 3.10+** (you already have 3.10.11 ✓)
- **Google Chrome** installed (any recent version)
- A LinkedIn account

## 2. One-time setup

Open PowerShell in the project folder (`c:\Users\dhanu\Desktop\AUTOMATION`) and run:

```powershell
# 1. (Recommended) create a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create your .env file from the template
copy .env.example .env
```

Then **open `.env` in Notepad** and replace:

```
LINKEDIN_EMAIL=your_email@example.com
LINKEDIN_PASSWORD=your_password_here
```

with your real LinkedIn email and password.

## 3. Tune your search (optional)

Open `config.py` and edit any of these:

| Setting | What it controls |
|---|---|
| `SEARCH_KEYWORDS` | Keyword to search (default: `"Java Developer Fresher"`) |
| `LOCATION` | Location (default: `"India"`) |
| `EXPERIENCE_LEVELS` | `"1,2"` = Internship + Entry level (freshers) |
| `MAX_APPLICATIONS_PER_RUN` | Daily safety cap (default: `25`) |
| `DATE_POSTED` | `r604800` = past week, `r86400` = past 24h, `""` = anytime |
| `DEFAULT_ANSWERS.phone_number` | **CHANGE this to your real phone number** |
| `DEFAULT_ANSWERS.salary_expectation` | Your expected salary (INR) |

## 4. Run it

```powershell
python main.py
```

A Chrome window will open and you'll see it:

1. Log into LinkedIn (if a CAPTCHA / OTP appears, **solve it manually** — the bot waits up to 90 s).
2. Open the jobs search page with your filters applied.
3. Click each Easy Apply job, fill the form using your defaults, and submit.
4. Print progress in the terminal AND save it to `bot.log` and `applied_jobs.csv`.

You can stop anytime with `Ctrl+C`. On the next run it will **skip jobs already applied**.

## 5. Files generated

| File | Purpose |
|---|---|
| `applied_jobs.csv` | History of every job attempted (timestamp, id, title, company, status) |
| `bot.log` | Detailed log of the run (useful if something fails) |

## 6. Troubleshooting

- **"chromedriver version mismatch"** → just rerun, `undetected-chromedriver` auto-downloads the right version.
- **Login stuck on CAPTCHA** → solve it in the open Chrome window; the bot will continue.
- **Jobs that need extra questions** (file uploads, custom essays) are auto-skipped and logged as `skipped`. Apply to those manually later.
- **LinkedIn rate-limit warning** → lower `MAX_APPLICATIONS_PER_RUN` to 10–15 and run only once a day.

## 7. Security note

Your password lives only in the local `.env` file. Never commit it to git or share it.
The `.env` file is intentionally **not** added to git tracking by this project.
