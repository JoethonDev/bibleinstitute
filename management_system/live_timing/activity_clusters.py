"""Dominant continuous-activity clustering over deterministic VAD intervals.

Observational building block for shadow timing (docs/TIMING_SHADOW_V1.md).
Pure deterministic logic: significant-voice filtering, continuity merging,
explainable ranking, dominant selection. No AI, no I/O, no truth input.

Detector v2 uses an exact five-minute split boundary and chooses the two
longest qualifying clusters. Policy changes must update fixtures and docs.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from .voice_activity import VOICE_SIGNIFICANT_VOICE_SECONDS, VoiceInterval

DETECTOR_VERSION = "activity_clusters_v2"

# A following significant interval joins the open cluster only when the gap
# is shorter than this. A gap at or above five minutes splits the clusters.
# Cluster boundaries always stay on real activity geometry.
CONTINUITY_GAP_SECONDS = 300.0

# A cluster must span at least this wall duration to become dominant.
# Shorter clusters stay inspectable but never dominant. The operator-approved
# minimum is 20 minutes (1200 s); a second session shorter than this is dropped.
MIN_DOMINANT_CLUSTER_SECONDS = 1200.0

# Fixed ranking weights (validated as-is; never fitted per lecture).
RANK_DURATION_WEIGHT = 0.4
RANK_ACTIVITY_WEIGHT = 0.3
RANK_DENSITY_WEIGHT = 0.2
RANK_CONTINUITY_WEIGHT = 0.1
RANK_DURATION_SATURATION_SECONDS = 5400.0
RANK_ACTIVITY_SATURATION_SECONDS = 3600.0

# With three or more qualifying clusters, a two-to-one wall-duration margin
# over the third supports a PAIR_WITH_MARGIN result; otherwise review is needed.
DOMINANT_SEPARATION_RATIO = 2.0


@dataclass(slots=True)
class RankComponents:
    duration_component: float
    activity_component: float
    density_component: float
    continuity_component: float
    score: float


@dataclass(slots=True)
class ActivityCluster:
    label: str
    start_seconds: float
    end_seconds: float
    wall_duration_seconds: float
    significant_segment_count: int
    significant_activity_seconds: float
    activity_density: float
    longest_internal_gap_seconds: float
    median_internal_gap_seconds: float
    minor_blip_count: int = 0
    minor_blip_seconds: float = 0.0
    rank: RankComponents | None = None
    dominant: bool = False


@dataclass(slots=True)
class DominantSelection:
    status: str  # SINGLE | PAIR | PAIR_WITH_MARGIN | REVIEW_STRUCTURE
    dominant_cluster_count: int
    selected_labels: list[str] = field(default_factory=list)
    explanation: str = ""


def split_significant_intervals(
    voice_intervals: list[VoiceInterval],
    minimum_significant_seconds: float = VOICE_SIGNIFICANT_VOICE_SECONDS,
) -> tuple[list[VoiceInterval], list[VoiceInterval]]:
    """Split sustained voice from minor blips.

    Only the sustained list anchors continuity; blips are diagnostics and
    must never extend or bridge a cluster (raw micro-events bridged real
    breaks in the P1-00 baseline).
    """
    sustained = [
        interval
        for interval in voice_intervals
        if interval.end_seconds - interval.start_seconds >= minimum_significant_seconds
    ]
    blips = [
        interval
        for interval in voice_intervals
        if interval.end_seconds - interval.start_seconds < minimum_significant_seconds
    ]
    return sustained, blips


def build_activity_clusters(
    sustained_intervals: list[VoiceInterval],
    continuity_gap_seconds: float = CONTINUITY_GAP_SECONDS,
    minor_intervals: list[VoiceInterval] | None = None,
) -> list[ActivityCluster]:
    """Merge sustained intervals into activity clusters (deterministic)."""
    ordered = sorted(
        sustained_intervals, key=lambda interval: (interval.start_seconds, interval.end_seconds)
    )
    groups: list[list[VoiceInterval]] = []
    for interval in ordered:
        if groups and interval.start_seconds - groups[-1][-1].end_seconds < continuity_gap_seconds:
            groups[-1].append(interval)
        else:
            groups.append([interval])
    blips = list(minor_intervals or [])
    clusters: list[ActivityCluster] = []
    for position, group in enumerate(groups, start=1):
        cluster_start = group[0].start_seconds
        cluster_end = max(interval.end_seconds for interval in group)
        activity_seconds = sum(
            interval.end_seconds - interval.start_seconds for interval in group
        )
        wall_duration = cluster_end - cluster_start
        internal_gaps = [
            following.start_seconds - previous.end_seconds
            for previous, following in zip(group, group[1:], strict=False)
        ]
        overlapped_blips = [
            blip
            for blip in blips
            if blip.end_seconds > cluster_start and blip.start_seconds < cluster_end
        ]
        clusters.append(
            ActivityCluster(
                label=f"cluster_{position:02d}",
                start_seconds=cluster_start,
                end_seconds=cluster_end,
                wall_duration_seconds=wall_duration,
                significant_segment_count=len(group),
                significant_activity_seconds=activity_seconds,
                activity_density=(activity_seconds / wall_duration) if wall_duration > 0 else 0.0,
                longest_internal_gap_seconds=max(internal_gaps) if internal_gaps else 0.0,
                median_internal_gap_seconds=float(statistics.median(internal_gaps))
                if internal_gaps
                else 0.0,
                minor_blip_count=len(overlapped_blips),
                minor_blip_seconds=sum(
                    blip.end_seconds - blip.start_seconds for blip in overlapped_blips
                ),
            )
        )
    return clusters


def score_activity_cluster(
    cluster: ActivityCluster,
    continuity_gap_seconds: float = CONTINUITY_GAP_SECONDS,
) -> ActivityCluster:
    """Attach explainable rank components; every component persists."""
    duration_component = min(1.0, cluster.wall_duration_seconds / RANK_DURATION_SATURATION_SECONDS)
    activity_component = min(
        1.0, cluster.significant_activity_seconds / RANK_ACTIVITY_SATURATION_SECONDS
    )
    density_component = max(0.0, min(1.0, cluster.activity_density))
    continuity_component = 1.0 - min(
        1.0, cluster.longest_internal_gap_seconds / continuity_gap_seconds
    )
    cluster.rank = RankComponents(
        duration_component=round(duration_component, 4),
        activity_component=round(activity_component, 4),
        density_component=round(density_component, 4),
        continuity_component=round(continuity_component, 4),
        score=round(
            RANK_DURATION_WEIGHT * duration_component
            + RANK_ACTIVITY_WEIGHT * activity_component
            + RANK_DENSITY_WEIGHT * density_component
            + RANK_CONTINUITY_WEIGHT * continuity_component,
            4,
        ),
    )
    return cluster


def select_dominant_clusters(
    clusters: list[ActivityCluster],
    minimum_dominant_seconds: float = MIN_DOMINANT_CLUSTER_SECONDS,
) -> DominantSelection:
    """Select the dominant lecture cluster(s); never invents extra breaks."""
    for cluster in clusters:
        if cluster.rank is None:
            score_activity_cluster(cluster)
    qualifying = sorted(
        [
            cluster
            for cluster in clusters
            if cluster.wall_duration_seconds >= minimum_dominant_seconds
        ],
        key=lambda cluster: (
            -cluster.wall_duration_seconds,
            -cluster.significant_activity_seconds,
            cluster.start_seconds,
        ),
    )
    if not qualifying:
        return DominantSelection(
            status="REVIEW_STRUCTURE",
            dominant_cluster_count=0,
            explanation="no cluster reached the minimum dominant wall duration",
        )
    if len(qualifying) == 1:
        return DominantSelection(
            status="SINGLE",
            dominant_cluster_count=1,
            selected_labels=[qualifying[0].label],
            explanation="one qualifying dominant cluster (probable lecture with no break)",
        )
    if len(qualifying) == 2:
        return DominantSelection(
            status="PAIR",
            dominant_cluster_count=2,
            selected_labels=[qualifying[0].label, qualifying[1].label],
            explanation="two qualifying dominant clusters (probable lecture with one break)",
        )
    selected_labels = [qualifying[0].label, qualifying[1].label]
    second_duration = qualifying[1].wall_duration_seconds
    third_duration = qualifying[2].wall_duration_seconds
    if third_duration > 0 and second_duration >= DOMINANT_SEPARATION_RATIO * third_duration:
        return DominantSelection(
            status="PAIR_WITH_MARGIN",
            dominant_cluster_count=2,
            selected_labels=selected_labels,
            explanation=(
                f"two longest clusters clearly exceed {qualifying[2].label} "
                f"(wall-duration margin {second_duration / third_duration:.2f}); "
                "remaining qualifiers kept as secondary"
            ),
        )
    return DominantSelection(
        status="REVIEW_STRUCTURE",
        dominant_cluster_count=2,
        selected_labels=selected_labels,
        explanation=(
            f"provisional timing uses the two longest of {len(qualifying)} qualifying clusters; "
            "there is no clear two-to-one wall-duration margin over the third"
        ),
    )


def provisional_timing(
    clusters: list[ActivityCluster], selection: DominantSelection
) -> dict | None:
    """Provisional boundaries from dominant-cluster geometry (not cuts)."""
    if selection.dominant_cluster_count == 0:
        return None
    by_label = {cluster.label: cluster for cluster in clusters}
    selected = sorted(
        (by_label[label] for label in selection.selected_labels if label in by_label),
        key=lambda cluster: cluster.start_seconds,
    )
    if len(selected) == 1:
        return {
            "start_seconds": selected[0].start_seconds,
            "break_start_seconds": None,
            "break_end_seconds": None,
            "rough_end_seconds": selected[0].end_seconds,
        }
    first, second = selected[0], selected[1]
    return {
        "start_seconds": first.start_seconds,
        "break_start_seconds": first.end_seconds,
        "break_end_seconds": second.start_seconds,
        "rough_end_seconds": second.end_seconds,
    }
