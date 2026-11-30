#!/usr/bin/env python3
"""Report what App Store Connect says about WARDEN's uploaded iOS builds.

An upload that printed "Upload succeeded" is not yet a build a tester can
install: App Store Connect processes it for 5-15 minutes and only then does it
show up in TestFlight as VALID. This asks the API directly, so the answer comes
from Apple rather than from a green export step.

Credentials are the same repository secrets the iOS build workflow uses; only
the key id and issuer id are needed for the token, and the .p8 is read from
disk rather than taken as an argument so it never lands in a process list.

    APP_STORE_CONNECT_KEY_ID=... APP_STORE_CONNECT_ISSUER_ID=... \
      ASC_KEY_PATH=/path/AuthKey.p8 python3 scripts/ios-build-status.py

A build that is VALID still reaches nobody until a TestFlight group holds it, so
`--groups` reports which groups exist and what they contain, and `--add-build-to`
puts the build in one. `hasAccessToAllBuilds` is Apple's "Enable automatic
distribution": when it is set, an upload joins the group on its own.

    ... python3 scripts/ios-build-status.py --build-number 10 --groups
    ... python3 scripts/ios-build-status.py --build-number 10 --add-build-to 'Internal'

`--await-testers` is the release gate the iOS build calls after its upload. It
waits for the build to leave PROCESSING and then for a TestFlight group that has
somebody in it to hold it. When no such group holds it, it adds the build to one
that has testers and keeps polling, printing what is missing every minute. It
fails only when that still has not landed by the deadline: a tag that reports
success while no tester can install the build is exactly the failure the gate
exists to catch.

The token is signed here with `openssl`, so the runner installs nothing.

Exit status: 0 everything looked fine, 1 the API call or configuration failed,
2 a build ended up FAILED or INVALID, 3 still processing when the wait ran out,
4 the build was VALID but still reached no tester.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.appstoreconnect.apple.com"
BUNDLE_ID = "us.innotel.warden"

HERE = Path(__file__).resolve().parent
# The reviewed listing copy, read here so a field can be compared with it rather
# than only reported as Apple holds it.
LISTING = HERE.parent / "mobile/store/ios/listing.json"

# What each state means to somebody waiting for a tester to install it.
MEANING = {
    "PROCESSING": "processing — App Store Connect is still reading the build",
    "VALID": "ready — it can be added to a TestFlight group",
    "FAILED": "processing failed — Apple emails the reason to the account holder",
    "INVALID": "invalid — App Store Connect rejected it, see the email or the API",
}


def utc(value: str) -> str:
    """App Store Connect timestamps carry an offset; the first 16 characters do
    not, and slicing them reports the upload in the account's local time."""
    try:
        return (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .strftime("%Y-%m-%d %H:%M UTC")
        )
    except ValueError:
        return value


# How a version leaves review, as the API names it. The option is not cosmetic:
# AFTER_APPROVAL goes to the store when App Review accepts the version, MANUAL
# waits in PENDING_DEVELOPER_RELEASE until somebody presses Release, and SCHEDULED
# waits for its earliest date. A version with no option set is released on
# whatever App Store Connect defaults to — which is the state the 1.0 submission
# was in, since nothing in this repository had ever written the field.
RELEASE_TYPES = ("MANUAL", "AFTER_APPROVAL", "SCHEDULED")

# The App Privacy questionnaire's answers, in the wording the console shows.
PRIVACY_ANSWERS = {
    "DATA_NOT_COLLECTED": "Data Not Collected",
    "DATA_COLLECTED": "Data Collected",
}

# Which commit each uploaded build was compiled from. App Store Connect knows a
# build number and nothing else — the binary carries no commit — so without this
# record "build 49" is a dead end: it names a file Apple holds, not code anyone
# can read. One entry per store build, keyed by version and build number.
BUILDS = HERE.parent / "mobile/store/ios/builds.json"


def release_meaning(release: str, earliest: str = "") -> str:
    """The release option as the sentence it means to somebody waiting for it."""
    if release == "AFTER_APPROVAL":
        return "automatic, when App Review approves it"
    if release == "MANUAL":
        return "manual — it waits in Pending Developer Release until somebody releases it"
    if release == "SCHEDULED":
        return (
            f"automatic, no earlier than {utc(earliest)}"
            if earliest
            else "automatic, no earlier than the date on the version"
        )
    return f"not a release option Apple knows ({release or 'empty'})"


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def der_signature_to_raw(der: bytes) -> bytes:
    """openssl writes an ECDSA signature as DER; JWT wants R and S, 32 bytes each."""
    index = 2
    if der[1] & 0x80:  # long-form length on the outer SEQUENCE
        index = 2 + (der[1] & 0x7F)
    if der[index] != 0x02:
        raise ValueError("unexpected signature encoding")

    r_length = der[index + 1]
    r = der[index + 2 : index + 2 + r_length]
    index += 2 + r_length

    if der[index] != 0x02:
        raise ValueError("unexpected signature encoding")
    s_length = der[index + 1]
    s = der[index + 2 : index + 2 + s_length]

    return int.from_bytes(r, "big").to_bytes(32, "big") + int.from_bytes(s, "big").to_bytes(32, "big")


def token(key_id: str, issuer_id: str, key_path: str) -> str:
    """An App Store Connect JWT, valid for twenty minutes."""
    issued = int(time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    claims = {"iss": issuer_id, "iat": issued, "exp": issued + 1200, "aud": "appstoreconnect-v1"}

    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode("utf-8")) for part in (header, claims)
    )

    signed = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", key_path, "-binary"],
        input=signing_input.encode("ascii"),
        capture_output=True,
    )
    if signed.returncode != 0:
        raise SystemExit(
            "could not sign the token with the .p8 at that path — "
            "is it the App Store Connect key, and is the file readable?\n"
            + signed.stderr.decode("utf-8", "replace").strip()
        )

    return f"{signing_input}.{b64url(der_signature_to_raw(signed.stdout))}"


def get(path: str, bearer: str, params: dict[str, str] | None = None) -> dict:
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        if error.code == 401:
            raise SystemExit(
                "App Store Connect refused the token (401). The key id, the issuer id "
                "or the key itself is wrong, or the key has been revoked.\n" + body
            )
        raise SystemExit(f"App Store Connect returned {error.code} for {path}:\n{body}")


def read(path: str, bearer: str, params: dict[str, str] | None = None) -> tuple[dict | None, str]:
    """A GET whose refusal is an answer rather than a crash.

    Three of the fields a submission needs are not guaranteed to be readable:
    the App Privacy answers are not in the API's published field list at all, a
    price schedule that was never set answers 404 for its prices, and Apple's
    schema changes. None of those is a reason to stop reporting everything else,
    so the failure comes back as text beside a None payload and the row says
    what could not be read. A 401 stays fatal: a rejected token says nothing
    about the listing.
    """
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return json.load(response), ""
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        if error.code == 401:
            raise SystemExit(
                "App Store Connect refused the token (401). The key id, the issuer id "
                "or the key itself is wrong, or the key has been revoked.\n" + body
            )
        return None, f"HTTP {error.code}"
    except urllib.error.URLError as error:
        return None, f"no answer from App Store Connect ({error.reason})"


def app_id(bearer: str) -> str:
    found = get("/v1/apps", bearer, {"filter[bundleId]": BUNDLE_ID, "fields[apps]": "bundleId"})
    data = found.get("data") or []
    if not data:
        raise SystemExit(
            f"no app record for {BUNDLE_ID} in App Store Connect. Create it under Apps -> "
            "+ -> New App before a build has anywhere to land."
        )
    return data[0]["id"]


def apps(bearer: str) -> list[dict]:
    """Every app record in the account.

    A bundle id is only meaningful against an app record, and nothing in this
    repository can say which records exist — an identifier somebody saw in the
    portal may belong to another app entirely, or to an app whose code is in
    another repository. Asking Apple settles it.
    """
    payload = get("/v1/apps", bearer, {"fields[apps]": "name,bundleId,sku", "limit": "200"})
    rows = []
    for row in payload.get("data") or []:
        attributes = row.get("attributes") or {}
        rows.append(
            {
                "bundle": attributes.get("bundleId") or "?",
                "name": attributes.get("name") or "?",
                "sku": attributes.get("sku") or "",
            }
        )
    return rows


def list_apps(bearer: str) -> int:
    rows = apps(bearer)
    if not rows:
        print("this App Store Connect account holds no app records at all.")
        return 0
    width = max(len(row["bundle"]) for row in rows)
    print(f"{len(rows)} app record(s) in App Store Connect:\n")
    for row in sorted(rows, key=lambda r: r["bundle"]):
        print(f"{row['bundle'].ljust(width)}  {row['name']}  (sku {row['sku'] or '-'})")
    return 0


def builds(bearer: str, app: str, limit: int) -> list[dict]:
    """The most recent builds, newest first, with the marketing version attached."""
    payload = get(
        "/v1/builds",
        bearer,
        {
            "filter[app]": app,
            "sort": "-uploadedDate",
            "limit": str(limit),
            "include": "preReleaseVersion",
            "fields[builds]": "version,uploadedDate,processingState,expired,preReleaseVersion",
        },
    )

    marketing = {
        item["id"]: item["attributes"].get("version")
        for item in payload.get("included") or []
        if item.get("type") == "preReleaseVersions"
    }

    rows = []
    for build in payload.get("data") or []:
        attributes = build["attributes"]
        relation = (build.get("relationships") or {}).get("preReleaseVersion", {}).get("data") or {}
        rows.append(
            {
                "id": build["id"],
                "marketing": marketing.get(relation.get("id"), "?"),
                "number": attributes.get("version") or "?",
                "state": attributes.get("processingState") or "?",
                "uploaded": utc(attributes.get("uploadedDate") or "?"),
                "expired": bool(attributes.get("expired")),
            }
        )
    return rows


def describe(rows: list[dict]) -> str:
    width = max((len(f"{r['marketing']} ({r['number']})") for r in rows), default=0)
    lines = []
    for row in rows:
        label = f"{row['marketing']} ({row['number']})".ljust(width)
        expired = "  [expired: installs disabled]" if row["expired"] else ""
        lines.append(f"{label}  {row['uploaded']}  {row['state']}{expired}")
        lines.append(f"{' ' * width}  {MEANING.get(row['state'], 'unknown state')}")
        lines.append(f"{' ' * width}  {source_line(row['marketing'], row['number'])}")
    return "\n".join(lines)


def summarise(rows: list[dict], wait_minutes: int) -> None:
    """The same table in the run's summary page, where it is easier to read."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target or not rows:
        return
    with open(target, "a", encoding="utf-8") as summary:
        summary.write("| Version | Uploaded | State | Means |\n| --- | --- | --- | --- |\n")
        for row in rows:
            summary.write(
                f"| {row['marketing']} ({row['number']}) | {row['uploaded']} "
                f"| {row['state']} | {MEANING.get(row['state'], 'unknown state')} |\n"
            )
        if wait_minutes:
            summary.write(f"\nWaited up to {wait_minutes} minutes for processing to finish.\n")


def post(path: str, bearer: str, payload: dict, conflict_is_ok: bool = False) -> None:
    request = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45):
            return
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        if error.code == 409:
            # 409 is "already in that group, or not VALID yet". The release gate
            # asks for the assignment itself, so a 409 means somebody or
            # something got there first — the next poll decides, not this call.
            if conflict_is_ok:
                return
            raise SystemExit(
                "App Store Connect refused the change (409): the build is already in "
                "that group, or it is not VALID yet.\n" + body
            )
        raise SystemExit(f"App Store Connect returned {error.code} for {path}:\n{body}")


def beta_groups(bearer: str, app: str) -> list[dict]:
    """TestFlight groups, each with the build numbers currently assigned to it.

    `hasAccessToAllBuilds` is the API's name for "Enable automatic distribution":
    with it set, an upload reaches the group without anyone adding it by hand.
    """
    payload = get(
        "/v1/betaGroups",
        bearer,
        {
            "filter[app]": app,
            "limit": "50",
            "include": "builds",
            "fields[builds]": "version",
            "limit[builds]": "50",
        },
    )

    numbered = {
        item["id"]: item["attributes"].get("version")
        for item in payload.get("included") or []
        if item.get("type") == "builds"
    }

    groups = []
    for group in payload.get("data") or []:
        attributes = group["attributes"]
        assigned = (group.get("relationships") or {}).get("builds", {}).get("data") or []
        groups.append(
            {
                "id": group["id"],
                "name": attributes.get("name") or "?",
                "internal": bool(attributes.get("isInternalGroup")),
                "all_builds": bool(attributes.get("hasAccessToAllBuilds")),
                # Which builds, not just their numbers: whether *this* upload is
                # in a group is asked by id, because two builds can share a
                # number on different marketing versions.
                "build_ids": [item["id"] for item in assigned],
                "builds": sorted(
                    (numbered.get(item["id"], "?") for item in assigned),
                    key=lambda value: (len(value), value),
                ),
            }
        )
    return groups


def testers(bearer: str, group: str) -> list[str]:
    """The people in a group. Only App Store Connect users can be internal
    testers, and a build reaches nobody whose Apple ID is not on this list."""
    payload = get(
        f"/v1/betaGroups/{group}/betaTesters",
        bearer,
        {"limit": "200", "fields[betaTesters]": "email,firstName,lastName"},
    )
    people = []
    for person in payload.get("data") or []:
        attributes = person["attributes"]
        name = " ".join(filter(None, [attributes.get("firstName"), attributes.get("lastName")]))
        email = attributes.get("email") or "?"
        people.append(f"{name} <{email}>" if name else email)
    return sorted(people)


def describe_groups(groups: list[dict]) -> str:
    if not groups:
        return (
            "no TestFlight groups yet. TestFlight -> Internal Testing -> + creates one; "
            "without a group no build is visible in the TestFlight app."
        )
    lines = []
    for group in groups:
        kind = "internal" if group["internal"] else "external"
        if group["all_builds"]:
            delivery = "automatic (every build joins it on its own)"
        else:
            delivery = "manual (builds must be added)"
        assigned = ", ".join(group["builds"]) if group["builds"] else "none"
        lines.append(f"{group['name']}  [{kind}]")
        lines.append(f"  distribution: {delivery}")
        lines.append(f"  builds: {assigned}")
        people = group.get("testers") or []
        lines.append("  testers: " + (", ".join(people) if people else "none — nobody can install it yet"))
    return "\n".join(lines)


def assign_to_group(
    groups: list[dict], name: str, build: dict, bearer: str, conflict_is_ok: bool = False
) -> None:
    wanted = [group for group in groups if group["name"].casefold() == name.casefold()]
    if not wanted:
        known = ", ".join(group["name"] for group in groups) or "none"
        raise SystemExit(f"no TestFlight group called {name!r}. Existing groups: {known}")
    group = wanted[0]
    if group["all_builds"] or build["id"] in group["build_ids"]:
        print(f"{build['marketing']} ({build['number']}) is already in {group['name']}.")
        return
    post(
        f"/v1/betaGroups/{group['id']}/relationships/builds",
        bearer,
        {"data": [{"type": "builds", "id": build["id"]}]},
        conflict_is_ok=conflict_is_ok,
    )
    print(f"Added {build['marketing']} ({build['number']}) to {group['name']}.")


def note(text: str) -> None:
    """One line in the run's summary page, where a release is read afterwards."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as summary:
        summary.write(text + "\n")


def availability(bearer: str, app: str, build: dict) -> tuple[bool, str, dict | None]:
    """Whether a tester can install this build, what stands in the way, and what
    would fix it.

    A VALID build is only *processed*. It reaches a phone when a TestFlight group
    holds it and that group has somebody in it — a group with no testers accepts
    the build and emails nobody, which looks the same as success everywhere the
    release job could see. So the answer comes from the API, and the third value
    is the group to add the build to when adding it would help: a group that has
    testers and does not hold it yet. None means waiting is the only option left,
    or the account cannot be fixed from here at all.
    """
    groups = beta_groups(bearer, app)
    if not groups:
        return False, (
            "no TestFlight group exists, so no build can be installed — "
            "TestFlight -> Internal Testing -> + creates one"
        ), None

    for group in groups:
        group["testers"] = testers(bearer, group["id"])

    holding = [group for group in groups if group["all_builds"] or build["id"] in group["build_ids"]]
    reached = [group for group in holding if group["testers"]]
    if reached:
        names = ", ".join(
            f"{group['name']} ({len(group['testers'])} tester{'s' if len(group['testers']) != 1 else ''})"
            for group in reached
        )
        return True, "in " + names, None

    holding_ids = {group["id"] for group in holding}
    candidates = [group for group in groups if group["testers"] and group["id"] not in holding_ids]
    # Internal groups first, because they install without Beta App Review; then the
    # widest audience; then the name, so the same account state always picks the
    # same group and two runs cannot disagree about where a build went.
    candidates.sort(key=lambda group: (not group["internal"], -len(group["testers"]), group["name"].casefold()))
    if candidates:
        best = candidates[0]
        people = f"{len(best['testers'])} tester{'s' if len(best['testers']) != 1 else ''}"
        if holding:
            names = ", ".join(group["name"] for group in holding)
            missing = f"{names} holds build {build['number']} but has no tester"
        else:
            missing = f"no TestFlight group holds build {build['number']}"
        return False, f"{missing}, and {best['name']} has {people} but does not hold it", best

    if holding:
        names = ", ".join(group["name"] for group in holding)
        return False, (
            f"build {build['number']} is in {names}, but no tester belongs to "
            "any TestFlight group — nobody is emailed and the TestFlight app lists "
            "nothing for them"
        ), None

    names = ", ".join(group["name"] for group in groups)
    return False, (
        f"no TestFlight group holds build {build['number']} and no group has a tester "
        f"(groups: {names}) — add a tester under App Store Connect -> TestFlight"
    ), None


def await_testers(bearer: str, app: str, build: dict, deadline: float) -> int:
    """Block until the build is installable, adding it to a group if nobody holds it.

    Failing is the last resort, not the first: a tag whose build App Store Connect
    processed but nobody can install is a release that reached no one, and waiting
    for a human to press *Add Builds* is exactly the gap this gate exists to close.
    So when no group with a tester holds the build it adds it to one, says which,
    and keeps polling. It exits non-zero only when that assignment never lands.
    """
    label = f"{build['marketing']} ({build['number']})"
    assigned: set[str] = set()
    while True:
        ready, detail, candidate = availability(bearer, app, build)
        if ready:
            print(f"\n{label} is available to testers: {detail}")
            note(f"{label} is available to testers {detail}.")
            return 0

        if candidate is not None and candidate["id"] not in assigned:
            group = candidate["name"]
            print(f"\n{label} is not installable: {detail}.\nAdding it to {group}.")
            assign_to_group([candidate], group, build, bearer, conflict_is_ok=True)
            assigned.add(candidate["id"])
            note(f"{label} was added to {group}: no TestFlight group with a tester held it.")
            # Straight back to the API: if the assignment landed, the next pass
            # says so, and if it has not appeared yet this group is skipped and
            # the loop waits like any other.
            continue

        if time.monotonic() >= deadline:
            print(f"\n::error::{label} is {build['state']} but never became installable: {detail}.")
            note(f"{label} never reached a tester: {detail}.")
            return 4
        print(f"\n{label} is {build['state']} but not installable yet — {detail}.\nChecking again in 60s…")
        time.sleep(60)


def select_target(rows: list[dict], build_number: str) -> dict | None:
    """The build the caller is asking about, or None if it is not listed yet."""
    if not build_number:
        return rows[0] if rows else None
    wanted = [row for row in rows if str(row["number"]) == str(build_number)]
    return wanted[0] if wanted else None


# The two screenshot sets App Store Connect requires from a universal app, by
# the API's own display-type names.
#
# The names lag the store's labels. Apple calls the largest iPhone the "6.9-inch
# display" in App Store Connect, but the API value is still APP_IPHONE_67, which
# accepts 1260x2736, 1290x2796 and 1320x2868 — the 6.9-inch screen sizes. The
# 13-inch iPad slot is APP_IPAD_PRO_3GEN_129, which accepts 2048x2732 and
# 2064x2752.
#
# Matching the family instead ("APP_IPHONE") was this check's first version, and
# it read ok for a 6.5-inch or 6.1-inch set — sizes App Store Connect refuses at
# submission. What is required is the slot, not any set from the family.
REQUIRED_SHOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('iPhone 6.9"', ("APP_IPHONE_67",)),
    ('iPad 13"', ("APP_IPAD_PRO_3GEN_129",)),
)
MIN_SHOTS_PER_SIZE = 3


def newest_version(bearer: str, app: str) -> dict:
    """The version page a submission is made against, with its build, its
    per-language text and its review notes attached."""
    # App Store Connect exposes versions only under their app; the top-level
    # collection answers 403 FORBIDDEN_ERROR rather than an empty list.
    payload = get(
        f"/v1/apps/{app}/appStoreVersions",
        bearer,
        {
            "filter[platform]": "IOS",
            "limit": "50",
            "include": "build,appStoreVersionLocalizations,appStoreReviewDetail",
        },
    )
    data = payload.get("data") or []
    if not data:
        raise SystemExit(
            "no iOS version page exists yet. App Store Connect -> Apps -> WARDEN -> "
            "the iOS version must exist before a build can be attached to it."
        )
    # The sub-collection refuses `sort`, so the newest is chosen here.
    # `included` holds every version's children, so pick the one being reported.
    version = max(data, key=lambda item: item["attributes"].get("createdDate") or "")
    payload = get(
        f"/v1/appStoreVersions/{version['id']}",
        bearer,
        {"include": "build,appStoreVersionLocalizations,appStoreReviewDetail"},
    )
    included = payload.get("included") or []

    def first(kind: str) -> dict | None:
        return next((item for item in included if item.get("type") == kind), None)

    return {
        "id": version["id"],
        "version": version["attributes"].get("versionString") or "?",
        "state": version["attributes"].get("appStoreState") or "?",
        # The copyright line shown on the product page. App Store Connect refuses
        # the submission without it, and it is not one of the localized fields.
        "copyright": (version["attributes"].get("copyright") or "").strip(),
        # How the version leaves review once App Review accepts it.
        "release": (version["attributes"].get("releaseType") or "").strip(),
        "earliest": (version["attributes"].get("earliestReleaseDate") or "").strip(),
        "build": first("builds"),
        "review": first("appStoreReviewDetails"),
        "localizations": [item for item in included if item.get("type") == "appStoreVersionLocalizations"],
    }


def screenshots(bearer: str, localization: str) -> list[dict]:
    sets = get(
        f"/v1/appStoreVersionLocalizations/{localization}/appScreenshotSets",
        bearer,
        {"limit": "50"},
    )
    rows = []
    for shot_set in sets.get("data") or []:
        shots = get(
            f"/v1/appScreenshotSets/{shot_set['id']}/appScreenshots",
            bearer,
            {"limit": "50"},
        )
        rows.append(
            {
                "display": shot_set["attributes"].get("screenshotDisplayType") or "?",
                "count": len(shots.get("data") or []),
            }
        )
    return rows


def app_info(bearer: str, app: str) -> dict:
    payload = get(
        f"/v1/apps/{app}/appInfos",
        bearer,
        {
            "limit": "5",
            "include": "appInfoLocalizations,primaryCategory,ageRatingDeclaration",
        },
    )
    included = payload.get("included") or []
    info = (payload.get("data") or [{}])[0]
    return {
        "category": next((i for i in included if i.get("type") == "appCategories"), None),
        "localizations": [i for i in included if i.get("type") == "appInfoLocalizations"],
        "rating": next((i for i in included if i.get("type") == "ageRatingDeclarations"), None),
        "state": (info.get("attributes") or {}).get("appStoreState") if info else None,
    }


def unrestricted_web(rating: dict | None) -> tuple[str, bool]:
    """The age-rating answer a browser lives or dies by, whatever Apple calls it."""
    if not rating:
        return "not answered yet", False
    for key, value in (rating.get("attributes") or {}).items():
        if "nrestrictedweb" in key.lower():
            return ("yes" if value else "no"), True
    return "not exposed by the API", True


def build_marketing(bearer: str, build: dict) -> str:
    """The version a build is stamped with — its CFBundleShortVersionString.

    A build carries two numbers that mean different things: `version` is the
    build string (CFBundleVersion), which only has to be new for every upload,
    and its pre-release version is the version number (CFBundleShortVersionString)
    the installed app reports. Only the build string is on the build resource
    included with a version page, so this asks for the build directly; an empty
    answer is the API declining to say rather than a zero, and is reported as
    such instead of guessed.
    """
    payload = get(f"/v1/builds/{build['id']}", bearer, {"include": "preReleaseVersion"})
    relation = (
        ((payload.get("data") or {}).get("relationships") or {})
        .get("preReleaseVersion", {})
        .get("data")
        or {}
    )
    for item in payload.get("included") or []:
        if item.get("type") == "preReleaseVersions" and item.get("id") == relation.get("id"):
            return (item.get("attributes") or {}).get("version") or ""
    return ""


def newest_valid_build(bearer: str, app: str) -> dict | None:
    """The build a release would actually ship.

    `builds` lists newest-uploaded first, so the first VALID row is the newest
    of the ones Apple has finished with. A build still PROCESSING is skipped
    rather than counted: nothing can be attached to a version until it is VALID,
    so it is not a newer candidate yet.
    """
    return next((row for row in builds(bearer, app, 50) if row["state"] == "VALID"), None)


def app_record(bearer: str, app: str) -> dict:
    """The app-level fields a submission is refused for, as opposed to the
    version page's. `contentRightsDeclaration` lives here: Apple asks every app
    whether it uses third-party content, and a version cannot go to review while
    the question is unanswered."""
    payload, error = read(
        f"/v1/apps/{app}",
        bearer,
        {"fields[apps]": "name,bundleId,contentRightsDeclaration"},
    )
    if payload is None:
        return {"error": error}
    return payload.get("data", {}).get("attributes") or {"error": "no attributes"}


def privacy(bearer: str, app: str) -> tuple[bool | None, str]:
    """Whether the App Privacy questionnaire has been answered.

    Apple refuses a submission with STATE_ERROR.APP_DATA_USAGES_REQUIRED when it
    has not, and the answer is app-level, so it is asked once here rather than
    per version.

    The resource is not in the public API: every path that names it answers 404,
    which is what the first live run of this check found. So a refusal returns
    None rather than False — a row that can never turn green would block every
    submit for a questionnaire somebody answered in the website months ago. It
    is reported as unverifiable, not counted as answered or as missing.
    """
    payload, error = read(f"/v1/apps/{app}/appDataUsages", bearer, {"limit": "50"})
    if payload is None:
        return None, (
            f"not reported by the API ({error}) — App Store Connect -> App Privacy "
            "answers this, and no submission is accepted before it is answered"
        )
    usages = payload.get("data") or []
    if not usages:
        return False, (
            "no answers yet — App Store Connect -> App Privacy; 'Data Not Collected' "
            "is an answer, an empty questionnaire is not"
        )
    return True, f"{len(usages)} data usage(s) declared"


def price(bearer: str, app: str) -> tuple[bool, str]:
    """Whether the app has a price, which Apple enforces with
    STATE_ERROR.APP_PRICING_REQUIRED.

    Free is a price: an app with no price schedule at all is refused, so the
    schedule and its first base-territory price are read rather than the amount.
    A schedule that exists but holds no current price answers 404 for its prices.
    """
    schedule, error = read(f"/v1/apps/{app}/appPriceSchedule", bearer, {"include": "baseTerritory"})
    if schedule is None:
        return False, f"no price schedule could be read ({error}) — App Store Connect -> Pricing"
    data = schedule.get("data") or {}
    territory = next(
        (item for item in schedule.get("included") or [] if item.get("type") == "territories"),
        None,
    )
    base = (territory or {}).get("id") or "?"
    prices, error = read(
        f"/v1/appPriceSchedules/{data.get('id') or app}/manualPrices",
        bearer,
        {"limit": "10"},
    )
    rows = (prices or {}).get("data") or []
    if not rows:
        return False, (
            f"no price set in {base} ({error or 'the schedule holds no price'}) — "
            "App Store Connect -> Pricing; Free is a price too"
        )
    return True, f"{len(rows)} price(s) from {base}"


def reviewed_release() -> tuple[str, str]:
    """The release option `listing.json` asks for, and its earliest date.

    Reading it here is the difference between a report and a check: a row that
    restates whatever App Store Connect holds reads green whether or not anyone
    chose that option, so it could not catch the version shipping on a default.

    An unreadable file returns empty strings rather than raising — the caller
    reports that as a gap beside the rest of the table instead of losing every
    other row to a stack trace.
    """
    try:
        copy = json.loads(LISTING.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    return (
        (copy.get("releaseType") or "").strip(),
        (copy.get("earliestReleaseDate") or "").strip(),
    )


def reviewed_privacy() -> str:
    """The App Privacy answer `listing.json` records, in Apple's own wording.

    The questionnaire has no read-back — every path that names it answers 404 —
    so this row can only report that Apple will not say. The reviewed answer is
    the other half of the row: without it the gate shows an unverifiable field
    and no indication of what was published, which is the one place a reader is
    entitled to see the claim the repository is making.
    """
    try:
        copy = json.loads(LISTING.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    answer = ((copy.get("appPrivacy") or {}).get("answer") or "").strip()
    # The API's enum is not the label a person reads in the console.
    return PRIVACY_ANSWERS.get(answer, answer)


def recorded_builds() -> list[dict]:
    """The source commits recorded for uploaded builds.

    An absent or unreadable file is an empty record rather than a crash: a build
    with no recorded commit is exactly what the caller has to report, and losing
    the rest of the table to a stack trace would hide it.
    """
    try:
        copy = json.loads(BUILDS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [row for row in (copy.get("builds") or []) if isinstance(row, dict)]


def recorded_source(marketing: str, number: str) -> dict | None:
    """The recorded entry for one uploaded build, matched on both numbers.

    The version matters as much as the build number: a 1.0 page and a 0.2.20
    upload name different releases, and matching the build number alone would
    trace a store build to a commit that produced something else.
    """
    for row in recorded_builds():
        if str(row.get("version") or "") == str(marketing) and str(row.get("build") or "") == str(number):
            return row
    return None


def source_line(marketing: str, number: str) -> str:
    """Which commit a build came from, or what to add so it can be traced."""
    source = recorded_source(marketing, number)
    if source is None:
        return (
            f"no source commit recorded — add {marketing} ({number}) to "
            "mobile/store/ios/builds.json"
        )
    commit = source.get("commitShort") or (source.get("commit") or "?")[:7]
    return f"built from {commit} — {source.get('subject') or 'no subject recorded'}"


def submission_report(bearer: str, app: str) -> int:
    version = newest_version(bearer, app)
    info = app_info(bearer, app)

    # "What's New" only exists once something has shipped; App Store Connect
    # hides it for a first version, so counting it as missing is a phantom gap.
    released = get(
        f"/v1/apps/{app}/appStoreVersions",
        bearer,
        {"filter[platform]": "IOS", "limit": "50"},
    )
    first_release = not any(
        item["attributes"].get("appStoreState") in ("READY_FOR_SALE", "REPLACED_WITH_NEW_VERSION")
        for item in released.get("data") or []
    )

    rows: list[tuple[str, bool | None, str]] = []

    # --- text, per language -------------------------------------------------
    for localization in version["localizations"]:
        attributes = localization.get("attributes") or {}
        language = attributes.get("locale") or "?"
        for field, label in (
            ("description", "description"),
            ("keywords", "keywords"),
            ("supportUrl", "support URL"),
            ("marketingUrl", "marketing URL"),
            ("promotionalText", "promotional text"),
            ("whatsNew", "what's new"),
        ):
            value = attributes.get(field) or ""
            if field == "whatsNew" and not value and first_release:
                rows.append((f"{language} {label}", True, "optional for a first version"))
                continue
            rows.append((f"{language} {label}", bool(value), value[:40] or "empty"))

        # --- screenshots ----------------------------------------------------
        # Per slot, not per family: a 6.5-inch iPhone set does not fill the
        # 6.9-inch slot, and only a 13-inch iPad set fills the iPad one.
        shots = screenshots(bearer, localization["id"])
        counts = {row["display"]: row["count"] for row in shots}
        found = ", ".join(f"{row['display']}={row['count']}" for row in shots) or "none"
        for label, accepted in REQUIRED_SHOTS:
            held = next((counts[name] for name in accepted if name in counts), 0)
            if held == 0:
                detail = f"no {' / '.join(accepted)} set — found {found}"
            elif held < MIN_SHOTS_PER_SIZE:
                detail = f"{held} in {accepted[0]}, needs {MIN_SHOTS_PER_SIZE}"
            else:
                detail = f"{held} in {accepted[0]}"
            rows.append((f"{language} {label} screenshots", held >= MIN_SHOTS_PER_SIZE, detail))

    # --- app information ----------------------------------------------------
    for localization in info["localizations"]:
        attributes = localization.get("attributes") or {}
        language = attributes.get("locale") or "?"
        for field in ("name", "subtitle", "privacyPolicyUrl"):
            value = attributes.get(field) or ""
            rows.append((f"{language} {field}", bool(value), value[:40] or "empty"))

    category = (info["category"] or {}).get("attributes") or {}
    # appCategories has no attributes; the id itself is the platform category.
    rows.append(("primary category", bool(info["category"]), category.get("name") or (info["category"] or {}).get("id") or "not set"))

    answer, rated = unrestricted_web(info["rating"])
    # A browser is required to answer yes here; answering no is a false
    # declaration rather than a rating choice, so it reads as a gap.
    rows.append(("age rating: unrestricted web access", rated and answer == "yes", answer))

    # --- the version page ---------------------------------------------------
    # An attached build is not enough to go green on. A version keeps whatever
    # build it was given, so one that has held build 43 since the last upload
    # still reads ok while build 44 sits VALID beside it — and a submit ships the
    # code from before the fix, with the newest screenshots next to it. The
    # comparison is against the newest VALID build, which is what a release
    # would ship.
    #
    # A build number is only half of what a build carries, and the half compared
    # here says nothing about which release the binary *is*. That is the version
    # it is stamped with, compared in its own row below.
    build = version["build"]
    attached = ((build or {}).get("attributes") or {}).get("version") or ""
    newest = newest_valid_build(bearer, app)
    if build is None:
        rows.append(("build attached", False, "none"))
    elif newest is None:
        rows.append(("build attached", True, f"{attached} (nothing VALID listed to compare)"))
    elif str(attached) == str(newest["number"]):
        rows.append(("build attached", True, f"{attached}, the newest VALID build"))
    else:
        rows.append(
            (
                "build attached",
                False,
                f"{attached} is attached, but {newest['marketing']} ({newest['number']}) "
                "is the newest VALID build",
            )
        )

    # App Store Connect files an upload under the app *and the version record*
    # named by the bundle id and the bundle's version number, so the two sides of
    # a version page have to agree. Build 43 was attached, VALID and newest on a
    # 1.0 page while carrying 0.2.20 — every row read ok, and a submit would have
    # released a 1.0 whose binary reports 0.2.20 in Settings and to App Review.
    # The build number cannot see that, so the build's own marketing version is
    # read and compared with the page.
    if build is not None:
        stamped = build_marketing(bearer, build)
        if not stamped:
            rows.append(("build version", True, f"build {attached}: the API reported no version"))
        elif stamped == version["version"]:
            rows.append(("build version", True, f"{stamped}, the version being submitted"))
        else:
            rows.append(
                (
                    "build version",
                    False,
                    f"build {attached} is stamped {stamped}, but this version is "
                    f"{version['version']} — upload a build of {version['version']} and attach it",
                )
            )

    # A build number names a file Apple holds, not the code that produced it: the
    # binary carries no commit and App Store Connect serves none. The record is
    # the only link back to the source, so an attached build without one is a gap
    # rather than a build nobody asked about — a store release that cannot be
    # traced to a commit cannot be audited or rebuilt at all.
    if build is None:
        rows.append(("build source", False, "no build attached, so nothing is traced to a commit"))
    else:
        source = recorded_source(version["version"], attached)
        if source is None:
            rows.append(
                (
                    "build source",
                    False,
                    f"build {attached} has no recorded commit — add {version['version']} "
                    f"({attached}) to mobile/store/ios/builds.json with the commit it was built from",
                )
            )
        else:
            commit = source.get("commitShort") or (source.get("commit") or "?")[:7]
            rows.append(
                (
                    "build source",
                    True,
                    f"{commit} — {source.get('subject') or 'no subject recorded'}",
                )
            )

    rows.append(
        (
            "copyright",
            bool(version["copyright"]),
            version["copyright"][:40]
            or "empty — Apple refuses the submission without the copyright line",
        )
    )

    # The fifth field nothing had ever set: the version is released on whatever
    # App Store Connect defaults to unless the option is chosen. Restating what
    # Apple holds would read green either way, so the row compares it with the
    # option `listing.json` holds — the reviewed value is what gets verified, and
    # a version left on a different one is a gap until the listing writes it.
    release = version.get("release") or ""
    earliest = version.get("earliest") or ""
    wanted, wanted_date = reviewed_release()
    if not wanted:
        rows.append(
            (
                "release setting",
                False,
                "listing.json names no releaseType, so nothing holds the version to a "
                "reviewed option — add AFTER_APPROVAL, MANUAL or SCHEDULED there",
            )
        )
    elif release != wanted:
        held = (
            f"{release} ({release_meaning(release, earliest)})"
            if release
            else "no release option"
        )
        rows.append(
            (
                "release setting",
                False,
                f"{held}, but listing.json asks for {wanted} "
                f"({release_meaning(wanted, wanted_date)}) — run the iOS listing "
                "workflow to write it",
            )
        )
    elif release == "SCHEDULED" and not earliest:
        rows.append(
            (
                "release setting",
                False,
                "scheduled, but the version holds no earliest release date",
            )
        )
    else:
        rows.append(("release setting", True, release_meaning(release, earliest)))

    review = (version["review"] or {}).get("attributes") or {}
    rows.append(("review notes", bool(review.get("notes")), (review.get("notes") or "empty")[:40]))

    # All three fields, because App Review needs all three to reach anyone: a
    # name, a phone and an address. Reading only the email — this check's first
    # version — went green on a record nobody could call, which is the one thing
    # it exists to prevent. Each field names the repository variable that fills
    # it, because a gap that only says "review contact" sends the reader into
    # the workflow to find out what to set.
    contact = (
        ("name", ("contactFirstName", "contactLastName"), "APP_REVIEW_CONTACT_NAME"),
        ("phone", ("contactPhone",), "APP_REVIEW_CONTACT_PHONE"),
        ("email", ("contactEmail",), "APP_REVIEW_CONTACT_EMAIL"),
    )
    missing = [
        f"{label} (set {variable})"
        for label, keys, variable in contact
        if not all((review.get(key) or "").strip() for key in keys)
    ]
    rows.append(
        (
            "review contact",
            not missing,
            ("missing " + ", ".join(missing)) if missing else "name, phone and email",
        )
    )

    # App Review needs a way into the app: either credentials, or an explicit
    # statement that there is nothing to sign in to. A version with neither is
    # refused after the submit — the one refusal that reads like a form error and
    # costs a whole round trip. Only the presence of each field is reported;
    # the password itself is never printed.
    demo_name = (review.get("demoAccountName") or "").strip()
    demo_password = (review.get("demoAccountPassword") or "").strip()
    if review.get("demoAccountRequired") is False:
        rows.append(("demo account", True, "not required (demoAccountRequired = false)"))
    elif demo_name and demo_password:
        rows.append(("demo account", True, "name and password set"))
    else:
        rows.append(
            (
                "demo account",
                False,
                "missing demoAccountRequired = false, or demoAccountName and "
                "demoAccountPassword",
            )
        )

    # --- the app record -----------------------------------------------------
    # These three are app-level, so they are not on the version page and every
    # other row could read ok while Apple refuses the submission for them. They
    # are read here because this check is what the submit gate trusts.
    record = app_record(bearer, app)
    if "contentRightsDeclaration" not in record:
        rows.append(
            (
                "content rights",
                False,
                f"could not be read ({record.get('error') or 'no attribute'}) — "
                "answer it on the app record in App Store Connect",
            )
        )
    else:
        declaration = record.get("contentRightsDeclaration") or ""
        rows.append(
            (
                "content rights",
                bool(declaration),
                {
                    "USES_THIRD_PARTY_CONTENT": "uses third-party content",
                    "DOES_NOT_USE_THIRD_PARTY_CONTENT": "does not use third-party content",
                }.get(declaration, declaration or "not declared — Apple refuses the submission without it"),
            )
        )

    answered, detail = privacy(bearer, app)
    if answered is None:
        # The one field the API cannot vouch for still shows what was reviewed:
        # the row says Apple does not report it *and* what the repository says
        # was published, so a reader does not have to leave the gate to find out
        # whether the published label is the one this submission claims.
        recorded = reviewed_privacy()
        detail += (
            f"; listing.json records {recorded} — the reviewed answer, not a read-back"
            if recorded
            else "; listing.json records no answer — set appPrivacy.answer"
        )
    rows.append(("app privacy answers", answered, detail))

    priced, detail = price(bearer, app)
    rows.append(("price", priced, detail))

    width = max((len(row[0]) for row in rows), default=0)
    print(f"App Store submission for {version['version']}  [{version['state']}]\n")
    for label, ok, detail in rows:
        # None is a field App Store Connect does not report through the API at
        # all: neither answered nor missing as far as this can tell.
        print(f"{'ok  ' if ok else '?   ' if ok is None else 'GAP '} {label.ljust(width)}  {detail}")

    gaps = [label for label, ok, _ in rows if ok is False]
    unverifiable = [label for label, ok, _ in rows if ok is None]
    print()
    # A field the API cannot answer is named on its own: passing it silently is
    # how the 1.0 check went green over five fields Apple then refused.
    if unverifiable:
        print(
            f"{len(unverifiable)} field(s) App Store Connect does not report, so this "
            "check cannot vouch for them — confirm each in the website:"
        )
        for label in unverifiable:
            print(f"  ? {label}")
        print()
    if gaps:
        print(f"{len(gaps)} field(s) still needed before this version can be submitted:")
        for gap in gaps:
            print(f"  - {gap}")
        return 1
    print("nothing missing that the API reports; the version can be submitted.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wait-minutes", type=int, default=0, help="poll until the build leaves PROCESSING")
    parser.add_argument("--build-version", default="", help="only report this marketing version")
    parser.add_argument(
        "--build-number",
        default="",
        help="follow this build number, waiting even before Apple lists it",
    )
    parser.add_argument("--limit", type=int, default=5, help="how many builds to list")
    parser.add_argument(
        "--submission",
        action="store_true",
        help="report what the current iOS version still needs before it can be submitted",
    )
    parser.add_argument(
        "--groups",
        action="store_true",
        help="also report the TestFlight groups and which builds they hold",
    )
    parser.add_argument(
        "--add-build-to",
        default="",
        help="add the reported build to this TestFlight group (needs a VALID build)",
    )
    parser.add_argument(
        "--await-testers",
        action="store_true",
        help="after processing, wait until a TestFlight group with a tester holds the build",
    )
    parser.add_argument(
        "--apps",
        action="store_true",
        help="list every app record in the account and exit",
    )
    args = parser.parse_args()

    key_id = os.environ.get("APP_STORE_CONNECT_KEY_ID", "").strip()
    issuer_id = os.environ.get("APP_STORE_CONNECT_ISSUER_ID", "").strip()
    key_path = os.environ.get("ASC_KEY_PATH", "").strip()

    missing = [
        name
        for name, value in (
            ("APP_STORE_CONNECT_KEY_ID", key_id),
            ("APP_STORE_CONNECT_ISSUER_ID", issuer_id),
            ("ASC_KEY_PATH", key_path),
        )
        if not value
    ]
    if missing:
        raise SystemExit(
            "missing " + ", ".join(missing) + " — set the App Store Connect secrets first."
        )
    if not os.path.exists(key_path):
        raise SystemExit(f"no key at {key_path}")

    bearer = token(key_id, issuer_id, key_path)

    if args.apps:
        return list_apps(bearer)

    app = app_id(bearer)

    if args.submission:
        return submission_report(bearer, app)

    deadline = time.monotonic() + args.wait_minutes * 60
    target: dict | None = None
    while True:
        rows = builds(bearer, app, args.limit)
        if args.build_version:
            rows = [row for row in rows if row["marketing"] == args.build_version]

        if not rows:
            print(f"no builds uploaded yet for {BUNDLE_ID}" + (f" {args.build_version}" if args.build_version else ""))
            return 1

        print(describe(rows))

        # Which build is being asked about? A named one if the caller named one,
        # otherwise the newest — the one somebody just uploaded. An older build
        # of the same version being VALID says nothing about the new one, and
        # treating it as the answer reports yesterday's state.
        target = select_target(rows, args.build_number)

        if target is None:
            # Apple lists a build only once it has begun processing it, so a
            # build that was just uploaded is missing rather than failed.
            if not args.wait_minutes or time.monotonic() >= deadline:
                print(f"\nbuild {args.build_number} is not listed yet.")
                return 3
            print(f"\nbuild {args.build_number} is not listed yet, checking again in 60s…\n")
            time.sleep(60)
            continue

        if target["state"] != "PROCESSING" or time.monotonic() >= deadline or not args.wait_minutes:
            break
        print(
            f"\n{target['marketing']} ({target['number']}) is still processing, "
            "checking again in 60s…\n"
        )
        time.sleep(60)

    # The release gate: the build finished processing, but that is not the same
    # as a tester being able to install it.
    if args.await_testers:
        if target is None:
            raise SystemExit("no build to follow — pass --build-number and --wait-minutes")
        summarise(rows, args.wait_minutes)
        if target["state"] in ("FAILED", "INVALID"):
            print(f"\n{target['marketing']} ({target['number']}) is {target['state']}; nothing can install it.")
            return 2
        return await_testers(bearer, app, target, deadline)

    # A VALID build is only installable once a TestFlight group holds it, so the
    # group is where the answer to "can a tester see it yet" actually lives.
    if args.add_build_to:
        if target is None or target["state"] != "VALID":
            label = args.build_number or (target["number"] if target else "newest")
            state = target["state"] if target else "not listed"
            raise SystemExit(f"build {label} is {state}; only a VALID build can join a group.")
        groups = beta_groups(bearer, app)
        assign_to_group(groups, args.add_build_to, target, bearer)
        groups = beta_groups(bearer, app)
    elif args.groups:
        groups = beta_groups(bearer, app)
    else:
        groups = []

    if groups:
        for group in groups:
            group["testers"] = testers(bearer, group["id"])
        print("\n" + describe_groups(groups))

    summarise(rows, args.wait_minutes)

    if target is None or target["state"] == "PROCESSING":
        print("\nStill processing. Run this again in a few minutes, or with --wait-minutes.")
        return 3
    if target["state"] in ("FAILED", "INVALID"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
