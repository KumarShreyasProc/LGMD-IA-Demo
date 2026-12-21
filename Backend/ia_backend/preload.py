"""Warms the result cache at startup with what the dashboard asks for first, so the first
visitor doesn't wait for the warehouse. The slicer lists mirror Frontend/src/config/model.ts
(FILTER_GROUPS, DETAIL_FILTER_GROUPS, CHART_FILTERS); tests/test_preload.py checks they match."""
from __future__ import annotations

import logging
import time

from .service import KPI_MEASURES, InsightAcceleratorService

log = logging.getLogger(__name__)

# Summary page: one slicer group at a time (FILTER_GROUPS, the 'dates' group has no slicers).
SUMMARY_SLICER_GROUPS: list[list[str]] = [
    ["crx_ptnt_id", "initiated_therapy", "initiated_paid_therapy", "current_sub_status", "current_status",
     "previous_targeted_therapy", "ltst_sp_ptnt_id"],
    ["enrolling_hcp_trgt", "enrolling_hcp_specialty", "enrolling_hcp_territory", "enrolling_hcp_region",
     "enrolling_hcp_area", "enrolling_hcp_priority", "enrollment_hcp_id", "enrolling_hcp_hco"],
    ["enrollment_crx_pyr_id", "enrollment_pbm", "enrollment_pyr_nm", "enrollment_plan_nm", "enrollment_pyr_typ",
     "rmh_isp_nm", "first_paid_sp"],
    ["prgrm_nm", "first_fill_shipment_type", "last_shipment_disp_type", "last_shipment_sp"],
]
# Detailed Table page: all its slicers in one request (DETAIL_FILTER_GROUPS, flattened).
DETAIL_SLICERS = ["enrolling_hcp_territory", "enrolling_hcp_region", "enrolling_hcp_area",
                  "enrollment_pyr_typ", "enrollment_pbm",
                  "current_status", "initiated_therapy", "initiated_paid_therapy", "first_fill_shipment_type"]
# Charts page (CHART_FILTERS).
CHART_SLICERS = ["prgrm_nm", "enrollment_pyr_typ"]

# Requests exactly as the frontend sends them, unfiltered, so their cache entries are the ones hit.
SLICER_REQUESTS: list[list[str]] = [
    [d for group in SUMMARY_SLICER_GROUPS for d in group],  # the Summary page's prefetch of every group
    *SUMMARY_SLICER_GROUPS, DETAIL_SLICERS, CHART_SLICERS,
]
KPI_REQUESTS: list[list[str]] = [
    KPI_MEASURES,                                     # default KPIs
    ["data_refresh_date"],                            # header: "Data as of"
    ["new_patients_written", "new_patients_filled"],  # Detailed Table total row
]


def warm_cache(service: InsightAcceleratorService) -> None:
    """Runs each preload query; a failure is logged and never raised."""
    started = time.perf_counter()
    done = failed = 0
    jobs = [(f"filter options {dims[:2]}…", lambda dims=dims: service.filter_options(dims, {}))
            for dims in SLICER_REQUESTS]
    jobs += [(f"KPIs {measures[:2]}…", lambda measures=measures: service.kpis({}, measures))
             for measures in KPI_REQUESTS]
    for name, job in jobs:
        try:
            job()
            done += 1
        except Exception as exc:  # noqa: BLE001 - preloading is best effort
            failed += 1
            log.warning("Cache preload failed for %s: %s", name, exc)
    log.info("Cache preload: %d done, %d failed in %.1fs", done, failed, time.perf_counter() - started)
