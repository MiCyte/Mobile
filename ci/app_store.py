#!/usr/bin/env python3
"""The App Store listing for MiCyte, written through the App Store Connect API.

    app_store.py read       # what App Store Connect holds now, and what submission still lacks
    app_store.py listing    # write store/listing.json where App Store Connect is empty: text,
                            # categories, age rating, price, territories (all but the
                            # listing's withheld ones); and the screenshots,
                            # review notes and build
    app_store.py submit     # listing, then submit the version for App Review
    app_store.py withdraw   # take a version waiting for review out of it ("Remove from Review"),
                            # so its locked fields can be written; `submit` sends it back

Run by .github/workflows/appstore.yml with the TestFlight workflow's key (ASC_KEY_ID,
ASC_ISSUER_ID, and the .p8 at ASC_KEY_PATH). BUILD names a build number; by default the newest
processed build of the listing's version. What only the operator can declare stays theirs:
the App Privacy answers (App Store Connect's web form; the API has none) and App Review's
contact and sign-in, written here only from REVIEW_* secrets when they are set.

Text the operator already typed into App Store Connect is theirs: a field is written only
where it is empty, or where listing.json's `replace` names it. `read` prints the listing text
(it is the public listing) and never the App Review sign-in or contact.

Every request goes to api.appstoreconnect.apple.com; nothing secret is printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

import jwt
import requests

API = "https://api.appstoreconnect.apple.com"
STORE = Path(__file__).resolve().parent.parent / "store"


class Refused(Exception):
    pass


class Client:
    def __init__(self) -> None:
        self.key = Path(os.environ["ASC_KEY_PATH"]).read_text()
        self.kid, self.iss = os.environ["ASC_KEY_ID"], os.environ["ASC_ISSUER_ID"]
        self.made = 0.0
        self.token = ""

    def _auth(self) -> dict:
        if time.time() - self.made > 600:
            now = int(time.time())
            self.token = jwt.encode({"iss": self.iss, "iat": now, "exp": now + 1080,
                                     "aud": "appstoreconnect-v1"}, self.key, algorithm="ES256",
                                    headers={"kid": self.kid, "typ": "JWT"})
            self.made = time.time()
        return {"Authorization": f"Bearer {self.token}"}

    def call(self, method: str, path: str, body: dict | None = None, *, ok404: bool = False):
        r = requests.request(method, API + path, json=body, timeout=60,
                             headers={**self._auth(), "Content-Type": "application/json"})
        if r.status_code == 404 and ok404:
            return None
        if r.status_code >= 400:
            errors = (r.json().get("errors") if r.content else None) or [{"detail": r.text[:300]}]
            # A 409 on submission names its reasons only under meta.associatedErrors (by the
            # resource each concerns), so those are part of what is refused.
            said = [f"{e.get('code', '')} {e.get('title', '')} {e.get('detail', '')}".strip()
                    for e in errors]
            for e in errors:
                for where, more in ((e.get("meta") or {}).get("associatedErrors") or {}).items():
                    said += [f"[{where}] {m.get('code', '')} {m.get('detail', '')}".strip() for m in more]
            raise Refused(f"{method} {path.split('?')[0]} -> {r.status_code}: " + "; ".join(said))
        return r.json() if r.content else {}

    def get(self, path: str, **kw):
        return self.call("GET", path, **kw)

    def all(self, path: str) -> list[dict]:
        out, page = [], self.get(path)
        while True:
            out += page.get("data") or []
            nxt = (page.get("links") or {}).get("next")
            if not nxt:
                return out
            page = self.get(nxt.removeprefix(API))


# What App Store Connect refuses, checked before anything is written: text over its limits
# (counted in bytes, which is never under Apple's count of characters) and screenshots of a
# size the display type does not take, portrait or landscape.
LIMITS = {"name": 30, "subtitle": 30, "promotional_text": 170, "keywords": 100,
          "description": 4000, "review_notes": 4000}
SHOT_SIZES = {"APP_IPHONE_67": {(1320, 2868), (1290, 2796), (1260, 2736)}}


def check(want: dict) -> None:
    over = [f"{k} {len(want[k].encode())}/{n}" for k, n in LIMITS.items()
            if len(want[k].encode()) > n]
    for kind, folder in want["screenshots"].items():
        files = sorted((STORE / folder).glob("*.png"))
        if len(files) > 10:
            over.append(f"{kind}: {len(files)} screenshots, at most 10")
        for f in files:
            head = f.read_bytes()[:24]
            w, h = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if kind in SHOT_SIZES and not {(w, h), (h, w)} & SHOT_SIZES[kind]:
                over.append(f"{f.name} is {w}x{h}, not a {kind} size")
    if over:
        raise Refused("App Store Connect would refuse: " + "; ".join(over))


def listing() -> dict:
    data = json.loads((STORE / "listing.json").read_text())
    data["description"] = (STORE / data["description_file"]).read_text().strip()
    data["review_notes"] = (STORE / data["review_notes_file"]).read_text().strip()
    return data


# ---- reading -------------------------------------------------------------------------------

def version_of(c: Client, app: str, want: str, *, create: bool) -> dict | None:
    versions = c.all(f"/v1/apps/{app}/appStoreVersions?filter[platform]=IOS&limit=50")
    mine = next((v for v in versions if v["attributes"]["versionString"] == want), None)
    if mine or not create:
        return mine
    return c.call("POST", "/v1/appStoreVersions", {"data": {
        "type": "appStoreVersions", "attributes": {"platform": "IOS", "versionString": want},
        "relationships": {"app": {"data": {"type": "apps", "id": app}}}}})["data"]


def editable_info(c: Client, app: str) -> dict:
    infos = c.all(f"/v1/apps/{app}/appInfos")
    done = {"READY_FOR_DISTRIBUTION", "READY_FOR_SALE", "REPLACED_WITH_NEW_INFO"}
    def state(i):
        a = i["attributes"]
        return a.get("state") or a.get("appStoreState") or ""
    return next((i for i in infos if state(i) not in done), infos[0])


def manual_prices(c: Client, price: dict | None) -> list[dict]:
    """The schedule's prices; none when no schedule was ever made (its id is then the app's,
    and asking for its prices answers 404)."""
    if not price:
        return []
    page = c.get(f"/v1/appPriceSchedules/{price['data']['id']}/manualPrices", ok404=True)
    return (page or {}).get("data") or []


def builds_of(c: Client, app: str, version: str) -> list[dict]:
    return c.all(f"/v1/builds?filter[app]={app}&filter[preReleaseVersion.version]={version}"
                 "&sort=-uploadedDate&limit=20&fields[builds]=version,processingState,uploadedDate,expired")


def read(c: Client, want: dict) -> list[str]:
    """Print what App Store Connect holds; return what submission still lacks."""
    app, lacks = want["app_id"], []
    a = c.get(f"/v1/apps/{app}?fields[apps]=name,bundleId,primaryLocale")["data"]["attributes"]
    print(f"app: {a['name']} ({a['bundleId']}), primary locale {a['primaryLocale']}")
    for v in c.all(f"/v1/apps/{app}/appStoreVersions?filter[platform]=IOS&limit=50"):
        va = v["attributes"]
        print(f"  version {va['versionString']}: {va.get('appVersionState') or va.get('appStoreState')}"
              f", release {va.get('releaseType')}")
    for b in builds_of(c, app, want["version"])[:6]:
        ba = b["attributes"]
        print(f"  build {ba['version']}: {ba['processingState']}, uploaded {ba['uploadedDate']}"
              + (", EXPIRED" if ba.get("expired") else ""))
    version = version_of(c, app, want["version"], create=False)
    if not version:
        return [f"no {want['version']} version yet (listing creates it)"]
    vid = version["id"]
    build = c.get(f"/v1/appStoreVersions/{vid}/build", ok404=True)
    built = (build or {}).get("data")
    print(f"  {want['version']} build attached: {built['attributes']['version'] if built else 'none'}")
    if not built:
        lacks.append("no build attached")
    if not version["attributes"].get("copyright"):
        lacks.append("copyright")
    locs = c.all(f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")
    loc = next((l for l in locs if l["attributes"]["locale"] == want["locale"]), None)
    if not loc:
        lacks.append(f"no {want['locale']} version text")
    else:
        la = loc["attributes"]
        for k in ("description", "keywords", "promotionalText", "supportUrl", "marketingUrl"):
            print(f"  {k}: {la.get(k)!r}")
        lacks += [k for k in ("description", "keywords", "supportUrl") if not la.get(k)]
        sets = c.all(f"/v1/appStoreVersionLocalizations/{loc['id']}/appScreenshotSets")
        for s in sets:
            shots = c.all(f"/v1/appScreenshotSets/{s['id']}/appScreenshots")
            print(f"  screenshots {s['attributes']['screenshotDisplayType']}: {len(shots)}")
        if not sets:
            lacks.append("no screenshots")
    info = editable_info(c, app)
    ia = info["attributes"]
    print(f"  app info: {ia.get('state') or ia.get('appStoreState')}")
    cats = {r: (c.get(f"/v1/appInfos/{info['id']}/{r}", ok404=True) or {}).get("data")
            for r in ("primaryCategory", "secondaryCategory")}
    print("  categories: " + ", ".join(f"{k}={(v or {}).get('id')}" for k, v in cats.items()))
    if not cats["primaryCategory"]:
        lacks.append("primary category")
    for l in c.all(f"/v1/appInfos/{info['id']}/appInfoLocalizations"):
        la = l["attributes"]
        print(f"  app info {la['locale']}: name {la.get('name')!r}, subtitle {la.get('subtitle')!r}, "
              f"privacy url {'set' if la.get('privacyPolicyUrl') else 'MISSING'}")
        if la["locale"] == want["locale"] and not la.get("privacyPolicyUrl"):
            lacks.append("privacy policy url")
    rating = (c.get(f"/v1/appInfos/{info['id']}/ageRatingDeclaration", ok404=True) or {}).get("data")
    if rating:
        print("  age rating: " + json.dumps(rating["attributes"], sort_keys=True))
        if any(v is None for k, v in rating["attributes"].items() if not k.startswith("ageRating")
               and k not in want["age_rating"]["leave"]):
            lacks.append("age rating unanswered")
    else:
        lacks.append("age rating")
    price = c.get(f"/v1/apps/{app}/appPriceSchedule", ok404=True)
    manual = manual_prices(c, price)
    print(f"  price schedule: {'set, ' + str(len(manual)) + ' manual price(s)' if manual else 'NONE'}")
    if not manual:
        lacks.append("price")
    avail = c.get(f"/v1/apps/{app}/appAvailabilityV2", ok404=True)
    if avail:
        withheld = want.get("withheld_territories") or {}
        on = [t for t in territory_availabilities(c, avail["data"]["id"]) if t["available"]]
        print(f"  availability: {len(on)} territories available"
              + (f", withheld: {', '.join(sorted(withheld))}" if withheld else ""))
        if not on:
            lacks.append("no territory available")
        still = sorted(t["territory"] for t in on if t["territory"] in withheld)
        if still:
            lacks.append("withheld but still available: " + ", ".join(still))
    else:
        print("  availability: NONE")
        lacks.append("availability")
    detail = (c.get(f"/v1/appStoreVersions/{vid}/appStoreReviewDetail", ok404=True) or {}).get("data")
    if detail:
        da = detail["attributes"]
        print("  review: contact " + ("set" if da.get("contactEmail") and da.get("contactPhone")
                                      else "MISSING") +
              f", sign-in required {da.get('demoAccountRequired')}, sign-in "
              + ("set" if da.get("demoAccountName") and da.get("demoAccountPassword") else "MISSING")
              + f", notes {len(da.get('notes') or '')} chars")
        if not (da.get("contactEmail") and da.get("contactPhone") and da.get("contactFirstName")):
            lacks.append("App Review contact (the operator's)")
        if da.get("demoAccountRequired") and not (da.get("demoAccountName")
                                                  and da.get("demoAccountPassword")):
            lacks.append("App Review sign-in (the operator's account)")
    else:
        lacks.append("App Review contact (the operator's)")
    subs = c.all(f"/v1/reviewSubmissions?filter[app]={app}&filter[platform]=IOS&limit=20")
    for s in subs[:4]:
        print(f"  review submission {s['id'][:8]}: {s['attributes'].get('state')}")
    print("  App Privacy: not readable through the API; the operator's answers in App Store Connect")
    return lacks


# ---- writing -------------------------------------------------------------------------------

def unset(held: dict, mine: dict, replace: list[str]) -> dict:
    """The fields of ``mine`` App Store Connect holds empty, or that ``replace`` names."""
    return {k: v for k, v in mine.items() if v and (k in replace or not held.get(k))}


def write_text(c: Client, want: dict, version: dict) -> str:
    vid, replace = version["id"], want.get("replace") or []
    attrs = unset(version["attributes"], {"copyright": want["copyright"],
                                          "releaseType": want["release_type"]}, replace)
    if attrs:
        c.call("PATCH", f"/v1/appStoreVersions/{vid}", {"data": {
            "type": "appStoreVersions", "id": vid, "attributes": attrs}})
    mine = {"description": want["description"], "keywords": want["keywords"],
            "promotionalText": want["promotional_text"], "supportUrl": want["support_url"],
            "marketingUrl": want["marketing_url"]}
    locs = c.all(f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")
    loc = next((l for l in locs if l["attributes"]["locale"] == want["locale"]), None)
    attrs = unset(loc["attributes"], mine, replace) if loc else mine
    if loc and attrs:
        c.call("PATCH", f"/v1/appStoreVersionLocalizations/{loc['id']}", {"data": {
            "type": "appStoreVersionLocalizations", "id": loc["id"], "attributes": attrs}})
    elif not loc:
        loc = c.call("POST", "/v1/appStoreVersionLocalizations", {"data": {
            "type": "appStoreVersionLocalizations",
            "attributes": {"locale": want["locale"], **attrs},
            "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": vid}}}}})["data"]
    print(f"  version text: wrote {sorted(attrs) or 'nothing (all set)'}")
    info = editable_info(c, want["app_id"])
    primary = (c.get(f"/v1/appInfos/{info['id']}/primaryCategory", ok404=True) or {}).get("data")
    if not primary or "categories" in replace:
        c.call("PATCH", f"/v1/appInfos/{info['id']}", {"data": {
            "type": "appInfos", "id": info["id"], "relationships": {
                "primaryCategory": {"data": {"type": "appCategories", "id": want["primary_category"]}},
                "secondaryCategory": {"data": {"type": "appCategories",
                                               "id": want["secondary_category"]}}}}})
        print("  categories written")
    names = {"name": want["name"], "subtitle": want["subtitle"],
             "privacyPolicyUrl": want["privacy_policy_url"]}
    infolocs = c.all(f"/v1/appInfos/{info['id']}/appInfoLocalizations")
    il = next((l for l in infolocs if l["attributes"]["locale"] == want["locale"]), None)
    if il:
        attrs = unset(il["attributes"], names, replace)
        if attrs:
            c.call("PATCH", f"/v1/appInfoLocalizations/{il['id']}", {"data": {
                "type": "appInfoLocalizations", "id": il["id"], "attributes": attrs}})
        print(f"  app info text: wrote {sorted(attrs) or 'nothing (all set)'}")
    else:
        c.call("POST", "/v1/appInfoLocalizations", {"data": {
            "type": "appInfoLocalizations", "attributes": {"locale": want["locale"], **names},
            "relationships": {"appInfo": {"data": {"type": "appInfos", "id": info["id"]}}}}})
    rating = (c.get(f"/v1/appInfos/{info['id']}/ageRatingDeclaration", ok404=True) or {}).get("data")
    if rating:
        # Every question this declaration holds, in ONE request: App Store Connect refuses an
        # answer sent without the others it requires. Yes/no questions are named in the
        # listing; every other is a level, answered NONE. Apple adds questions over time
        # (dating, shared location, social media by 2026), and one it adds that is neither
        # named nor a level is refused by name.
        answers = want["age_rating"]
        held = rating["attributes"]
        said = {k: (False if k in answers["false"] else "NONE") for k in held
                if k not in answers["leave"] and not k.startswith("ageRating")}
        c.call("PATCH", f"/v1/ageRatingDeclarations/{rating['id']}", {"data": {
            "type": "ageRatingDeclarations", "id": rating["id"], "attributes": said}})
        print(f"  age rating: {sum(v is False for v in said.values())} no, "
              f"{sum(v == 'NONE' for v in said.values())} none")
    return loc["id"]


def write_price(c: Client, app: str) -> None:
    price = c.get(f"/v1/apps/{app}/appPriceSchedule", ok404=True)
    if manual_prices(c, price):
        print("  price: already set")
        return
    points = c.all(f"/v1/apps/{app}/appPricePoints?filter[territory]=USA&limit=200"
                   "&fields[appPricePoints]=customerPrice")
    free = next(p for p in points if float(p["attributes"]["customerPrice"]) == 0.0)
    c.call("POST", "/v1/appPriceSchedules", {"data": {
        "type": "appPriceSchedules", "relationships": {
            "app": {"data": {"type": "apps", "id": app}},
            "baseTerritory": {"data": {"type": "territories", "id": "USA"}},
            "manualPrices": {"data": [{"type": "appPrices", "id": "${free}"}]}}},
        "included": [{"type": "appPrices", "id": "${free}", "attributes": {"startDate": None},
                      "relationships": {"appPricePoint": {"data": {"type": "appPricePoints",
                                                                    "id": free["id"]}}}}]})
    print("  price: free, from the US base territory")


def territory_availabilities(c: Client, avail_id: str) -> list[dict]:
    """Each territory's availability: its id, its territory's code (CHN) and whether it is on."""
    rows = c.all(f"/v2/appAvailabilities/{avail_id}/territoryAvailabilities?limit=200"
                 "&include=territory")
    out = [{"id": r["id"], "available": bool(r["attributes"].get("available")),
            "territory": (((r.get("relationships") or {}).get("territory") or {}).get("data")
                          or {}).get("id")} for r in rows]
    # Without its territory a row cannot be told withheld or not, and reading every row as
    # "not withheld" would report a withheld territory as off while it is still sold.
    if any(not t["territory"] for t in out):
        raise Refused("territory availabilities came back without their territories")
    return out


def write_availability(c: Client, want: dict) -> None:
    app, withheld = want["app_id"], want.get("withheld_territories") or {}
    avail = c.get(f"/v1/apps/{app}/appAvailabilityV2", ok404=True)
    if avail:
        print("  availability: already set")
        for t in territory_availabilities(c, avail["data"]["id"]):
            if t["available"] and t["territory"] in withheld:
                c.call("PATCH", f"/v1/territoryAvailabilities/{t['id']}", {"data": {
                    "type": "territoryAvailabilities", "id": t["id"],
                    "attributes": {"available": False}}})
                print(f"  availability: {t['territory']} withheld")
        return
    territories = [t for t in c.all("/v1/territories?limit=200") if t["id"] not in withheld]
    included = [{"type": "territoryAvailabilities", "id": f"${{t{i}}}",
                 "attributes": {"available": True},
                 "relationships": {"territory": {"data": {"type": "territories", "id": t["id"]}}}}
                for i, t in enumerate(territories)]
    c.call("POST", "/v2/appAvailabilities", {"data": {
        "type": "appAvailabilities", "attributes": {"availableInNewTerritories": True},
        "relationships": {
            "app": {"data": {"type": "apps", "id": app}},
            "territoryAvailabilities": {"data": [{"type": "territoryAvailabilities", "id": i["id"]}
                                                 for i in included]}}},
        "included": included})
    print(f"  availability: {len(territories)} territories, and new ones as Apple adds them")


def write_screenshots(c: Client, want: dict, loc_id: str) -> None:
    sets = {s["attributes"]["screenshotDisplayType"]: s for s in
            c.all(f"/v1/appStoreVersionLocalizations/{loc_id}/appScreenshotSets")}
    for kind, folder in want["screenshots"].items():
        files = sorted((STORE / folder).glob("*.png"))
        if not files:
            print(f"  screenshots {kind}: none in store/{folder}; left as App Store Connect has them")
            continue
        s = sets.get(kind) or c.call("POST", "/v1/appScreenshotSets", {"data": {
            "type": "appScreenshotSets", "attributes": {"screenshotDisplayType": kind},
            "relationships": {"appStoreVersionLocalization": {"data": {
                "type": "appStoreVersionLocalizations", "id": loc_id}}}}})["data"]
        for old in c.all(f"/v1/appScreenshotSets/{s['id']}/appScreenshots"):
            c.call("DELETE", f"/v1/appScreenshots/{old['id']}")
        for f in files:
            raw = f.read_bytes()
            shot = c.call("POST", "/v1/appScreenshots", {"data": {
                "type": "appScreenshots", "attributes": {"fileName": f.name, "fileSize": len(raw)},
                "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets",
                                                                "id": s["id"]}}}}})["data"]
            for op in shot["attributes"]["uploadOperations"]:
                part = raw[op["offset"]:op["offset"] + op["length"]]
                r = requests.request(op["method"], op["url"], data=part, timeout=120,
                                     headers={h["name"]: h["value"] for h in op["requestHeaders"]})
                if r.status_code >= 400:
                    raise Refused(f"upload of {f.name} -> {r.status_code}")
            c.call("PATCH", f"/v1/appScreenshots/{shot['id']}", {"data": {
                "type": "appScreenshots", "id": shot["id"],
                "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(raw).hexdigest()}}})
            for _ in range(30):
                state = (c.get(f"/v1/appScreenshots/{shot['id']}")["data"]["attributes"]
                         .get("assetDeliveryState") or {})
                if state.get("state") in ("COMPLETE", "FAILED"):
                    break
                time.sleep(2)
            if state.get("state") == "FAILED":
                raise Refused(f"{f.name}: {state.get('errors')}")
            print(f"  screenshot {kind} {f.name}: {state.get('state')}")


def write_review(c: Client, want: dict, vid: str) -> None:
    attrs = {"notes": want["review_notes"]}
    env = {k: os.environ.get(k, "").strip() for k in (
        "REVIEW_USERNAME", "REVIEW_PASSWORD", "REVIEW_FIRST_NAME", "REVIEW_LAST_NAME",
        "REVIEW_PHONE", "REVIEW_EMAIL")}
    if env["REVIEW_USERNAME"] and env["REVIEW_PASSWORD"]:
        attrs.update(demoAccountRequired=True, demoAccountName=env["REVIEW_USERNAME"],
                     demoAccountPassword=env["REVIEW_PASSWORD"])
    else:
        # The app opens on the network signed out (2026-12-01), so review needs no account.
        attrs.update(demoAccountRequired=False)
    for key, field in (("REVIEW_FIRST_NAME", "contactFirstName"), ("REVIEW_LAST_NAME", "contactLastName"),
                       ("REVIEW_PHONE", "contactPhone"), ("REVIEW_EMAIL", "contactEmail")):
        if env[key]:
            attrs[field] = env[key]
    detail = (c.get(f"/v1/appStoreVersions/{vid}/appStoreReviewDetail", ok404=True) or {}).get("data")
    if detail:
        held = detail["attributes"]
        if all(held.get(k) == v for k, v in attrs.items()):
            print("  review details: already as written")
            return
        # Once the details exist, Apple refuses an update that lacks the contact (first name,
        # last name, phone, email), even one that only changes the notes.
        if not all(held.get(f) or attrs.get(f) for f in (
                "contactFirstName", "contactLastName", "contactPhone", "contactEmail")):
            print("  review details: not updated; App Store Connect needs the App Review contact "
                  "first (App Review Information, or the REVIEW_* secrets)")
            return
        c.call("PATCH", f"/v1/appStoreReviewDetails/{detail['id']}", {"data": {
            "type": "appStoreReviewDetails", "id": detail["id"], "attributes": attrs}})
    else:
        c.call("POST", "/v1/appStoreReviewDetails", {"data": {
            "type": "appStoreReviewDetails", "attributes": attrs,
            "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": vid}}}}})
    print("  review notes written" + ("; sign-in from secrets" if "demoAccountName" in attrs else "")
          + ("; contact from secrets" if "contactEmail" in attrs else ""))


def attach_build(c: Client, want: dict, vid: str) -> None:
    wanted = os.environ.get("BUILD", "").strip()
    builds = [b for b in builds_of(c, want["app_id"], want["version"])
              if b["attributes"]["processingState"] == "VALID" and not b["attributes"].get("expired")]
    build = next((b for b in builds if not wanted or b["attributes"]["version"] == wanted), None)
    if not build:
        raise Refused(f"no processed build {wanted or ''} of {want['version']} yet")
    c.call("PATCH", f"/v1/appStoreVersions/{vid}/relationships/build",
           {"data": {"type": "builds", "id": build["id"]}})
    print(f"  build {build['attributes']['version']} attached")


def submit(c: Client, want: dict, vid: str) -> None:
    app = want["app_id"]
    open_ = [s for s in c.all(f"/v1/reviewSubmissions?filter[app]={app}&filter[platform]=IOS&limit=20")
             if s["attributes"].get("state") == "READY_FOR_REVIEW"]
    sub = open_[0] if open_ else c.call("POST", "/v1/reviewSubmissions", {"data": {
        "type": "reviewSubmissions", "attributes": {"platform": "IOS"},
        "relationships": {"app": {"data": {"type": "apps", "id": app}}}}})["data"]
    items = c.all(f"/v1/reviewSubmissions/{sub['id']}/items")
    if not items:
        c.call("POST", "/v1/reviewSubmissionItems", {"data": {
            "type": "reviewSubmissionItems", "relationships": {
                "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sub["id"]}},
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": vid}}}}})
    done = c.call("PATCH", f"/v1/reviewSubmissions/{sub['id']}", {"data": {
        "type": "reviewSubmissions", "id": sub["id"], "attributes": {"submitted": True}}})
    print(f"  submitted for App Review: {done['data']['attributes'].get('state')}")


def withdraw(c: Client, want: dict, vid: str) -> None:
    """App Store Connect's "Remove from Review": a version waiting for review has its text and
    screenshots locked. One already in review is left to finish."""
    waiting = [s for s in c.all(f"/v1/reviewSubmissions?filter[app]={want['app_id']}"
                                "&filter[platform]=IOS&limit=20")
               if s["attributes"].get("state") == "WAITING_FOR_REVIEW"]
    if not waiting:
        raise Refused("no submission is waiting for review, so none was withdrawn")
    for s in waiting:
        c.call("PATCH", f"/v1/reviewSubmissions/{s['id']}", {"data": {
            "type": "reviewSubmissions", "id": s["id"], "attributes": {"canceled": True}}})
    for _ in range(60):
        va = c.get(f"/v1/appStoreVersions/{vid}")["data"]["attributes"]
        state = va.get("appVersionState") or va.get("appStoreState")
        if state not in ("WAITING_FOR_REVIEW", "IN_REVIEW"):
            print(f"  withdrawn from App Review: version {want['version']} is {state}")
            return
        time.sleep(5)
    raise Refused(f"version still {state} five minutes after the withdrawal was asked")


def main(mode: str) -> int:
    c, want = Client(), listing()
    try:
        if mode == "withdraw":
            version = version_of(c, want["app_id"], want["version"], create=False)
            if not version:
                raise Refused(f"no version {want['version']}")
            withdraw(c, want, version["id"])
        if mode in ("listing", "submit"):
            check(want)
            print(f"writing the {want['version']} listing")
            version = version_of(c, want["app_id"], want["version"], create=True)
            loc_id = write_text(c, want, version)
            write_price(c, want["app_id"])
            write_availability(c, want)
            write_review(c, want, version["id"])
            attach_build(c, want, version["id"])
            write_screenshots(c, want, loc_id)
        lacks = read(c, want)
        if lacks:
            print("STILL LACKING: " + "; ".join(lacks))
        if mode == "submit":
            if lacks:
                print("not submitted: App Store Connect would refuse it while these lack")
                return 1
            submit(c, want, version["id"])
        return 0
    except Refused as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("read", "listing", "submit", "withdraw"):
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
