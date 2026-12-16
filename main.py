"""
Playwright script: open the CGI Frankfurt and Berlin embassy visa
appointment sites (same underlying platform, different jurisdictions),
fill the booking form (state, appointment type, service), read the next
available appointment date from the datepicker, and Telegram/email-alert
if a date is open on or before CUTOFF_DATE.

Uses Playwright (not Selenium) because it bundles its own tested
Chromium build — no chromedriver-vs-browser version matching, no snap
package interference, much more reliable on headless Linux servers.
First-time setup after `uv sync` needs the browser binary once:
    uv run playwright install chromium --with-deps

Runs forever by default, checking every 15 minutes (POLL_SECONDS env var
to change). Meant to run as a long-lived process on a server:

    uv run main.py

Single check and exit (e.g. for cron/systemd timer instead):

    RUN_ONCE=1 uv run main.py

Show the browser window instead of headless (debugging):

    SHOW_BROWSER=1 uv run main.py

If a site fails to load / times out / behaves unexpectedly, that site is
NOT retried within the same cycle by default (RETRY_ATTEMPTS=1) — it's
logged and then skipped for FAILURE_COOLDOWN_SECONDS (hardcoded 15 min)
before the next try; other sites keep being checked meanwhile. Set RETRY_ATTEMPTS higher to retry in-cycle first,
waiting RETRY_DELAY_SECONDS (default 60s) between tries.

Sends a Telegram heartbeat every HEARTBEAT_SECONDS (default 1800s / 30min)
so you know it's still alive and checking.
"""

import json
import os
import smtplib
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

load_dotenv()

CUTOFF_DATE = date(2027, 1, 13)

# Appointment is booked as a "Family" group (radio apt_group=2) for this
# many members; the site's #family_members dropdown offers 2-4.
FAMILY_MEMBERS = 3
APPOINTMENT_DESC = f"Family appointment — {FAMILY_MEMBERS} members"

# Don't hit the sites during this local window — likely the platform's own
# maintenance window, so it's especially flaky/likely to be down then.
CET_ZONE = ZoneInfo("Europe/Berlin")  # auto CET/CEST per DST
BLACKOUT_START_HOUR = 2  # 2AM CEST (checks run until 02:00)
BLACKOUT_END_HOUR = 5  # 5AM CEST

GMAIL_USERNAME = os.environ.get("GMAIL_USERNAME")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")
RECEIVER_EMAIL = os.environ.get("RECEIVER_EMAIL")


def _parse_chat_ids(raw: str | None) -> list[str]:
    """TELEGRAM_*_CHAT_ID / _USERS env vars may be a single id or a
    JSON-array-looking string (e.g. '["123", "456"]'). Normalize to a
    list of strings either way."""
    if not raw:
        return []
    raw = raw.strip()
    if raw.startswith("["):
        try:
            return [str(x) for x in json.loads(raw)]
        except (json.JSONDecodeError, TypeError):
            print(f"Could not parse chat id list {raw!r} — ignoring.")
            return []
    return [raw]


@dataclass
class Site:
    """One appointment site to watch. Both known sites run the same
    underlying booking platform, so only these values differ."""
    name: str
    url: str
    state_value: str  # <select id="dropdown"> option value to pick
    telegram_bot: str | None
    telegram_chat_ids: list[str] = field(default_factory=list)
    # After this local (CET) date, the watcher stops actively checking
    # this site at all (skipped every cycle) — None means no expiry.
    stop_checking_after: date | None = None
    # Manual on/off switch — set False to fully disable a site (skipped
    # every cycle and in heartbeats) regardless of stop_checking_after.
    enabled: bool = True


SITES = [
    Site(
        name="CGI Frankfurt",
        url="https://appointment.cgifrankfurt.gov.in/",
        state_value="North Rhine-Westphalia",  # matches the site's spelling exactly
        telegram_bot=os.environ.get("TELEGRAM_BOT"),
        telegram_chat_ids=_parse_chat_ids(os.environ.get("TELEGRAM_CHAT_ID")),
    ),
    Site(
        name="Embassy Berlin",
        url="https://appointment.indianembassyberlin.gov.in/",
        # Site's own <option> has a mislabeled value attr (value="Hesse"
        # for the option whose visible text is "Berlin" — copy-paste bug
        # on their end). We select by visible label, not value, so this
        # picks "Berlin" regardless of what their value attr says.
        state_value="Berlin",
        telegram_bot=os.environ.get("TELEGRAM_BERLIN_BOT"),
        telegram_chat_ids=_parse_chat_ids(os.environ.get("TELEGRAM_BERLIN_BOT_USERS")),
        stop_checking_after=date(2026, 9, 5),
        enabled=False,
    ),
]


# --- mPortal (passportindia.gov.in) Surrender Certificate status tracker ---
# Separate from the appointment-booking sites above: this logs into the
# user's own mPortal account and checks "Track Application Status" for
# each Surrender Certificate application. Disabled while only Frankfurt
# appointment availability is being monitored.
MPORTAL_URL = os.environ.get("MPORTAL_WEBSITE", "https://mportal.passportindia.gov.in/gpsp/AuthNavigation/Login")
MPORTAL_USERID = os.environ.get("MPORTAL_USERID")
MPORTAL_PASSWORD = os.environ.get("MPORTAL_PASSWORD")
MPORTAL_HOME_URL = "https://mportal.passportindia.gov.in/gpsp/MainNavigation/Home"
MPORTAL_ENABLED = False

# Application Reference Numbers to track, with the last known status.
# Statuses are seeded with what was already confirmed manually — the
# watcher only alerts on a *change* from these baselines, not on the
# first check after startup.
MPORTAL_APPLICATIONS = {
    "26-2004411209": "Surrender Certificate application form has been submitted.",
    "26-2004253057": "Surrender Certificate application form has been submitted.",
    "26-2004235605": "Surrender Certificate application form has been submitted.",
    "26-2000021832": "Surrender Certificate application form has been submitted.",
}

# In-memory last-known-status per ARN, seeded from MPORTAL_APPLICATIONS
# above. Updated whenever a check finds a (confirmed, alerted) change.
MPORTAL_LAST_STATUS: dict[str, str] = dict(MPORTAL_APPLICATIONS)

# No dedicated mPortal Telegram bot exists — reuse the main (Frankfurt)
# bot/chat, wrapped in its own Site so send_telegram_message has a name
# to log against and isn't silently tied to SITES[0]'s position.
MPORTAL_TELEGRAM_SITE = Site(
    name="mPortal",
    url=MPORTAL_HOME_URL,
    state_value="",
    telegram_bot=os.environ.get("TELEGRAM_BOT"),
    telegram_chat_ids=_parse_chat_ids(os.environ.get("TELEGRAM_CHAT_ID")),
)


def send_email(subject: str, body: str) -> bool:
    """Returns True only if the email was actually sent."""
    recipients = list(dict.fromkeys(
        address.strip()
        for address in (RECEIVER_EMAIL or "").split(",")
        if address.strip()
    ))
    if not GMAIL_USERNAME or not GMAIL_APP_PASSWORD or not recipients:
        print("GMAIL_USERNAME / GMAIL_APP_PASSWORD / email recipient(s) not set in .env — skipping email.")
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = GMAIL_USERNAME
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(GMAIL_USERNAME, GMAIL_APP_PASSWORD)
            smtp.send_message(msg, to_addrs=recipients)
        return True
    except Exception as e:
        print(f"Email send failed: {e}")
        return False


TELEGRAM_CHUNK_CHAR_LIMIT = 3500


def _chunk_telegram_message(text: str) -> list[str]:
    """Split a Telegram message at line boundaries below Telegram's limit."""
    chunks: list[str] = []
    current_lines: list[str] = []
    current_length = 0
    for line in text.splitlines():
        if len(line) > TELEGRAM_CHUNK_CHAR_LIMIT:
            print("Telegram message contains a line too long to split safely.")
            return []
        added_length = len(line) + (1 if current_lines else 0)
        if current_lines and current_length + added_length > TELEGRAM_CHUNK_CHAR_LIMIT:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_length = 0
            added_length = len(line)
        current_lines.append(line)
        current_length += added_length
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks or [text]


def send_telegram_message(site: Site, text: str, html: bool = False) -> bool:
    """Returns True only if the message was sent to every configured
    chat id for this site (partial failure counts as failure, so a
    caller tracking "already alerted" won't skip a retry that some
    recipients still need)."""
    if not site.telegram_bot or not site.telegram_chat_ids:
        print(f"[{site.name}] Telegram bot/chat id(s) not set in .env — skipping alert.")
        return False
    chunks = _chunk_telegram_message(text)
    if not chunks:
        return False
    all_ok = True
    for chat_id in site.telegram_chat_ids:
        for index, chunk in enumerate(chunks, start=1):
            part = f"Part {index}/{len(chunks)}\n{chunk}" if len(chunks) > 1 else chunk
            payload = {"chat_id": chat_id, "text": part}
            if html:
                payload["parse_mode"] = "HTML"
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{site.telegram_bot}/sendMessage",
                    json=payload,
                    timeout=15,
                )
            except requests.RequestException as e:
                print(f"[{site.name}] Telegram send to {chat_id} failed: {type(e).__name__}.")
                all_ok = False
                break
            if not resp.ok:
                print(f"[{site.name}] Telegram send to {chat_id} failed: {resp.status_code} {resp.text}")
                all_ok = False
                break
    return all_ok


# How long every navigation / element wait may take. Hardcoded high on
# purpose: the appointment site routinely takes 30-45s just to send the
# first byte, so anything near 45s fails on a normal (slow) day.
PAGE_TIMEOUT_MS = 180_000  # 3 min

# Max time to wait for the page to go network-quiet after a step. This is
# only a "settle" hint — we explicitly wait for the next element anyway —
# so it's shorter and never fails the check on its own.
SETTLE_TIMEOUT_MS = 60_000


def wait_for_settle(page) -> None:
    """Best-effort wait for network idle. Slow sites with long-polling or
    tracker requests may never go fully idle; that's fine, the following
    element waits (PAGE_TIMEOUT_MS) are what actually gate progress."""
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass


def click_checkbox_and_proceed(page):
    checkbox = page.locator("input[type='checkbox']").first
    checkbox.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    if not checkbox.is_checked():
        checkbox.click()  # real click fires the page's change listener

    proceed_btn = page.locator(
        "button:has-text('PROCEED'), button:has-text('Proceed'), "
        "input[type='submit'][value*='PROCEED' i]"
    ).first
    proceed_btn.wait_for(state="attached", timeout=PAGE_TIMEOUT_MS)
    # Button may start disabled until validation JS re-enables it.
    page.wait_for_function(
        "(el) => el.disabled === false || el.getAttribute('disabled') === null",
        arg=proceed_btn.element_handle(),
        timeout=PAGE_TIMEOUT_MS,
    )
    proceed_btn.click()


def fill_booking_form(page, site: Site):
    """Pages 1-3: agreement, state, appointment type/category/service."""
    # "domcontentloaded" instead of the default "load": we only need the
    # DOM ready (we explicitly wait for specific elements afterward
    # anyway), and "load" also waits on every image/font/tracker script,
    # which was timing out on a slow server connection to a slow site.
    page.goto(site.url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")

    # --- Page 1: agree checkbox + proceed ---
    click_checkbox_and_proceed(page)
    wait_for_settle(page)

    # --- Page 2: select state, checkbox, proceed ---
    state_select = page.locator("#dropdown")
    state_select.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    # Select by visible label, not value — Berlin's own <option> has a
    # mismatched value attribute (see Site definition above).
    state_select.select_option(label=site.state_value)
    # dropdown has no 'selected' HTML attr, so .select_option()'s implicit
    # change event may not be enough for the page's own listener; fire it
    # explicitly to be safe.
    state_select.dispatch_event("change")
    click_checkbox_and_proceed(page)
    wait_for_settle(page)

    # --- Page 3: appointment type, service category, service ---

    # 1. Select a family appointment for FAMILY_MEMBERS people.
    family_radio = page.locator("input[name='apt_group'][value='2']")
    family_radio.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    family_radio.click()
    family_members = page.locator("#family_members")
    family_members.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    family_members.select_option(value=str(FAMILY_MEMBERS))
    family_members.dispatch_event("change")

    # 2. Service Category -> OCI Services (value=1)
    category_select = page.locator("#category")
    category_select.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    category_select.select_option(value="1")
    category_select.dispatch_event("change")
    category_select.dispatch_event("input")

    # 3. Wait for the AJAX-populated "Select Service" dropdown to appear
    #    (the #service element itself doesn't exist until the AJAX
    #    response injects it), then choose the Surrender Certificate
    #    service from the populated options.
    service_select = page.locator("#service")
    service_select.wait_for(state="attached", timeout=PAGE_TIMEOUT_MS)
    page.wait_for_function(
        "(el) => el.options.length > 1",
        arg=service_select.element_handle(),
        timeout=PAGE_TIMEOUT_MS,
    )

    options = service_select.locator("option").all_text_contents()
    matched = next((o for o in options if "surrender" in o.strip().lower()), None)
    if not matched:
        raise RuntimeError(f"Surrender Certificate service not found in OCI service options: {options}")
    service_select.select_option(label=matched)
    service_select.dispatch_event("change")


def find_available_dates(page) -> list[date]:
    """Open the appointment datepicker and return every available
    (non-struck) date found, in order, across the browsable range.

    jQuery UI datepicker marks unavailable days as disabled <span> cells
    (class 'booked-dates' or 'weekends'); available days render as a
    clickable <a> inside the <td>. Site allows browsing ~90 days ahead.

    Doesn't click any date — this is a read-only scan (previously the
    first match was clicked to fill the field, but now that we report
    every available date, there's no single "the" date to select).
    """
    date_input = page.locator("#appmnt_date")
    date_input.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    date_input.click()

    picker = page.locator("#ui-datepicker-div")
    picker.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)

    found: list[date] = []

    for _ in range(4):  # current month + a few months ahead, bounded safety
        calendar = picker.locator(".ui-datepicker-calendar")
        calendar.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)

        # changeMonth/changeYear render these as <select> dropdowns;
        # read the selected option's text directly.
        month_text = picker.locator("select.ui-datepicker-month").evaluate(
            "el => el.options[el.selectedIndex].text"
        )
        year_text = picker.locator("select.ui-datepicker-year").evaluate(
            "el => el.options[el.selectedIndex].text"
        )
        fmt = "%d %B %Y" if len(month_text) > 3 else "%d %b %Y"

        available_links = calendar.locator("td:not(.ui-datepicker-unselectable) a")
        for day_text in available_links.all_inner_texts():
            parsed = datetime.strptime(f"{day_text.strip()} {month_text} {year_text}", fmt).date()
            found.append(parsed)

        # Move to next month regardless of whether this one had hits, so
        # we keep scanning the full browsable range instead of stopping
        # at the first month with an opening.
        next_btn = picker.locator(".ui-datepicker-next")
        next_btn_classes = next_btn.get_attribute("class") or ""
        if "ui-state-disabled" in next_btn_classes:
            break  # can't page further forward
        next_btn.click()
        picker.locator(".ui-datepicker-calendar").wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)

    return found


def read_open_slots(page, day: date) -> list[str]:
    """Load the time slots for `day` and return the open ones (e.g.
    ["0930-0950", ...]). The datepicker can show a date as available even
    when every slot on it is "(Closed)", so this is the real availability
    check.

    Calls the page's own callTimeslots() directly instead of clicking the
    date: it reads #appmnt_date plus the already-filled form, and its AJAX
    is synchronous (async: false), so #timeslots is populated by the time
    evaluate() returns. Closed slots render as disabled radio inputs."""
    return page.evaluate(
        """(value) => {
            jQuery('#ui-datepicker-div').hide();
            jQuery('#timeslots').html('');
            jQuery('#appmnt_date').val(value);
            callTimeslots();
            return Array.from(
                document.querySelectorAll("#timeslots input[name='appmnt_time']:not([disabled])")
            ).map(el => {
                const label = document.querySelector(`label[for='${el.id}']`);
                return (label ? label.innerText.split('\\n')[0] : el.id).trim();
            });
        }""",
        day.strftime("%d-%m-%Y"),
    )


def find_open_slots(page) -> dict[date, list[str]]:
    """The earliest datepicker-available date that has at least one open
    time slot, mapped to its open slots (empty if none has any). Stops at
    the first such date — only the earliest date/slot is reported, and
    loading every later date's slots made each check slow and noisy."""
    for day in sorted(find_available_dates(page)):
        slots = read_open_slots(page, day)
        if slots:
            return {day: slots}
    return {}


def check_once(site: Site) -> dict[date, list[str]]:
    """Run the full flow once for one site. Returns every date with open
    time slots (possibly empty), mapped to those slots."""
    headless = not os.environ.get("SHOW_BROWSER")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            # Linux server hardening: no sandbox (needed running as root /
            # in most containers) and use /tmp instead of /dev/shm (often
            # tiny on VPS/containers and causes crashes mid-run otherwise).
            args=["--no-sandbox", "--disable-dev-shm-usage"] if headless else [],
        )
        try:
            context = browser.new_context(viewport={"width": 1920, "height": 1080})
            page = context.new_page()
            page.set_default_timeout(PAGE_TIMEOUT_MS)
            try:
                fill_booking_form(page, site)
                return find_open_slots(page)
            except Exception as e:
                # net::ERR_* means the site never answered (refused, timed
                # out, DNS) — there's no page to snapshot, only Chrome's
                # own error screen, and saving it races its navigation.
                if "net::ERR_" not in str(e):
                    save_failure_snapshot(page, site)
                raise
        finally:
            browser.close()


# On a failed check, the page as it was at that moment (screenshot + HTML)
# is saved here, so a timeout can be told apart from an error page, a
# maintenance notice or a block page. Only the newest few are kept.
FAILURE_SNAPSHOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "failure_snapshots")
FAILURE_SNAPSHOTS_KEPT = 20


def save_failure_snapshot(page, site: Site) -> None:
    """Best effort: logs what the browser was showing when the check
    failed and saves it to FAILURE_SNAPSHOT_DIR. Never raises, so it
    can't hide the original error."""
    try:
        name = f"{site.name.replace(' ', '_')}_{datetime.now(CET_ZONE).strftime('%Y%m%d_%H%M%S')}"
        os.makedirs(FAILURE_SNAPSHOT_DIR, exist_ok=True)
        base = os.path.join(FAILURE_SNAPSHOT_DIR, name)
        with open(base + ".html", "w", encoding="utf-8") as f:
            f.write(page.content())
        page.screenshot(path=base + ".png", full_page=True, timeout=30_000)
        body = " ".join(page.inner_text("body", timeout=10_000).split())[:300]
        print(f"[{site.name}] Page at failure: url={page.url} title={page.title()!r} "
              f"text={body!r} (saved {base}.png/.html)")

        old = sorted(os.listdir(FAILURE_SNAPSHOT_DIR))
        for stale in old[:-FAILURE_SNAPSHOTS_KEPT * 2]:  # .html + .png per failure
            os.remove(os.path.join(FAILURE_SNAPSHOT_DIR, stale))
    except Exception as e:
        print(f"[{site.name}] Could not save failure snapshot: {e}")


RETRY_ATTEMPTS = int(os.environ.get("RETRY_ATTEMPTS", "1"))
RETRY_DELAY_SECONDS = int(os.environ.get("RETRY_DELAY_SECONDS", "60"))


def check_with_retry(site: Site) -> dict[date, list[str]]:
    """Run check_once(site), retrying with a delay if the site fails to
    load or behaves unexpectedly (timeouts, missing elements, connection
    errors, etc). Raises only after all attempts are exhausted."""
    last_error = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return check_once(site)
        except Exception as e:
            last_error = e
            stamp = datetime.now().isoformat(timespec="seconds")
            print(f"[{stamp}] [{site.name}] Attempt {attempt}/{RETRY_ATTEMPTS} failed: {e}")
            if attempt < RETRY_ATTEMPTS:
                print(f"[{stamp}] [{site.name}] Retrying in {RETRY_DELAY_SECONDS}s...")
                time.sleep(RETRY_DELAY_SECONDS)
    raise last_error


# Check history per site, for heartbeat reporting — every *successful*
# check since the last heartbeat, not just the latest. Failed checks are
# deliberately excluded (see run_check_for_site) so the heartbeat stays
# short and readable instead of dumping raw Playwright errors. Each
# entry: {"stamp": <local-time str>, "result": <human-readable str>}.
# Cleared after each heartbeat fires (see maybe_send_heartbeat).
CHECK_HISTORY: dict[str, list[dict]] = {site.name: [] for site in SITES}


def _record_check(site: Site, stamp: str, result: str) -> None:
    CHECK_HISTORY.setdefault(site.name, []).append({"stamp": stamp, "result": result})


# Per-site set of qualifying dates we've already successfully alerted on
# (Telegram AND email both went through). Once a date is in here, it
# won't trigger another alert on a later cycle — avoids re-notifying
# about the same open slot every poll cycle. A genuinely *new* date
# (e.g. another slot opens up) still alerts, since only that new date
# is missing from the set.
ALERTED_DATES: dict[str, set[date]] = {site.name: set() for site in SITES}


# After a failed check, wait this long before trying that site again.
# Non-blocking: the site is just skipped on poll ticks until the cooldown
# has passed, so other sites, heartbeats and mPortal keep running.
FAILURE_COOLDOWN_SECONDS = 15 * 60

# Poll ticks fire on a fixed schedule, so "15 min since the last check"
# or "30 min since the last heartbeat" can land a few ms short of the
# exact boundary. Interval comparisons allow this much slack so a timer
# that's due on this tick doesn't slip a whole extra tick.
SCHEDULE_SLACK_SECONDS = 60

# Per-site time.monotonic() at which the last *failed* check started.
# Measured from the start so check duration doesn't push the retry
# one extra poll tick later.
LAST_FAILURE_AT: dict[str, float] = {}


def run_check_for_site(site: Site) -> None:
    """Single check-and-alert cycle for one site. Never raises — logs and
    swallows errors so a bad run doesn't kill the surrounding loop or the
    other sites. After a failure, the site is skipped until
    FAILURE_COOLDOWN_SECONDS have passed."""
    started = time.monotonic()
    failed_at = LAST_FAILURE_AT.get(site.name)
    if failed_at is not None and started - failed_at < FAILURE_COOLDOWN_SECONDS - SCHEDULE_SLACK_SECONDS:
        remaining = int(FAILURE_COOLDOWN_SECONDS - (started - failed_at))
        stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
        print(f"[{stamp}] [{site.name}] In failure cooldown — retrying in ~{remaining}s.")
        return

    try:
        open_slots = check_with_retry(site)
    except Exception as e:
        LAST_FAILURE_AT[site.name] = started
        stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
        # Full console log (Playwright errors are multi-line and verbose —
        # fine for local debugging).
        print(f"[{stamp}] [{site.name}] Check failed after {RETRY_ATTEMPTS} attempts: {e}")
        print(f"[{stamp}] [{site.name}] Waiting {FAILURE_COOLDOWN_SECONDS // 60} min before next try.")
        # Heartbeat, though, should skip failed checks entirely (per user
        # request) rather than show the raw error — so we don't record
        # this in CHECK_HISTORY at all.
        return

    stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")

    if not open_slots:
        print(f"[{stamp}] [{site.name}] No date with open time slots found in the browsable range.")
        _record_check(site, stamp, "no open slot found")
        return

    next_date = next(iter(open_slots))
    next_date_str = next_date.strftime("%d %B %Y")
    next_slot = open_slots[next_date][0]
    print(f"[{stamp}] [{site.name}] Next open slot: {next_date_str} {next_slot}")
    _record_check(site, stamp, f"next open slot: {next_date_str} {next_slot}")

    qualifying = [d for d in open_slots if d <= CUTOFF_DATE]
    already_alerted = ALERTED_DATES.setdefault(site.name, set())

    if not qualifying:
        print(f"[{stamp}] [{site.name}] No dates on or before cutoff "
              f"(next available: {next_date_str}) — no alert sent.")
        return

    next_qualifying_date = qualifying[0]
    if next_qualifying_date in already_alerted:
        print(f"[{stamp}] [{site.name}] Next qualifying date "
              f"{next_qualifying_date.strftime('%d %B %Y')} was already alerted — no repeat sent.")
        return

    next_qualifying_date_str = next_qualifying_date.strftime("%d %B %Y")
    slot_str = open_slots[next_qualifying_date][0]
    telegram_msg = (
        "🎉 <b>APPOINTMENT AVAILABLE!</b> 🎉\n\n"
        f"📍 <b>{_escape_html(site.name)}</b>\n"
        f"👨‍👩‍👧 {_escape_html(APPOINTMENT_DESC)}\n"
        f"📅 <b>{_escape_html(next_qualifying_date_str)}</b>\n"
        f"🕒 Time slot: <b>{_escape_html(slot_str)}</b>\n"
        f"⏰ On or before cutoff ({_escape_html(CUTOFF_DATE.strftime('%d %B %Y'))})\n\n"
        f"👉 <a href=\"{site.url}\">Book now</a> — slots fill fast!"
    )
    email_subject = f"{site.name} Surrender Certificate appointment available — {next_qualifying_date_str}"
    email_msg = (
        f"{site.name} Surrender Certificate appointment available: "
        f"{next_qualifying_date_str} (on/before {CUTOFF_DATE.strftime('%d %B %Y')})\n"
        f"Time slot: {slot_str}\n"
        f"{APPOINTMENT_DESC}\n"
        f"Book now: {site.url}"
    )

    telegram_ok = send_telegram_message(site, telegram_msg, html=True)
    print(f"[{stamp}] [{site.name}] Telegram alert {'sent' if telegram_ok else 'FAILED'}.")

    email_ok = send_email(subject=email_subject, body=email_msg)
    print(f"[{stamp}] [{site.name}] Email alert {'sent' if email_ok else 'FAILED'}.")

    # Only mark dates as alerted once BOTH channels confirmed success —
    # if either failed, we want to retry next cycle rather than silently
    # drop the notification.
    if telegram_ok and email_ok:
        already_alerted.add(next_qualifying_date)


def _mportal_login(page) -> None:
    page.goto(MPORTAL_URL, timeout=PAGE_TIMEOUT_MS)
    page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
    page.get_by_placeholder("User ID*").fill(MPORTAL_USERID)
    page.get_by_placeholder("Password*").fill(MPORTAL_PASSWORD)
    page.get_by_text("Login", exact=True).last.click()
    page.wait_for_url("**/MainNavigation/Home", timeout=PAGE_TIMEOUT_MS)
    page.wait_for_timeout(1500)  # let the submitted-applications table settle


def _mportal_track_status(page, arn: str) -> str:
    """Opens the More Actions menu for the row matching `arn` and reads
    back the "Application Status" value from the tracker dialog. Site is
    React Native Web (no real <table>/<button> markup, duplicate ids), so
    rows are matched by vertical position instead of a DOM relationship."""
    arn_locator = page.get_by_text(arn, exact=False).first
    arn_box = arn_locator.bounding_box()
    if not arn_box:
        raise RuntimeError(f"ARN {arn} not found on mPortal home page — application list may have changed.")

    more_buttons = page.locator("div[data-focusable='true'][tabindex='0']")
    best = None
    best_dy = float("inf")
    row_center_y = arn_box["y"] + arn_box["height"] / 2
    for i in range(more_buttons.count()):
        box = more_buttons.nth(i).bounding_box()
        if not box or box["x"] <= 1300:  # "More Actions" column is far right
            continue
        dy = abs((box["y"] + box["height"] / 2) - row_center_y)
        if dy < best_dy:
            best_dy = dy
            best = more_buttons.nth(i)
    if best is None:
        raise RuntimeError(f"Could not find 'More Actions' button for ARN {arn}.")

    best.click()
    page.get_by_text("Track Application Status", exact=True).click(timeout=PAGE_TIMEOUT_MS)

    # The dialog opens and populates its content asynchronously — give it
    # a moment to fully render before reading (a plain wait_for on the
    # "Close" button's visibility isn't enough: the button can be visible
    # and stable before the ARN/status text nodes next to it finish
    # rendering, which was silently producing truncated/wrong reads).
    page.wait_for_timeout(2000)

    close_btn = page.get_by_text("Close", exact=True)
    close_btn.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)

    def _dialog_text() -> str:
        dialog = close_btn.locator("..").locator("..").locator("..")
        return dialog.inner_text()

    deadline = time.monotonic() + (PAGE_TIMEOUT_MS / 1000)
    full_text = ""
    while time.monotonic() < deadline:
        full_text = _dialog_text()
        if arn in full_text:
            break
        page.wait_for_timeout(300)
    else:
        raise RuntimeError(f"Track Application Status dialog for {arn} never rendered "
                            f"the expected content in time (last seen: {full_text!r}).")

    # full_text looks like:
    #   Application Reference Number\n-\n<arn>\nApplicant Name\n-\n<name>\nApplication Status\n-\n<status>\nClose
    # Pull out the line right after the last "Application Status" / "-" pair.
    lines = [l.strip() for l in full_text.splitlines() if l.strip()]
    status = None
    for i, line in enumerate(lines):
        if line == "Application Status" and i + 2 < len(lines) and lines[i + 1] == "-":
            status = lines[i + 2]
    if status is None:
        raise RuntimeError(f"Could not parse status text for ARN {arn}: {full_text!r}")

    close_btn.click()
    page.wait_for_timeout(500)
    return status


def check_mportal_statuses() -> dict[str, str]:
    """Logs into mPortal once and reads the current status for every
    tracked ARN. Returns {arn: status}. Raises on login failure or if
    the page structure doesn't match what we expect (caller handles
    retry/logging, same pattern as the appointment sites)."""
    if not MPORTAL_USERID or not MPORTAL_PASSWORD:
        raise RuntimeError("MPORTAL_USERID / MPORTAL_PASSWORD not set in .env")

    headless = not os.environ.get("SHOW_BROWSER")
    results: dict[str, str] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"] if headless else [],
        )
        try:
            context = browser.new_context(viewport={"width": 1600, "height": 1000})
            page = context.new_page()
            page.set_default_timeout(PAGE_TIMEOUT_MS)
            _mportal_login(page)

            for arn in MPORTAL_APPLICATIONS:
                results[arn] = _mportal_track_status(page, arn)
                # Track Application Status navigates away from Home;
                # go back before processing the next ARN.
                page.goto(MPORTAL_HOME_URL, timeout=PAGE_TIMEOUT_MS)
                page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
                page.wait_for_timeout(1000)
        finally:
            browser.close()

    return results


def run_mportal_check() -> None:
    """Single mPortal check-and-alert cycle. Never raises.

    Every cycle sends a short Telegram ping either way (so you know it
    ran), but only sends the "status changed" Telegram + email when an
    application's status actually differs from MPORTAL_LAST_STATUS —
    no long per-application list on the routine no-change case."""
    stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
    try:
        current = check_mportal_statuses()
    except Exception as e:
        print(f"[{stamp}] [mPortal] Check failed: {e}")
        return

    changes = {arn: status for arn, status in current.items()
               if MPORTAL_LAST_STATUS.get(arn) != status}

    if not changes:
        print(f"[{stamp}] [mPortal] Checked {len(current)} application(s) — no status changes.")
        send_telegram_message(
            MPORTAL_TELEGRAM_SITE,
            f"✅ mPortal: no status change for any of the {len(current)} Surrender Certificate application(s).",
        )
        return

    for arn, new_status in changes.items():
        old_status = MPORTAL_LAST_STATUS.get(arn, "(unknown)")
        print(f"[{stamp}] [mPortal] {arn} status changed: {old_status!r} -> {new_status!r}")

    change_lines = "\n\n".join(
        f"📄 {arn}\nOld: {MPORTAL_LAST_STATUS.get(arn, '(unknown)')}\nNew: {status}"
        for arn, status in changes.items()
    )
    telegram_text = f"Surrender certificate status changed\n\n{change_lines}"
    telegram_ok = send_telegram_message(MPORTAL_TELEGRAM_SITE, telegram_text)
    print(f"[{stamp}] [mPortal] Telegram alert {'sent' if telegram_ok else 'FAILED'}.")

    email_body = "\n\n".join(
        f"{arn}\nOld: {MPORTAL_LAST_STATUS.get(arn, '(unknown)')}\nNew: {status}"
        for arn, status in changes.items()
    )
    email_ok = send_email(
        subject=f"Passport application status update ({len(changes)} change(s))",
        body=email_body,
    )
    print(f"[{stamp}] [mPortal] Email alert {'sent' if email_ok else 'FAILED'}.")

    # Only advance the baseline once both channels confirmed — same
    # "don't silently drop a notification" rule as the appointment sites.
    if telegram_ok and email_ok:
        MPORTAL_LAST_STATUS.update(changes)


def run_check() -> None:
    """Runs the check-and-alert cycle for every configured site that's
    enabled and still within its stop_checking_after window."""
    today = datetime.now(CET_ZONE).date()
    for site in SITES:
        if not site.enabled:
            continue  # manually disabled — skip silently every cycle
        if site.stop_checking_after and today > site.stop_checking_after:
            print(f"[{datetime.now(CET_ZONE).isoformat(timespec='seconds')}] [{site.name}] "
                  f"Past stop date ({site.stop_checking_after.strftime('%d %B %Y')}) — skipping.")
            continue
        run_check_for_site(site)


def seconds_until_blackout_ends() -> float:
    """0 if we're outside the blackout window right now; otherwise how
    many seconds until BLACKOUT_END_HOUR CEST today/tomorrow."""
    now = datetime.now(CET_ZONE)
    if not (BLACKOUT_START_HOUR <= now.hour < BLACKOUT_END_HOUR):
        return 0

    end = now.replace(hour=BLACKOUT_END_HOUR, minute=0, second=0, microsecond=0)
    if end <= now:
        end += timedelta(days=1)
    return (end - now).total_seconds()


# mPortal has its own, wider blackout window — 19:00 CEST to 04:00 CEST
# (crosses midnight), separate from the appointment sites' 02:00-05:00 window.
MPORTAL_BLACKOUT_START_HOUR = 19  # 7 PM CEST
MPORTAL_BLACKOUT_END_HOUR = 4  # 4 AM CEST


def in_mportal_blackout() -> bool:
    """True if we're currently within the 19:00-04:00 CEST mPortal
    blackout window. Handles the midnight-crossing range directly
    (unlike seconds_until_blackout_ends's same-day range)."""
    hour = datetime.now(CET_ZONE).hour
    return hour >= MPORTAL_BLACKOUT_START_HOUR or hour < MPORTAL_BLACKOUT_END_HOUR


HEARTBEAT_SECONDS = int(os.environ.get("HEARTBEAT_SECONDS", str(30 * 60)))  # 30 min


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _format_heartbeat(site: Site, stamp: str) -> str:
    """HTML-formatted heartbeat body for one site: bold header + a
    bullet list of every successful check since the last heartbeat
    (time only, CHECK_HISTORY stamps already carry the date via ISO).
    Failed checks are intentionally excluded — see run_check_for_site."""
    checks = CHECK_HISTORY.get(site.name, [])
    lines = [
        f"🟢 <b>{_escape_html(site.name)}</b> watcher alive — {_escape_html(stamp)}",
        f"👨‍👩‍👧 Checking: {_escape_html(APPOINTMENT_DESC)}",
    ]

    if not checks:
        lines.append("No successful checks this period.")
    else:
        lines.append(f"<b>{len(checks)} check(s) this period:</b>")
        for c in checks:
            time_only = c["stamp"].split("T", 1)[1] if "T" in c["stamp"] else c["stamp"]
            lines.append(f"✅ <code>{_escape_html(time_only)}</code> — {_escape_html(c['result'])}")

    return "\n".join(lines)


HEARTBEAT_SENT_SITES: set[str] = set()


def maybe_send_heartbeat(last_heartbeat: float) -> float:
    """Send a Telegram 'still alive' ping (per site) if HEARTBEAT_SECONDS
    have elapsed since the last one. Lists every check recorded for that
    site since the previous heartbeat (HTML-formatted). Failed deliveries
    are retried on the next loop without clearing their check history.
    Returns the (possibly updated) last-sent timestamp (time.monotonic())."""
    now = time.monotonic()
    if now - last_heartbeat < HEARTBEAT_SECONDS - SCHEDULE_SLACK_SECONDS:
        return last_heartbeat

    stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
    today = datetime.now(CET_ZONE).date()
    active_sites = [
        site for site in SITES
        if site.enabled and not (site.stop_checking_after and today > site.stop_checking_after)
    ]
    active_names = {site.name for site in active_sites}
    HEARTBEAT_SENT_SITES.intersection_update(active_names)
    if not active_sites:
        return now

    failed_sites = []
    for site in active_sites:
        if site.name in HEARTBEAT_SENT_SITES:
            continue
        if send_telegram_message(site, _format_heartbeat(site, stamp), html=True):
            HEARTBEAT_SENT_SITES.add(site.name)
            CHECK_HISTORY[site.name] = []
        else:
            failed_sites.append(site.name)

    if failed_sites:
        print(f"[{stamp}] Heartbeat delivery failed for {', '.join(failed_sites)}; will retry.")
        return last_heartbeat

    HEARTBEAT_SENT_SITES.clear()
    print(f"[{stamp}] Heartbeat sent.")
    return now


MPORTAL_POLL_SECONDS = int(os.environ.get("MPORTAL_POLL_SECONDS", str(30 * 60)))  # 30 min


def maybe_run_mportal_check(last_mportal_check: float) -> float:
    """Runs the mPortal status check if MPORTAL_POLL_SECONDS have elapsed
    since the last one, unless we're inside the 19:00-04:00 CEST mPortal
    blackout window (paused, no check/alert during that time). Returns
    the (possibly updated) last-run timestamp (time.monotonic())."""
    if not MPORTAL_ENABLED:
        return last_mportal_check

    now = time.monotonic()
    if now - last_mportal_check < MPORTAL_POLL_SECONDS:
        return last_mportal_check
    if in_mportal_blackout():
        stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
        print(f"[{stamp}] [mPortal] In blackout window "
              f"({MPORTAL_BLACKOUT_START_HOUR}:00-0{MPORTAL_BLACKOUT_END_HOUR}:00 CEST) — skipping check.")
        return now  # still advance the timer so we don't check again until the next interval
    run_mportal_check()
    return now


def main() -> None:
    """Runs forever, checking every POLL_SECONDS (default 900s / 15min).
    Set RUN_ONCE=1 to run a single check and exit (useful for testing
    or if you want to drive the interval with an external scheduler
    instead).

    Skips checks during the {BLACKOUT_START_HOUR}AM-{BLACKOUT_END_HOUR}AM
    CEST blackout window (site is especially likely to be down/flaky
    then) — sleeps until the window ends instead of polling through it.

    Sends a Telegram heartbeat every HEARTBEAT_SECONDS (default 30 min)
    so you know the watcher is still running, independent of whether an
    appointment was found.

    The separate mPortal application-status checker is disabled unless
    MPORTAL_ENABLED is explicitly changed.
    """
    poll_seconds = int(os.environ.get("POLL_SECONDS", "900"))

    if os.environ.get("RUN_ONCE"):
        wait = seconds_until_blackout_ends()
        if wait > 0:
            print(f"In blackout window ({BLACKOUT_START_HOUR}-{BLACKOUT_END_HOUR} CEST) — skipping this run.")
        else:
            run_check()
        if MPORTAL_ENABLED:
            run_mportal_check()
        return

    mportal_status = f", mPortal status every {MPORTAL_POLL_SECONDS}s" if MPORTAL_ENABLED else ""
    print(f"Starting watcher loop: checking every {poll_seconds}s, "
          f"heartbeat every {HEARTBEAT_SECONDS}s{mportal_status}. Ctrl+C to stop.")
    last_heartbeat = float("-inf")  # forces an immediate heartbeat on first loop
    last_mportal_check = float("-inf")  # forces an immediate mPortal check on first loop
    # Checks start every poll_seconds on a fixed schedule (not poll_seconds
    # *after* each check finishes), so slow page loads don't stretch the
    # interval — 15 min polls give exactly 2 checks per 30 min heartbeat.
    next_tick = time.monotonic()
    while True:
        last_heartbeat = maybe_send_heartbeat(last_heartbeat)
        last_mportal_check = maybe_run_mportal_check(last_mportal_check)

        wait = seconds_until_blackout_ends()
        if wait > 0:
            stamp = datetime.now(CET_ZONE).isoformat(timespec="seconds")
            print(f"[{stamp}] In blackout window ({BLACKOUT_START_HOUR}-{BLACKOUT_END_HOUR} CEST) — "
                  f"sleeping {int(wait)}s until it ends.")
            time.sleep(wait)
            next_tick = time.monotonic()
            continue
        run_check()
        next_tick += poll_seconds
        # A check that overran the whole interval starts the next one now
        # instead of firing a backlog of missed ticks.
        now = time.monotonic()
        next_tick = max(next_tick, now)
        time.sleep(next_tick - now)


if __name__ == "__main__":
    main()
