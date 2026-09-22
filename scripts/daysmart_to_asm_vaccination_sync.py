"""
DaySmart to ASM Vaccination Data Sync
------------------------------------
Pulls given vaccinations from DaySmart /reminders (item.type == "Vaccinations",
givenDate populated) and writes them to the matching ASM shelter animal via
csv_import.

CRITICAL LESSON FROM THIS PROJECT'S HISTORY -- ROOT CAUSE CONFIRMED: writing
a vaccination type string that doesn't exactly match a real ASM
vaccinationtype.VaccinationType name doesn't leave the field unset -- ASM3's
real csv_import source (src/asm3/csvimport.py on GitHub) shows an unmatched
VACCINATIONTYPE falls back to `asm3.configuration.default_vaccination_type()`,
a shelter-configured system default (apparently set to a "combo" type on
this shelter's ASM account), which is exactly how ~100 records got
mislabeled previously. To prevent a repeat, this script:
  1. Reads ASM's live vaccinationtype table via a custom SQL report (see
     ASM_VACCINATION_TYPES_REPORT_TITLE / SETUP below) every run, rather
     than trusting a hardcoded ID/name list that can drift out of date.
  2. Only sends a row when DaySmart's reminder item.label has a confident
     normalized match against one of those real names. A reminder with no
     confident match is SKIPPED and logged for manual review -- never sent
     under a best-guess/default type, so ASM's own default-type fallback
     above never gets triggered by this script.

FIELD NAME BUG FOUND AND FIXED (2026-09-06): the given-date column is
VACCINATIONGIVENDATE, not VACCINATIONDATE -- also confirmed against the
real csv_import source. An earlier version of this script sent
"VACCINATIONDATE", which ASM's importer does not recognize.

DATE MAPPING BUG FOUND AND FIXED (2026-09-12) -- confirmed against ASM3's
real csvimport.py: VACCINATIONDUEDATE maps to animalvaccination.DateRequired,
NOT DateExpires, and VACCINATIONEXPIRESDATE (a column this script never
sent) is what maps to DateExpires. At this shelter, DateRequired must
always equal DateOfVaccination (the shot was given -- there's nothing left
"required" about it), and DateExpires is the actual next-due date.
DaySmart's own "due" field (dueDate) is that same next-due-date concept,
i.e. it corresponds to ASM's DateExpires, not DateRequired. The previous
version of this script sent DaySmart's dueDate as VACCINATIONDUEDATE,
which silently wrote it into DateRequired instead (wrong field) while
never populating DateExpires at all (left blank). Every row this script
writes now sets VACCINATIONDUEDATE to the given date itself and
VACCINATIONEXPIRESDATE to DaySmart's dueDate.

ISACTIVE FILTER ADDED THEN REMOVED (2026-09-04, reverted 2026-09-21) --
ROOT CAUSE CONFIRMED WRONG: the 2026-09-04 fix assumed isActive: false
(with a deleteAt timestamp) meant "cancelled/erroneous duplicate," and
only synced isActive: true reminders. A live investigation (Spicy Mac,
S2026538) proved this wrong: DaySmart sets isActive: false + deleteAt on
a reminder the moment the NEXT reminder in the same multi-dose series is
created -- every dose in a series (e.g. a kitten's FVRCP given 08/21,
then again 09/04, then again 09/18) gets its OWN real, distinct
givenDate, but only the LATEST reminder in the chain stays isActive:
true. Each prior reminder's deleteAt exactly equals the next reminder's
createAt -- confirmed from raw DaySmart JSON, not inferred. The filter
was silently dropping every earlier real dose in any series shelter-
wide, at scale, not just for this one animal. Now this script syncs
every reminder with a real givenDate regardless of isActive -- a
reminder never given is already excluded by the givenDate check above,
and true same-date duplicates are still caught by the DUPLICATE CHECK
below (same animal, same resolved type, given date within 1 day), so
isActive was never actually needed as a safety net for real duplicates.

DUPLICATE CHECK: before writing, this script reads ASM's existing
vaccination records via ASM_VACCINATION_REPORT_TITLE (see SETUP) and skips
any DaySmart reminder that already has a matching ASM record (same animal,
same resolved type, given date within 1 day). If EITHER required ASM
report can't be read, nothing is written this run -- writing blind without
a working duplicate check is exactly what this script exists to prevent.

SETUP: two custom SQL reports must exist in ASM (Reports -> Add report,
SQL/Advanced type, no criteria) with these exact titles:

  "Vaccinations (All Time)"  (ASM_VACCINATION_REPORT_TITLE)
    SELECT av.ID AS VaccinationID, av.AnimalID AS AnimalID,
           av.VaccinationID AS VaccinationTypeID,
           av.AdministeringVetID AS AdministeringVetID, av.GivenBy AS GivenBy,
           a.ShelterCode AS ShelterCode, a.AnimalName AS AnimalName,
           vt.VaccinationType AS VaccinationType,
           av.DateOfVaccination AS DateGiven, av.DateRequired AS DateRequired,
           av.DateExpires AS DateExpires, av.BatchNumber AS BatchNumber,
           av.BatchExpiryDate AS BatchExpiryDate, av.Manufacturer AS Manufacturer,
           av.RabiesTag AS RabiesTag, av.Cost AS Cost,
           av.CostPaidDate AS CostPaidDate, av.Comments AS Comments
    FROM animalvaccination av
    INNER JOIN animal a ON a.ID = av.AnimalID
    LEFT OUTER JOIN vaccinationtype vt ON vt.ID = av.VaccinationID
    WHERE av.DateOfVaccination Is Not Null
    ORDER BY a.ShelterCode
  (VaccinationID added 2026-09-12 for the one-time cleanup of records
  written before the DATE MAPPING BUG fix above. Every other new column
  added 2026-09-17 so a MATCH-AND-UPDATE (see below) can safely
  round-trip a record through common.asm.update_vaccination() without
  blanking fields it doesn't touch -- ASM3's update endpoint is a
  full-record overwrite, not a partial patch. This script's own
  duplicate check only uses VaccinationType/DateGiven/DateExpires.)

MATCH-AND-UPDATE (added 2026-09-17, live writes DISABLED 2026-09-22):
previously, a DaySmart reminder that matched an existing ASM record (same
type, given date within 1 day) was always just skipped, even if that ASM
record was missing information DaySmart has -- most notably DateExpires,
which every record written before the 2026-09-12 fix has blank. A match
whose ASM DateExpires is blank is identified as needing enrichment
(filling in DateExpires from DaySmart's dueDate); nothing else about a
matched record would be touched.

CONFIRMED BROKEN IN PRODUCTION (2026-09-22): ASM's "animal_vaccination"
mode=save endpoint (common.asm.update_vaccination()) has failed with the
same generic HTTP 500 on every single attempt -- every diagnostic test AND
the first real scheduled run after this feature went live (18/18 enrich
attempts failed, while the same run's 162 new-record inserts via
csv_import all succeeded fine). The endpoint is not usable on this ASM
account in its current state. Rather than keep hammering it, live enrich
writes are now disabled entirely: matches needing a DateExpires fill-in
are only ever logged and included in the emailed report's "Needs manual
DateExpires entry in ASM" section (see send_sync_report's needs_attention
param in common/report.py) for someone to enter by hand in ASM's UI.
common.asm.update_vaccination() is left in place, unused, in case ASM/
ShelterManager support ever resolves whatever is wrong with this endpoint
and it's worth re-enabling.

  "Vaccination Types (All)"  (ASM_VACCINATION_TYPES_REPORT_TITLE)
    SELECT ID, VaccinationType FROM vaccinationtype ORDER BY VaccinationType

If either report is missing/misnamed, this script logs why and writes
nothing that run (see DUPLICATE CHECK above).

Matching: the ASM shelter code embedded in the DaySmart patient name (e.g.
"Biscuit - A2024001"). Deceased/adopted/inactive animals are excluded on
both sides (see common/asm.py and common/daysmart.py).

Run (dry run, default):  python3 scripts/daysmart_to_asm_vaccination_sync.py
Run (live):               python3 scripts/daysmart_to_asm_vaccination_sync.py --live
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import os
import re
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

REPORT_TO = [addr.strip() for addr in os.environ.get("VACCINATION_SYNC_REPORT_TO", "").split(",") if addr.strip()]

FLOW_NAME = "DaySmart to ASM Vaccination Data Sync"

ASM_VACCINATION_REPORT_TITLE = "Vaccinations (All Time)"
ASM_VACCINATION_TYPES_REPORT_TITLE = "Vaccination Types (All)"

GIVEN_DATE_TOLERANCE_DAYS = 1


def _ci_get(row: dict, *names: str):
    upper = {str(k).upper(): v for k, v in row.items()}
    for name in names:
        if name.upper() in upper:
            return upper[name.upper()]
    return None


def _rows_to_csv(rows: list[dict]) -> str:
    """Render a list of same-shaped row dicts as CSV text, for log review --
    mirrors the [DRY RUN] CSV preview already logged for rows to write, so
    the skipped-as-duplicate rows are just as easy to pull into a
    spreadsheet for a human to review."""
    if not rows:
        return ""
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def normalise_vax_name(s: str) -> str:
    """
    Strip DaySmart's trailing '*' and normalize whitespace/case/wording for
    matching. Applied to both sides (DaySmart labels and ASM type names), so
    it's safe regardless of which side spells it out. Two wording variations
    confirmed via real dry runs against live data:
      - DaySmart uses "Rabies 1 year"/"Rabies 3 year"; ASM's vaccinationtype
        table uses the abbreviated "Rabies 1 yr"/"Rabies 3 yr".
      - ASM's FVRCP/FELV combo dose/year entries were created as "FVRCP/FELV
        COMBO #1" etc.; DaySmart's reminder item labels are "FVRCP/FELV #1"
        etc., with no "combo" in them.
    Neither is a typo, just a different convention on each side -- safe to
    fold together. An actual misspelling (e.g. ASM's "FVRVP #2" instead of
    "FVRCP #2") is NOT handled here; that needs a real fix in ASM's data,
    not a fuzzy-match guess (see this project's ~100-record vaccination
    mislabeling history for why guessing at a type match is dangerous).
    """
    normalised = re.sub(r"\s+", " ", (s or "").strip().rstrip("*").strip()).lower()
    normalised = re.sub(r"\byears?\b", "yr", normalised)
    normalised = re.sub(r"\bcombo\b", "", normalised)
    return re.sub(r"\s+", " ", normalised).strip()


def load_asm_vaccination_types() -> dict[str, str] | None:
    """normalized name -> real ASM VaccinationType name (exact string to write)."""
    raw = asm.get_report(ASM_VACCINATION_TYPES_REPORT_TITLE)
    if raw is None:
        return None
    types: dict[str, str] = {}
    for row in raw:
        name = (_ci_get(row, "VaccinationType") or "").strip()
        if name:
            types[normalise_vax_name(name)] = name
    log.info("ASM: %d vaccination type(s) loaded for name matching.", len(types))
    return types


def load_asm_existing_vaccinations() -> dict[str, list[dict]] | None:
    """
    SHELTERCODE -> list of existing ASM vaccination records, each carrying
    every field common.asm.update_vaccination() needs to safely round-trip
    the record (see MATCH-AND-UPDATE in the module docstring) alongside the
    type/given/expires fields the duplicate check itself uses.
    """
    raw = asm.get_report(ASM_VACCINATION_REPORT_TITLE)
    if raw is None:
        return None
    by_code: dict[str, list[dict]] = {}
    for row in raw:
        code = (_ci_get(row, "ShelterCode") or "").strip()
        if not code:
            continue
        by_code.setdefault(code, []).append({
            "vaccination_id": _ci_get(row, "VaccinationID"),
            "animal_id": _ci_get(row, "AnimalID"),
            "type_id": _ci_get(row, "VaccinationTypeID"),
            "administering_vet_id": _ci_get(row, "AdministeringVetID"),
            "given_by": _ci_get(row, "GivenBy"),
            "type": (_ci_get(row, "VaccinationType") or "").strip(),
            "given": _ci_get(row, "DateGiven"),
            "required": _ci_get(row, "DateRequired"),
            "expires": _ci_get(row, "DateExpires"),
            "batch_number": _ci_get(row, "BatchNumber"),
            "batch_expiry": _ci_get(row, "BatchExpiryDate"),
            "manufacturer": _ci_get(row, "Manufacturer"),
            "rabies_tag": _ci_get(row, "RabiesTag"),
            "cost": _ci_get(row, "Cost"),
            "cost_paid_date": _ci_get(row, "CostPaidDate"),
            "comments": _ci_get(row, "Comments"),
        })
    log.info("ASM: existing vaccination records loaded for %d animal(s).", len(by_code))
    return by_code


def find_matching_asm_record(existing: list[dict], vax_type: str, given_date: str) -> dict | None:
    for rec in existing:
        if rec["type"].strip().lower() != vax_type.strip().lower():
            continue
        if dates_close(rec.get("given"), given_date, GIVEN_DATE_TOLERANCE_DAYS):
            return rec
    return None


def build_rows(
    token: str,
    patients: list[dict],
    asm_names: dict[str, str],
    asm_existing_vax: dict[str, list[dict]],
    asm_vax_types: dict[str, str],
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Returns (rows_to_insert, rows_to_enrich, skipped_duplicates, skipped_no_type_match)."""
    patients_by_id = {p["id"]: p for p in patients}
    raw = daysmart.paginate(token, "reminders")

    rows, enrich, skipped_dup, skipped_no_match = [], [], [], []

    for r in raw:
        item = r.get("item") or {}
        if (item.get("type") or "").lower() != "vaccinations":
            continue
        given_date = r.get("givenDate", "")
        if not given_date:
            continue
        # isActive deliberately NOT checked here -- see ISACTIVE FILTER
        # ADDED THEN REMOVED in the module docstring. A given reminder that's
        # isActive: false just means a later reminder in the same dose
        # series has since been created; it's still a real, distinct dose.

        patient_id = (r.get("patient") or {}).get("id", "")
        patient = patients_by_id.get(patient_id)
        if not patient:
            continue
        code = patient["asm_code"]
        if code not in asm_names:
            continue

        ds_label = item.get("label", "")
        matched_type = asm_vax_types.get(normalise_vax_name(ds_label))
        if not matched_type:
            skipped_no_match.append({
                "ANIMALCODE": code, "ANIMALNAME": asm_names[code],
                "DaySmartLabel": ds_label, "GivenDate": fmt_date_for_asm(given_date),
            })
            continue

        row = {
            "ANIMALCODE": code,
            "ANIMALNAME": asm_names[code],
            "VACCINATIONTYPE": matched_type,
            "VACCINATIONGIVENDATE": fmt_date_for_asm(given_date),
            # VACCINATIONDUEDATE maps to ASM's DateRequired, which must equal
            # the given date once the shot has actually been given (see DATE
            # MAPPING BUG note above) -- NOT DaySmart's own "due" date.
            "VACCINATIONDUEDATE": fmt_date_for_asm(given_date),
            # VACCINATIONEXPIRESDATE maps to ASM's DateExpires -- the real
            # next-due date, which is what DaySmart's dueDate represents.
            "VACCINATIONEXPIRESDATE": fmt_date_for_asm(r.get("dueDate", "")),
            "VACCINATIONCOMMENTS": r.get("note", ""),
        }

        matched = find_matching_asm_record(asm_existing_vax.get(code, []), matched_type, given_date)
        if matched:
            # See MATCH-AND-UPDATE in the module docstring: a match missing
            # DateExpires (every record from before the 2026-09-12 fix) gets
            # enriched instead of silently skipped. Anything else about an
            # already-matched record is left alone.
            ds_due = r.get("dueDate", "")
            if not str(matched.get("expires") or "").strip() and ds_due:
                enrich.append({
                    "record": matched,
                    "new_expires": fmt_date_for_asm(ds_due),
                    "ANIMALCODE": code, "ANIMALNAME": asm_names[code],
                    "VACCINATIONTYPE": matched_type,
                    "GivenDate": fmt_date_for_asm(given_date),
                    "NewDateExpires": fmt_date_for_asm(ds_due),
                })
            else:
                skipped_dup.append(row)
            continue

        rows.append(row)

    log.info(
        "Vaccination rows to write: %d (skipped %d already in ASM, %d to enrich with a missing DateExpires, "
        "%d with no confident type match)",
        len(rows), len(skipped_dup), len(enrich), len(skipped_no_match),
    )
    if skipped_no_match:
        log.warning(
            "Vaccination labels with no confident ASM type match (add/rename in ASM's "
            "vaccinationtype table, or fix the DaySmart inventory item label, then re-run): %s",
            sorted({s["DaySmartLabel"] for s in skipped_no_match}),
        )
    return rows, enrich, skipped_dup, skipped_no_match


def main():
    parser = argparse.ArgumentParser(description=FLOW_NAME)
    parser.add_argument("--live", action="store_true", help="Actually write to ASM. Default is dry run.")
    args = parser.parse_args()

    log.info("=== %s started at %s (live=%s) ===", FLOW_NAME, datetime.now(timezone.utc).isoformat(), args.live)

    token = daysmart.get_token()
    patients = daysmart.get_active_patients_with_asm_code(token)

    animals = asm.get_shelter_animals()
    asm_names = asm.get_animal_names(animals)

    asm_vax_types = load_asm_vaccination_types()
    asm_existing_vax = load_asm_existing_vaccinations()

    if asm_vax_types is None or asm_existing_vax is None:
        log.error(
            "Could not read one or both required ASM reports -- refusing to write any "
            "vaccination data this run (writing without a working duplicate/type check "
            "is exactly what this script exists to prevent). See SETUP in the docstring."
        )
        send_sync_report(FLOW_NAME, [], REPORT_TO, dry_run=not args.live, send_failed=True)
        log.info("=== %s aborted at %s ===", FLOW_NAME, datetime.now(timezone.utc).isoformat())
        return

    rows, enrich, skipped_dup, skipped_no_match = build_rows(
        token, patients, asm_names, asm_existing_vax, asm_vax_types
    )

    if skipped_dup:
        log.info("Skipped -- already in ASM (%d):\n%s", len(skipped_dup), _rows_to_csv(skipped_dup))

    ok = asm.csv_import(rows, FLOW_NAME, args.live)
    if args.live:
        asm.post_sync_cleanup(dry_run=False)

    # Live auto-update via asm.update_vaccination() is DISABLED -- see
    # MATCH-AND-UPDATE / CONFIRMED BROKEN IN PRODUCTION in the module
    # docstring. Every match needing a DateExpires fill-in is reported for
    # manual entry instead, live run or not.
    needs_attention = [{k: v for k, v in u.items() if k != "record"} for u in enrich]
    if needs_attention:
        log.info(
            "%d existing ASM record(s) need DateExpires filled in manually in ASM "
            "(live auto-update disabled -- see module docstring):\n%s",
            len(needs_attention), _rows_to_csv(needs_attention),
        )

    send_sync_report(
        FLOW_NAME,
        rows if ok else [],
        REPORT_TO,
        dry_run=not args.live,
        send_failed=not ok,
        skipped_duplicates=skipped_dup + skipped_no_match,
        needs_attention=needs_attention,
        needs_attention_label="Needs manual DateExpires entry in ASM",
        needs_attention_note=(
            "These DaySmart records matched an existing ASM vaccination record that's "
            "missing DateExpires. ASM's update endpoint is currently broken (server "
            "error on every attempt), so this can't be filled in automatically -- "
            "please enter NewDateExpires by hand on each record in ASM."
        ),
    )

    log.info("=== %s complete at %s ===", FLOW_NAME, datetime.now(timezone.utc).isoformat())


if __name__ == "__main__":
    main()
