"""
DaySmart to ASM Medical Notes Data Sync
------------------------------------
Pulls billed medical items from DaySmart /invoice-items (pharmacy
prescriptions, labs/diagnostics, other medical treatments, dietary
supplements -- spay/neuter is excluded, that's
daysmart_to_asm_spay_neuter_sync.py's job, and vaccinations are excluded,
that's daysmart_to_asm_vaccination_sync.py's job) and writes them to the
matching ASM shelter animal via csv_import.

INCLUDE_TYPES BUG FOUND AND FIXED (2026-11-30): see the comment above
INCLUDE_TYPES itself for the full writeup -- the short version is the
original filter guessed at DaySmart category names that matched zero
real items, which is why this sync was paused since 2026-09-11.

DUPLICATE-CHECK DATE FORMAT BUG FOUND AND FIXED (2026-12-01): the
duplicate check compared dates as plain strings
(`e.get("date") == date_str`), but the two sides were never in the same
format -- the DaySmart-side candidate date was MM/DD/YYYY (via
fmt_date_for_asm()), while the ASM-side existing-record date, read
straight from the SQL report, is ISO YYYY-MM-DDTHH:MM:SS. These never
compared equal, so EVERY run treated every previously-written record as
new again. Confirmed live: the 2026-11-30 historical backfill (973 real
rows) went 973 -> 1946 (one accidental retry after a csv_import timeout,
see common.asm.csv_import's timeout comment) -> 2915 (two further
scheduled runs, each re-adding the same 973 rows yet again) within about
24 hours, caught only because a planned cleanup's safety check (see
old-repo diagnostic workflow) refused to proceed on finding triples
instead of the expected pairs. Fixed by comparing with dates_close()
(common/matching.py) against the RAW DaySmart date, the same pattern
daysmart_to_asm_vaccination_sync.py already uses for this exact
comparison -- never compare an ASM-report date string directly against
an already-ASM-formatted one again.

DUPLICATE-CHECK NAME ESCAPING BUG FOUND AND FIXED (2026-12-15): same
disease as the date bug above, different field. DaySmart item names
containing "<" or ">" (real lab test names using them as age
thresholds, e.g. "FeLV SNAP Test < 6mo", "SNAP Feline Triple (...) >6
mo") come back from ASM's SQL report HTML-entity-escaped
("&lt;"/"&gt;"), but the DaySmart-side candidate name is always the raw
literal text. The duplicate check's name comparison never matched for
these items, so every affected item got rewritten as "new" on every
single run, forever. Confirmed live: total records at 3,694 against an
expected ~1,294 unique, with specific items duplicated 25-26x --
roughly one extra copy per run since the 2026-12-01 date-format fix
went live (~2 runs/day for 14 days). Fixed with html.unescape() on the
ASM-side name at load time (see load_asm_existing_medical()), once,
rather than at every comparison.

FIELD NAME BUG FOUND AND FIXED (2026-09-06): the date column is
MEDICALGIVENDATE, not MEDICALDATE. Confirmed against ASM3's real
open-source csv_import handler (src/asm3/csvimport.py on GitHub), which
reads MEDICALTYPE/MEDICALNAME/MEDICALDOSAGE/MEDICALGIVENDATE/MEDICALCOMMENTS
and passes them to asm3.medical.insert_regimen_from_form(), writing into
the animalmedical table (TreatmentName, Dosage, StartDate, Comments,
MedicalTypeID, status="2"/completed, singlemulti="0"/single dose). An
earlier version of this script sent "MEDICALDATE", which ASM's importer
does not recognize -- every row would have landed with a blank StartDate.
This project has already been burned once by an unverified field-name
guess (the DaySmart "birthday" vs "birthdate" bug) and once by an
unverified default (~100 vaccination records mislabeled) -- checking the
real source before shipping is exactly what those lessons argue for.

MEDICALTYPE is intentionally still not sent: csv_import resolves it via a
lookup against lksmedicaltype.MedicalTypeName with create=False, and
silently writes MedicalTypeID="0" (i.e. leaves it unset) for anything
missing or unmatched -- confirmed via the same source read. That's a data
gap, not data corruption (unlike the vaccination type bug, which silently
substituted a WRONG real type), so it's left unset here rather than
guessing at ASM's lksmedicaltype names without verifying them the same way.

DUPLICATE-CHECK INVOICE-VS-DATE BUG FOUND AND FIXED (2026-12-29): a
THIRD duplicate-check failure mode, different from the two above.
Confirmed from ASM's audit trail for Mau (S2026730/730S): the same real
DaySmart invoice (#607) got written to ASM twice, ~9 hours apart --
"Fluids Subcutaneous" and "Simbadol (Buprenorphine) Injection" both
times, same invoice number both times, but dated 2026-12-19 in the
first write and 2026-12-16 in the second. DaySmart's reported item date
apparently shifted between the two runs -- most likely a clinic staff
member correcting a provisional service date after the fact -- and a
3-day shift is well outside GIVEN_DATE_TOLERANCE_DAYS (1), so the old
(name, date) duplicate check never recognized it as the same record.
The invoice number itself (already captured in MEDICALCOMMENTS as
"Invoice: Invoice #607") stayed identical across both writes and is the
stable anchor the date isn't. Fixed by matching on (name, invoice
number) when both sides have a resolvable invoice number -- which is
the normal case -- falling back to the original date-based check only
when an invoice number isn't available on one/both sides (e.g. older
records written before invoice tracking, or a DaySmart item not tied to
any invoice).

DUPLICATE CHECK: reads ASM's existing regimen records via
ASM_MEDICAL_REPORT_TITLE (see SETUP below) and skips any DaySmart invoice
item that already has a matching ASM record (same animal, same name, AND
same invoice number when both sides have one -- see DUPLICATE-CHECK
INVOICE-VS-DATE BUG above -- otherwise date within
GIVEN_DATE_TOLERANCE_DAYS via dates_close(), see DUPLICATE-CHECK DATE
FORMAT BUG above for why this isn't a plain string comparison). If that
report can't be read, nothing is written this run -- writing blind
without a working duplicate check is exactly what this script exists to
prevent. Within a single run, exact repeat items are also deduped
against each other before the ASM check even runs.

SETUP: a custom SQL report must exist in ASM (Reports -> Add report,
SQL/Advanced type, no criteria) with this exact title:

  "Medical Notes (All Time)"  (ASM_MEDICAL_REPORT_TITLE)
    SELECT
        am.ID AS MedicalID,
        a.ShelterCode AS ShelterCode,
        a.AnimalName AS AnimalName,
        am.TreatmentName AS MedicalName,
        am.StartDate AS MedicalGivenDate,
        am.Dosage AS MedicalDosage,
        am.Comments AS MedicalComments
    FROM animalmedical am
    INNER JOIN animal a ON a.ID = am.AnimalID
    ORDER BY a.ShelterCode
  (MedicalID added 2026-12-01 for the duplicate-record cleanup after the
  date-format bug above -- not used by this script's own duplicate check.
  MedicalComments IS used by the duplicate check as of 2026-12-29 -- see
  DUPLICATE-CHECK INVOICE-VS-DATE BUG above -- to recover the invoice
  number each record was written under.)

If it's missing or misnamed, this script logs why and writes nothing that
run.

Matching: the ASM shelter code embedded in the DaySmart patient name (e.g.
"Biscuit - A2024001"). Deceased/adopted/inactive animals are excluded on
both sides (see common/asm.py and common/daysmart.py).

Run (dry run, default):  python3 scripts/daysmart_to_asm_medical_notes_sync.py
Run (live):               python3 scripts/daysmart_to_asm_medical_notes_sync.py --live
"""

from __future__ import annotations

import argparse
import html
import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(__file__))

from common import asm, daysmart
from common.matching import dates_close, fmt_date_for_asm
from common.report import send_sync_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

REPORT_TO = [addr.strip() for addr in os.environ.get("MEDICAL_NOTES_SYNC_REPORT_TO", "").split(",") if addr.strip()]

FLOW_NAME = "DaySmart to ASM Medical Notes Data Sync"

ASM_MEDICAL_REPORT_TITLE = "Medical Notes (All Time)"

GIVEN_DATE_TOLERANCE_DAYS = 1

# Confirmed against a live DaySmart itemType/label breakdown (2026-11-30,
# 2,844 real invoice-items) -- the original set below (added 2026-09-04)
# guessed at category names ("medication", "dewormer", "treatment",
# "preventative") that matched ZERO real DaySmart items. Only
# "laboratory / diagnostics" and "supplements" ever matched anything.
# This cost the 2026-09-11 pause: DaySmart's real type for dewormers/
# antibiotics/pain meds is "Pharmacy", not "medication", so every
# pharmacy-billed treatment was silently dropped. The full real
# breakdown found two more real categories that are genuine treatments
# given to the animal and were also being dropped: "Pharmacy" (547 +
# 391 items -- Pyrantel, Albon, Simbadol, etc.) and "Other Medical" (133
# items -- e.g. subcutaneous fluids). "Dietary Products" (label
# "Supplements") was already correct. Deliberately still excluded:
# "Immunizations" (that's daysmart_to_asm_vaccination_sync.py's job),
# "Other Non-Medical" (nail trims, microchips), "Professional Services"
# (exam visit fees), and "Administrative Fees" (junk charges -- one real
# medication, GS-441524, was found miscategorized there, but that's a
# DaySmart data-entry issue to fix at the source, not something to
# pattern-match around here).
INCLUDE_TYPES = {
    "laboratory / diagnostics", "labs + diagnostics", "laboratory supplies",
    "pharmacy", "prescriptions",
    "other medical",
    "dietary products", "supplements",
}


def _ci_get(row: dict, *names: str):
    upper = {str(k).upper(): v for k, v in row.items()}
    for name in names:
        if name.upper() in upper:
            return upper[name.upper()]
    return None


_INVOICE_COMMENT_PREFIX = "Invoice: "


def _parse_invoice_label(comments: str | None) -> str:
    """Reverses the "Invoice: <label>" MEDICALCOMMENTS format this script
    itself writes (see build_rows()) -- returns "" if unparseable/blank,
    which correctly falls back to date-based matching for those records."""
    s = (comments or "").strip()
    return s[len(_INVOICE_COMMENT_PREFIX):].strip() if s.startswith(_INVOICE_COMMENT_PREFIX) else ""


def load_asm_existing_medical() -> dict[str, list[dict]] | None:
    """SHELTERCODE -> list of {id, name, date, invoice} regimens already recorded in ASM."""
    raw = asm.get_report(ASM_MEDICAL_REPORT_TITLE)
    if raw is None:
        return None
    by_code: dict[str, list[dict]] = {}
    for row in raw:
        code = (_ci_get(row, "ShelterCode") or "").strip()
        if not code:
            continue
        by_code.setdefault(code, []).append({
            "id": _ci_get(row, "MedicalID"),
            # html.unescape() -- see DUPLICATE-CHECK NAME ESCAPING BUG in
            # the module docstring. ASM's SQL report returns names
            # containing "<"/">" HTML-entity-escaped ("&lt;"/"&gt;"), but
            # the DaySmart-side candidate name used for comparison is
            # always the raw literal text -- unescape here, once, at load
            # time, so every later comparison just works.
            "name": html.unescape((_ci_get(row, "MedicalName") or "").strip()),
            "date": _ci_get(row, "MedicalGivenDate"),
            "invoice": _parse_invoice_label(_ci_get(row, "MedicalComments")),
        })
    log.info("ASM: existing medical regimen records loaded for %d animal(s).", len(by_code))
    return by_code


def build_rows(
    token: str,
    patients: list[dict],
    asm_names: dict[str, str],
    asm_existing_medical: dict[str, list[dict]],
) -> tuple[list[dict], list[dict]]:
    """Returns (rows_to_write, skipped_duplicates)."""
    patients_by_id = {p["id"]: p for p in patients}
    raw = daysmart.paginate(token, "invoice-items")

    rows, skipped = [], []
    seen_this_run: set[tuple[str, str, str]] = set()

    for item in raw:
        name = (item.get("name") or item.get("displayName") or "").strip()
        name_lower = name.lower()
        if "spay" in name_lower or "neuter" in name_lower:
            continue

        item_type = (item.get("itemType") or {}).get("type", "").lower()
        item_type_label = (item.get("itemType") or {}).get("label", "").lower()
        if item_type not in INCLUDE_TYPES and item_type_label not in INCLUDE_TYPES:
            continue

        patient_id = (item.get("patient") or {}).get("id", "")
        patient = patients_by_id.get(patient_id)
        if not patient:
            continue
        code = patient["asm_code"]
        if code not in asm_names:
            continue

        date_str = fmt_date_for_asm(item.get("date", ""))
        dedup_key = (code, name_lower, date_str)
        if dedup_key in seen_this_run:
            continue
        seen_this_run.add(dedup_key)

        qty = item.get("quantity", "")
        uom = (item.get("itemUom") or {}).get("label", "")
        dosage = f"{qty} {uom}".strip() if qty else ""
        invoice_label = (item.get("invoice") or {}).get("label", "")

        row = {
            "ANIMALCODE": code,
            "ANIMALNAME": asm_names[code],
            "MEDICALNAME": name,
            "MEDICALGIVENDATE": date_str,
            "MEDICALDOSAGE": dosage,
            "MEDICALCOMMENTS": f"{_INVOICE_COMMENT_PREFIX}{invoice_label}",
        }

        existing = asm_existing_medical.get(code, [])

        def _is_duplicate(e: dict) -> bool:
            if e["name"].strip().lower() != name_lower:
                return False
            # Prefer matching by invoice number -- the stable anchor. See
            # DUPLICATE-CHECK INVOICE-VS-DATE BUG in the module docstring:
            # DaySmart's own reported item date can shift after the fact
            # (e.g. a staff correction), but the invoice identifier doesn't.
            if invoice_label and e.get("invoice"):
                return e["invoice"] == invoice_label
            # No usable invoice number on one/both sides -- fall back to
            # the original date-based check. Compare against the RAW
            # DaySmart date (item.get("date", "")), not the already-
            # ASM-formatted date_str -- dates_close() parses both sides
            # itself. Comparing date_str (MM/DD/YYYY) against ASM's own
            # ISO-formatted existing-record date as plain strings is
            # exactly the DUPLICATE-CHECK DATE FORMAT BUG from the module
            # docstring.
            return dates_close(e.get("date"), item.get("date", ""), GIVEN_DATE_TOLERANCE_DAYS)

        if any(_is_duplicate(e) for e in existing):
            skipped.append(row)
            continue

        rows.append(row)

    log.info("Medical notes rows to write: %d (skipped %d already in ASM)", len(rows), len(skipped))
    return rows, skipped


def main():
    parser = argparse.ArgumentParser(description=FLOW_NAME)
    parser.add_argument("--live", action="store_true", help="Actually write to ASM. Default is dry run.")
    args = parser.parse_args()

    log.info("=== %s started at %s (live=%s) ===", FLOW_NAME, datetime.now(timezone.utc).isoformat(), args.live)

    token = daysmart.get_token()
    patients = daysmart.get_active_patients_with_asm_code(token)

    animals = asm.get_shelter_animals()
    asm_names = asm.get_animal_names(animals)

    asm_existing_medical = load_asm_existing_medical()
    if asm_existing_medical is None:
        log.error(
            "Could not read the required ASM report '%s' -- refusing to write any "
            "medical notes data this run (writing without a working duplicate check "
            "is exactly what this script exists to prevent). See SETUP in the docstring.",
            ASM_MEDICAL_REPORT_TITLE,
        )
        send_sync_report(FLOW_NAME, [], REPORT_TO, dry_run=not args.live, send_failed=True)
        log.info("=== %s aborted at %s ===", FLOW_NAME, datetime.now(timezone.utc).isoformat())
        return

    rows, skipped = build_rows(token, patients, asm_names, asm_existing_medical)

    ok = asm.csv_import(rows, FLOW_NAME, args.live)
    if args.live:
        asm.post_sync_cleanup(dry_run=False)

    send_sync_report(
        FLOW_NAME,
        rows if ok else [],
        REPORT_TO,
        dry_run=not args.live,
        send_failed=not ok,
        skipped_duplicates=skipped,
    )

    log.info("=== %s complete at %s ===", FLOW_NAME, datetime.now(timezone.utc).isoformat())


if __name__ == "__main__":
    main()
