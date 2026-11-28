"""Deterministic MR artifact detectors (motion/ghosting, low SNR, slab discontinuity)."""

import statistics
from dataclasses import replace
from pathlib import Path

from .base import ArtifactDetector, ArtifactFinding, DetectorRegistry, SlicePixels
from .quality_config import (
    GhostingConfig,
    SlabConfig,
    SNRConfig,
    load_image_quality_config,
)


def _subsample_grid(sl: SlicePixels, target_dim: int = 96) -> tuple[list[list[float]], int, int]:
    step_r = max(1, sl.rows // target_dim)
    step_c = max(1, sl.columns // target_dim)
    px = sl.pixels
    cols = sl.columns
    grid = []
    for r in range(0, sl.rows, step_r):
        base = r * cols
        grid.append([float(px[base + c]) for c in range(0, cols, step_c)])
    return grid, len(grid), len(grid[0]) if grid else 0


def _corner_stats(grid: list[list[float]], gh: int, gw: int) -> tuple[float, float]:
    bh = max(2, gh // 8)
    bw = max(2, gw // 8)
    corners = []
    for r_range in (range(0, bh), range(gh - bh, gh)):
        for c_range in (range(0, bw), range(gw - bw, gw)):
            for r in r_range:
                row = grid[r]
                for c in c_range:
                    corners.append(row[c])
    if not corners:
        return 0.0, 0.0
    mean = statistics.fmean(corners)
    std = statistics.pstdev(corners)
    return mean, std


def _foreground_values(grid: list[list[float]], threshold: float) -> list[float]:
    return [val for row in grid for val in row if val > threshold]


def _snr_background(
    grid: list[list[float]], height: int, width: int, background_ceiling: float
) -> tuple[float, float] | None:
    """Select a representative patch of low-intensity, locally varying background."""
    patch_height = max(4, height // 16)
    patch_width = max(4, width // 16)
    # Each patch has at least 16 samples. Assess patches separately so a
    # difference in intensity between corners cannot inflate the noise estimate.
    row_starts = (0, height - patch_height)
    col_starts = (0, width - patch_width)
    if height >= 32:
        row_starts += (patch_height, height - 2 * patch_height)
    if width >= 32:
        col_starts += (patch_width, width - 2 * patch_width)
    candidates = []
    for row_start in row_starts:
        for col_start in col_starts:
            patch = [
                row[col_start:col_start + patch_width]
                for row in grid[row_start:row_start + patch_height]
            ]
            values = [value for row in patch for value in row]
            if max(values) > background_ceiling:
                continue
            noise = statistics.pstdev(values)
            if noise <= 1e-6:
                continue
            # A boundary or gradient can have a large patch deviation
            # even when most neighboring samples are nearly identical.
            neighbor_differences = [
                abs(value - neighbor)
                for first, second in zip(patch, patch[1:])
                for column, value in enumerate(first[:-1])
                for neighbor in (first[column + 1], second[column])
            ]
            if statistics.median(neighbor_differences) >= 0.5 * noise:
                candidates.append((statistics.fmean(values), noise))
    if not candidates:
        return None
    candidates.sort(key=lambda stats: stats[1])
    return candidates[len(candidates) // 2]


def _foreground_snr(sl: SlicePixels, signal_floor: float, signal: float) -> float | None:
    """Estimate SNR from local foreground variation when corners are unusable."""
    pixels, cols = sl.pixels, sl.columns
    differences = []
    # Sample across the slice, but compare native neighbors one pixel apart.
    for r in range(0, sl.rows - 1, max(1, sl.rows // 96)):
        for c in range(0, cols - 1, max(1, cols // 96)):
            index = r * cols + c
            value = pixels[index]
            if value >= signal_floor:
                for neighbor in (pixels[index + 1], pixels[index + cols]):
                    if neighbor >= signal_floor:
                        differences.append(abs(value - neighbor))
    if len(differences) < 16:
        return None
    # For independent Gaussian noise, median |X - Y| is about 0.954 times sigma.
    noise = statistics.median(differences) / 0.9538725524
    return signal / noise if noise > 1e-6 else None


class LowSNRDetector(ArtifactDetector):
    """Detects degraded signal-to-noise ratio across slices."""

    detector_id = "low_snr"
    artifact_type = "low_snr"
    _ROLE_ALIASES = {
        "t2w_axial": "t2w_tra",
        "t2w_coronal": "t2w_cor",
        "t2w_sagittal": "t2w_sag",
    }

    def __init__(
        self,
        *,
        min_snr_ok: float | None = None,
        min_snr_warn: float | None = None,
        role_thresholds: dict[str, tuple[float, float]] | None = None,
        thresholds: SNRConfig | None = None,
    ):
        settings = thresholds or load_image_quality_config().low_snr
        self.min_snr_ok = (
            settings.default.min_snr_ok if min_snr_ok is None else min_snr_ok
        )
        self.min_snr_warn = (
            settings.default.min_snr_warn if min_snr_warn is None else min_snr_warn
        )
        self._role_thresholds = role_thresholds or {
            role: (limits.min_snr_ok, limits.min_snr_warn)
            for role, limits in settings.roles.items()
        }

    def detect(  # noqa: D102
        self, slices: tuple[SlicePixels, ...], *, role: str | None = None
    ) -> ArtifactFinding:
        role_key = (role or "").lower()
        if role_key not in self._role_thresholds:
            role_key = self._ROLE_ALIASES.get(role_key, role_key)
        ok_lim, warn_lim = self._role_thresholds.get(
            role_key, (self.min_snr_ok, self.min_snr_warn)
        )
        threshold = {"min_snr_ok": ok_lim, "min_snr_warn": warn_lim}
        if not slices:
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "GRAY",
                "no_pixel_data",
                None,
                threshold,
            )

        snrs: list[tuple[int, float]] = []
        has_eligible_slice = False
        for idx, sl in enumerate(slices):
            if sl.rows < 8 or sl.columns < 8:
                continue
            has_eligible_slice = True
            grid, gh, gw = _subsample_grid(sl)
            signal_values = sorted(val for row in grid for val in row if val > 0)
            if not signal_values:
                continue
            upper_decile = signal_values[len(signal_values) * 9 // 10]
            # Require the entire patch to be dim compared with foreground.
            background_ceiling = 0.2 * upper_decile
            background = _snr_background(grid, gh, gw, background_ceiling)
            if background is not None and background[0] + 3.0 * background[1] < upper_decile:
                bg_mean, bg_std = background
                fg_threshold = max(background_ceiling, bg_mean + 3.0 * bg_std)
                fg_mean = statistics.fmean(_foreground_values(grid, fg_threshold))
                snr = (fg_mean - bg_mean) / bg_std
            else:
                foreground = signal_values[len(signal_values) * 3 // 4:]
                snr = _foreground_snr(sl, foreground[0], statistics.median(foreground))
            if snr is not None:
                snrs.append((idx, snr))

        if not snrs:
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "GRAY",
                "snr_unavailable" if has_eligible_slice else "image_too_small_for_snr",
                None,
                threshold,
            )

        median_snr = statistics.median(val for _, val in snrs)
        score = round(median_snr, 2)
        low_slices = tuple(idx for idx, val in snrs if val < warn_lim)
        warn_slices = tuple(idx for idx, val in snrs if warn_lim <= val < ok_lim)
        if median_snr < warn_lim or len(low_slices) > max(1, len(snrs) // 3):
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "RED",
                "snr_critically_low",
                score,
                threshold,
                low_slices,
                "Nízký poměr signál/šum (SNR) — zopakovat sekvenci nebo zkontrolovat cívky",
            )
        if median_snr < ok_lim or warn_slices:
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "ORANGE",
                "snr_reduced",
                score,
                threshold,
                warn_slices or low_slices,
                "Snížené SNR — ověřit diagnostickou hodnotu",
            )
        return ArtifactFinding(
            self.detector_id,
            self.artifact_type,
            "GREEN",
            "snr_acceptable",
            score,
            threshold,
        )


def _ghost_foreground(
    grid: list[list[float]], background: float, contrast: float,
    padding: tuple[float, float] | None,
) -> list[list[bool]]:
    height, width = len(grid), len(grid[0])
    seed_level = background + 0.45 * contrast
    tissue_level = background + 0.25 * contrast
    eligible = [
        [
            value >= tissue_level and (padding is None or not padding[0] <= value <= padding[1])
            for value in row
        ]
        for row in grid
    ]
    mask = [
        [allowed and value >= seed_level for allowed, value in zip(row, pixels, strict=True)]
        for row, pixels in zip(eligible, grid, strict=True)
    ]
    seeds = [(r, c) for r, row in enumerate(mask) for c, seeded in enumerate(row) if seeded]
    # Retain dimmer tissue connected to the bright foreground. Isolated low-level
    # signal can still be measured in the background ROIs.
    while seeds:
        r, c = seeds.pop()
        for rr, cc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
            if 0 <= rr < height and 0 <= cc < width and eligible[rr][cc] and not mask[rr][cc]:
                mask[rr][cc] = True
                seeds.append((rr, cc))
    return mask


def _ghost_background_patches(
    grid: list[list[float]], mask: list[list[bool]], padding: tuple[float, float] | None,
) -> list[float]:
    """Sample background along the rows that intersect the foreground envelope."""
    tile = 4
    margin = 3
    width = len(grid[0])
    patches = []
    for start in range(0, len(grid) - tile + 1, tile):
        rows = grid[start:start + tile]
        extents = []
        for mask_row in mask[start:start + tile]:
            foreground = [i for i, occupied in enumerate(mask_row) if occupied]
            if foreground:
                extents.append((foreground[0], foreground[-1]))
        if len(extents) != tile:
            continue
        left = min(first for first, _ in extents)
        right = max(last for _, last in extents)
        for lower, upper in ((1, left - margin), (right + 1 + margin, width - 1)):
            for column in range(lower, upper - tile + 1, tile):
                values = [value for row in rows for value in row[column:column + tile]]
                if padding is None or all(not padding[0] <= v <= padding[1] for v in values):
                    patches.append(statistics.fmean(values))
    return sorted(patches)


def _ghosting_score(sl: SlicePixels) -> tuple[float | None, str]:
    if sl.rows < 8 or sl.columns < 8:
        return None, "image_too_small_for_motion"
    if sl.phase_direction not in {"ROW", "COL"}:
        return None, "ghosting_phase_direction_missing"

    grid, _, _ = _subsample_grid(sl)
    padding = sl.padding_range
    values = sorted(
        value for row in grid for value in row
        if padding is None or not padding[0] <= value <= padding[1]
    )
    if len(values) < 64:
        return None, "ghosting_background_insufficient"
    background = values[(len(values) - 1) // 10]
    foreground = values[95 * (len(values) - 1) // 100]
    if foreground - background <= 1e-6:
        return None, "ghosting_contrast_insufficient"

    # Envelope estimate for ROI selection, not a segmentation of the prostate.
    mask = _ghost_foreground(grid, background, foreground - background, padding)
    along_rows = _ghost_background_patches(grid, mask, padding)
    along_columns = _ghost_background_patches(
        [list(column) for column in zip(*grid, strict=True)],
        [list(column) for column in zip(*mask, strict=True)],
        padding,
    )
    # DICOM ROW is along a row (vary the column index). COL varies the row index.
    phase, control = (
        (along_rows, along_columns) if sl.phase_direction == "ROW"
        else (along_columns, along_rows)
    )
    if min(len(phase), len(control)) < 3:
        return None, "ghosting_background_insufficient"

    scale = foreground - statistics.median(control)
    if scale <= 1e-6:
        return None, "ghosting_contrast_insufficient"
    # Compare equally sized patches using the same upper quantile in both directions.
    phase_signal = phase[9 * (len(phase) - 1) // 10]
    control_signal = control[9 * (len(control) - 1) // 10]
    return max(0.0, (phase_signal - control_signal) / scale), ""


class MotionGhostingDetector(ArtifactDetector):
    """Estimate phase-encoding ghosting in background outside the foreground envelope."""

    detector_id = "motion_ghosting"
    artifact_type = "motion_ghosting"

    def __init__(
        self,
        *,
        max_ghost_ok: float | None = None,
        max_ghost_crit: float | None = None,
        thresholds: GhostingConfig | None = None,
    ):
        settings = thresholds or load_image_quality_config().motion_ghosting
        self.max_ghost_ok = settings.max_ghost_ok if max_ghost_ok is None else max_ghost_ok
        self.max_ghost_crit = settings.max_ghost_crit if max_ghost_crit is None else max_ghost_crit

    def detect(  # noqa: D102
        self, slices: tuple[SlicePixels, ...], *, role: str | None = None
    ) -> ArtifactFinding:
        threshold = {"max_ghost_ok": self.max_ghost_ok, "max_ghost_crit": self.max_ghost_crit}
        per_image = []
        scores = []
        for index, sl in enumerate(slices):
            score, reason = _ghosting_score(sl)
            if score is None:
                status = "GRAY"
            else:
                scores.append(score)
                if score > self.max_ghost_crit:
                    status, reason = "RED", "ghosting_provisional_high"
                elif score > self.max_ghost_ok:
                    status, reason = "ORANGE", "ghosting_provisional_elevated"
                else:
                    status, reason = "GREEN", "ghosting_provisional_low"
            per_image.append(ArtifactFinding(
                self.detector_id, self.artifact_type, status, reason,
                round(score, 4) if score is not None else None, threshold,
                (index,) if status in {"RED", "ORANGE"} else (),
                sop_uid=sl.sop_uid, affects_verdict=False,
            ))

        critical = tuple(i for i, item in enumerate(per_image) if item.status == "RED")
        affected = tuple(
            i for i, item in enumerate(per_image) if item.status in {"RED", "ORANGE"}
        )
        median = statistics.median(scores) if scores else None
        # Grade the stack only if at least half of its slices support measurement.
        if not slices:
            status, reason = "GRAY", "no_pixel_data"
        elif len(slices) == 1:
            status, reason = per_image[0].status, per_image[0].reason
        elif len(scores) * 2 < len(slices):
            status, reason = "GRAY", "ghosting_slice_coverage_insufficient"
        elif len(critical) >= max(2, (len(scores) + 3) // 4) or median > self.max_ghost_crit:
            status, reason = "RED", "ghosting_provisional_high"
        elif affected:
            status, reason = "ORANGE", "ghosting_provisional_elevated"
        else:
            status, reason = "GREEN", "ghosting_provisional_low"
        return ArtifactFinding(
            self.detector_id, self.artifact_type, status, reason,
            round(median, 4) if median is not None else None, threshold, affected,
            per_image=tuple(per_image), affects_verdict=False,
            details={
                "evaluated_slices": len(scores), "total_slices": len(slices),
                "affected_slices": len(affected), "critical_slices": len(critical),
            },
        )


class SlabDiscontinuityDetector(ArtifactDetector):
    """Detects post-processing / multi-slab intensity discontinuities across adjacent slices."""

    detector_id = "slab_discontinuity"
    artifact_type = "slab_discontinuity"

    def __init__(
        self,
        *,
        max_jump_ok: float | None = None,
        max_jump_crit: float | None = None,
        thresholds: SlabConfig | None = None,
    ):
        settings = thresholds or load_image_quality_config().slab_discontinuity
        self.max_jump_ok = settings.max_jump_ok if max_jump_ok is None else max_jump_ok
        self.max_jump_crit = settings.max_jump_crit if max_jump_crit is None else max_jump_crit

    def detect(  # noqa: D102
        self, slices: tuple[SlicePixels, ...], *, role: str | None = None
    ) -> ArtifactFinding:
        if len(slices) < 3:
            finding = ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "GRAY",
                "too_few_slices_for_slab_check" if slices else "no_pixel_data",
                None,
                {"max_jump_ok": self.max_jump_ok, "max_jump_crit": self.max_jump_crit},
            )
            return replace(
                finding,
                per_image=tuple(replace(finding, sop_uid=image.sop_uid) for image in slices),
            )
        means = []
        for sl in slices:
            step = max(1, len(sl.pixels) // 4096)
            sample = sl.pixels[::step]
            means.append(statistics.fmean(sample) if sample else 0.0)
        global_scale = max(statistics.median(means), max(means, default=0.0) * 0.25, 1e-6)
        jumps = [abs(b - a) / global_scale for a, b in zip(means, means[1:])]
        med_jump = statistics.median(jumps) if jumps else 0.0
        # Look for isolated sharp step discontinuity far above typical slice-to-slice variation.
        max_jump = round(max(jumps, default=0.0), 4)
        anomaly_slices = tuple(
            idx + 1
            for idx, jmp in enumerate(jumps)
            if jmp > self.max_jump_ok and jmp > 3.0 * max(med_jump, 0.05)
        )
        crit_slices = tuple(
            idx + 1
            for idx, jmp in enumerate(jumps)
            if jmp > self.max_jump_crit and jmp > 3.5 * max(med_jump, 0.05)
        )
        threshold = {"max_jump_ok": self.max_jump_ok, "max_jump_crit": self.max_jump_crit}
        per_image = []
        for index, image in enumerate(slices):
            status, reason, score = "GREEN", "slice_continuity_ok", None
            if index == 0:
                status, reason = "GRAY", "no_previous_slice_for_slab_check"
            else:
                score = round(jumps[index - 1], 4)
                if index in crit_slices:
                    status, reason = "RED", "slab_discontinuity_detected"
                elif index in anomaly_slices:
                    status, reason = "ORANGE", "mild_slab_discontinuity"
            per_image.append(ArtifactFinding(
                self.detector_id, self.artifact_type, status, reason, score, threshold,
                sop_uid=image.sop_uid,
            ))
        if crit_slices:
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "RED",
                "slab_discontinuity_detected",
                max_jump,
                threshold,
                crit_slices,
                "Narušená návaznost řezů / multi-slab postprocessingový artefakt",
                per_image=tuple(per_image),
            )
        if anomaly_slices:
            return ArtifactFinding(
                self.detector_id,
                self.artifact_type,
                "ORANGE",
                "mild_slab_discontinuity",
                max_jump,
                threshold,
                anomaly_slices,
                "Zjištěn skok intenzity mezi řezy",
                per_image=tuple(per_image),
            )
        return ArtifactFinding(
            self.detector_id,
            self.artifact_type,
            "GREEN",
            "slice_continuity_ok",
            max_jump,
            threshold,
            per_image=tuple(per_image),
        )


def default_registry(config_path: Path | None = None) -> DetectorRegistry:
    settings = load_image_quality_config(config_path)
    return DetectorRegistry(
        (
            LowSNRDetector(thresholds=settings.low_snr),
            MotionGhostingDetector(thresholds=settings.motion_ghosting),
            SlabDiscontinuityDetector(thresholds=settings.slab_discontinuity),
        )
    )
