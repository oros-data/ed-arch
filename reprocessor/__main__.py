"""Reprocessor entrypoint, run as a one-shot job with python -m reprocessor: republish the receipts that need it, log the summary, exit.

It configures logging once, reads its settings (reprocessor.republish.load_settings)
and builds the receipt store the checkpoint store and the publisher chosen by
RECEIPT_STORE and MESSAGING (cloud.selection, reprocessor.checkpoints). A missing or invalid setting, or a receipt store
that cannot be set up, is logged as a CRITICAL line naming it and the process
exits 1 without reading a receipt. Otherwise it runs once under a fresh
request_id, which every line and every republished message carries, logs the
summary and exits with the run's exit code: 0 when it finished or reached
REPROCESSOR_MAX_COUNT or REPROCESSOR_MAX_SECONDS, 1 when it stopped on a
receipt store, checkpoint or publish error.
"""

import logging
import os
import sys

from cloud.selection import publisher_from_environment, receipt_store_from_environment
from lib.logs import configure_logging, request_id_context, request_id_from
from reprocessor.checkpoints import checkpoint_store_from_environment
from reprocessor.republish import SERVICE, load_settings, log_summary, reprocess, run_publishes

logger = logging.getLogger(__name__)


def main() -> int:
    """Configure logging, the settings and the backends, run one reprocessing pass and return its exit code."""
    configure_logging(SERVICE)
    try:
        settings = load_settings(os.environ)
        receipts = receipt_store_from_environment(os.environ)
        publisher = publisher_from_environment(os.environ)
        checkpoints = checkpoint_store_from_environment(os.environ)
    except ValueError as error:
        logger.critical("reprocessor is not configured, nothing republished: %s", error)
        return 1
    try:
        receipts.connect()
    except Exception as error:
        logger.critical(
            "receipt store could not be set up, nothing republished: check that %s store=%r error=%s",
            receipts.check,
            receipts.location,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    with request_id_context(request_id_from(None)) as request_id:
        logger.info(
            "reprocessor started statuses=%s min_age_seconds=%d failed_error_types=%s project=%s "
            "source=%s received_from=%s received_to=%s dry_run=%s resume=%s max_count=%d "
            "max_seconds=%d max_per_second=%s max_republishes=%d page_size=%d store=%r "
            "checkpoints=%r topic=%s",
            ",".join(settings.statuses),
            settings.min_age_seconds,
            ",".join(sorted(settings.failed_error_types)) or "-",
            ",".join(settings.projects) or "-",
            ",".join(settings.sources) or "-",
            settings.received_from.isoformat() if settings.received_from else "-",
            settings.received_to.isoformat() if settings.received_to else "-",
            settings.dry_run,
            settings.resume,
            settings.max_count,
            settings.max_seconds,
            settings.max_per_second,
            settings.max_republishes,
            settings.page_size,
            receipts.location,
            checkpoints.location,
            publisher.topic,
        )
        run, close = run_publishes()
        try:
            summary = reprocess(receipts, publisher, checkpoints, settings, request_id, run)
        finally:
            close()
        log_summary(summary, settings)
        return summary.exit_code


if __name__ == "__main__":
    sys.exit(main())
