from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Callable, Iterable

from config import TrackerConfig, config, enabled_sources, get_source
from database import Database
from scrapers.hmt_official import OfficialHMTScraper
from scrapers.hmt_store import HMTStoreScraper
from scrapers.dwc import DWCScraper
from models import AlertState, TrackingRule, Watch

logger = logging.getLogger(__name__)


@dataclass
class AlertCandidate:
    """
    A watch that qualifies for a Telegram alert.

    The Telegram notifier will consume this object later.
    """

    watch: Watch
    alert_type: str
    rule_ids: list[str] = field(default_factory=list)


@dataclass
class SourceRunResult:
    """Result of processing one source."""

    source: str

    success: bool = False
    products_found: int = 0
    new_products: int = 0
    in_stock_products: int = 0

    alerts_created: int = 0

    error: str | None = None


@dataclass
class TrackerRunResult:
    """Summary of a complete tracker execution."""

    run_id: int

    success: bool

    sources: list[SourceRunResult] = field(
        default_factory=list
    )

    total_products: int = 0
    new_products: int = 0
    in_stock_products: int = 0
    alerts_created: int = 0

    first_run_seed: bool = False

    error: str | None = None

    @property
    def failed_sources(self) -> list[SourceRunResult]:
        """Return source runs that failed."""

        return [
            result
            for result in self.sources
            if not result.success
        ]


class Tracker:
    """
    Main HMT tracking engine.

    This class deliberately does not send Telegram messages itself.

    Its responsibility ends at:
        scrape -> compare -> persist -> create alert records

    The Telegram notifier can then send those pending records.

    This separation is important because a Telegram failure should not
    cause the scraper to repeat or recreate catalogue events.
    """

    def __init__(
        self,
        database: Database,
        *,
        tracker_config: TrackerConfig = config,
    ) -> None:
        self.db = database
        self.config = tracker_config

        self._run_lock = threading.Lock()
        self.alert_enricher = None

    # ------------------------------------------------------------------
    # Run recovery
    # ------------------------------------------------------------------

    def _recover_stale_runs(self) -> None:
        """Mark abandoned scrape runs as failed.

        A process restart or an unexpected termination can leave a scrape
        record stuck in ``running`` state. Only runs older than ten minutes
        are recovered so a legitimately long-running scrape is not marked
        failed while it is still active.
        """

        now = datetime.now(timezone.utc)
        stale_after = timedelta(minutes=10)

        for run in self.db.get_scrape_runs(limit=100):
            if run.get("status") != "running":
                continue

            started_at = run.get("started_at")
            if not started_at:
                continue

            try:
                started = datetime.fromisoformat(
                    str(started_at).replace("Z", "+00:00")
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Could not parse started_at for scrape run %s: %r",
                    run.get("id"),
                    started_at,
                )
                continue

            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)

            if now - started <= stale_after:
                continue

            run_id = int(run["id"])
            self.db.finish_scrape_run(
                run_id,
                status="failed",
                error="Run interrupted before completion.",
            )

            logger.warning(
                "Recovered stale scrape run %s as failed; it started at %s.",
                run_id,
                started_at,
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        *,
        alert_callback: Callable[
            [AlertCandidate],
            None,
        ]
        | None = None,
    ) -> TrackerRunResult:
        """
        Execute one complete tracker run.

        Args:
            alert_callback:
                Optional callback invoked after an alert has been
                persisted. The callback is intended for the Telegram
                notifier.

        Returns:
            TrackerRunResult containing source/run statistics.
        """

        # Prevent two scheduler/manual runs from scraping simultaneously.
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError(
                "A tracker run is already in progress."
            )

        # Recover abandoned records before creating the new run record.
        # This keeps the run history accurate after a process/container
        # restart without touching a scrape that may still be active.
        try:
            self._recover_stale_runs()
            run_id = self.db.start_scrape_run()
        except Exception:
            self._run_lock.release()
            raise

        result = TrackerRunResult(
            run_id=run_id,
            success=True,
        )

        try:
            logger.info(
                "Starting tracker run %s.",
                run_id,
            )

            rules = self.db.get_tracking_rules(
                enabled_only=True
            )

            first_run = self._is_first_run()

            result.first_run_seed = first_run

            sources = list(self.config.sources)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(
                    self._run_source, source.name, rules=rules,
                    seed_only=first_run, alert_callback=alert_callback,
                ) for source in sources if source.enabled]
                source_results = [future.result() for future in futures]
            for source_result in source_results:
                result.sources.append(
                    source_result
                )

                result.total_products += (
                    source_result.products_found
                )

                result.new_products += (
                    source_result.new_products
                )

                result.in_stock_products += (
                    source_result.in_stock_products
                )

                result.alerts_created += (
                    source_result.alerts_created
                )

            # A run is considered successful if at least one enabled
            # source succeeded. Individual source failures are preserved
            # in the result and source_status table.
            successful_sources = [
                source
                for source in result.sources
                if source.success
            ]

            result.success = bool(
                successful_sources
            )

            if not result.success:
                result.error = (
                    "All enabled sources failed."
                )

            self.db.finish_scrape_run(
                run_id,
                status=(
                    "success"
                    if result.success
                    else "failed"
                ),
                total_found=result.total_products,
                new_products=result.new_products,
                in_stock=result.in_stock_products,
                alerts_created=result.alerts_created,
                error=result.error,
            )

            logger.info(
                "Tracker run %s finished: "
                "success=%s products=%s new=%s alerts=%s",
                run_id,
                result.success,
                result.total_products,
                result.new_products,
                result.alerts_created,
            )

            return result

        except Exception as exc:
            logger.exception(
                "Tracker run %s failed.",
                run_id,
            )

            result.success = False
            result.error = str(exc)

            self.db.finish_scrape_run(
                run_id,
                status="failed",
                error=str(exc),
            )

            return result

        finally:
            self._run_lock.release()

    # ------------------------------------------------------------------
    # Source processing
    # ------------------------------------------------------------------

    def _run_source(
        self,
        source: str,
        *,
        rules: list[TrackingRule],
        seed_only: bool,
        alert_callback: Callable[
            [AlertCandidate],
            None,
        ]
        | None,
    ) -> SourceRunResult:
        """Scrape, compare and persist one source."""

        result = SourceRunResult(
            source=source
        )

        if not self.db.is_source_enabled(source):
            logger.info(
                "Source %s is disabled.",
                source,
            )

            result.success = True

            return result

        try:
            processed_ids: set[str] = set()
            def process_discovered(watch: Watch) -> None:
                if watch.id in processed_ids:
                    return
                processed_ids.add(watch.id)
                is_new = not self.db.watch_exists(watch.id)
                if is_new:
                    result.new_products += 1
                self._process_watch(
                    watch, is_new=is_new, rules=rules, seed_only=seed_only,
                    result=result, alert_callback=alert_callback,
                )

            watches = self._scrape_source(source, on_watch=process_discovered)

            if not watches:
                raise RuntimeError(
                    f"Source {source} returned no watches."
                )

            result.success = True
            result.products_found = len(
                watches
            )

            result.in_stock_products = sum(
                1
                for watch in watches
                if watch.in_stock
            )

            self.db.set_source_success(
                source,
                products_found=len(watches),
            )

            logger.info(
                "Source %s returned %s products.",
                source,
                len(watches),
            )

            for watch in watches:
                process_discovered(watch)

            return result

        except Exception as exc:
            result.success = False
            result.error = str(exc)

            self.db.set_source_failure(
                source,
                error=str(exc),
            )

            logger.exception(
                "Source %s failed. Existing catalogue state "
                "will not be treated as out of stock.",
                source,
            )

            return result

    def _scrape_source(
        self,
        source: str,
        on_watch=None,
    ) -> list[Watch]:
        """Construct the appropriate scraper and execute it."""

        source_config = next(s for s in self.config.sources if s.name == source)

        if source == "hmt.in":
            scraper = OfficialHMTScraper(
                source_config,
                timeout_seconds=(
                    self.config.request_timeout_seconds
                ),
                retries=self.config.request_retries,
            )

        elif source == "hmt.store":
            scraper = HMTStoreScraper(
                base_url=source_config.base_url,
                shop_id=self.config.store_shop_id,
                page_size=self.config.store_page_size,
                timeout=self.config.request_timeout_seconds,
                retries=self.config.request_retries,
            )

        elif source == "dwc":
            scraper = DWCScraper(base_url=source_config.base_url, mode=self.config.dwc_fetch_mode,
                                 timeout=self.config.request_timeout_seconds, retries=self.config.request_retries)

        else:
            raise ValueError(
                f"No scraper registered for source: {source}"
            )

        if source == "hmt.store":
            rules = self.db.get_tracking_rules(enabled_only=True)
            def should_verify(product, product_id):
                probe = Watch.create(
                    id=str(product_id), source=source,
                    name=str(product.get("name") or ""),
                    sku=str(product.get("sku") or ""),
                    product_url="", in_stock=False,
                )
                return any(rule.matches(probe) for rule in rules)
            scraper.should_verify = should_verify

        try:
            if source == "hmt.store":
                return scraper.scrape(on_watch=on_watch)
            return scraper.scrape()
        finally:
            scraper.session.close()

    # ------------------------------------------------------------------
    # Watch processing
    # ------------------------------------------------------------------

    def _setting_bool(self, key: str, default: bool) -> bool:
        value = self.db.get_setting(key, str(default).lower())
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _setting_int(self, key: str, default: int, minimum: int, maximum: int) -> int:
        value = self.db.get_setting(key, str(default))
        try:
            return max(minimum, min(maximum, int(value)))
        except (TypeError, ValueError):
            return max(minimum, min(maximum, int(default)))

    def _alert_enabled(self, event: str, default: bool) -> bool:
        return self._setting_bool(f"alert_{event}", default)

    def _repeat_alert_due(self, watch: Watch) -> bool:
        """Return True when a repeat alert is due for an in-stock watch.

        Repeat alerts are based on the timestamp of the last successfully
        delivered Telegram alert. The notifier records that timestamp in
        ``alert_states`` only after Telegram confirms delivery, so a failed
        or pending alert cannot start the repeat timer.
        """

        if not watch.in_stock:
            return False

        if not self._alert_enabled(
            "repeat_enabled",
            self.config.alert_repeat_enabled,
        ):
            return False

        interval_minutes = self._setting_int(
            "repeat_interval_minutes",
            self.config.alert_repeat_interval_minutes,
            1,
            10080,
        )
        route = self.db.notification_routes().get(watch.source, {})
        if not route.get("telegram"):
            if not route.get("whatsapp") or not self.db.whatsapp_target:
                return False
            with self.db.connection() as conn:
                target = self.db.whatsapp_target
                if conn.execute("SELECT 1 FROM alerts WHERE watch_id=? AND whatsapp_session=? AND whatsapp_channel_id=? AND whatsapp_status IN ('pending','retrying','sending','uncertain') LIMIT 1", (watch.id, *target)).fetchone():
                    return False
                row = conn.execute("SELECT MAX(whatsapp_sent_at) FROM alerts WHERE watch_id=? AND whatsapp_session=? AND whatsapp_channel_id=? AND whatsapp_status='sent'", (watch.id, *target)).fetchone()
                last = row[0]
        else:
            state = self.db.get_alert_state(watch.id)
            last = state.last_alerted_at if state else None
        if not last:
            return False
        try:
            last_alerted = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            logger.warning(
                "Could not parse last_alerted_at for watch %s: %r",
                watch.id,
                last,
            )
            return False

        if last_alerted.tzinfo is None:
            last_alerted = last_alerted.replace(tzinfo=timezone.utc)

        return (
            datetime.now(timezone.utc) - last_alerted
            >= timedelta(minutes=interval_minutes)
        )

    def _process_watch(
        self,
        watch: Watch,
        *,
        is_new: bool,
        rules: list[TrackingRule],
        seed_only: bool,
        result: SourceRunResult,
        alert_callback: Callable[[AlertCandidate], None] | None,
    ) -> None:
        """Process one scraped watch and create at most one alert."""

        existing = None if is_new else self.db.get_watch(watch.id)

        unknown_observation = watch.availability == "unknown"
        previous_stock_check = existing.last_stock_check if existing else watch.last_stock_check
        if unknown_observation and existing is not None:
            watch.availability = existing.availability
            watch.in_stock = existing.in_stock
            watch.stock_count = existing.stock_count

        # Capture previous values BEFORE updating the catalogue.
        was_in_stock = existing.in_stock if existing is not None else None
        previous_price = existing.price if existing is not None else None
        previous_availability = existing.availability if existing else None

        if existing is None:
            self.db.save_watch(watch)
        else:
            existing.update_from(watch)
            if unknown_observation:
                existing.last_stock_check = previous_stock_check
            self.db.save_watch(existing)
            watch = existing

        matching_rules = [
            rule for rule in rules if rule.matches(watch)
        ]

        if not matching_rules and watch.source != "dwc":
            return

        alert_type: str | None = None
        should_alert = False

        if unknown_observation:
            return

        if watch.source == "dwc":
            # DWC is an all-variants availability subscription, independent of HMT rules.
            if (is_new or previous_availability == "unknown") and watch.in_stock:
                alert_type = "new"
                should_alert = self._setting_bool("dwc_alert_new", self.config.dwc_alert_on_first_seen)
            elif previous_availability == "out_of_stock" and watch.in_stock:
                alert_type = "back_in_stock"
                should_alert = self._setting_bool("dwc_alert_back_in_stock", True)
            elif previous_availability == "available" and watch.availability == "out_of_stock":
                alert_type = "out_of_stock"
                should_alert = self._setting_bool("dwc_alert_out_of_stock", True)
        elif watch.availability == "coming_soon" and previous_availability != "coming_soon":
            should_alert = self._alert_enabled("coming_soon", True)
            alert_type = "new" if is_new else "coming_soon"
        elif is_new:
            # A newly discovered tracked watch must alert even during the
            # initial catalogue seed. This is intentionally independent of
            # the UI's "silent seed" setting for untracked watches.
            should_alert = (
                self._alert_enabled(
                    "new_products",
                    self.config.alert_new_products_only,
                )
                and (watch.in_stock or not self._setting_bool("alert_only_when_in_stock", self.config.alert_only_when_in_stock))
            )
            alert_type = "new"

        else:
            # Stock transitions have priority over price changes so one
            # scrape does not produce multiple Telegram alerts for a watch.
            if previous_availability != "out_of_stock" and watch.availability == "out_of_stock":
                should_alert = self._alert_enabled(
                    "out_of_stock",
                    self.config.alert_out_of_stock,
                )
                alert_type = "out_of_stock"

            elif was_in_stock is False and watch.in_stock and not seed_only:
                should_alert = (
                    self._alert_enabled(
                        "back_in_stock",
                        self.config.alert_back_in_stock,
                    )
                )
                alert_type = "back_in_stock"

            elif (
                previous_price is not None
                and watch.price is not None
                and float(previous_price) != float(watch.price)
            ):
                should_alert = self._alert_enabled(
                    "price_changes",
                    self.config.alert_price_changes,
                )
                alert_type = "price_changed"

        # Repeat alerts only apply while the watch remains in stock.
        if watch.source != "dwc" and not should_alert and watch.in_stock and self._repeat_alert_due(watch):
            should_alert = True
            alert_type = "repeat"

        if not should_alert or alert_type is None:
            return

        self._enrich_alert(watch)
        alert_id = self.db.create_alert(
            watch=watch,
            alert_type=alert_type,
            status="pending",
            telegram_chat_id=self.config.telegram.chat_id or None,
        )

        result.alerts_created += 1

        candidate = AlertCandidate(
            watch=watch,
            alert_type=alert_type,
            rule_ids=[rule.id for rule in matching_rules],
        )

        logger.info(
            "Created %s alert %s for watch %s.",
            alert_type,
            alert_id,
            watch.name,
        )

        if alert_callback is not None:
            try:
                alert_callback(candidate)
            except Exception as exc:
                self.db.mark_alert_failed(alert_id, str(exc))
                logger.exception(
                    "Alert callback failed for %s.",
                    watch.id,
                )

    # ------------------------------------------------------------------
    # Tracking-rule activation
    # ------------------------------------------------------------------

    def _enrich_alert(self, watch):
        if self.alert_enricher is not None and watch.source in ("hmt.in", "hmt.store"):
            try:
                self.alert_enricher(watch)
            except Exception:
                logger.exception("Optional HMT alert enrichment failed; preserving stock event")

    def activate_tracking_rule(
        self,
        rule: TrackingRule,
        *,
        alert_callback: Callable[[AlertCandidate], None] | None = None,
    ) -> int:
        """
        Immediately evaluate a newly enabled tracking rule against the
        existing catalogue.

        This is intentionally separate from normal scrape processing. A
        watch may already be in stock when a user creates a tracker; in
        that case there is no ``new product`` or ``back in stock`` event
        for the scraper to detect. The rule activation itself is the event
        that should produce the initial alert.

        Returns the number of alert records created.
        """

        if not rule.enabled:
            return 0

        watches = self.db.get_watches(
            source=rule.source,
            in_stock=True,
        )

        created = 0

        for watch in watches:
            if watch.source == "dwc" or not rule.matches(watch):
                continue

            self._enrich_alert(watch)
            alert_id = self.db.create_alert(
                watch=watch,
                alert_type="tracked",
                status="pending",
                telegram_chat_id=(
                    self.config.telegram.chat_id or None
                ),
            )

            created += 1

            candidate = AlertCandidate(
                watch=watch,
                alert_type="tracked",
                rule_ids=[rule.id],
            )

            logger.info(
                "Created initial tracking alert %s for rule %s and watch %s.",
                alert_id,
                rule.id,
                watch.name,
            )

            if alert_callback is not None:
                try:
                    alert_callback(candidate)
                except Exception as exc:
                    self.db.mark_alert_failed(
                        alert_id,
                        str(exc),
                    )
                    logger.exception(
                        "Tracking alert callback failed for watch %s.",
                        watch.id,
                    )

        return created

    # ------------------------------------------------------------------
    # First-run detection
    # ------------------------------------------------------------------

    def _is_first_run(self) -> bool:
        """
        Determine whether the catalogue has ever been seeded.

        We check the catalogue itself rather than scrape history because
        a failed run should never permanently disable initial seeding.
        """

        return (
            self.db.count_watches() == 0
        )

    # ------------------------------------------------------------------
    # Utility operations for the UI
    # ------------------------------------------------------------------

    def preview_matches(
        self,
        watch: Watch,
    ) -> list[TrackingRule]:
        """
        Return enabled tracking rules matching a watch.

        Useful for the catalogue/configuration UI.
        """

        rules = self.db.get_tracking_rules(
            enabled_only=True
        )

        return [
            rule
            for rule in rules
            if rule.matches(watch)
        ]

    def is_tracked(
        self,
        watch: Watch,
    ) -> bool:
        """Return whether at least one enabled rule tracks a watch."""

        return bool(
            self.preview_matches(
                watch
            )
        )

    def get_pending_alert_count(self) -> int:
        """Return alerts waiting to be delivered."""

        return len(
            self.db.get_alerts(
                status="pending",
                limit=100000,
            )
        )