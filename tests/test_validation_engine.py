import json
from array import array
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from random import Random

import pytest
from mr_quality_monitor.analysis.image_quality.base import (
    ArtifactFinding,
    DetectorRegistry,
    SlicePixels,
)
from mr_quality_monitor.analysis.image_quality.detectors import (
    LowSNRDetector,
    MotionGhostingDetector,
    _corner_stats,
    _snr_background,
    _subsample_grid,
)
from mr_quality_monitor.analysis.sequence_identifier import identify
from mr_quality_monitor.analysis.series_aggregator import group_acquisitions
from mr_quality_monitor.analysis.validation_engine import (
    CompletionEvidence,
    evaluate,
    evaluate_study,
)
from mr_quality_monitor.dicom.metadata_parser import parse_dataset
from mr_quality_monitor.protocols.manager import ProtocolSnapshot
from mr_quality_monitor.protocols.models import Protocol
from pydicom.uid import generate_uid

NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)
CONFIRMED = CompletionEvidence(source="synthetic-test", reference="test-approval-1")


@pytest.mark.parametrize("phase", ["ROW", "COL"])
def test_ghosting_detects_shifted_signal_in_the_dicom_phase_axis(phase):
    rng = Random(11)
    grid = [
        [
            rng.uniform(2, 4)
            + (100 if 24 <= r < 68 and 20 <= c < 52 else 0)
            + (20 if 24 <= r < 68 and 60 <= c < 92 else 0)
            for c in range(96)
        ]
        for r in range(96)
    ]
    if phase == "COL":
        grid = list(zip(*grid, strict=True))
    image = SlicePixels(
        "shifted", 96, 96, array("f", (v for row in grid for v in row)), phase_direction=phase,
    )
    detector = MotionGhostingDetector()
    finding = detector.detect((image,))
    assert finding.status == "RED" and finding.score == pytest.approx(0.2, abs=0.015)
    assert finding.affected_slices == (0,)
    assert not finding.affects_verdict
    perpendicular = replace(image, phase_direction="COL" if phase == "ROW" else "ROW")
    assert detector.detect((perpendicular,)).status == "GREEN"


def test_ghosting_abstains_for_cropped_anatomy_padding_and_missing_phase():
    detector = MotionGhostingDetector()
    cropped = SlicePixels("cropped", 100, 100, array("f", (
        (30 if r < 8 or r >= 92 else 100) if 17 <= c < 83 else 0
        for r in range(100) for c in range(100)
    )), phase_direction="ROW")
    clean = SlicePixels("clean", 96, 96, array("f", (
        100 if 24 <= r < 68 and 20 <= c < 52 else 0 for r in range(96) for c in range(96)
    )), phase_direction="ROW")
    padded = replace(clean, sop_uid="padded", padding_range=(0, 0))
    unknown_phase = replace(clean, sop_uid="unknown", phase_direction=None)
    finding = detector.detect((cropped, clean, padded, unknown_phase))
    assert finding.status == "GRAY" and finding.reason == "ghosting_slice_coverage_insufficient"
    assert finding.details == {
        "evaluated_slices": 1, "total_slices": 4, "affected_slices": 0, "critical_slices": 0,
    }
    assert [(item.sop_uid, item.reason, item.score) for item in finding.per_image] == [
        ("cropped", "ghosting_background_insufficient", None),
        ("clean", "ghosting_provisional_low", 0),
        ("padded", "ghosting_contrast_insufficient", None),
        ("unknown", "ghosting_phase_direction_missing", None),
    ]


def test_snr_distinguishes_clean_air_from_cropped_tissue():
    def image_with_corners(low, high):
        rng = Random(17)
        return SlicePixels("test", 64, 64, array("f", (
            rng.uniform(low, high) if (r < 8 or r >= 56) and (c < 8 or c >= 56)
            else rng.uniform(95, 105)
            for r in range(64) for c in range(64)
        )))

    cropped = image_with_corners(20, 50)
    grid, height, width = _subsample_grid(cropped)
    values = sorted(cropped.pixels)
    upper_decile = values[len(values) * 9 // 10]
    mean, noise = _corner_stats(grid, height, width)
    assert mean + 3 * noise < upper_decile  # The previous corner gate accepted tissue here.
    assert _snr_background(grid, height, width, 0.2 * upper_decile) is None
    detector = LowSNRDetector()
    assert detector.detect((cropped,)).score > 15

    clean = image_with_corners(1, 3)
    grid, height, width = _subsample_grid(clean)
    assert _snr_background(grid, height, width, 20) is not None
    assert detector.detect((clean,)).score > 100


def test_snr_rejects_padding_boundary_and_tracks_noisy_slice():
    padded = SlicePixels("padding", 64, 64, array("f", (
        100 if 8 <= r < 56 and 8 <= c < 56 else (15 if c >= 6 else 0)
        for r in range(64) for c in range(64)
    )))
    grid, height, width = _subsample_grid(padded)
    assert _snr_background(grid, height, width, 20) is None

    rng = Random(23)
    noisy = SlicePixels("noise", 64, 64, array("f", (
        rng.expovariate(0.1) for _ in range(64 * 64)
    )))
    (finding,) = DetectorRegistry((LowSNRDetector(),)).evaluate((padded, noisy))
    assert finding.status == "RED" and 0 < finding.score < 5
    assert finding.affected_slices == (1,)
    first, second = finding.per_image
    assert (first.sop_uid, first.status, first.reason, first.score) == (
        "padding", "GRAY", "snr_unavailable", None,
    )
    assert (second.sop_uid, second.status, second.score) == ("noise", "RED", finding.score)


@pytest.mark.parametrize(
    "pirads,legacy",
    [("t2w_axial", "t2w_tra"), ("t2w_coronal", "t2w_cor"), ("t2w_sagittal", "t2w_sag")],
)
def test_snr_threshold_aliases_preserve_explicit_roles_and_default(pirads, legacy):
    configured = LowSNRDetector()
    assert configured.detect((), role=pirads).threshold == {
        "min_snr_ok": 5, "min_snr_warn": 3,
    }
    assert configured.detect((), role=legacy).threshold == configured.detect(
        (), role=pirads
    ).threshold
    custom = LowSNRDetector(role_thresholds={pirads: (12, 9), legacy: (7, 4)})
    assert custom.detect((), role=pirads).threshold == {"min_snr_ok": 12, "min_snr_warn": 9}
    assert custom.detect((), role=legacy).threshold == {"min_snr_ok": 7, "min_snr_warn": 4}
    assert custom.detect((), role="unknown").threshold == {"min_snr_ok": 8, "min_snr_warn": 5}


@pytest.fixture
def images(image):
    image.SeriesDescription = "t2_synthetic"
    image.ScanningSequence = "SE"
    image.RepetitionTime = 4000
    image.EchoTime = 100
    image.PixelSpacing = [0.5, 0.5]
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.SliceThickness = 3
    result = []
    for position in (0, 3, 6):
        item = deepcopy(image)
        item.SOPInstanceUID = generate_uid()
        item.ImagePositionPatient = [0, 0, position]
        result.append(item)
    return result


def snapshot(data):
    return ProtocolSnapshot.create(Protocol.model_validate(data))


def group(images):
    (result,) = group_acquisitions(tuple(parse_dataset(image)[0] for image in images))
    return result


def result(images, data, **kwargs):
    return evaluate(group(images), snapshot(data), evaluated_at=NOW, **kwargs)


def test_green_metadata_only_demo_has_details(images, protocol_data):
    evaluation = result(images, protocol_data)
    assert (
        evaluation.status == evaluation.metadata_status == evaluation.completeness_status == "GREEN"
    )
    assert evaluation.image_status == "GRAY" and not evaluation.image_required
    assert not evaluation.clinical_quality_evaluated
    assert evaluation.mode == "DEMO"
    assert len(evaluation.checks) == 6  # Both rules run against all three members.
    assert evaluation.checks[0].unit == "ms"
    assert evaluation.checks[0].paths == ("RepetitionTime",)
    assert evaluation.completion_details["actual_members"] == 3
    assert evaluation.protocol_sha256 == snapshot(protocol_data).sha256
    json.dumps(evaluation.to_dict(), allow_nan=False)


def test_advisory_ghosting_is_reported_without_changing_image_verdict(images, protocol_data):
    protocol_data["sequences"][0]["image_required"] = True
    ghosting = ArtifactFinding(
        "motion_ghosting", "motion_ghosting", "RED", "ghosting_provisional_high",
        0.2, {}, affects_verdict=False,
    )
    snr = ArtifactFinding("low_snr", "low_snr", "GREEN", "snr_acceptable", 10, {})
    evaluation = result(images, protocol_data, image_findings=(ghosting, snr))
    assert evaluation.image_status == evaluation.status == "GREEN"
    check = next(check for check in evaluation.checks if check.rule_id == "image:motion_ghosting")
    assert check.status == "RED" and not check.affects_verdict


def test_parameter_error_blocks_image_results_for_all_repeated_acquisitions(images, protocol_data):
    protocol_data["sequences"][0]["image_required"] = True
    good = group(images)
    repeats = deepcopy(images)
    series_uid = generate_uid()
    for member in repeats:
        member.SeriesInstanceUID = series_uid
        member.SOPInstanceUID = generate_uid()
    repeats[1].RepetitionTime = 6000
    bad = group(repeats)
    cached = ArtifactFinding("low_snr", "low_snr", "GREEN", "snr_acceptable", 100, {})
    protocol = snapshot(protocol_data)
    result = evaluate_study(
        (good, bad), protocol,
        image_findings={good.key: (cached,), bad.key: (cached,)},
    )
    assert {item.metadata_status for item in result.acquisitions} == {"GREEN", "RED"}
    assert all(
        item.image_status == "GRAY" and "image_skipped_parameter_error" in item.reasons
        and not any(check.rule_id.startswith("image:") for check in item.checks)
        for item in result.acquisitions
    )
    direct = evaluate(bad, protocol, image_findings=(cached,))
    assert direct.image_status == "GRAY"
    assert not direct.clinical_quality_evaluated


@pytest.mark.parametrize(
    "tr,expected",
    [(3500, "GREEN"), (4500, "GREEN"), (3200, "ORANGE"), (5000, "ORANGE"), (5001, "RED")],
)
def test_all_range_boundaries_and_warning_band(images, protocol_data, tr, expected):
    images[1].RepetitionTime = tr
    evaluation = result(images, protocol_data)
    assert evaluation.status == expected
    if expected != "GREEN":
        failure = next(check for check in evaluation.checks if check.status != "GREEN")
        assert failure.sop_uid == str(images[1].SOPInstanceUID)
        assert failure.actual == tr


def test_warning_severity_outside_target(images, protocol_data):
    images[0].EchoTime = 150
    # TE is a group dimension; construct a candidate from the same received series
    # to ensure every member is checked even if an upstream grouping policy changes.
    acquisition = group(images[1:])
    acquisition = replace(acquisition, members=tuple(parse_dataset(item)[0] for item in images))
    assert evaluate(acquisition, snapshot(protocol_data), evaluated_at=NOW).status == "ORANGE"


@pytest.mark.parametrize(
    "missing_policy,expected",
    [
        ("unknown", "GRAY"),
        ("critical", "RED"),
        ("warning", "ORANGE"),
    ],
)
def test_required_missing_metadata_policy(images, protocol_data, missing_policy, expected):
    del images[1].RepetitionTime
    protocol_data["sequences"][0]["parameters"][0]["on_missing"] = missing_policy
    assert result(images, protocol_data).status == expected


def test_optional_missing_metadata_does_not_fail(images, protocol_data):
    del images[1].RepetitionTime
    protocol_data["sequences"][0]["parameters"][0]["required"] = False
    assert result(images, protocol_data).status == "GREEN"


def test_image_required_stays_unknown_despite_good_metadata(images, protocol_data):
    protocol_data["sequences"][0]["image_required"] = True
    evaluation = result(images, protocol_data)
    assert evaluation.status == "GRAY"
    assert evaluation.metadata_status == "GREEN"
    assert "image_not_evaluated" in evaluation.reasons


def test_critical_failure_wins_over_incomplete_image_and_series(images, protocol_data):
    images[0].RepetitionTime = 6000
    protocol_data["sequences"][0]["image_required"] = True
    evaluation = result(images[:2], protocol_data)
    assert evaluation.status == "RED"
    assert evaluation.completeness_status == "GRAY"
    assert evaluation.image_status == "GRAY"


def test_pending_wins_over_warning_but_keeps_issue(images, protocol_data):
    images[0].RepetitionTime = 3200
    evaluation = result(images[:2], protocol_data)
    assert evaluation.status == "GRAY"
    assert any(check.status == "ORANGE" for check in evaluation.checks)


def test_explicit_completion_requires_evidence_not_group_flag(images, protocol_data):
    protocol_data["sequences"][0]["completion"] = {"mode": "explicit"}
    acquisition = replace(group(images), complete=True)
    assert evaluate(acquisition, snapshot(protocol_data)).status == "GRAY"
    assert evaluate(acquisition, snapshot(protocol_data), completion=CONFIRMED).status == "GREEN"


def test_unknown_and_ambiguous_identification(images, protocol_data):
    for image in images:
        image.SeriesDescription = "other"
    assert result(images, protocol_data).identification.state == "unknown"
    for image in images:
        image.SeriesDescription = "t2_synthetic"
    extra = deepcopy(protocol_data["sequences"][0])
    extra["sequence_id"], extra["order"] = "ALSO_T2", 2
    protocol_data["sequences"].append(extra)
    evaluation = result(images, protocol_data)
    assert evaluation.identification.state == "ambiguous"
    assert evaluation.sequence_id is None and evaluation.status == "GRAY"


def test_possible_candidate_blocks_false_unique_identification(images, protocol_data):
    extra = deepcopy(protocol_data["sequences"][0])
    extra["sequence_id"], extra["order"] = "POSSIBLE", 2
    extra["identifiers"][1] = {
        "field": "ProtocolName",
        "constraint": {"kind": "exact", "value": "missing"},
    }
    protocol_data["sequences"].append(extra)
    identification = identify(group(images), Protocol.model_validate(protocol_data))
    assert identification.state == "ambiguous"
    assert {candidate.decision for candidate in identification.candidates} == {"match", "unknown"}


def test_known_mismatch_excludes_candidate_with_other_missing_metadata(images, protocol_data):
    extra = deepcopy(protocol_data["sequences"][0])
    extra["sequence_id"], extra["order"] = "CT_ONLY", 2
    extra["identifiers"] = [
        {"field": "Modality", "constraint": {"kind": "exact", "value": "CT"}},
        {"field": "ProtocolName", "constraint": {"kind": "exact", "value": "missing"}},
    ]
    protocol_data["sequences"].append(extra)
    assert result(images, protocol_data).sequence_id == "T2"


def test_reproducible_result_and_changed_input_hash(images, protocol_data):
    first = result(images, protocol_data)
    assert result(images, protocol_data) == first
    images[0].RepetitionTime = 4100
    changed = result(images, protocol_data)
    assert changed.input_sha256 != first.input_sha256
    assert changed.protocol_sha256 == first.protocol_sha256


def test_geometry_policy_is_configurable(images, protocol_data):
    acquisition = replace(group(images), issues=("declared_spacing_mismatch",))
    assert evaluate(acquisition, snapshot(protocol_data)).status == "GRAY"
    protocol_data["sequences"][0]["geometry_severity"] = "critical"
    assert evaluate(acquisition, snapshot(protocol_data)).status == "RED"


def test_missing_sequence_pending_then_error_only_at_finalization(protocol_data):
    protocol = snapshot(protocol_data)
    assert evaluate_study((), protocol).status == "GRAY"
    finalized = evaluate_study((), protocol, finalization=CONFIRMED)
    assert finalized.status == "RED"
    assert finalized.sequences[0].reason == "required_sequence_absent_at_finalization"


def test_finalization_does_not_complete_each_acquisition(images, protocol_data):
    protocol_data["sequences"][0]["completion"] = {"mode": "explicit"}
    acquisition = group(images)
    protocol = snapshot(protocol_data)
    assert evaluate_study((acquisition,), protocol, finalization=CONFIRMED).status == "GRAY"
    evaluation = evaluate_study(
        (acquisition,), protocol, completions={acquisition.key: CONFIRMED}, finalization=CONFIRMED
    )
    assert evaluation.status == "GREEN"


def test_unknown_candidate_at_finalization_is_not_proven_missing(images, protocol_data):
    for image in images:
        del image.SeriesDescription
    evaluation = evaluate_study((group(images),), snapshot(protocol_data), finalization=CONFIRMED)
    assert evaluation.status == "GRAY"
    assert evaluation.sequences[0].reason == "identification_uncertain"


def test_optional_absent_sequence_does_not_prevent_green(images, protocol_data):
    extra = deepcopy(protocol_data["sequences"][0])
    extra.update(sequence_id="OPTIONAL", order=2, required=False)
    extra["identifiers"][1]["constraint"]["value"] = "absent"
    protocol_data["sequences"].append(extra)
    evaluation = evaluate_study((group(images),), snapshot(protocol_data), finalization=CONFIRMED)
    assert evaluation.status == "GREEN"
    assert evaluation.sequences[1].reason == "optional_sequence_absent"


def test_mixed_studies_and_duplicate_group_rejected(images, protocol_data):
    first = group(images)
    for image in images:
        image.StudyInstanceUID = generate_uid()
    other = group_acquisitions(tuple(parse_dataset(item)[0] for item in images))
    with pytest.raises(ValueError, match="StudyInstanceUID"):
        evaluate_study((first, *other), snapshot(protocol_data))
    with pytest.raises(ValueError, match="Duplicate acquisition"):
        evaluate_study((first, first), snapshot(protocol_data))


def test_naive_evaluation_time_rejected(images, protocol_data):
    with pytest.raises(ValueError, match="timezone"):
        evaluate(group(images), snapshot(protocol_data), evaluated_at=datetime(2026, 1, 1))


def test_invalid_or_conflicting_metadata_never_passes(images, protocol_data):
    from mr_quality_monitor.analysis.metadata_normalizer import MetadataValue

    acquisition = group(images)
    member = acquisition.members[0]
    fields = {**member.fields, "RepetitionTime": MetadataValue(4000, "ms", "conflicting")}
    acquisition = replace(
        acquisition, members=(replace(member, fields=fields), *acquisition.members[1:])
    )
    assert evaluate(acquisition, snapshot(protocol_data)).status == "GRAY"


def test_good_repeat_does_not_hide_bad_repeat(images, protocol_data):
    first = group(images)
    series_uid = generate_uid()
    for image in images:
        image.SOPInstanceUID = generate_uid()
        image.SeriesInstanceUID = series_uid
        image.RepetitionTime = 6000
    second = group(images)
    evaluation = evaluate_study((first, second), snapshot(protocol_data), finalization=CONFIRMED)
    assert evaluation.status == "RED"
    assert len(evaluation.acquisitions) == 2
    assert len(evaluation.sequences[0].candidate_groups) == 2


def test_study_result_is_json_serializable_and_versioned(images, protocol_data):
    evaluation = evaluate_study((group(images),), snapshot(protocol_data), finalization=CONFIRMED)
    serialized = json.loads(json.dumps(evaluation.to_dict(), allow_nan=False))
    assert serialized["finalization"]["source"] == "synthetic-test"
    assert serialized["protocol_id"] == "SYNTHETIC"
    assert serialized["protocol_version"] == "1-demo"


def test_late_member_reopens_count_completion(images, protocol_data):
    assert result(images, protocol_data).status == "GREEN"
    late = deepcopy(images[-1])
    late.SOPInstanceUID = generate_uid()
    late.ImagePositionPatient = [0, 0, 9]
    evaluation = result([*images, late], protocol_data)
    assert evaluation.completeness_status == "GRAY"
    assert evaluation.status == "GRAY"


def test_duplicate_members_do_not_satisfy_completion_count(images, protocol_data):
    acquisition = group(images[:2])
    acquisition = replace(acquisition, members=(*acquisition.members, acquisition.members[0]))
    evaluation = evaluate(acquisition, snapshot(protocol_data))
    assert evaluation.status == "GRAY"
    assert "completion_identity_uncertain" in evaluation.reasons
