"""
LinkedIn Auto-Apply Bot
-----------------------
Logs into LinkedIn, searches for jobs matching the configured keyword/filters,
and submits Easy Apply applications one by one.

Designed to be defensive: a failure on a single job does NOT abort the run.
"""

from __future__ import annotations

import csv
import logging
import os
import random
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus

import undetected_chromedriver as uc
from dotenv import load_dotenv
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

import config

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("linkedin-bot")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
@dataclass
class JobCard:
    job_id: str
    title: str
    company: str


def human_pause(min_s: float = 0.8, max_s: float = 2.0) -> None:
    """Random small delay to look more human and avoid rate limits."""
    time.sleep(random.uniform(min_s, max_s))


def _detect_chrome_major_version() -> Optional[int]:
    """
    Find the installed Chrome major version on Windows.
    Tries: 1) Windows registry, 2) running chrome.exe --version on common paths.
    Returns None if Chrome cannot be found.
    """
    # 1) Registry (most reliable)
    try:
        import winreg  # Windows-only stdlib module

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Google\Chrome\BLBeacon") as key:
                    version, _ = winreg.QueryValueEx(key, "version")
                    major = int(str(version).split(".")[0])
                    return major
            except OSError:
                continue
    except ImportError:
        pass  # not on Windows

    # 2) Fallback: ask chrome.exe directly
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for chrome_path in candidates:
        if not os.path.isfile(chrome_path):
            continue
        try:
            # Reading the version from the file resource is more reliable than --version
            # (Chrome on Windows ignores --version and just launches a window).
            ps_cmd = (
                f"(Get-Item '{chrome_path}').VersionInfo.ProductVersion"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=10,
            )
            match = re.search(r"(\d+)\.\d+\.\d+\.\d+", result.stdout)
            if match:
                return int(match.group(1))
        except (subprocess.SubprocessError, OSError):
            continue
    return None


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class LinkedInBot:
    BASE_URL = "https://www.linkedin.com"
    LOGIN_URL = f"{BASE_URL}/login"

    def __init__(self) -> None:
        load_dotenv()
        self.email = os.getenv("LINKEDIN_EMAIL")
        self.password = os.getenv("LINKEDIN_PASSWORD")
        if not self.email or not self.password:
            raise RuntimeError(
                "Missing LINKEDIN_EMAIL / LINKEDIN_PASSWORD in .env file. "
                "Copy .env.example to .env and fill them in."
            )

        self.driver = self._build_driver()
        self.wait = WebDriverWait(self.driver, config.PAGE_LOAD_TIMEOUT)
        self.applied_ids = self._load_applied_ids()
        self.applied_this_run = 0

    # ------------------------------------------------------------------
    # Driver / persistence
    # ------------------------------------------------------------------
    def _build_driver(self) -> uc.Chrome:
        options = uc.ChromeOptions()
        if config.HEADLESS:
            options.add_argument("--headless=new")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")

        # CRITICAL: 'eager' = consider page loaded once DOMContentLoaded fires
        # (don't wait for late XHRs / ads / trackers). LinkedIn never truly
        # "finishes" loading otherwise.
        options.page_load_strategy = "eager"

        # Persistent profile keeps you logged in across runs.
        profile_path = Path(config.CHROME_PROFILE_DIR).resolve()
        profile_path.mkdir(parents=True, exist_ok=True)
        options.add_argument(f"--user-data-dir={profile_path}")
        log.info("Using Chrome profile: %s", profile_path)

        version_main = config.CHROME_MAJOR_VERSION or _detect_chrome_major_version()
        if version_main:
            log.info("Using Chrome major version %d for driver match.", version_main)
        else:
            log.warning("Could not detect Chrome version; letting driver pick latest.")

        driver = uc.Chrome(options=options, version_main=version_main)
        driver.set_page_load_timeout(config.PAGE_LOAD_TIMEOUT)
        try:
            driver.maximize_window()
        except Exception:  # noqa: BLE001
            pass
        return driver

    def _safe_get(self, url: str) -> None:
        """
        Navigate to a URL without crashing if LinkedIn's page never settles.
        On timeout, send window.stop() (like clicking the browser's Stop button)
        and continue with whatever has loaded so far.
        """
        try:
            self.driver.get(url)
        except TimeoutException:
            log.warning("    [slow page] forcing stop on: %s", url)
            try:
                self.driver.execute_script("window.stop();")
            except Exception:  # noqa: BLE001
                pass

    def _load_applied_ids(self) -> set[str]:
        path = Path(config.APPLIED_JOBS_CSV)
        if not path.exists():
            return set()
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            return {row["job_id"] for row in reader if row.get("job_id")}

    def _record_applied(self, job: JobCard, status: str) -> None:
        path = Path(config.APPLIED_JOBS_CSV)
        new_file = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["timestamp", "job_id", "title", "company", "status"])
            writer.writerow(
                [time.strftime("%Y-%m-%d %H:%M:%S"), job.job_id, job.title, job.company, status]
            )
        if status == "applied":
            self.applied_ids.add(job.job_id)
            self.applied_this_run += 1

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    LOGGED_OUT_FRAGMENTS = (
        "/login",
        "/uas/login",
        "/authwall",
        "/signup",
        "/checkpoint/lg/",  # login-specific checkpoint
        "/check/manage",    # add-phone interstitial — still logged out for our purposes
    )

    LOGGED_IN_FRAGMENTS = (
        "/feed",
        "/jobs",
        "/mynetwork",
        "/messaging",
        "/notifications",
        "/in/",
    )

    def _is_logged_in(self) -> bool:
        """
        Robust login check: URL is the source of truth. If we're on linkedin.com
        and NOT on a login/auth page, consider us logged in.
        """
        try:
            url = self.driver.current_url or ""
        except Exception:  # noqa: BLE001
            return False
        if "linkedin.com" not in url:
            return False
        if any(frag in url for frag in self.LOGGED_OUT_FRAGMENTS):
            return False
        # Strong positive signal
        if any(frag in url for frag in self.LOGGED_IN_FRAGMENTS):
            return True
        # Fallback: any other linkedin.com page that isn't login → try element check
        for selector in (
            "header.global-nav",
            "nav.global-nav",
            "#global-nav",
            "input[placeholder*='Search']",
            "[data-test-global-nav-link]",
        ):
            try:
                if self.driver.find_elements(By.CSS_SELECTOR, selector):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def login(self) -> None:
        log.info("Opening LinkedIn feed (will redirect to login if needed)...")
        try:
            self._safe_get(f"{self.BASE_URL}/feed/")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "Could not open LinkedIn. Is your internet OK and Chrome window still open?"
            ) from exc
        human_pause(2, 4)

        if self._is_logged_in():
            log.info("Already logged in (cached session). Skipping login.")
            return

        log.info("Not logged in — going to login page...")
        self._safe_get(self.LOGIN_URL)
        human_pause(2, 3)

        try:
            email_field = self.wait.until(EC.presence_of_element_located((By.ID, "username")))
            email_field.clear()
            email_field.send_keys(self.email)

            pwd_field = self.driver.find_element(By.ID, "password")
            pwd_field.clear()
            pwd_field.send_keys(self.password)

            human_pause(1, 2)
            pwd_field.send_keys(Keys.RETURN)
            log.info("Submitted credentials. Waiting for LinkedIn to authenticate...")
        except TimeoutException:
            log.warning(
                "Login form did not appear in %d s. Will keep waiting in case you "
                "are mid-redirect or being shown a checkpoint.",
                config.PAGE_LOAD_TIMEOUT,
            )

        # Wait up to 3 minutes — long enough for you to solve any CAPTCHA / 2FA.
        log.info("=" * 60)
        log.info("If you see a CAPTCHA, OTP, or 'verify' screen in Chrome,")
        log.info("solve it MANUALLY now. The bot will continue automatically.")
        log.info("(Waiting up to 3 minutes...)")
        log.info("=" * 60)

        deadline = time.time() + 180
        last_logged_url = ""
        while time.time() < deadline:
            try:
                current_url = self.driver.current_url or ""
                if current_url != last_logged_url:
                    log.info("    [waiting] current URL: %s", current_url)
                    last_logged_url = current_url

                if self._is_logged_in():
                    log.info("Logged in successfully. URL: %s", current_url)
                    human_pause(2, 4)
                    return
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).lower()
                if "no such window" in msg or "target window already closed" in msg:
                    raise RuntimeError(
                        "Chrome window was closed before login completed. "
                        "Just rerun `python main.py` — the window must stay open "
                        "until the bot says 'Logged in successfully.'"
                    ) from exc
            time.sleep(2)

        # Final fallback: log the page state so we know what to fix next time.
        try:
            final_url = self.driver.current_url
        except Exception:  # noqa: BLE001
            final_url = "<unavailable>"
        raise RuntimeError(
            f"Login did not complete within 3 minutes. Last URL: {final_url}. "
            "If you can see your LinkedIn home feed, the bot's detector is wrong — "
            "tell the developer the URL above."
        )

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    def _build_search_url(self, page: int = 0) -> str:
        params = [
            f"keywords={quote_plus(config.SEARCH_KEYWORDS)}",
            f"location={quote_plus(config.LOCATION)}",
            f"f_E={config.EXPERIENCE_LEVELS}",
        ]
        if config.EASY_APPLY_ONLY:
            params.append("f_AL=true")
        if config.DATE_POSTED:
            params.append(f"f_TPR={config.DATE_POSTED}")
        if page > 0:
            params.append(f"start={page * 25}")
        return f"{self.BASE_URL}/jobs/search/?{'&'.join(params)}"

    def _get_job_cards(self) -> list[JobCard]:
        """Scroll through the job list panel and collect every visible job card."""
        try:
            self.wait.until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "div.scaffold-layout__list, div.jobs-search-results-list")
                )
            )
        except TimeoutException:
            log.warning("Job list container did not appear.")
            return []

        # Scroll inside the left-hand list panel to trigger lazy loading.
        try:
            scrollable = self.driver.find_element(
                By.CSS_SELECTOR, "div.scaffold-layout__list > div, div.jobs-search-results-list"
            )
            for _ in range(8):
                self.driver.execute_script(
                    "arguments[0].scrollTop = arguments[0].scrollTop + 600;", scrollable
                )
                time.sleep(0.4)
        except NoSuchElementException:
            pass

        cards: list[JobCard] = []
        seen_ids: set[str] = set()  # dedupe — LinkedIn renders nested elements per job
        elements = self.driver.find_elements(
            By.CSS_SELECTOR, "li[data-occludable-job-id], div.job-card-container"
        )
        for el in elements:
            try:
                job_id = el.get_attribute("data-occludable-job-id") or el.get_attribute(
                    "data-job-id"
                )
                if not job_id:
                    try:
                        link = el.find_element(By.CSS_SELECTOR, "a[href*='/jobs/view/']")
                        href = link.get_attribute("href") or ""
                        if "/jobs/view/" in href:
                            job_id = href.split("/jobs/view/")[1].split("/")[0].split("?")[0]
                    except NoSuchElementException:
                        pass
                if not job_id or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                title = "Unknown"
                for sel in (
                    "a.job-card-container__link span[aria-hidden='true']",
                    "a.job-card-list__title span[aria-hidden='true']",
                    "a.job-card-container__link",
                    "a.job-card-list__title",
                ):
                    try:
                        elem = el.find_element(By.CSS_SELECTOR, sel)
                        text = elem.text.strip()
                        if text:
                            # Strip duplicated title + " with verification" suffix that LinkedIn shows
                            title = text.split("\n")[0].strip()
                            break
                    except NoSuchElementException:
                        continue

                company = "Unknown"
                for sel in (
                    "span.job-card-container__primary-description",
                    "div.artdeco-entity-lockup__subtitle",
                    "div.artdeco-entity-lockup__subtitle span",
                    ".job-card-container__company-name",
                ):
                    try:
                        elem = el.find_element(By.CSS_SELECTOR, sel)
                        text = elem.text.strip()
                        if text:
                            company = text.split("\n")[0].strip()
                            break
                    except NoSuchElementException:
                        continue

                cards.append(JobCard(job_id=job_id, title=title, company=company))
            except StaleElementReferenceException:
                continue
        return cards

    # ------------------------------------------------------------------
    # Apply flow
    # ------------------------------------------------------------------
    def _open_job(self, job: JobCard) -> bool:
        url = f"{self.BASE_URL}/jobs/view/{job.job_id}/"
        self._safe_get(url)
        human_pause(2, 3)
        try:
            self.wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "div.jobs-details, main"))
            )
            return True
        except TimeoutException:
            return False

    # XPath: find ANY clickable element (button, a, role=button) whose aria-label
    # OR visible descendant text contains "easy apply" (case-insensitive).
    # LinkedIn 2026 sometimes renders Easy Apply as <a> not <button>, so we
    # must check both.
    _UPPER_AZ = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    _LOWER_AZ = "abcdefghijklmnopqrstuvwxyz"
    EASY_APPLY_XPATH = (
        "//*[(self::button or self::a or @role='button') and ("
        f"  contains(translate(normalize-space(@aria-label), '{_UPPER_AZ}', '{_LOWER_AZ}'), 'easy apply')"
        f"  or contains(translate(normalize-space(.), '{_UPPER_AZ}', '{_LOWER_AZ}'), 'easy apply')"
        ")]"
    )

    # Match ANY visible LinkedIn dialog (LinkedIn obfuscates class names so we
    # rely on stable ARIA attributes).
    MODAL_SELECTORS = (
        "div[role='dialog'][aria-modal='true'], "
        "div[role='dialog'][aria-labelledby], "
        "div[role='dialog'][aria-label], "
        "div.jobs-easy-apply-modal, "
        "div.artdeco-modal, "
        "dialog[open]"
    )

    # Phrases that appear ONLY when the Easy Apply form is open.
    FORM_TEXT_MARKERS = (
        "submit application",
        "review your application",
        "save this application",
        "phone country code",
        "your job application has been submitted",
        "your application was sent",
    )

    # Buttons that prove a form is open and walkable.
    FORM_BUTTON_LABELS = ("next", "continue", "review", "submit application")

    def _form_buttons_present(self) -> bool:
        """True if any Next / Continue / Review / Submit button is visible."""
        try:
            buttons = self.driver.find_elements(By.TAG_NAME, "button")
        except Exception:  # noqa: BLE001
            return False
        for btn in buttons:
            try:
                if not btn.is_displayed() or not btn.is_enabled():
                    continue
                text = (btn.text or "").strip().lower()
                aria = (btn.get_attribute("aria-label") or "").strip().lower()
                blob = f"{text} {aria}"
                if "easy apply" in blob:  # not a form-nav button, ignore
                    continue
                if any(label in blob for label in self.FORM_BUTTON_LABELS):
                    return True
            except StaleElementReferenceException:
                continue
        return False

    def _modal_present(self) -> bool:
        """
        True if the Easy Apply form is open. Uses 4 independent strategies
        so it works even when LinkedIn changes their DOM.
        """
        # 1. Standard ARIA dialog selectors
        try:
            if self.driver.find_elements(By.CSS_SELECTOR, self.MODAL_SELECTORS):
                return True
        except Exception:  # noqa: BLE001
            pass

        # 2. Form-nav buttons (Next / Submit application / Review)
        if self._form_buttons_present():
            return True

        # 3. Body text contains a phrase only seen inside the form
        try:
            body_text = (self.driver.find_element(By.TAG_NAME, "body").text or "").lower()
            if any(marker in body_text for marker in self.FORM_TEXT_MARKERS):
                return True
        except Exception:  # noqa: BLE001
            pass

        # 4. An iframe just appeared (LinkedIn sometimes renders the form here)
        try:
            for frame in self.driver.find_elements(By.TAG_NAME, "iframe"):
                src = (frame.get_attribute("src") or "").lower()
                title = (frame.get_attribute("title") or "").lower()
                if "apply" in src or "apply" in title:
                    return True
        except Exception:  # noqa: BLE001
            pass

        return False

    def _click_easy_apply(self) -> bool:
        """Click the Easy Apply element and confirm the modal opened."""
        # Wait up to 15s for the button (LinkedIn lazy-loads the apply card).
        end = time.time() + 15
        btn = None
        while time.time() < end:
            btn = self._find_easy_apply_button()
            if btn is not None:
                break
            time.sleep(0.5)

        if btn is None:
            self._debug_dump("no_easy_apply_button")
            return False

        click_methods = [
            ("ActionChains", self._click_action_chains),
            ("native", self._click_native),
            ("javascript", self._click_javascript),
        ]
        for name, method in click_methods:
            try:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'});", btn
                )
                human_pause(0.5, 0.9)
                method(btn)
                # Poll for the form to open — up to 10 s.
                form_deadline = time.time() + 10
                while time.time() < form_deadline:
                    if self._modal_present():
                        log.info("    -> Easy Apply form opened (click via %s)", name)
                        human_pause(0.8, 1.5)
                        return True
                    time.sleep(0.3)
                log.info(
                    "    [click via %s] no form detected; trying next method...", name
                )
                btn = self._find_easy_apply_button() or btn
            except StaleElementReferenceException:
                btn = self._find_easy_apply_button() or btn
            except Exception as exc:  # noqa: BLE001
                log.info("    [click via %s] %s; trying next", name, exc.__class__.__name__)
                btn = self._find_easy_apply_button() or btn

        self._debug_dump("easy_apply_click_failed")
        return False

    # ----- click strategies -----
    def _click_action_chains(self, el) -> None:
        """Real mouse simulation — most realistic, triggers all event handlers."""
        ActionChains(self.driver).move_to_element(el).pause(0.2).click(el).perform()

    def _click_native(self, el) -> None:
        el.click()

    def _click_javascript(self, el) -> None:
        self.driver.execute_script("arguments[0].click();", el)

    def _find_easy_apply_button(self):
        """Return the first Easy Apply element (button/a/role=button), or None."""
        try:
            candidates = self.driver.find_elements(By.XPATH, self.EASY_APPLY_XPATH)
        except Exception:  # noqa: BLE001
            candidates = []

        if not candidates:
            # CSS fallbacks across <button>, <a>, [role=button]
            candidates = self.driver.find_elements(
                By.CSS_SELECTOR,
                "button.jobs-apply-button, "
                "a.jobs-apply-button, "
                "[data-control-name*='easy_apply'], "
                "button[aria-label*='Easy Apply' i], "
                "a[aria-label*='Easy Apply' i]",
            )

        # Filter out elements that are clearly OUTSIDE the apply card
        # (e.g. an "Apply" link in the footer for accessibility).
        # The real button has 'apply' in its class, aria-label, or sits inside the top card.
        for el in candidates:
            try:
                if not el.is_enabled():
                    continue
                aria = (el.get_attribute("aria-label") or "").lower()
                if "easy apply" in aria:
                    return el
            except StaleElementReferenceException:
                continue

        # Second pass: any candidate (text-only match), even if aria-label is missing.
        for el in candidates:
            try:
                if el.is_enabled():
                    return el
            except StaleElementReferenceException:
                continue
        return candidates[0] if candidates else None

    def _debug_dump(self, tag: str) -> None:
        """
        Save a screenshot + dump every element that mentions 'apply' anywhere
        (text, aria-label, class). Lets us see exactly what LinkedIn is rendering.
        Capped at 3 dumps per run.
        """
        if not hasattr(self, "_debug_count"):
            self._debug_count = 0
        if self._debug_count >= 3:
            return
        self._debug_count += 1
        try:
            ts = time.strftime("%H%M%S")
            shot = f"debug_{tag}_{ts}.png"
            self.driver.save_screenshot(shot)
            log.info("    [DEBUG] saved screenshot: %s", shot)

            # Find every element whose text/aria-label/class contains 'apply'
            apply_xpath = (
                "//*[contains(translate(., 'APLY', 'aply'), 'apply') "
                "or contains(translate(@aria-label, 'APLY', 'aply'), 'apply') "
                "or contains(translate(@class, 'APLY', 'aply'), 'apply')]"
            )
            elements = self.driver.find_elements(By.XPATH, apply_xpath)
            log.info("    [DEBUG] elements mentioning 'apply' on page: %d", len(elements))

            shown = 0
            for el in elements:
                if shown >= 25:
                    break
                try:
                    tag_name = el.tag_name
                    aria = (el.get_attribute("aria-label") or "").strip()[:80]
                    cls = (el.get_attribute("class") or "").strip()[:60]
                    role = (el.get_attribute("role") or "").strip()
                    txt = (el.text or "").strip().replace("\n", " | ")[:80]
                    visible = el.is_displayed()
                    # Only show element if it actually mentions 'apply' itself
                    # (XPath . returns descendant text too, which is noisy).
                    if not any("apply" in s.lower() for s in (txt, aria, cls)):
                        continue
                    log.info(
                        "    [DEBUG]  <%s role=%r vis=%s> aria=%r text=%r class=%r",
                        tag_name, role, visible, aria, txt, cls,
                    )
                    shown += 1
                except Exception:  # noqa: BLE001
                    continue
            if shown == 0:
                log.info("    [DEBUG] (no element textually matched 'apply' on this page)")
        except Exception as exc:  # noqa: BLE001
            log.info("    [DEBUG] dump failed: %s", exc)

    def _fill_easy_apply_form(self) -> str:
        """
        Walk the (possibly multi-step) Easy Apply modal:
          fill visible fields -> click Next/Continue -> repeat -> Review -> Submit.
        Returns one of: 'submitted', 'skipped' (manual input needed), 'error'.
        """
        # Always reset to the main document at the end so iframe state doesn't
        # leak across jobs.
        try:
            return self._do_fill_easy_apply_form()
        finally:
            try:
                self.driver.switch_to.default_content()
            except Exception:  # noqa: BLE001
                pass

    def _do_fill_easy_apply_form(self) -> str:
        max_steps = 10
        for step in range(max_steps):
            log.info("    [form step %d] filling fields...", step + 1)
            human_pause(0.6, 1.2)
            self._fill_visible_inputs()
            human_pause(0.4, 0.8)

            # ORDER MATTERS: 'submit application' must be tested before 'submit'
            # (otherwise we'd match the same button twice). 'review' goes
            # before 'next' because some forms show both temporarily.
            if self._click_button_by_label(["submit application"]):
                log.info("    [form step %d] clicked Submit application", step + 1)
                if self._wait_for_submission_success():
                    self._dismiss_post_apply_modal()
                    return "submitted"
                # No success indicator — assume submitted anyway if modal closed
                if not self._modal_present():
                    return "submitted"
                log.info("    [form step %d] modal still open after Submit; trying again", step + 1)
                continue

            if self._click_button_by_label(["review your application", "review"]):
                log.info("    [form step %d] clicked Review", step + 1)
                continue

            if self._click_button_by_label(["next", "continue"]):
                log.info("    [form step %d] clicked Next/Continue", step + 1)
                continue

            # No actionable button found -> form needs manual input we can't supply
            log.info(
                "    [form step %d] no Next/Review/Submit button. "
                "Form likely needs manual input. Skipping.", step + 1,
            )
            self._close_modal(discard=True)
            return "skipped"

        log.warning("    Hit max form steps without submitting.")
        self._close_modal(discard=True)
        return "skipped"

    def _wait_for_submission_success(self) -> bool:
        """
        After clicking Submit, LinkedIn shows a confirmation: an inline
        "Application sent" heading, a 'Done' button, or just closes the modal.
        Wait up to 8 s for any of these.
        """
        deadline = time.time() + 8
        success_phrases = (
            "application sent", "your application was sent",
            "applied", "done",
        )
        while time.time() < deadline:
            try:
                # Look for confirmation text anywhere in the modal/toast.
                page_text = (self.driver.find_element(By.TAG_NAME, "body").text or "").lower()
                if any(p in page_text for p in success_phrases):
                    return True
                # Or the modal closed entirely.
                if not self._modal_present():
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)
        return False

    def _get_form_root(self):
        """
        Return the element to scope form walking inside.
        First switches into any apply iframe; then prefers the dialog whose
        labels/headings/buttons identify it as the Easy Apply modal (LinkedIn
        often renders OTHER dialogs at the same time — e.g. a Premium upsell
        — and we must not scope to those). Falls back to <body>.
        """
        # If LinkedIn rendered the form in an iframe, switch into it.
        try:
            for frame in self.driver.find_elements(By.TAG_NAME, "iframe"):
                src = (frame.get_attribute("src") or "").lower()
                title = (frame.get_attribute("title") or "").lower()
                if "apply" in src or "apply" in title:
                    self.driver.switch_to.frame(frame)
                    log.info("    [form] switched into apply iframe")
                    break
        except Exception:  # noqa: BLE001
            pass

        modals = self.driver.find_elements(By.CSS_SELECTOR, self.MODAL_SELECTORS)
        visible_modals = []
        for m in modals:
            try:
                if m.is_displayed():
                    visible_modals.append(m)
            except StaleElementReferenceException:
                continue

        if visible_modals:
            best = max(visible_modals, key=self._score_apply_modal)
            return best

        try:
            return self.driver.find_element(By.TAG_NAME, "body")
        except NoSuchElementException:
            return None

    def _score_apply_modal(self, modal) -> int:
        """Higher score = more likely the Easy Apply form modal."""
        try:
            aria_label = (modal.get_attribute("aria-label") or "").lower()
            labelled_id = (modal.get_attribute("aria-labelledby") or "").strip()
            label_txt = ""
            if labelled_id:
                first_id = labelled_id.split()[0]
                try:
                    el = self.driver.find_element(By.ID, first_id)
                    label_txt = (el.text or "").lower()
                except Exception:  # noqa: BLE001
                    pass
            heading_txt = ""
            try:
                h = modal.find_element(By.CSS_SELECTOR, "h1, h2, h3")
                heading_txt = (h.text or "").lower()
            except Exception:  # noqa: BLE001
                pass
            blob = " ".join([aria_label, label_txt, heading_txt])

            score = 0
            if "apply to" in blob or "submit application" in blob:
                score += 100
            if "easy apply" in blob:
                score += 50
            if "apply" in blob:
                score += 25

            # A modal containing form-nav buttons is almost certainly the form.
            try:
                for btn in modal.find_elements(By.TAG_NAME, "button"):
                    txt = (btn.text or "").lower()
                    aria = (btn.get_attribute("aria-label") or "").lower()
                    blob2 = f"{txt} {aria}"
                    if "easy apply" in blob2:
                        continue
                    if any(lbl in blob2 for lbl in self.FORM_BUTTON_LABELS):
                        score += 30
                        break
            except Exception:  # noqa: BLE001
                pass

            # De-prioritize Premium / upsell dialogs.
            if "premium" in blob or "free trial" in blob:
                score -= 50
            return score
        except StaleElementReferenceException:
            return -1

    def _fill_visible_inputs(self) -> None:
        """Best-effort fill of any empty text/number/select inputs in the form."""
        modal = self._get_form_root()
        if modal is None:
            return

        # Text + number inputs
        for inp in modal.find_elements(By.CSS_SELECTOR, "input[type='text'], input[type='number'], input[type='tel']"):
            try:
                if inp.get_attribute("value"):
                    continue
                label_text = self._label_for(inp).lower()
                value = self._answer_for(label_text, numeric=inp.get_attribute("type") in ("number", "tel"))
                inp.send_keys(value)
            except (StaleElementReferenceException, NoSuchElementException):
                continue

        # Textareas
        for ta in modal.find_elements(By.TAG_NAME, "textarea"):
            try:
                if ta.get_attribute("value"):
                    continue
                ta.send_keys(config.DEFAULT_ANSWERS["default_text"])
            except StaleElementReferenceException:
                continue

        # Selects (dropdowns) — pick the first non-placeholder option
        for sel in modal.find_elements(By.TAG_NAME, "select"):
            try:
                select = Select(sel)
                if select.first_selected_option.text.strip().lower() not in ("", "select an option"):
                    continue
                for opt in select.options[1:]:
                    txt = opt.text.strip().lower()
                    if txt and txt not in ("select an option",):
                        select.select_by_visible_text(opt.text)
                        break
            except (StaleElementReferenceException, NoSuchElementException):
                continue

        # Radio groups (Yes/No questions) — pick "Yes" by default
        try:
            fieldsets = modal.find_elements(By.CSS_SELECTOR, "fieldset[data-test-form-builder-radio-button-form-component]")
            for fs in fieldsets:
                if fs.find_elements(By.CSS_SELECTOR, "input[type='radio']:checked"):
                    continue
                labels = fs.find_elements(By.TAG_NAME, "label")
                target = next((l for l in labels if l.text.strip().lower() == "yes"), None) or (labels[0] if labels else None)
                if target:
                    self.driver.execute_script("arguments[0].click();", target)
        except NoSuchElementException:
            pass

    def _label_for(self, element) -> str:
        try:
            elem_id = element.get_attribute("id")
            if elem_id:
                lbl = self.driver.find_element(By.CSS_SELECTOR, f"label[for='{elem_id}']")
                return lbl.text.strip()
        except NoSuchElementException:
            pass
        return element.get_attribute("aria-label") or ""

    def _answer_for(self, label: str, numeric: bool) -> str:
        defaults = config.DEFAULT_ANSWERS
        if "phone" in label or "mobile" in label:
            return defaults["phone_number"]
        if "experience" in label or "years" in label:
            return defaults["years_of_experience"]
        if "salary" in label or "compensation" in label or "ctc" in label:
            return defaults["salary_expectation"]
        if "notice" in label:
            return defaults["notice_period"]
        return defaults["default_text"] if numeric else "Yes"

    # ------------------------------------------------------------------
    # Shadow-DOM-aware click helpers
    # ------------------------------------------------------------------
    # LinkedIn's 2026 Easy Apply modal renders inside Shadow DOM and/or
    # an unnamed iframe. Selenium's find_elements() does NOT pierce
    # Shadow DOM, so we use raw JavaScript walkers below.

    _SCROLL_ALL_SCROLLABLES_JS = r"""
        (function() {
            var nodes = document.querySelectorAll('*');
            for (var i = 0; i < nodes.length; i++) {
                var n = nodes[i];
                if (n.scrollHeight > n.clientHeight + 4) {
                    n.scrollTop = n.scrollHeight;
                }
            }
            // Recurse into shadow roots
            function shadowScroll(root) {
                var els = root.querySelectorAll ? root.querySelectorAll('*') : [];
                for (var i = 0; i < els.length; i++) {
                    var e = els[i];
                    if (e.scrollHeight > e.clientHeight + 4) {
                        e.scrollTop = e.scrollHeight;
                    }
                    if (e.shadowRoot) shadowScroll(e.shadowRoot);
                }
            }
            shadowScroll(document);
        })();
    """

    _FIND_CLICKABLE_JS = r"""
        var labels = arguments[0];
        var navExact = {
            'home': 1, 'me': 1, 'for business': 1, 'jobs': 1, 'messaging': 1,
            'notifications': 1, 'my network': 1, 'save': 1, 'follow': 1,
            'following': 1, 'more options': 1, "i'm interested": 1,
            'i’m interested': 1, 'save the job': 1, 'dismiss': 1,
            'close': 1, 'back': 1, 'message': 1, 'post a job': 1,
            'try premium for ₹0': 1, 'sign in': 1, 'join now': 1
        };

        function visible(el) {
            var r = el.getBoundingClientRect();
            if (r.width <= 1 || r.height <= 1) return false;
            var s = getComputedStyle(el);
            return s.visibility !== 'hidden'
                && s.display !== 'none'
                && parseFloat(s.opacity || '1') > 0.01;
        }

        function check(el) {
            if (!visible(el)) return null;
            if (el.disabled) return null;
            if (el.getAttribute('aria-disabled') === 'true') return null;
            var text = (el.innerText || el.textContent || '')
                .trim().toLowerCase().replace(/\s+/g, ' ');
            var aria = (el.getAttribute('aria-label') || '')
                .trim().toLowerCase().replace(/\s+/g, ' ');
            if (text.indexOf('easy apply') >= 0) return null;
            if (aria.indexOf('easy apply') >= 0) return null;
            if (navExact[text]) return null;
            for (var i = 0; i < labels.length; i++) {
                var lc = labels[i];
                if (text.indexOf(lc) >= 0 || aria.indexOf(lc) >= 0) {
                    return el;
                }
            }
            return null;
        }

        function walk(root) {
            if (!root || !root.querySelectorAll) return null;
            var sel = 'button, a, [role="button"], '
                    + 'input[type="submit"], input[type="button"]';
            var cands = root.querySelectorAll(sel);
            for (var i = 0; i < cands.length; i++) {
                var m = check(cands[i]);
                if (m) return m;
            }
            // Recurse into any shadow roots
            var all = root.querySelectorAll('*');
            for (var j = 0; j < all.length; j++) {
                if (all[j].shadowRoot) {
                    var found = walk(all[j].shadowRoot);
                    if (found) return found;
                }
            }
            return null;
        }

        return walk(document);
    """

    _DUMP_BUTTONS_JS = r"""
        var out = [];
        function visible(el) {
            var r = el.getBoundingClientRect();
            if (r.width <= 1 || r.height <= 1) return false;
            var s = getComputedStyle(el);
            return s.visibility !== 'hidden' && s.display !== 'none';
        }
        function walk(root, prefix) {
            if (!root || !root.querySelectorAll || out.length > 40) return;
            var sel = 'button, a, [role="button"], input[type="submit"]';
            var cands = root.querySelectorAll(sel);
            for (var i = 0; i < cands.length && out.length < 40; i++) {
                var el = cands[i];
                if (!visible(el)) continue;
                var t = (el.innerText || el.textContent || '')
                    .trim().replace(/\s+/g, ' ').slice(0, 50);
                var a = (el.getAttribute('aria-label') || '').trim().slice(0, 50);
                if (!t && !a) continue;
                out.push(prefix + ': ' + JSON.stringify(t) + ' / '
                    + JSON.stringify(a));
            }
            var all = root.querySelectorAll('*');
            for (var j = 0; j < all.length && out.length < 40; j++) {
                if (all[j].shadowRoot) walk(all[j].shadowRoot, prefix + '[shadow]');
            }
        }
        walk(document, 'doc');
        return out;
    """

    def _click_button_by_label(self, labels: list[str]) -> bool:
        """
        Find and click a Next / Continue / Review / Submit button.

        LinkedIn renders the Easy Apply form inside Shadow DOM and/or an
        unnamed iframe. We:
          1) Scroll all scrollable containers (incl. shadow trees) to the
             bottom so any footer button below the fold becomes reachable.
          2) Run a JS walker that descends into Shadow DOM looking for any
             <button> / <a> / role=button whose text or aria-label matches.
          3) If not found, switch into each iframe and repeat.

        Excludes the persistent "Easy Apply" button and known nav buttons
        ("home", "save", "follow", etc.).
        """
        label_lcs = [lbl.lower() for lbl in labels]

        # Always start from the top frame so the search is consistent.
        try:
            self.driver.switch_to.default_content()
        except Exception:  # noqa: BLE001
            pass

        # 1) Try the main document (recurses into shadow DOM via JS).
        if self._try_find_and_click(label_lcs):
            return True

        # 2) Try every iframe one by one.
        try:
            iframes = self.driver.find_elements(By.TAG_NAME, "iframe")
        except Exception:  # noqa: BLE001
            iframes = []

        for idx, frame in enumerate(iframes):
            try:
                self.driver.switch_to.frame(frame)
            except Exception:  # noqa: BLE001
                self._safe_default_content()
                continue
            try:
                if self._try_find_and_click(label_lcs):
                    log.info("    [click] inside iframe #%d", idx)
                    self._safe_default_content()
                    return True
            finally:
                self._safe_default_content()

        # No match — dump what we DO see, to make future debugging easy.
        try:
            sample = self.driver.execute_script(self._DUMP_BUTTONS_JS) or []
        except Exception:  # noqa: BLE001
            sample = []
        log.info(
            "    [no-match] looking for %s; visible clickables (incl. shadow): %s",
            labels, sample[:15],
        )
        return False

    def _safe_default_content(self) -> None:
        try:
            self.driver.switch_to.default_content()
        except Exception:  # noqa: BLE001
            pass

    def _try_find_and_click(self, label_lcs: list[str]) -> bool:
        """Scroll, find, and click in the current browsing context."""
        try:
            self.driver.execute_script(self._SCROLL_ALL_SCROLLABLES_JS)
        except Exception:  # noqa: BLE001
            pass

        try:
            element = self.driver.execute_script(
                self._FIND_CLICKABLE_JS, label_lcs
            )
        except Exception as exc:  # noqa: BLE001
            log.info("    [find-clickable] JS error: %s", exc)
            return False

        if element is None:
            return False

        try:
            self.driver.execute_script(
                "arguments[0].scrollIntoView({block:'center', inline:'center'});",
                element,
            )
        except Exception:  # noqa: BLE001
            pass
        human_pause(0.3, 0.6)

        # Try real click first; fall back to JS click + dispatched event.
        try:
            element.click()
        except (
            ElementClickInterceptedException,
            StaleElementReferenceException,
            Exception,
        ):
            try:
                self.driver.execute_script("arguments[0].click();", element)
            except Exception:  # noqa: BLE001
                # Last resort: dispatch a synthetic click event.
                try:
                    self.driver.execute_script(
                        "arguments[0].dispatchEvent("
                        "new MouseEvent('click', {bubbles:true, cancelable:true, view:window})"
                        ");",
                        element,
                    )
                except Exception:  # noqa: BLE001
                    return False

        try:
            sig = self.driver.execute_script(
                "var e=arguments[0];"
                "return ((e.innerText||e.textContent||'').trim().slice(0,40))"
                "+ ' / ' + (e.getAttribute('aria-label')||'').slice(0,40);",
                element,
            )
        except Exception:  # noqa: BLE001
            sig = "?"
        log.info("    [click] %s (matched %s)", sig, label_lcs)
        return True

    def _close_modal(self, discard: bool = False) -> None:
        try:
            close_btn = self.driver.find_element(
                By.CSS_SELECTOR, "button[aria-label='Dismiss'], button.artdeco-modal__dismiss"
            )
            self.driver.execute_script("arguments[0].click();", close_btn)
            human_pause()
            if discard:
                # Confirm "Discard" if a confirmation dialog appears
                for btn in self.driver.find_elements(By.TAG_NAME, "button"):
                    text = (btn.text or "").strip().lower()
                    if text in ("discard", "discard application"):
                        self.driver.execute_script("arguments[0].click();", btn)
                        break
        except NoSuchElementException:
            pass

    def _dismiss_post_apply_modal(self) -> None:
        """LinkedIn shows a 'Your application was sent' modal — close it."""
        try:
            close_btn = self.driver.find_element(
                By.CSS_SELECTOR, "button[aria-label='Dismiss']"
            )
            self.driver.execute_script("arguments[0].click();", close_btn)
        except NoSuchElementException:
            pass

    # ------------------------------------------------------------------
    # Orchestration
    # ------------------------------------------------------------------
    def apply_to_jobs(self) -> None:
        for page in range(config.MAX_PAGES_TO_SCAN):
            if self.applied_this_run >= config.MAX_APPLICATIONS_PER_RUN:
                log.info("Hit per-run application cap. Stopping.")
                return

            url = self._build_search_url(page)
            log.info("Loading search page %d: %s", page + 1, url)
            self._safe_get(url)
            human_pause(3, 5)

            cards = self._get_job_cards()
            log.info("Found %d job cards on page %d.", len(cards), page + 1)
            if not cards:
                log.info("No more jobs on page %d. Stopping.", page + 1)
                return

            for job in cards:
                if self.applied_this_run >= config.MAX_APPLICATIONS_PER_RUN:
                    return
                if job.job_id in self.applied_ids:
                    log.info("Skip (already applied): %s @ %s", job.title, job.company)
                    continue

                log.info(
                    "[%d/%d] Trying: %s @ %s (id=%s)",
                    self.applied_this_run + 1,
                    config.MAX_APPLICATIONS_PER_RUN,
                    job.title,
                    job.company,
                    job.job_id,
                )
                try:
                    if not self._open_job(job):
                        self._record_applied(job, "open_failed")
                        continue
                    if not self._click_easy_apply():
                        log.info("    -> No Easy Apply button (external apply). Skipping.")
                        self._record_applied(job, "no_easy_apply")
                        continue

                    result = self._fill_easy_apply_form()
                    self._record_applied(job, result)
                    log.info("    -> %s", result.upper())
                    human_pause(2, 4)
                except Exception as exc:  # noqa: BLE001 — never let one job kill the run
                    log.exception("    -> ERROR on job %s: %s", job.job_id, exc)
                    self._record_applied(job, "error")
                    self._close_modal(discard=True)

    def quit(self) -> None:
        try:
            self.driver.quit()
        except Exception:  # noqa: BLE001
            pass

    # Make `with LinkedInBot() as bot:` work cleanly
    def __enter__(self) -> "LinkedInBot":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.quit()
