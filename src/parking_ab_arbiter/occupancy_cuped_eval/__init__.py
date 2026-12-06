"""Welford-stabilized CUPED parking occupancy evaluator subpackage."""

from .contracts import (
    CupedBaselineParams,
    CupedComparisonResult,
    CupedObservationRecord,
    VariantCupedSummary,
)
from .service import OccupancyCupedEvalService

__all__ = [
    "CupedBaselineParams",
    "CupedComparisonResult",
    "CupedObservationRecord",
    "OccupancyCupedEvalService",
    "VariantCupedSummary",
]
