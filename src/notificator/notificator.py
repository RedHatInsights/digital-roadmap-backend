from __future__ import annotations

import asyncio
import time

from collections import Counter
from collections import defaultdict
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import UTC
from uuid import UUID
from uuid import uuid4
from uuid import uuid5

import structlog

from notificator.notificator_config import NotificatorSettings
from roadmap.common import query_host_inventory
from roadmap.common import query_host_inventory_without_packages
from roadmap.common import rhel_major_minor
from roadmap.database import get_db
from roadmap.models import SupportStatus
from roadmap.models import SystemInfo
from roadmap.v1 import upcoming
from roadmap.v1.lifecycle.app_streams import NEVRA
from roadmap.v1.lifecycle.app_streams import systems_by_app_stream
from roadmap.v1.lifecycle.rhel import get_relevant_systems


logger = structlog.get_logger(__name__)


NOTIFY_STATUSES = {SupportStatus.retired, SupportStatus.near_retirement}

# Random UUID for Insights Planning
# generated using `python -c "import uuid; print(uuid.uuid4())"`
NOTIFICATION_NAMESPACE = UUID("e0d6dbe4-7b1b-411b-8017-24edac0ce3cd")


def _make_notification_uuid(
    application: str,
    event_type: str,
    org_id: str,
    day: date,
    *,
    force_email: bool = False,
) -> UUID:
    """Generate a deterministic UUID v5 for a notification.

    The same combination of application, event_type, org_id and calendar day
    always produces the same UUID, which lets the notification backend
    deduplicate repeated deliveries for the same report.

    When ``force_email`` is true (available on admin API), a random UUID is used
    so each trigger delivers a fresh email.
    """
    if force_email:
        return uuid4()

    name = f"{day.isoformat()}:{application}:{event_type}:{org_id}"
    return uuid5(NOTIFICATION_NAMESPACE, name)


class Notificator:
    def __init__(self, org_id: int):
        self.org_id = org_id
        self.settings = NotificatorSettings.create()

    async def get_relevant_appstreams(self) -> dict[str, dict[str, dict[str, int]]]:
        """Stream hosts from HBI and aggregate appstream counts for notification.

        Opens its own DB session and streams hosts via ``yield_per`` to avoid
        materializing all host rows in memory.  Appstreams with status in
        ``NOTIFY_STATUSES`` are aggregated into counts grouped by os_major.
        Appstreams with other statuses (e.g. supported) are not counted, but
        their os_major is still tracked so that every OS major that has *any*
        appstream gets a zero-count entry in every section.

        Each status is guaranteed to exist, the key contains the status name -
        e.g. "appstream_retired" or "appstream_near_retirement".
        """
        start_time = time.time()
        logger.info("Processing appstreams", org_id=self.org_id)

        relevant_appstreams = {}
        async for session in get_db():
            async for result in query_host_inventory(
                org_id=str(self.org_id),
                session=session,
                settings=self.settings,
                host_groups=set(),  # unrestricted access, response for org_id can be requested
                scope_tags=[],  # cloud-only batch job, never runs under IoP, so never scoped
            ):
                relevant_appstreams = await systems_by_app_stream(
                    org_id=str(self.org_id),
                    systems=result,
                )

        appstreams_sections: dict[str, dict[str, dict[str, int]]] = {
            f"appstream_{status.name}": {} for status in NOTIFY_STATUSES
        }
        # Track unique systems per (status, os_major) group separately a single system
        # can appear in multiple appstreams, so naive len() summing would over-count.
        unique_systems: dict[str, dict[str, set[SystemInfo]]] = {
            f"appstream_{status.name}": {} for status in NOTIFY_STATUSES
        }
        all_os_keys: set[str] = set()

        for app_stream, systems in relevant_appstreams.items():
            os_key = f"rhel{app_stream.app_stream_entity.os_major}"
            all_os_keys.add(os_key)

            status = app_stream.app_stream_entity.support_status
            if status in NOTIFY_STATUSES:
                status_key = f"appstream_{status.name}"
                appstreams_sections[status_key].setdefault(os_key, {"count": 0, "systems_count": 0})
                appstreams_sections[status_key][os_key]["count"] += 1
                unique_systems[status_key].setdefault(os_key, set()).update(systems)

        # Resolve unique system sets into final integer counts
        for status_key, os_groups in unique_systems.items():
            for os_key, systems_set in os_groups.items():
                appstreams_sections[status_key][os_key]["systems_count"] = len(systems_set)

        # Ensure every status group has entries for all os_majors seen in any appstream
        # (including supported ones), so the consumer always gets a consistent shape.
        # Using a nested for loop here is safe; not many RHEL versions are expected.
        for section in appstreams_sections.values():
            for os_key in all_os_keys:
                section.setdefault(os_key, {"count": 0, "systems_count": 0})

        elapsed = time.time() - start_time
        logger.info(
            "Processed appstreams",
            org_id=self.org_id,
            appstream_count=len(relevant_appstreams),
            duration_seconds=round(elapsed, 2),
        )
        return appstreams_sections

    async def get_relevant_rhel(self) -> dict[str, dict[str, int]]:
        """Stream hosts from HBI and aggregate RHEL version counts for notification.

        Opens its own DB session and streams hosts via ``yield_per`` to avoid
        materializing all host rows in memory.  RHEL versions are filtered to
        include only ones with status specified in ``NOTIFY_STATUSES`` and
        aggregated into counts.

        Each status is guaranteed to exist, the key contains the status name -
        e.g. "rhel_retired" or "rhel_near_retirement".
        """
        start_time = time.time()
        logger.info("Processing RHEL releases", org_id=self.org_id)

        relevant_systems = None
        async for session in get_db():
            # RHEL aggregation only reads the OS version and installed products.
            async for result in query_host_inventory_without_packages(
                org_id=str(self.org_id),
                session=session,
                settings=self.settings,
                host_groups=set(),
                scope_tags=[],  # cloud-only batch job, never runs under IoP, so never scoped
            ):
                relevant_systems = await get_relevant_systems(
                    org_id=str(self.org_id),
                    systems=result,
                )

        rhel_sections: dict[str, dict[str, int]] = {
            f"rhel_{status.name}": {"rhel_versions_count": 0, "systems_count": 0} for status in NOTIFY_STATUSES
        }
        if relevant_systems is not None:
            for system in relevant_systems.data:
                if system.name != "RHEL":
                    continue
                if system.support_status in NOTIFY_STATUSES:
                    key = f"rhel_{system.support_status.name}"
                    rhel_sections[key]["rhel_versions_count"] += 1
                    rhel_sections[key]["systems_count"] += system.count

        elapsed = time.time() - start_time
        logger.info(
            "Processed RHEL systems",
            org_id=self.org_id,
            relevant_systems_count=len(relevant_systems.data) if relevant_systems else 0,
            duration_seconds=round(elapsed, 2),
        )
        return rhel_sections

    async def get_lifecycle_notification(self, *, force_email: bool = False) -> dict:
        """Gather required information for notification and build kafka message for notification backend.

        RHEL and appstream data are each streamed from the database
        independently so that host rows are never fully materialised in memory.
        """
        logger.info("Building lifecycle notification", org_id=self.org_id)

        rhel_grouped = await self.get_relevant_rhel()
        appstream_grouped = await self.get_relevant_appstreams()

        payload = _build_lifecycle_notification_payload(
            rhel_grouped=rhel_grouped,
            appstream_grouped=appstream_grouped,
            org_id=str(self.org_id),
            event_type="retiring-lifecycle-monthly-report",
            application="life-cycle",
            force_email=force_email,
        )

        logger.info("Built lifecycle notification", org_id=self.org_id, event_type="retiring-lifecycle-monthly-report")
        return payload

    async def _stream_and_match_hosts(
        self,
        reverse_index: dict[tuple[int, str], set[int]],
    ) -> tuple[defaultdict[int, int], set[int]]:
        """Stream hosts from HBI and match packages against the reverse index.

        Returns (affected_counts, os_major_versions) where affected_counts maps
        upcoming item indices to the number of hosts that have at least one
        matching package, and os_major_versions is the set of all OS major
        versions observed across hosts.
        """
        affected_counts: defaultdict[int, int] = defaultdict(int)
        os_major_versions: set[int] = set()
        missing: defaultdict[str, int] = defaultdict(int)

        system_count = 0
        async for session in get_db():
            async for result in query_host_inventory(
                org_id=str(self.org_id),
                session=session,
                settings=self.settings,
                host_groups=set(),
                scope_tags=[],  # cloud-only batch job, never runs under IoP, so never scoped
            ):
                async for system in result.yield_per(2_000).mappings():
                    system_count += 1
                    if system_count % 1_000 == 0:
                        logger.info("Processed systems for upcoming changes", org_id=self.org_id, count=system_count)
                        await asyncio.sleep(0)

                    packages = system["packages"] or []

                    try:
                        os_major, _ = rhel_major_minor(system)
                    except ValueError:
                        missing["os_version"] += 1
                        continue

                    if not packages:
                        missing["packages"] += 1
                        continue

                    os_major_versions.add(os_major)

                    matched_items: set[int] = set()
                    for package in packages:
                        pkg_name = NEVRA.from_string(package).name
                        indices = reverse_index.get((os_major, pkg_name))
                        if indices:
                            matched_items.update(indices)

                    for idx in matched_items:
                        affected_counts[idx] += 1

        if missing:
            missing_items = ", ".join(f"{key}: {value}" for key, value in missing.items())
            logger.info(f"Missing {missing_items} for org {self.org_id}")

        return affected_counts, os_major_versions

    async def get_relevant_upcoming(self) -> Counter[str]:
        """Stream hosts from HBI and count upcoming changes for notification.

        Uses a fused single-pass streaming approach to avoid materializing
        the full per-host package mapping in memory.  Instead of building a
        ``dict[SystemInfo, set[str]]`` (16+ GB for large orgs), this method:

        1. Pre-loads upcoming items and builds a reverse index
           ``(os_major, package_name) → set[item_index]``
        2. Streams hosts via ``yield_per`` batches, matching each host's
           packages against the reverse index and discarding per-host data
           after each row
        3. Counts items by type using only those with affected systems
           within the date window

        Returns a Counter keyed by ``UpcomingType`` value (addition, change,
        deprecation, enhancement).  Merging enhancement into addition is done
        at payload-build time so the raw counts stay separable.

        Example::

            Counter({"addition": 5, "deprecation": 2, "change": 1, "enhancement": 3})
        """
        start_time = time.time()
        logger.info("Processing upcoming changes", org_id=self.org_id)

        # Step 1: Pre-load upcoming items and build reverse index
        upcoming_items = upcoming.read_upcoming_file(self.settings.upcoming_json_path)
        reverse_index: dict[tuple[int, str], set[int]] = defaultdict(set)
        for idx, item in enumerate(upcoming_items):
            for pkg_name in item.packages:
                reverse_index[(item.os_major, pkg_name)].add(idx)

        # Step 2: Stream hosts and match against reverse index
        affected_counts, os_major_versions = await self._stream_and_match_hosts(reverse_index)

        # Step 3: Apply date and type counting
        today = datetime.now(UTC).date()
        cutoff = _upcoming_cutoff_date(today)
        counts: Counter[str] = Counter()

        for idx, item in enumerate(upcoming_items):
            if affected_counts.get(idx, 0) == 0:
                continue
            if item.os_major not in os_major_versions:
                continue

            deployed_date = item.details.deployedDate
            if deployed_date is None:
                logger.info(
                    f"{item.name} was not yet deployed, added to roadmap on {item.details.dateAdded}. Using today's date."
                )
                deployed_date = today
            if cutoff <= deployed_date <= today:
                counts[item.type] += 1

        elapsed = time.time() - start_time
        logger.info(
            "Processed upcoming changes",
            org_id=self.org_id,
            counts=dict(counts),
            cutoff_date=str(cutoff),
            duration_seconds=round(elapsed, 2),
        )
        return counts

    async def get_roadmap_notification(self, *, force_email: bool = False) -> dict:
        """Gather required information for notification and build kafka message for notification backend.

        Host data is streamed from the database so that host rows are never
        fully materialised in memory.
        """
        logger.info("Building roadmap notification", org_id=self.org_id)

        upcoming_counts = await self.get_relevant_upcoming()

        payload = _build_roadmap_notification_payload(
            upcoming_counts=upcoming_counts,
            org_id=str(self.org_id),
            force_email=force_email,
        )

        logger.info("Built roadmap notification", org_id=self.org_id, event_type="roadmap-monthly-report")
        return payload


def _upcoming_cutoff_date(reference_date: date) -> date:
    """Return the first day of the previous month (start of the reporting window).

    The reporting window spans from the 1st of the previous month to today,
    e.g. if today is May 2 the cutoff is April 1.
    """
    first_of_this_month = reference_date.replace(day=1)
    last_of_prev_month = first_of_this_month - timedelta(days=1)
    return last_of_prev_month.replace(day=1)


def _build_roadmap_notification_payload(
    upcoming_counts: Counter[str],
    org_id: str,
    bundle: str = "rhel",
    application: str = "roadmap",
    event_type: str = "roadmap-monthly-report",
    *,
    force_email: bool = False,
) -> dict:
    """Build kafka message for roadmap notification backend using their specified format.

    ``enhancement`` counts are folded into ``addition`` for the payload.

    Returns::

        {
            "version": "v1.0.0",
            "id": "63961201-...",
            "bundle": "rhel",
            "application": "roadmap",
            "event_type": "roadmap-monthly-report",
            "timestamp": "2026-04-15T15:50:05Z",
            "org_id": "1234",
            "context": {
                "roadmap": {
                    "report_date": "April 2026"
                }
            },
            "events": [{
                "metadata": {},
                "payload": {
                    "addition": {"count": 4},
                    "deprecation": {"count": 5},
                    "change": {"count": 0},
                }
            }],
            "recipients": [],
        }
    """
    now = datetime.now(UTC)
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    first_of_this_month = now.date().replace(day=1)
    previous_month = first_of_this_month - timedelta(days=1)
    report_date = previous_month.strftime("%B %Y")

    payload_counts = {
        "addition": upcoming_counts["addition"] + upcoming_counts["enhancement"],
        "deprecation": upcoming_counts["deprecation"],
        "change": upcoming_counts["change"],
    }

    return {
        "version": "v1.0.0",
        "id": str(_make_notification_uuid(application, event_type, org_id, day=now.date(), force_email=force_email)),
        "bundle": bundle,
        "application": application,
        "event_type": event_type,
        "timestamp": timestamp,
        "org_id": org_id,
        "context": {
            application: {
                "report_date": report_date,
            }
        },
        "events": [
            {
                "metadata": {},
                "payload": {type_key: {"count": count} for type_key, count in payload_counts.items()},
            },
        ],
        "recipients": [],
    }


def _build_lifecycle_notification_payload(
    rhel_grouped: dict[str, dict[str, int]],
    appstream_grouped: dict[str, dict[str, dict[str, int]]],
    org_id: str,
    event_type: str,
    bundle: str = "rhel",
    application: str = "life-cycle",
    *,
    force_email: bool = False,
) -> dict:
    """Build kafka message for notification backend using their specified format.

    Returns::

        {
            "version": "v1.0.0",
            "id": "db6e6cee-...",
            "bundle": "rhel",
            "application": "life-cycle",
            "event_type": "retiring-lifecycle-monthly-report",
            "timestamp": "2026-02-24T12:00:00Z",
            "org_id": "1234",
            "context": {
                "lifecycle": {
                    "report_date": "February 2026"
                }
            },
            "events": [{
                "metadata": {},
                "payload": {
                    "rhel_retired": {"rhel_versions_count": 6, "systems_count": 5},
                    "rhel_near_retirement": {"rhel_versions_count": 1, "systems_count": 3},
                    "appstream_retired": {
                        "rhel8": {"count": 2, "systems_count": 5},
                        "rhel9": {"count": 2, "systems_count": 8},
                    },
                    "appstream_near_retirement": {
                        "rhel8": {"count": 5, "systems_count": 7},
                        "rhel9": {"count": 22, "systems_count": 6},
                    },
                }
            }],
            "recipients": [],
        }
    """
    now = datetime.now(UTC)
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    report_date = now.strftime("%B %Y")  # e.g., "May 2026"

    return {
        "version": "v1.0.0",
        "id": str(_make_notification_uuid(application, event_type, org_id, day=now.date(), force_email=force_email)),
        "bundle": bundle,
        "application": application,
        "event_type": event_type,
        "timestamp": timestamp,
        "org_id": org_id,
        "context": {
            application.replace("-", ""): {
                "report_date": report_date,
            }
        },
        "events": [
            {
                "metadata": {},
                "payload": {**rhel_grouped, **appstream_grouped},
            },
        ],
        "recipients": [],
    }
