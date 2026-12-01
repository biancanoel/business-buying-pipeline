"""The weekly run: fetch listings, store new ones, and have Claude read them.

Steps, in order:
1. Fetch every current listing from each source.
2. Split them into new listings and ones already stored. Stored ones only
   get their "last seen" time updated.
3. Store new listings straight away, before Claude reads them, so a run
   that stops part-way loses nothing it fetched.
4. Claude reads every stored listing it has not read yet that is within
   the price limit. Because "not read yet" is stored, this also catches up
   listings skipped for price when a search's limit widens, listings whose
   reading failed, and listings a stopped run never reached.

5. Match every stored listing against each saved search: number and
   location checks first, then a model's call on business type for the
   listings those checks keep (judged once per listing and search).

6. Post each saved search's new matches to Slack in one message (or a
   "no new matches" note), then mark them as sent.

The decisions are small pure functions (tested); `run_pipeline` only calls
the sources, Claude and the database in order, and is checked by real runs.
"""

import json
from collections.abc import Callable, Iterable
from typing import Protocol
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from business_finder.extraction.extractor import (
    ExtractionError,
    Extractor,
    extraction_price_ceiling,
    merge_fields,
    needs_model_extraction,
)
from business_finder.duplicates import plan_announcements
from business_finder.extraction.business_type_judge import BusinessTypeJudge
from business_finder.geography import (
    Gazetteer,
    distance_miles,
    listings_not_out_of_reach,
    locate,
    search_areas_for,
    within_search_area,
)
from business_finder.matching import (
    business_criteria_fingerprint,
    check_criteria,
    decide_match,
    listings_needing_judgment,
)
from business_finder.models import BusinessTypeJudgment, Listing, ListingFields, ListingSource, SavedSearch
from business_finder.notifiers.slack import SOURCE_NAMES, MatchDetails, weekly_message
from business_finder.sources import SourceAdapter
from business_finder.sources.email_listings import ClaudeAlertReader
from business_finder.sources.email_alerts import AlertInbox, AlertInboxError, new_alert_emails
from business_finder.sources.polite_http import BlockedByBotCheckError
from business_finder.storage import Storage

# How often to report progress while Claude reads listings.
PROGRESS_EVERY_N_LISTINGS = 25


class ListingsNotSavedError(Exception):
    """Raised when new listings are not in the database after being saved.

    The run stops straight away, before any time or money is spent having
    Claude read listings that would not be kept.
    """


@dataclass
class RunSummary:
    """What one run did, for the person running it."""

    fetched: int = 0
    new: int = 0
    seen_again: int = 0
    read_by_claude: int = 0
    skipped_over_price_limit: int = 0
    skipped_out_of_reach: int = 0
    failed_readings: list[str] = field(default_factory=list)
    alert_emails_read: int = 0
    failed_alert_emails: list[str] = field(default_factory=list)
    blocked_sources: list[ListingSource] = field(default_factory=list)


# --- Decisions -----------------------------------------------------------------


def split_new_and_known(fetched: Iterable[Listing], known_ids: set[str]) -> tuple[list[Listing], set[str]]:
    """Separate fetched listings into new ones and the IDs of ones already stored."""
    new_listings = []
    known_ids_seen = set()
    for listing in fetched:
        if listing.source_listing_id in known_ids:
            known_ids_seen.add(listing.source_listing_id)
        else:
            new_listings.append(listing)
    return new_listings, known_ids_seen


def listings_to_extract(listings: Iterable[Listing], price_ceiling: int | None) -> list[Listing]:
    """Choose the listings Claude should read: not read yet, and within the price limit."""
    return [
        listing
        for listing in listings
        if listing.extracted_at is None and needs_model_extraction(listing, price_ceiling)
    ]


def with_extraction(listing: Listing, claudes_reading: ListingFields, read_at: datetime) -> Listing:
    """Apply Claude's reading to a listing and mark it as read.

    The site's own fields still win where both have a value (see `merge_fields`).
    """
    return listing.model_copy(
        update={"fields": merge_fields(listing.fields, claudes_reading), "extracted_at": read_at}
    )


def listings_unless_blocked(fetch: Callable[[], Iterable[Listing]]) -> list[Listing] | None:
    """Collect a source's listings, or return None if the site showed a bot check.

    A bot check means the site doesn't want automated visits right now, so
    the source is skipped for this run rather than stopping the whole run.
    Listings fetched before the check are dropped too: a partial list would
    make the listings it missed look like they had disappeared.
    """
    try:
        return list(fetch())
    except BlockedByBotCheckError:
        return None


def stop_if_not_saved(source: ListingSource, expected: int, found: int) -> None:
    """Stop the run if fewer new listings are in the database than were saved."""
    if found < expected:
        missing = expected - found
        raise ListingsNotSavedError(
            f"{missing} of {expected} new {source.value} listings were not in the database after saving; "
            "stopping before Claude reads anything."
        )


# --- Saved searches ----------------------------------------------------------------


def load_saved_search_files(directory: Path) -> list[SavedSearch]:
    """Read every saved search from the JSON files in a directory.

    Until there is a website for editing criteria, these files are where
    saved searches are edited; each run copies them into the database.
    """
    return [
        SavedSearch.model_validate(json.loads(path.read_text()))
        for path in sorted(directory.glob("*.json"))
    ]


# --- The run -------------------------------------------------------------------------


def run_pipeline(
    sources: list[SourceAdapter],
    extractor: Extractor,
    storage: Storage,
    saved_searches: list[SavedSearch],
    report: Callable[[str], None] = lambda message: None,
    gazetteer: Gazetteer | None = None,
    approximate_margin_miles: float = 50,
    alert_inbox: AlertInbox | None = None,
    alert_reader: ClaudeAlertReader | None = None,
) -> RunSummary:
    """Run steps 1 to 4 once. `report` receives progress messages.

    With a `gazetteer`, listings clearly out of reach of every saved search
    are not sent to Claude; they stay unread and are caught up if a search's
    area widens.
    """
    started_at = datetime.now(UTC)
    summary = RunSummary()

    for saved_search in saved_searches:
        storage.save_saved_search(saved_search)

    for source in sources:
        report(f"Fetching {source.source.value} listings…")
        known_ids = storage.known_source_listing_ids(source.source)
        fetched = listings_unless_blocked(lambda: source.fetch_listings(known_ids))
        if fetched is None:
            summary.blocked_sources.append(source.source)
            report("  skipped: the site showed a bot check, so it isn't checked this run")
            continue
        new_listings, known_ids_seen = split_new_and_known(fetched, known_ids)
        storage.mark_listings_seen(source.source, known_ids_seen, started_at)
        inserted = storage.insert_new_listings(new_listings)
        new_ids = [listing.source_listing_id for listing in new_listings]
        found = storage.count_saved_from_fresh_connection(source.source, new_ids)
        stop_if_not_saved(source.source, expected=len(new_ids), found=found)
        summary.fetched += len(fetched)
        summary.new += inserted
        summary.seen_again += len(known_ids_seen)
        report(f"  {len(fetched)} fetched: {inserted} new, {len(known_ids_seen)} already stored")

    if alert_inbox is not None and alert_reader is not None:
        ingest_alert_emails(alert_inbox, alert_reader, storage, summary, report)

    price_ceiling = extraction_price_ceiling(saved_searches)
    awaiting = storage.listings_awaiting_extraction()
    within_price = listings_to_extract(awaiting, price_ceiling)
    to_read = within_price
    if gazetteer is not None:
        areas = search_areas_for(saved_searches, gazetteer)
        to_read = listings_not_out_of_reach(within_price, gazetteer, areas, approximate_margin_miles)
    summary.skipped_over_price_limit = len(awaiting) - len(within_price)
    summary.skipped_out_of_reach = len(within_price) - len(to_read)
    report(
        f"Claude is reading {len(to_read)} listings "
        f"(skipped: {summary.skipped_over_price_limit} over the price limit, {summary.skipped_out_of_reach} out of reach)…"
    )

    for number, listing in enumerate(to_read, start=1):
        try:
            claudes_reading = extractor.extract(listing.raw_text)
        except ExtractionError as error:
            summary.failed_readings.append(f"{listing.url}: {error}")
            continue
        storage.save_extraction(with_extraction(listing, claudes_reading, read_at=datetime.now(UTC)))
        summary.read_by_claude += 1
        if number % PROGRESS_EVERY_N_LISTINGS == 0:
            report(f"  {number} of {len(to_read)} read")

    return summary


# --- Step 1b: listing-alert emails --------------------------------------------------------


def ingest_alert_emails(
    inbox: AlertInbox,
    reader: ClaudeAlertReader,
    storage: Storage,
    summary: RunSummary,
    report: Callable[[str], None],
) -> None:
    """Store the listings from new alert emails, then mark each email as processed.

    An email is marked only after its listings are confirmed saved, so an
    email whose reading fails is tried again next run. If the inbox cannot
    be read at all, the run carries on with the other sources.
    """
    try:
        emails = new_alert_emails(inbox.recent_emails(), storage.processed_email_ids())
    except AlertInboxError as error:
        report(f"Skipping alert emails: {error}")
        return
    report(f"Reading {len(emails)} new alert emails…")

    for alert in emails:
        try:
            listings = reader.read(alert)
        except ExtractionError as error:
            summary.failed_alert_emails.append(f"{alert.subject}: {error}")
            continue
        known_ids = storage.known_source_listing_ids(alert.source)
        new_listings, known_ids_seen = split_new_and_known(listings, known_ids)
        storage.mark_listings_seen(alert.source, known_ids_seen, datetime.now(UTC))
        inserted = storage.insert_new_listings(new_listings)
        new_ids = [listing.source_listing_id for listing in new_listings]
        found = storage.count_saved_from_fresh_connection(alert.source, new_ids)
        stop_if_not_saved(alert.source, expected=len(new_ids), found=found)
        storage.mark_email_processed(alert.message_id, alert.source, alert.received_at, alert.text, len(listings))

        summary.alert_emails_read += 1
        summary.fetched += len(listings)
        summary.new += inserted
        summary.seen_again += len(known_ids_seen)
        report(f"  {alert.source.value}: {len(listings)} listings ({inserted} new) from \"{alert.subject[:60]}\"")


# --- Step 5: matching ------------------------------------------------------------------


@dataclass
class MatchSummary:
    """What one matching pass did for one saved search."""

    search_name: str
    not_ruled_out: int = 0
    judged: int = 0
    confirmed_matches: int = 0
    possible_matches: int = 0
    failed_judgments: list[str] = field(default_factory=list)


def match_listings(
    storage: Storage,
    judge: BusinessTypeJudge,
    saved_searches: list[SavedSearch],
    gazetteer: Gazetteer,
    approximate_margin_miles: float,
    report: Callable[[str], None] = lambda message: None,
) -> list[MatchSummary]:
    """Match every stored listing against each saved search and store the matches."""
    current_year = datetime.now(UTC).year
    listings = storage.load_listings()
    summaries = []

    for saved_search in saved_searches:
        summary = MatchSummary(search_name=saved_search.name)
        area = search_areas_for([saved_search], gazetteer)[0]

        checks = {}
        for listing in listings:
            within_reach = within_search_area(locate(listing.fields, gazetteer), area, approximate_margin_miles)
            check = check_criteria(listing.fields, saved_search, within_reach, current_year)
            if not check.ruled_out:
                checks[listing.id] = (listing, check)
        summary.not_ruled_out = len(checks)

        judgments = storage.load_judgments(saved_search.id)
        candidates = [listing for listing, _ in checks.values()]
        needing = listings_needing_judgment(candidates, judgments, saved_search, judge.version)
        report(f"{saved_search.name}: {len(checks)} listings pass the number checks; judging business type for {len(needing)}…")
        fingerprint = business_criteria_fingerprint(saved_search, judge.version)
        for listing in needing:
            try:
                answer = judge.judge(listing, saved_search)
            except ExtractionError as error:
                summary.failed_judgments.append(f"{listing.url}: {error}")
                continue
            judgment = BusinessTypeJudgment(
                saved_search_id=saved_search.id,
                listing_id=listing.id,
                fits=answer.fits,
                matched_type=answer.matched_type,
                reason=answer.reason,
                criteria_fingerprint=fingerprint,
            )
            storage.save_judgment(judgment)
            judgments[listing.id] = judgment
            summary.judged += 1

        still_matching_listing_ids = set()
        for listing, check in checks.values():
            match = decide_match(listing, check, judgments.get(listing.id), saved_search)
            if match is None:
                continue
            storage.save_match(match)
            still_matching_listing_ids.add(listing.id)
            if match.is_confirmed:
                summary.confirmed_matches += 1
            else:
                summary.possible_matches += 1

        storage.remove_unsent_matches_except(saved_search.id, still_matching_listing_ids)
        report(f"  {summary.confirmed_matches} confirmed matches, {summary.possible_matches} possible matches")
        summaries.append(summary)
    return summaries


# --- Step 6: notifications ---------------------------------------------------------------


class Notifier(Protocol):
    def post(self, message: dict) -> None: ...


def notify_matches(
    storage: Storage,
    notifier: Notifier,
    saved_searches: list[SavedSearch],
    gazetteer: Gazetteer,
    report: Callable[[str], None] = lambda message: None,
    unchecked_sources: Iterable[ListingSource] = (),
) -> None:
    """Post each search's unsent matches, then mark them as sent.

    `unchecked_sources` are sites this run could not check (for example
    because of a bot check); the message names them so a gap is noticed.

    The same business listed on several sites is announced once, with links
    to the other copies, and never again once announced. Matches are only
    marked as sent after Slack accepts the message, so a failed post is
    retried on the next run.
    """
    listings_by_id = {listing.id: listing for listing in storage.load_listings()}
    for saved_search in saved_searches:
        area = search_areas_for([saved_search], gazetteer)[0]
        all_matches = storage.load_matches(saved_search.id)
        unsent = [match for match in all_matches if match.notified_at is None]
        already_sent_listings = [listings_by_id[match.listing_id] for match in all_matches if match.notified_at is not None]
        judgments = storage.load_judgments(saved_search.id)
        plan = plan_announcements([(match, listings_by_id[match.listing_id]) for match in unsent], already_sent_listings)

        entries = []
        for entry in plan.entries:
            location = locate(entry.listing.fields, gazetteer)
            judgment = judgments.get(entry.listing.id)
            entries.append(
                MatchDetails(
                    match=entry.match,
                    listing=entry.listing,
                    matched_type=judgment.matched_type if judgment else None,
                    miles_away=distance_miles(area.center, location.point) if location.point else None,
                    precision=location.precision,
                    also_listed_at=[
                        (SOURCE_NAMES.get(other.source, other.source.value), other.url) for other in entry.also_listed
                    ],
                )
            )

        notifier.post(
            weekly_message(
                saved_search, entries, target_city=saved_search.target_city, unchecked_sources=list(unchecked_sources)
            )
        )
        storage.mark_matches_sent(saved_search.id, [match.listing_id for match in unsent], sent_at=datetime.now(UTC))
        report(
            f"{saved_search.name}: posted {len(entries)} new businesses to Slack "
            f"({len(plan.held_back)} already announced from another site held back)"
        )
