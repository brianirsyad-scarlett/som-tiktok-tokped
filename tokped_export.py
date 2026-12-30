"""Daily Tokopedia seller-center order export.

Meant to run unattended from launchd every day. By default it exports one day
at a time for the rolling window [today-45 days, today] -- pass --start/--end
to override for a manual backfill.

Tokopedia's export is asynchronous: clicking "Export" only queues a report in
the "Export history" list -- the actual file is only saved once you separately
click that row's own Download button, and at this account's order volume
(thousands/day) a single day's report can take a long time to generate, or
occasionally seem to never finish. So this runs in two phases instead of one
trigger-then-immediately-download step per day:

  Phase 1 (trigger_all_exports): queue all 45 days' reports, one at a time.
  Tokopedia's own report filename encodes the TRIGGER time, not the target
  date filter, and generation finishes in server-side order (which varies
  with each day's order volume), not trigger order -- so there's no way to
  work out afterwards which finished report belongs to which day. Instead,
  right after clicking Export for a given day, this watches the history list
  for the one new row that appears (still disabled/generating) and records
  that EXACT filename as the answer for that day. Ground truth, captured live,
  not inferred.

  Phase 2 (download_ready_reports): poll the Export history list and download
  each day's report by its exact recorded filename as soon as that filename's
  Download button is enabled. Anything still generating when Phase 2's timeout
  is hit is left pending -- rerun with --resume-dir to keep polling for it
  without re-triggering (which would just queue a duplicate report), since
  Tokopedia keeps generating it server-side regardless of whether this script
  is running.

Each file is downloaded locally first (into exports/<run-timestamp>/), renamed
to its target date, then copied into the OneDrive "TikTok Seller Data" folder --
launchd-driven Chrome downloads straight into an OneDrive-synced folder are
unreliable (same lesson as the SCRWMS/Alfamart automations), so keep the
browser writing locally only.
"""
import argparse
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException

from tokped_common import ORDERS_URL, EXPORTS_DIR, build_driver, ensure_logged_in, wait_clickable, close_stray_windows, tag_finder_file

ONEDRIVE_EXPORT_DIR = (
    "/Users/salesops/Library/CloudStorage/OneDrive-PT.OptoLumbungSejahtera/"
    "SOM/Anchanto Report/E-Commerce Data/TikTok Seller Data"
)

TRIGGERED_MAP_FILENAME = "triggered_map.json"

# Finds every "All order-<date>-<time>.csv" filename currently rendered in the
# Export history list, plus whether that row's Download button is disabled
# (still generating) -- restricted to this exact report type/pattern so it
# never picks up Tokopedia's other unrelated report types (e.g. "Untuk
# Dikirim pesanan..." shipping reminders) that share the same list.
ALL_ROWS_JS = r"""
const rows = [];
const all = Array.from(document.querySelectorAll('*'));
const seen = new Set();
for (const el of all) {
    if (el.children.length > 0) continue;
    const text = (el.textContent || '').trim();
    const m = text.match(/^(All order-\d{4}-\d{2}-\d{2}-\d{2}:\d{2}\.csv)$/);
    if (!m) continue;
    if (seen.has(m[1])) continue;
    seen.add(m[1]);
    let row = el;
    let disabled = true;
    for (let i = 0; i < 8 && row; i++) {
        row = row.parentElement;
        if (!row) break;
        const b = row.querySelectorAll('button');
        if (b.length > 0 && b.length < 5) {
            disabled = Array.from(b).some(x => x.disabled);
            break;
        }
    }
    rows.push({name: m[1], disabled});
}
return rows;
"""

CLICK_BY_NAME_JS = r"""
const targetName = arguments[0];
const buttons = Array.from(document.querySelectorAll('button')).filter(
    b => (b.innerText || '').trim() === 'Download' && !b.disabled
);
for (const btn of buttons) {
    let row = btn;
    let name = null;
    for (let i = 0; i < 6 && row; i++) {
        row = row.parentElement;
        if (!row) break;
        const m = (row.textContent || '').match(/(All order-\d{4}-\d{2}-\d{2}-\d{2}:\d{2}\.csv)/);
        if (m) { name = m[1]; break; }
    }
    if (name === targetName) {
        btn.scrollIntoView({block: 'center'});
        btn.click();
        return true;
    }
}
return false;
"""


# Exports started from the other order tabs are not named "All order-..." (the To-ship tab's is "Untuk Dikirim pesanan-...";
# the others are unknown), so the split-export path uses variants that accept any "<name>-YYYY-MM-DD-HH:MM.<csv|xlsx>".
_ANY_NAME = r"([^\n]*?-\d{4}-\d{2}-\d{2}-\d{2}:\d{2}\.(?:csv|xlsx))"
ALL_ROWS_JS_ANY = ALL_ROWS_JS.replace(r"/^(All order-\d{4}-\d{2}-\d{2}-\d{2}:\d{2}\.csv)$/", "/^" + _ANY_NAME + "$/")
CLICK_BY_NAME_JS_ANY = CLICK_BY_NAME_JS.replace(r"/(All order-\d{4}-\d{2}-\d{2}-\d{2}:\d{2}\.csv)/", "/" + _ANY_NAME + "/")


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", help="YYYY-MM-DD, defaults to 45 days before today")
    ap.add_argument("--end", help="YYYY-MM-DD, defaults to today")
    ap.add_argument("--days-back", type=int, default=45, help="used when --start is omitted")
    ap.add_argument("--download-timeout", type=int, default=1800, help="seconds to wait for reports to finish generating (phase 2)")
    ap.add_argument("--resume-dir", help="skip Phase 1 (no new exports triggered) and just keep polling/downloading the pending days recorded in this run's exports/<...>/triggered_map.json")
    ap.add_argument("--dates", help="comma-separated YYYY-MM-DD list of specific (possibly non-contiguous) days to re-export, instead of a --start/--end range -- e.g. for refreshing a scattered set of previously-downloaded days")
    return ap.parse_args()


def safe_click(driver, element):
    """Executes standard click with JS fallback if overlay intervenes."""
    try:
        element.click()
    except Exception:
        driver.execute_script("arguments[0].click();", element)


def generate_date_range(start_date, end_date):
    """Generates individual dates sequentially."""
    current = start_date
    while current <= end_date:
        yield current
        current += timedelta(days=1)


DAY_CELL_JS = """
const targetMonth = arguments[0], targetYear = arguments[1], day = arguments[2];
const headers = Array.from(document.querySelectorAll('.p-picker-header-value'));
for (const h of headers) {
    // Exact "MM/YYYY" match -- a loose .includes() check is a real bug: the
    // header format is "MM/YYYY" (e.g. "09/2026"), and for year 2026
    // specifically, month "02" is a substring of "2026" itself ("20-02-6"),
    // so .includes("02") && .includes("2026") was TRUE for every header in
    // 2026 regardless of which month was actually shown -- confirmed
    // 2026-09-28 as the cause of several dates silently exporting the wrong
    // month's data (day-of-month stayed right, month became whatever was
    // actually on screen).
    if (h.textContent.trim() !== (targetMonth + "/" + targetYear)) continue;
    // walk up from this month's header until we reach the ancestor that also
    // contains that month's day grid (the picker shows two months side by
    // side, so we must stay scoped to the matching panel, not just grab the
    // first day cell with a matching number from whichever panel is first).
    let node = h;
    for (let i = 0; i < 8 && node; i++) {
        node = node.parentElement;
        if (node && node.querySelector('.p-picker-cell-in-view')) {
            const cells = Array.from(node.querySelectorAll('.p-picker-cell-in-view .p-picker-date-value'));
            const match = cells.find(c => c.textContent.trim() === day);
            if (match) return match;
            break;
        }
    }
}
return null;
"""


def _any_header_matches(driver, target_month_str, target_year_str):
    """True if either visible calendar panel (the picker shows two months
    side by side) is already showing the target month/year.

    Requires an exact "MM/YYYY" match, not a substring check -- see
    DAY_CELL_JS's comment for why a loose .includes()-style check on month
    "02" falsely matches any 2026 header (the year "2026" itself contains
    "02" as a substring), which made navigate_to_target_month believe it had
    already reached February without ever actually navigating there.
    """
    target = f"{target_month_str}/{target_year_str}"
    for h in driver.find_elements(By.CSS_SELECTOR, '.p-picker-header-value'):
        if h.text.strip() == target:
            return True
    return False


def _current_header_month_year(driver):
    """Parses the first visible calendar panel's 'MM/YYYY' header text into
    (month, year), or None if it can't be read."""
    headers = driver.find_elements(By.CSS_SELECTOR, '.p-picker-header-value')
    if not headers:
        return None
    m = re.match(r"(\d{2})/(\d{4})", headers[0].text.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def navigate_to_target_month(driver, target_date):
    """Adjusts calendar view to match target month/year.

    Checks BOTH visible panels, not just the first -- a picker showing two
    months at once (e.g. Aug/Sep) only ever has one header match if the
    target is Sep, and checking just the first (Aug) panel would never
    match, clicking "previous" forever past the target with no way to stop.

    The picker's scroll position PERSISTS across separate Filter-panel opens
    within the same page session (confirmed 2026-09-28, re-exporting a
    scattered/non-contiguous list of dates): after processing a January day
    the view stays on Jan/Feb, and a later March target is FORWARD of that,
    not backward. A previous-only search can only ever find months further
    in the past than wherever the picker currently happens to be sitting --
    it silently searches the wrong direction and exhausts max_clicks. So the
    direction (the 'previous' or 'next' arrow) is chosen each call based on
    whether the target is before or after the currently-visible month, not
    hardcoded to 'previous'.
    """
    target_month_str = target_date.strftime("%m")
    target_year_str = target_date.strftime("%Y")
    max_clicks = 36  # 3 years in either direction is far more than this job ever needs

    if _any_header_matches(driver, target_month_str, target_year_str):
        return

    current = _current_header_month_year(driver)
    if current is None:
        forward = False  # can't tell -- fall back to the old backward-only search
    else:
        cur_month, cur_year = current
        target_total = target_date.year * 12 + target_date.month
        forward = target_total > (cur_year * 12 + cur_month)

    icon_class = "arco-icon-right" if forward else "arco-icon-left"

    for _ in range(max_clicks):
        try:
            if _any_header_matches(driver, target_month_str, target_year_str):
                return
            nav_btn = driver.find_element(
                By.XPATH, f"//*[contains(@class, '{icon_class}')]/ancestor::div[contains(@class, 'p-picker-header-icon')]"
            )
            safe_click(driver, nav_btn)
            time.sleep(0.5)
        except Exception as e:
            print(f"Calendar navigation warning: {e}")
            return

    raise RuntimeError(f"Could not navigate the date picker to {target_month_str}/{target_year_str}")


def find_day_cell(driver, target_date):
    return driver.execute_script(
        DAY_CELL_JS, target_date.strftime("%m"), target_date.strftime("%Y"), target_date.strftime("%d")
    )


def trigger_all_exports(driver, wait, dates):
    """Phase 1: queue one export per day, oldest to newest. `dates` is any
    iterable of datetime objects -- a contiguous generate_date_range() or an
    explicit scattered list (e.g. re-refreshing specific days). Returns
    {date: report_name} -- the exact filename Tokopedia assigned to each
    day's report, captured live right after triggering it (see module
    docstring for why this replaces position/order-based matching)."""
    print(f"Navigating to Orders page: {ORDERS_URL}")
    driver.get(ORDERS_URL)
    time.sleep(3)

    print("Selecting 'All' orders tab...")
    all_tab = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'div[data-log_click_for="all"]'))
    safe_click(driver, all_tab)
    time.sleep(1)

    triggered = {}
    main_handle = driver.current_window_handle
    last_used_minute = None  # see the wait-for-minute-rollover note below

    # 2026-12-03: a day now and then gets no history row within the wait (Oct 19 on 12-01, Nov 26 on 12-03),
    # which failed the whole night. Days that miss get one more pass after the rest are queued.
    to_queue = sorted(dates)
    for pass_no in (1, 2):
        for single_date in to_queue:
            formatted_date_log = single_date.strftime("%d %B %Y")
            print(f"\n--- Triggering export for: {formatted_date_log} ---")

            try:
                if len(driver.window_handles) > 1:
                    close_stray_windows(driver, main_handle)

                print("Opening Filter panel...")
                filter_btn = wait_clickable(
                    driver, wait,
                    (By.XPATH, "//span[text()='Filter'] | //*[contains(@class, 'sc-fnVmsx') and text()='Filter']"),
                )
                safe_click(driver, filter_btn)
                time.sleep(1)

                print("Opening Date Picker...")
                from_input = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'input[placeholder="From"]'))
                safe_click(driver, from_input)
                time.sleep(1)

                navigate_to_target_month(driver, single_date)

                day_cell = None
                for _ in range(10):
                    day_cell = find_day_cell(driver, single_date)
                    if day_cell is not None:
                        break
                    time.sleep(0.3)
                if day_cell is None:
                    raise RuntimeError(f"Could not find the day cell for {single_date:%Y-%m-%d} in the date picker")

                safe_click(driver, day_cell)
                time.sleep(0.3)
                # Re-find rather than reuse the same reference -- selecting a date
                # can cause a re-render that leaves the old element stale.
                day_cell = find_day_cell(driver, single_date) or day_cell
                safe_click(driver, day_cell)
                time.sleep(0.5)

                print("Applying filter...")
                apply_btn = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="apply"]'))
                safe_click(driver, apply_btn)
                time.sleep(2)

                print("Opening Export panel (export_entry)...")
                export_entry_btn = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export_entry"]'))
                safe_click(driver, export_entry_btn)
                time.sleep(1.5)

                # Snapshot the history list now that the panel (and its
                # pre-existing rows) is actually open and rendered -- snapshotting
                # before the panel opens sees ~0 rows, which would make every
                # pre-existing row look "new" below.
                before_names = {r["name"] for r in driver.execute_script(ALL_ROWS_JS)}

                # Tokopedia's own report filename only has MINUTE granularity
                # (e.g. "All order-2026-09-16-17:01.csv") and carries no other
                # identifying info -- two days triggered inside the same clock
                # minute get the literally identical, indistinguishable filename
                # (confirmed live: two separate DOM rows with the same text).
                # Since that name is the only handle Phase 2 has to click the
                # right row -- including on a completely fresh page load via
                # --resume-dir, where no DOM/JS state from this run survives --
                # the only reliable fix is to never let two days share a minute.
                if last_used_minute == datetime.now().strftime("%H:%M"):
                    while datetime.now().strftime("%H:%M") == last_used_minute:
                        time.sleep(1)

                print("Clicking Export (queues the report)...")
                export_confirm_btn = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export"]'))
                safe_click(driver, export_confirm_btn)

                new_name = None
                deadline = time.time() + 30
                while time.time() < deadline:
                    rows = driver.execute_script(ALL_ROWS_JS)
                    new_rows = [r["name"] for r in rows if r["name"] not in before_names]
                    if new_rows:
                        new_name = new_rows[0]
                        break
                    time.sleep(0.3)

                if not new_name:
                    raise RuntimeError("Export queued but no new report row appeared in history within 30s")

                triggered[single_date] = new_name
                last_used_minute = datetime.now().strftime("%H:%M")
                print(f"Queued export for {formatted_date_log} -> {new_name}")
                time.sleep(1)  # brief pacing buffer before the next trigger

            except Exception as day_err:
                print(f"WARNING: failed to queue export for {formatted_date_log}: {day_err}")
                continue

        to_queue = [d for d in sorted(dates) if d not in triggered]
        if not to_queue or pass_no == 2:
            break
        print(f"\nRetrying {len(to_queue)} day(s) that did not queue: {', '.join(f'{d:%Y-%m-%d}' for d in to_queue)}")

    return triggered


# ---- days over Tokopedia's 200K-orders-per-export cap (12 Dec 2026: 274,528 orders) -------------------------------
# "Export a maximum of 200K orders at one time". A day above that never queues (no new history row) and, because
# TikTok.parquet's build aborts on any missing day, one such day froze TikTok data for 11 days. Such a day is exported in
# pieces -- one order-status tab (and, for Shipped, one status) at a time, each under the cap -- and the pieces are merged.
# The merge is only accepted when the distinct Order IDs equal the "All" tab's order count for that day.
EXPORT_CAP = 200_000
SPLIT_TOLERANCE = 0.0002
SPLIT_PIECES = [  # (tab data-log_click_for, status radio text or None, [(filter field, [options]), ...])
    # 12 Dec 2026: Shipped/Delivered alone was ~190K orders and Tokopedia never finished generating it (>90 min), so it is cut
    # by order channel and, for LIVE (140K), by shipping provider. Anything not covered shows up as a count mismatch below.
    ("to_ship", None, []),
    ("shipped", "In transit", []),
    ("shipped", "Delivered", [("Order channel", ["Videos"])]),
    ("shipped", "Delivered", [("Order channel", ["Product cards"])]),
    ("shipped", "Delivered", [("Order channel", ["LIVE"]), ("Shipping provider", ["GoTo Logistics GTL", "J&T-MP", "J&T Cargo"])]),  # the providers other than J&T Express that have Delivered orders (12 Dec 2026); selecting all 13 returned 0
    ("shipped", "Delivered", [("Order channel", ["LIVE"]), ("Shipping provider", ["J&T Express"])]),
    # "Completed" grows as deliveries settle (135K orders on 30 Dec 2026) and then never finishes generating either: by channel.
    ("completed", None, [("Order channel", ["LIVE"])]),
    ("pending", None, []),
    ("cancellation", None, []),
    ("fail_delivery", None, []),
    # Selecting several providers at once only returned the first/last ones (68 orders instead of ~22K), so they go one by one.
    ("shipped", "Delivered", [("Order channel", ["LIVE"]), ("Shipping provider", ["GoTo Logistics GTL"])]),
    ("shipped", "Delivered", [("Order channel", ["LIVE"]), ("Shipping provider", ["J&T-MP"])]),
    ("shipped", "Delivered", [("Order channel", ["LIVE"]), ("Shipping provider", ["J&T Cargo"])]),
    ("completed", None, [("Order channel", ["Videos"])]),
    ("completed", None, [("Order channel", ["Product cards"])]),
]


def _orders_found(driver):
    txt = driver.find_element(By.TAG_NAME, "body").text
    m = re.search(r"([\d,]+) orders? found", txt)
    return int(m.group(1).replace(",", "")) if m else None


def _select_filter_options(driver, field, options):
    """Pick `options` in the Filters panel's `field` multi-select (placeholder text or label)."""
    for opt in options:
        el = driver.execute_script(
            "const t=arguments[0]; const c=[...document.querySelectorAll('input,span,div')].filter(e=>e.offsetParent!==null && "
            "((e.placeholder||'')===t || (e.children.length==0 && (e.textContent||'').trim()===t))); return c.length? c[0]:null", field)
        if el is None:
            raise RuntimeError(f"filter {field!r} not found")
        driver.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].click()", el)
        time.sleep(1.2)
        ok = driver.execute_script(
            "const o=[...document.querySelectorAll('[class*=option], [role=option]')].filter(e=>e.offsetParent!==null && "
            "(e.innerText||'').trim()===arguments[0]); if(!o.length) return false; o[0].click(); return true", opt)
        if not ok:
            raise RuntimeError(f"option {opt!r} not found in filter {field!r}")
        time.sleep(0.6)
    driver.find_element(By.XPATH, "//*[text()='Filters']").click()  # close the dropdown
    time.sleep(0.5)


def _open_day_in_tab(driver, wait, day, tab_key, status, filters=()):
    driver.get(ORDERS_URL)
    time.sleep(3)
    safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, f'div[data-log_click_for="{tab_key}"]')))
    time.sleep(2)
    safe_click(driver, wait_clickable(driver, wait, (By.XPATH, "//span[text()='Filter']")))
    time.sleep(1.5)
    if status:
        ok = driver.execute_script(
            "const r=[...document.querySelectorAll('.p-radio')].find(e=>(e.innerText||'').trim().startsWith(arguments[0]));"
            "if(!r) return false; r.click(); return true;", status)
        if not ok:
            raise RuntimeError(f"status option {status!r} not found in the {tab_key} tab")
    for field, options in filters:
        _select_filter_options(driver, field, options)
    if tab_key == "fail_delivery":  # this tab dates orders by "Time returned"; the day split is by "Time created"
        driver.execute_script(
            "const e=[...document.querySelectorAll('span,div')].find(x=>x.offsetParent!==null && x.children.length==0 && (x.textContent||'').trim()==='Time returned'); if(e) e.click()")
        time.sleep(1)
        ok = driver.execute_script(
            "const o=[...document.querySelectorAll('[class*=option], [role=option], li')].filter(e=>e.offsetParent!==null && (e.innerText||'').trim()==='Time created'); if(!o.length) return false; o[0].click(); return true")
        if not ok:
            raise RuntimeError("could not switch the Failed delivery tab to 'Time created'")
        time.sleep(0.8)
    safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, 'input[placeholder="From"]')))
    time.sleep(1)
    navigate_to_target_month(driver, day)
    cell = find_day_cell(driver, day)
    safe_click(driver, cell)
    time.sleep(0.3)
    safe_click(driver, find_day_cell(driver, day) or cell)
    time.sleep(0.5)
    safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="apply"]')))
    time.sleep(4)
    return _orders_found(driver)


OVERSIZE_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oversize_days.json")
PIECES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oversize_pieces")  # outside the run folder so the next night resumes
PIECES_MAX_AGE_H = 48  # unfinished pieces older than this are thrown away and the split starts over
OVERSIZE_REFRESH_DAYS = 7  # a split day costs ~1.5 h of Tokopedia report generation, and its numbers settle after a week or two


def _load_oversize_cache():
    try:
        return json.load(open(OVERSIZE_CACHE))
    except (OSError, ValueError):
        return {}


def _save_oversize_cache(cache):
    json.dump(cache, open(OVERSIZE_CACHE, "w"), indent=1, sort_keys=True)


def export_oversize_day(driver, wait, day, run_dir, download_timeout=3600, piece_dir=None):
    """Export `day` in pieces, merge them into run_dir/<day>.csv and return that file name. Raises unless the merged
    file covers exactly the day's order count. Resumable: pieces.json in piece_dir records each piece's queued report and
    downloaded file, so a rerun with the same piece_dir does not queue or download anything twice."""
    import pandas as pd

    total = _open_day_in_tab(driver, wait, day, "all", None)
    print(f"{day:%Y-%m-%d}: {total} orders in the All tab -- over the {EXPORT_CAP:,} cap, exporting in pieces")
    piece_dir = piece_dir or os.path.join(PIECES_DIR, f"{day:%Y-%m-%d}")
    state_path = os.path.join(piece_dir, "pieces.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    if state and time.time() - state.get("_started", 0) > PIECES_MAX_AGE_H * 3600:
        print(f"  unfinished pieces are over {PIECES_MAX_AGE_H} h old -- starting over")
        shutil.rmtree(piece_dir, ignore_errors=True)
        state = {}
    os.makedirs(piece_dir, exist_ok=True)
    state.setdefault("_started", time.time())

    def save():
        json.dump(state, open(state_path, "w"), indent=1)

    frames, last_minute = [], None
    for i, (tab_key, status, filters) in enumerate(SPLIT_PIECES):
        label = (tab_key + ('/' + status if status else '') + ''.join(f"/{f}={'+'.join(o) if len(o) < 4 else str(len(o)) + 'opts'}" for f, o in filters))
        st = state.setdefault(label, {})
        piece_path = os.path.join(piece_dir, f"{i}_{tab_key}_{(status or '').replace(' ', '')}.csv")  # index i keeps pieces distinct
        if not (st.get("file") and os.path.exists(piece_path)):
            if not st.get("name"):
                n = _open_day_in_tab(driver, wait, day, tab_key, status, filters)
                st["count"] = n
                if not n:
                    print(f"  {label}: 0 orders -- skipped")
                    st["skipped"] = True
                    save()
                    continue
                if n > EXPORT_CAP:
                    raise RuntimeError(f"{day:%Y-%m-%d} piece {label} still has {n:,} orders (> {EXPORT_CAP:,})")
                safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export_entry"]')))
                time.sleep(1.5)
                before = {r["name"] for r in driver.execute_script(ALL_ROWS_JS_ANY)}
                if last_minute == datetime.now().strftime("%H:%M"):  # report names only have minute resolution
                    while datetime.now().strftime("%H:%M") == last_minute:
                        time.sleep(1)
                safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export"]')))
                name, deadline = None, time.time() + 40
                while time.time() < deadline and not name:
                    new = [r["name"] for r in driver.execute_script(ALL_ROWS_JS_ANY) if r["name"] not in before]
                    name = new[0] if new else None
                    time.sleep(0.5)
                if not name:
                    raise RuntimeError(f"{day:%Y-%m-%d} piece {label}: export did not queue")
                last_minute = datetime.now().strftime("%H:%M")
                st["name"] = name
                save()
                print(f"  {label}: {n:,} orders queued as {name}")
            else:
                print(f"  {label}: resuming report {st['name']}")
                driver.get(ORDERS_URL)
                time.sleep(3)
            got, pend = download_ready_reports(driver, wait, {day: st["name"]}, run_dir, timeout=download_timeout,
                                               rows_js=ALL_ROWS_JS_ANY, click_js=CLICK_BY_NAME_JS_ANY, refresh_every=150)
            if pend:
                raise RuntimeError(f"{day:%Y-%m-%d} piece {label} did not finish generating (report {st['name']} -- rerun to resume)")
            os.rename(os.path.join(run_dir, got[day]), piece_path)
            st["file"] = os.path.basename(piece_path)
            save()
        if st.get("skipped"):
            continue
        df = pd.read_csv(piece_path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        print(f"    {label}: {len(df):,} rows, {df['Order ID'].nunique():,} orders (page said {st.get('count'):,})")
        frames.append(df)
    # Pieces are exported minutes apart, so an order can change status in between (In transit -> Delivered) and show up
    # in two pieces. Keep each order's rows from the LATEST piece only.
    seen, kept = set(), []
    for df in reversed(frames):
        ids = set(df["Order ID"])
        kept.append(df[~df["Order ID"].isin(seen)])
        seen |= ids
    merged = pd.concat(list(reversed(kept)), ignore_index=True).drop_duplicates()
    got_orders = merged["Order ID"].nunique()
    # Orders change status while the pieces are being exported (counts drift by tens of orders even inside one piece), so a
    # shortfall of up to 0.02% (12 Dec 2026: 11 of 274,528) is accepted and logged; anything larger is a missing piece.
    if got_orders < total * (1 - SPLIT_TOLERANCE) or got_orders > total * (1 + SPLIT_TOLERANCE):
        raise RuntimeError(f"{day:%Y-%m-%d}: pieces cover {got_orders:,} orders but the All tab says {total:,} -- not using them "
                           f"(pieces kept in {piece_dir})")
    if got_orders != total:
        print(f"{day:%Y-%m-%d}: NOTE pieces cover {got_orders:,} of {total:,} orders ({total - got_orders:+,} vs the All tab)")
    target = f"{day:%Y-%m-%d}.csv"
    merged.to_csv(os.path.join(run_dir, target), index=False, encoding="utf-8-sig")
    shutil.rmtree(piece_dir, ignore_errors=True)
    print(f"{day:%Y-%m-%d}: merged {len(merged):,} rows / {got_orders:,} orders -> {target}")
    return target


def _wait_for_expected_download(run_dir, expected_name, timeout=30):
    """Wait for the specific file this click should produce, not just "any
    new file" -- Tokopedia's own page can trigger unrelated downloads on its
    own (e.g. a periodic shipping-reminder report) once Chrome is told to
    allow downloads without prompting, and those can land in run_dir around
    the same time as ours. Matching "whatever's newest" risked renaming that
    unrelated file to our target date instead of the real one.

    Chrome sanitizes ':' (invalid in filenames) to '_' when saving, and may
    append " (1)", " (2)", etc. if a same-named file already exists in this
    run_dir (e.g. two reports triggered in the same minute).
    """
    base, ext = os.path.splitext(expected_name.replace(":", "_"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        matches = [
            f for f in os.listdir(run_dir)
            if f.startswith(base) and f.endswith(ext) and not f.endswith((".crdownload", ".tmp"))
        ]
        if matches:
            name = matches[0]
            path = os.path.join(run_dir, name)
            size1 = os.path.getsize(path)
            time.sleep(1)
            if os.path.exists(path) and os.path.getsize(path) == size1:
                return name
        time.sleep(0.5)
    return None


def download_ready_reports(driver, wait, triggered_map, run_dir, timeout=480, poll_interval=8,
                           rows_js=None, click_js=None, refresh_every=None):
    """Phase 2: poll the Export history list and download each day's report
    by its exact recorded filename as soon as that filename's Download button
    is enabled. Returns (downloaded, still_pending) where downloaded maps
    date -> local filename and still_pending is the list of dates that never
    finished generating within the timeout."""

    def panel_is_open():
        # Presence alone is unreliable -- "Export history" text can exist
        # elsewhere in the page (e.g. an embedded i18n string blob) even when
        # the panel was never actually opened, which previously made this
        # skip clicking export_entry and silently see zero rows all run.
        try:
            return any(
                el.is_displayed()
                for el in driver.find_elements(By.XPATH, "//*[contains(text(),'Export history')]")
            )
        except Exception:
            return False

    if not panel_is_open():
        export_entry_btn = wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export_entry"]'))
        safe_click(driver, export_entry_btn)
        try:
            WebDriverWait(driver, 10).until(lambda d: panel_is_open())
        except TimeoutException:
            print("WARNING: clicked to open the Export panel but it still doesn't look open")

    pending = dict(triggered_map)  # date -> report_name; shrinks as each completes
    downloaded = {}
    deadline = time.time() + timeout
    last_reload = time.time()

    while pending and time.time() < deadline:
        try:
            rows = {r["name"]: r["disabled"] for r in driver.execute_script(rows_js or ALL_ROWS_JS)}
        except Exception as e:
            print(f"WARNING: couldn't read export history rows: {e}")
            rows = {}

        matched_this_pass = False
        for target_date, report_name in list(pending.items()):
            if rows.get(report_name) is not False:
                continue  # not seen yet, or still generating (disabled)

            clicked = driver.execute_script(click_js or CLICK_BY_NAME_JS, report_name)
            if not clicked:
                continue
            new_file = _wait_for_expected_download(run_dir, report_name, timeout=30)
            if new_file:
                target_name = f"{target_date:%Y-%m-%d}{os.path.splitext(new_file)[1]}"
                target_path = os.path.join(run_dir, target_name)
                os.rename(os.path.join(run_dir, new_file), target_path)
                tag_finder_file(target_path)
                downloaded[target_date] = target_name
                del pending[target_date]
                print(f"Downloaded {target_name} (from '{report_name}')")
            else:
                print(f"WARNING: clicked Download for '{report_name}' but no new file appeared in {run_dir}")
            # Stop iterating this snapshot and re-query fresh next loop --
            # the list can re-render after a click, which would make the
            # rest of this snapshot's disabled/enabled info stale.
            matched_this_pass = True
            break

        if pending and not matched_this_pass:
            time.sleep(poll_interval)
            # The history list of a long-open page does not refresh by itself (12 Dec 2026: a finished report sat unseen for
            # 27 min), so the split-export path reloads the page and reopens the panel every `refresh_every` seconds.
            if refresh_every and time.time() - last_reload > refresh_every:
                last_reload = time.time()
                try:
                    driver.get(ORDERS_URL)
                    time.sleep(3)
                    safe_click(driver, wait_clickable(driver, wait, (By.CSS_SELECTOR, 'button[data-log_click_for="export_entry"]')))
                    time.sleep(2)
                except Exception as e:
                    print(f"WARNING: could not reload the export history: {e}")

    return downloaded, list(pending.keys())


def _save_pending_map(run_dir, triggered_map, pending_dates):
    """(Re)write triggered_map.json to just the days still not downloaded, so
    a later `--resume-dir` run knows exactly what's left to poll for -- and so
    the file disappears once nothing's left to resume."""
    map_path = os.path.join(run_dir, TRIGGERED_MAP_FILENAME)
    if not pending_dates:
        try:
            os.remove(map_path)
        except FileNotFoundError:
            pass
        return
    remaining = {d.strftime("%Y-%m-%d"): triggered_map[d] for d in pending_dates}
    with open(map_path, "w") as f:
        json.dump(remaining, f, indent=2)


def _copy_to_onedrive_with_retry(src, dest, attempts=5, delay=5):
    """Copy into the OneDrive folder without writing into the existing file.

    'OSError: [Errno 11] Resource deadlock avoided' (EDEADLK) comes from the File Provider when
    the destination is a cloud-only ("dataless") placeholder: writing into it makes OneDrive
    download it first. Since ~2026-10-20 every nightly overwrite failed this way (only the one
    brand-new file copied, 1/46). 2026-12-03: write a temp file next to it and os.replace() it over
    the placeholder instead, so the old content is never opened."""
    tmp = os.path.join(os.path.dirname(dest), f".{os.path.basename(dest)}.tmp")
    for attempt in range(1, attempts + 1):
        try:
            shutil.copyfile(src, tmp)
            shutil.copystat(src, tmp)
            os.replace(tmp, dest)
            return True
        except OSError as e:
            print(f"WARNING: copy attempt {attempt}/{attempts} failed for {os.path.basename(dest)}: {e}")
            try:
                os.remove(tmp)
            except OSError:
                pass
            if attempt < attempts:
                time.sleep(delay)
    print(f"ERROR: giving up copying {os.path.basename(dest)} to OneDrive after {attempts} attempts -- still in {os.path.dirname(src)}")
    return False


def _finish(run_dir, downloaded, pending, not_triggered=0):
    print(f"\n{len(downloaded)} file(s) downloaded to {run_dir}")

    if downloaded:
        os.makedirs(ONEDRIVE_EXPORT_DIR, exist_ok=True)
        copied = 0
        failed_in_a_row = 0
        for name in downloaded.values():
            if failed_in_a_row >= 3:
                print(f"OneDrive is not taking writes right now -- skipping the rest; onedrive_sync_tiktok.py copies them later")
                break
            dest = os.path.join(ONEDRIVE_EXPORT_DIR, name)
            if _copy_to_onedrive_with_retry(os.path.join(run_dir, name), dest):
                try:
                    tag_finder_file(dest)
                except Exception:
                    pass
                copied += 1
                failed_in_a_row = 0
            else:
                failed_in_a_row += 1
        print(f"Copied {copied}/{len(downloaded)} file(s) to {ONEDRIVE_EXPORT_DIR}")

    # Anything else sitting in run_dir is a report we did NOT ask for (e.g. an
    # unrelated report type, or a duplicate flushed alongside a real one) --
    # never copy those anywhere, and don't leave them cluttering local disk.
    stray = [f for f in os.listdir(run_dir) if os.path.isfile(os.path.join(run_dir, f)) and f not in downloaded.values() and f != TRIGGERED_MAP_FILENAME and not f.startswith(".")]
    if stray:
        print(f"\nRemoving {len(stray)} file(s) not matching a requested day (not copied anywhere): {stray}")
        for f in stray:
            os.remove(os.path.join(run_dir, f))

    if not_triggered:
        print(f"\n{not_triggered} day(s) failed to even queue an export this run.")
    if pending:
        pending_str = ", ".join(d.strftime("%Y-%m-%d") for d in pending)
        print(f"{len(pending)} day(s) queued but not ready within the timeout (rerun with --resume-dir {run_dir} to keep polling): {pending_str}")

    if not_triggered or pending:
        raise SystemExit(1)

    print("\nAll daily exports finished processing!")


def main():
    args = parse_args()

    if args.resume_dir:
        run_dir = args.resume_dir
        map_path = os.path.join(run_dir, TRIGGERED_MAP_FILENAME)
        with open(map_path) as f:
            raw_map = json.load(f)
        triggered = {datetime.strptime(k, "%Y-%m-%d"): v for k, v in raw_map.items()}
        print(f"Resuming: {len(triggered)} pending day(s) from {map_path}")

        driver = build_driver(download_dir=run_dir)
        wait = WebDriverWait(driver, 20)
        try:
            ensure_logged_in(driver, wait, interactive=False)
            driver.get(ORDERS_URL)
            downloaded, pending = download_ready_reports(driver, wait, triggered, run_dir, timeout=args.download_timeout)
        finally:
            driver.quit()

        _save_pending_map(run_dir, triggered, pending)
        _finish(run_dir, downloaded, pending)
        return

    if args.dates:
        dates = sorted(
            datetime.strptime(d.strip(), "%Y-%m-%d") for d in args.dates.split(",") if d.strip()
        )
        date_desc = f"{len(dates)} specific date(s): {', '.join(d.strftime('%Y-%m-%d') for d in dates)}"
    else:
        end_dt = datetime.strptime(args.end, "%Y-%m-%d") if args.end else datetime.now()
        start_dt = (
            datetime.strptime(args.start, "%Y-%m-%d") if args.start
            else end_dt - timedelta(days=args.days_back)
        )
        # Normalize to midnight so comparisons/iteration are calendar-day based.
        start_dt = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = end_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        dates = list(generate_date_range(start_dt, end_dt))
        date_desc = f"{start_dt:%Y-%m-%d} .. {end_dt:%Y-%m-%d}"

    # Days already exported in pieces within the last OVERSIZE_REFRESH_DAYS days are left alone (their merged file is in GCS).
    oversize = _load_oversize_cache()
    fresh_oversize = []
    for d in dates:
        k = d.strftime("%Y-%m-%d")
        if k in oversize and (datetime.now().date() - datetime.strptime(oversize[k], "%Y-%m-%d").date()).days < OVERSIZE_REFRESH_DAYS:
            fresh_oversize.append(d)
    if fresh_oversize:
        print(f"Skipping {len(fresh_oversize)} oversize day(s) exported in pieces within the last {OVERSIZE_REFRESH_DAYS} days: "
              f"{', '.join(d.strftime('%Y-%m-%d') for d in fresh_oversize)}")
        dates = [d for d in dates if d not in fresh_oversize]

    run_dir = os.path.join(EXPORTS_DIR, datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    os.makedirs(run_dir, exist_ok=True)

    print(f"Date range: {date_desc}")
    print(f"Local download dir: {run_dir}")

    driver = build_driver(download_dir=run_dir)
    wait = WebDriverWait(driver, 20)

    triggered, downloaded, pending = {}, {}, []
    kept_older = set()  # oversize days whose refresh failed but that already have a complete merged file in GCS
    try:
        ensure_logged_in(driver, wait, interactive=False)
        triggered = trigger_all_exports(driver, wait, dates)
        print(f"\n{len(triggered)}/{len(dates)} day(s) queued. Now polling for completed reports...")
        # Persist right away -- if this process dies mid Phase 2, `--resume-dir`
        # can still pick up every day that was successfully queued.
        _save_pending_map(run_dir, triggered, list(triggered.keys()))
        downloaded, pending = download_ready_reports(driver, wait, triggered, run_dir, timeout=args.download_timeout)
        # Days that would not queue because they are over the 200K-orders cap are exported in pieces instead.
        for day in [d for d in dates if d not in triggered]:
            try:
                n = _open_day_in_tab(driver, wait, day, "all", None)
                if n and n > EXPORT_CAP:
                    downloaded[day] = export_oversize_day(driver, wait, day, run_dir)
                    oversize[day.strftime("%Y-%m-%d")] = datetime.now().strftime("%Y-%m-%d")
                    _save_oversize_cache(oversize)
                else:
                    print(f"{day:%Y-%m-%d}: {n} orders -- not over the cap, so the queue failure is something else")
            except Exception as e:
                print(f"WARNING: split export of {day:%Y-%m-%d} failed: {type(e).__name__}: {str(e)[:300]}")
                if day.strftime("%Y-%m-%d") in oversize:
                    kept_older.add(day)
                    print(f"  ({day:%Y-%m-%d}: keeping the complete copy exported on {oversize[day.strftime('%Y-%m-%d')]}; next run resumes)")
    finally:
        driver.quit()

    _save_pending_map(run_dir, triggered, pending)
    not_triggered = len([d for d in dates if d not in triggered and d not in downloaded and d not in kept_older])
    _finish(run_dir, downloaded, pending, not_triggered=not_triggered)


if __name__ == "__main__":
    main()
