"""One site-native check-in per session, with before/after evidence (UTC+8)."""
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

HOST = "glados.cloud"
ORIGIN = "https://" + HOST
POST_PATH = "/api/user/checkin"
DAY = "2026-12-06"
ZONE = timezone(timedelta(hours=8))
CHECKIN = re.compile(r"(?:^|[:/_-])checkin(?:$|[:/_-])", re.I)


class Uncertain(Exception):
    """Only use fixed, non-sensitive messages."""


def site_day():
    return datetime.now(ZONE).date().isoformat()


def timestamp_ms(raw):
    if type(raw) in (int, float) and math.isfinite(raw) and 946684800000 <= raw < 4102444800000:
        return int(raw)
    if isinstance(raw, str):
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                return int(stamp.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            pass
    raise Uncertain("unreadable ledger timestamp")


def amount(raw):
    if isinstance(raw, bool):
        return None
    try:
        n = Decimal(str(raw))
        return int(n) if n.is_finite() and 0 <= n < 1000000 and n == n.to_integral_value() else None
    except (ValueError, InvalidOperation):
        return None


def daily_rows(data, day):
    if not isinstance(data, dict) or type(data.get("code")) is not int or data["code"] != 0 or not isinstance(data.get("history"), list):
        raise Uncertain("could not read points history")
    rows, seen, older = [], set(), False
    for row in data["history"]:
        if not isinstance(row, dict) or not isinstance(row.get("business"), str):
            raise Uncertain("unreadable ledger entry")
        ms = timestamp_ms(row.get("time"))
        date = datetime.fromtimestamp(ms / 1000, ZONE).date().isoformat()
        older |= date < day
        if date != day or not CHECKIN.search(row["business"]):
            continue
        rid = row.get("id")
        if rid is not None:
            if str(rid) in seen:
                continue
            seen.add(str(rid))
        rows.append((ms, amount(row.get("change"))))
    if not rows and not older and len(data["history"]) >= 10:
        raise Uncertain("visible history does not cover the start of the day")
    return rows


def reply_award(reply):
    if not isinstance(reply, dict):
        return None
    found = re.search(r"\bgot\s+(\d+)\s+points?\b|获得\s*(\d+)\s*(?:积分|点|分)", str(reply.get("message", "")), re.I)
    return amount(next(n for n in found.groups() if n is not None)) if found else None


def result(state, posts=0, **evidence):
    return {"outcome": state, "posts": posts, **evidence}


def reconcile(reply, before, after, started_ms, ended_ms, posts, http):
    code = reply.get("code") if isinstance(reply, dict) else None
    code = code if type(code) is int else None
    reward = reply_award(reply)
    fresh = list((Counter(after) - Counter(before)).elements()) if after is not None else None
    amounts = [n for _, n in fresh] if fresh is not None else None
    evidence = dict(http=http, code=code, response_points=reward, new_ledger_points=amounts)
    if isinstance(reply, dict) and (reply.get("reason") == "turnstile" or "cloudflare verification failed" in str(reply.get("message", "")).lower()):
        return result("HUMAN_VERIFICATION_REQUIRED", posts, **evidence)
    if http is not None and 200 <= http < 300 and (code == 1 or (isinstance(reply, dict) and reply.get("repeated") is True)):
        return result("REPEAT_NO_AWARD_ATTRIBUTED" if after else "UNCONFIRMED", posts, **evidence)
    if (posts == 1 and http is not None and 200 <= http < 300 and code == 0 and reward is not None
            and fresh is not None and len(fresh) == 1 and fresh[0][1] == reward
            and started_ms - 5000 <= fresh[0][0] <= ended_ms + 5000):
        return result("CONFIRMED_FIRST_CHECKIN", posts, **evidence)
    return result("UNCONFIRMED", posts, **evidence)


def account_cookies(raw):
    separator = r"\|\|\|" if "|||" in raw else r"[\r\n]+" if "\n" in raw or "\r" in raw else "&"
    lines = [re.sub(r"^cookie:\s*", "", x.strip().strip("\"'"), flags=re.I) for x in re.split(separator, raw) if x.strip()]
    if len(lines) != 2 or lines[0] == lines[1]:
        raise Uncertain("two distinct configured sessions are required")
    accounts = []
    for line in lines:
        jar = []
        for field in line.split(";"):
            name, eq, value = field.strip().partition("=")
            if eq and name and value:
                jar.append({"url": ORIGIN, "name": name, "value": value})
        if not jar:
            raise Uncertain("empty session")
        accounts.append(jar)
    return accounts


def path_matches(url, path):
    loc = urlsplit(url)
    return loc.scheme == "https" and loc.netloc == HOST and loc.path.rstrip("/") == path


def read_history(context):
    response = context.request.get(ORIGIN + "/api/user/points", headers={"Cache-Control": "no-store"},
                                   max_redirects=0, timeout=15000)
    try:
        if not response.ok:
            raise Uncertain("ledger HTTP " + str(response.status))
        return response.json()
    finally:
        response.dispose()


def trial(context, history=read_history, day=DAY, today=site_day, poll_delays=(0, 2, 5, 10)):
    if today() != day:
        return result("OUTSIDE_TARGET_DATE")
    before = daily_rows(history(context), day)
    if before:
        return result("SKIPPED_ALREADY_CHECKED", existing_ledger_points=[n for _, n in before])
    page = context.new_page()
    armed, posts, started_ms, verification = False, 0, None, "unknown"

    def guard(route):
        nonlocal armed, posts, started_ms
        request = route.request
        if request.method != "POST" or urlsplit(request.url).path.rstrip("/") != POST_PATH:
            return route.fallback()
        if not armed or not path_matches(request.url, POST_PATH) or verification != "clear" or today() != day:
            return route.abort()
        armed, posts, started_ms = False, 1, int(time.time() * 1000)
        route.fallback()

    def observe(response):
        nonlocal verification
        if not path_matches(response.url, POST_PATH + "/challenge"):
            return
        try:
            obj = response.json() if response.ok else {}
            if type(obj.get("code")) is not int or obj["code"] != 0 or not obj.get("nonce"):
                verification = "unknown"
            elif obj.get("turnstile") is False:
                verification = "clear"
            else:
                verification = "required" if obj.get("turnstile") else "unknown"
        except Exception:
            verification = "unknown"

    context.route("**/api/user/checkin*", guard)
    page.on("response", observe)
    reply, http = None, None
    try:
        response = page.goto(ORIGIN + "/console/checkin", wait_until="domcontentloaded", timeout=35000)
        if not response or not response.ok or not path_matches(page.url, "/console/checkin"):
            return result("SITE_OR_LOGIN_UNAVAILABLE")
        limit = time.monotonic() + 15
        while verification == "unknown" and time.monotonic() < limit:
            page.wait_for_timeout(150)
        if verification != "clear":
            return result("HUMAN_VERIFICATION_REQUIRED" if verification == "required" else "VERIFICATION_REQUIREMENT_UNKNOWN")
        button = page.locator("button.ckb")
        button.wait_for(state="visible", timeout=15000)
        # Another client can sign in while the site loads.
        before = daily_rows(history(context), day)
        if before:
            return result("SKIPPED_ALREADY_CHECKED", existing_ledger_points=[n for _, n in before])
        if today() != day:
            return result("OUTSIDE_TARGET_DATE")
        armed = True
        with page.expect_response(lambda resp: resp.request.method == "POST" and path_matches(resp.url, POST_PATH), timeout=25000) as incoming:
            button.click(timeout=10000)
        http = incoming.value.status
        reply = incoming.value.json()
    except Exception:
        if not posts:
            return result("SITE_SUBMISSION_UNAVAILABLE")
    finally:
        armed = False
    if not posts:
        return result("NO_SUBMISSION")
    after = None
    for delay in poll_delays:
        if delay:
            time.sleep(delay)
        try:
            after = daily_rows(history(context), day)
        except Exception:
            continue
        if after:
            break
    return reconcile(reply, before, after, started_ms, int(time.time() * 1000), posts, http)


def main():
    if site_day() != DAY:
        print("Outside the configured UTC+8 test date; no account access.")
        return 1
    from playwright.sync_api import sync_playwright
    accounts = account_cookies(os.environ.get("COOKIES", ""))
    failures = False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False)
        for index, jar in enumerate(accounts, 1):
            context = browser.new_context(timezone_id="Asia/Shanghai", service_workers="block")
            try:
                context.add_cookies(jar)
                observation = trial(context)
            except Uncertain as exc:
                observation = {"outcome": "INCONCLUSIVE", "reason": str(exc)}
            except Exception:
                observation = {"outcome": "INCONCLUSIVE"}
            finally:
                context.close()
            print("ACCOUNT_RESULT " + json.dumps({"account": index, **observation}, ensure_ascii=True), flush=True)
            failures |= observation["outcome"] not in {"CONFIRMED_FIRST_CHECKIN", "REPEAT_NO_AWARD_ATTRIBUTED", "SKIPPED_ALREADY_CHECKED"}
        browser.close()
    return int(failures)


if __name__ == "__main__":
    sys.exit(main())
