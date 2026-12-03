import json
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from mr_quality_monitor.analysis.image_quality.base import ArtifactFinding
from mr_quality_monitor.analysis.sequence_identifier import identify
from mr_quality_monitor.analysis.series_aggregator import group_acquisitions
from mr_quality_monitor.analysis.study_rules import evaluate_study_rules
from mr_quality_monitor.analysis.validation_engine import (
    CompletionEvidence,
    evaluate,
    evaluate_study,
)
from mr_quality_monitor.dicom.metadata_parser import parse_dataset
from mr_quality_monitor.protocols.manager import ProtocolManager, ProtocolSnapshot, load_protocol
from mr_quality_monitor.protocols.models import Protocol
from pydantic import ValidationError
from pydicom.uid import generate_uid

WORKPLACE_PROFILE = Path("config/protocols/prostate_pirads_v2_1.yaml")
PIRADS_REFERENCE = Path("tests/fixtures/protocols/prostate_pirads_reference.yaml")


def test_workplace_t2_group_prefers_axial_without_requiring_it(image):
    snapshot = load_protocol(WORKPLACE_PROFILE)
    image.ImageType = ["ORIGINAL", "PRIMARY"]
    image.ImagePositionPatient = [0, 0, 0]
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.Rows = image.Columns = 200
    image.PixelSpacing = [0.7, 0.7]
    image.InPlanePhaseEncodingDirection = "ROW"
    records = []
    for protocol_name, sequence_name, thickness in (
        ("t2_tse_tra", "*tse2d1_16", 3.1),
        ("t2_tse_cor", "*tse2d1_16", 4),
        ("t2_tse_sag_DRB", "*tse2d1_17", 4),
        ("ep2d_diff_zoomit_b50_800_tra_DRB", "*ez_b50t", 4),
        ("ep2d_diff_zoomit_b50_800_tra_DRB", "*ez_b800t", 4),
        ("ep2d_diff_zoomit_b50_800_tra_DRB", "*ez_b50_800", 4),
        ("ep2d_diff_zoomit_b50_800_tra_DRB", "*ez_calc_b2000", 4),
    ):
        member = deepcopy(image)
        member.SOPInstanceUID = generate_uid()
        member.SeriesInstanceUID = generate_uid()
        member.ProtocolName, member.SequenceName = protocol_name, sequence_name
        member.SliceThickness = member.SpacingBetweenSlices = thickness
        b_value = {"*ez_b50t": 50, "*ez_b800t": 800, "*ez_calc_b2000": 1400}.get(sequence_name)
        if b_value is not None:
            member.DiffusionBValue = b_value
        records.extend(parse_dataset(member))

    groups = group_acquisitions(tuple(records))
    finding = ArtifactFinding("low_snr", "low_snr", "GREEN", "snr_acceptable", 20, {})
    result = evaluate_study(
        groups, snapshot, finalization=CompletionEvidence(source="test", reference="complete"),
        image_findings={group.key: (finding,) for group in groups},
    )
    assert result.status == "ORANGE", (
        result.study_checks, [(item.sequence_id, item.status, item.reasons)
                              for item in result.acquisitions],
    )
    (two_planes,) = result.study_checks
    assert two_planes.reason == "preferred_sequence_missing_or_invalid"
    assert set(two_planes.details["valid_sequences"]) == {"T2_CORONAL", "T2_SAGITTAL"}
    by_sequence = {item.sequence_id: item for item in result.acquisitions}
    axial = {check.rule_id: check.status for check in by_sequence["T2_AXIAL"].checks}
    assert axial["t2_slice_thickness"] == "RED"
    assert axial["t2_phase_resolution"] == axial["t2_frequency_resolution"] == "GREEN"
    assert all(
        not any(check.rule_id.startswith("t2_") for check in by_sequence[sequence_id].checks)
        for sequence_id in ("T2_CORONAL", "T2_SAGITTAL")
    )


def test_pirads_identifies_dce(image):
    protocol = load_protocol(PIRADS_REFERENCE).protocol
    image.ImageType = ["ORIGINAL", "PRIMARY"]
    image.SeriesDescription = "DCE T1 dynamic"
    image.ProtocolName = "DCE T1 dynamic"

    group, = group_acquisitions(parse_dataset(image))
    assert identify(group, protocol).sequence_id == "DCE_T1"


@pytest.mark.parametrize(
    "sequence_name,sequence_id,passing,invalid",
    [
        ("*ez_b50t", "DWI_LOW_B", (0, 100), (-1, 101)),
        ("*ez_b800t", "DWI_INTERMEDIATE_B", (800, 1000), (799, 1001)),
        ("*ez_b50_800", "DWI_ADC", (), ()),
        ("*ez_calc_b2000", "DWI_HIGH_B", (1400, 2000), (1399,)),
    ],
)
def test_workplace_recognizes_dwi_and_validates_its_parameters(
    image, sequence_name, sequence_id, passing, invalid,
):
    snapshot = load_protocol(WORKPLACE_PROFILE)
    image.ProtocolName = "ep2d_diff_zoomit_b50_800_tra_DRB"
    image.SequenceName = sequence_name
    image.SeriesDescription = "diffusion"
    image.ImageType = ["DERIVED", "PRIMARY", "DIFFUSION"]
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.SliceThickness = image.SpacingBetweenSlices = 4
    definition = next(seq for seq in snapshot.protocol.sequences if seq.sequence_id == sequence_id)
    assert definition.required

    def evaluate_image():
        group, = group_acquisitions(parse_dataset(image))
        return evaluate(group, snapshot)

    result = evaluate_image()
    assert result.identification.sequence_id == sequence_id
    checks = {check.rule_id: check for check in result.checks}
    assert checks["dwi_slice_thickness"].status == checks["dwi_slice_gap"].status == "GREEN"
    if passing:
        assert checks["b_value"].reason == "required_metadata_absent"
        for value, status in [(value, "GREEN") for value in passing] + [
            (value, "RED") for value in invalid
        ]:
            image.DiffusionBValue = value
            result = evaluate_image()
            assert result.identification.sequence_id == sequence_id
            assert next(check.status for check in result.checks if check.rule_id == "b_value") == (
                status
            )
    else:
        assert "b_value" not in checks

    image.SliceThickness = 4.1
    image.SpacingBetweenSlices = 4.2
    checks = {check.rule_id: check for check in evaluate_image().checks}
    assert checks["dwi_slice_thickness"].status == checks["dwi_slice_gap"].status == "RED"

    image.ProtocolName = "other_diffusion_protocol"
    image.ImageType = ["DERIVED", "PRIMARY", "DIFFUSION", "ADC" if not passing else "TRACEW"]
    if passing:
        image.DiffusionBValue = passing[0]
    assert evaluate_image().identification.sequence_id is None


@pytest.mark.parametrize(
    "image_type,b_value,expected",
    [
        (["ORIGINAL", "PRIMARY"], 0, "DWI_LOW_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 100, "DWI_LOW_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 400, "DWI_ADDITIONAL_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 800, "DWI_INTERMEDIATE_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 1000, "DWI_INTERMEDIATE_B"),
        (["ORIGINAL", "PRIMARY"], 1400, "DWI_HIGH_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 1600, "DWI_HIGH_B"),
        (["DERIVED", "PRIMARY", "DIFFUSION", "ADC"], 800, "DWI_ADC"),
        (["DERIVED", "PRIMARY", "DIFFUSION"], 1399, None),
    ],
)
def test_pirads_classifies_generic_dwi_with_dicom_metadata(image, image_type, b_value, expected):
    snapshot = load_protocol(PIRADS_REFERENCE)
    image.ImageType = image_type
    image.DiffusionBValue = b_value
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.EchoTime, image.RepetitionTime = 90, 3000
    group, = group_acquisitions(parse_dataset(image))
    result = evaluate(group, snapshot)
    assert result.sequence_id == expected
    if expected not in {None, "DWI_ADC"}:
        checks = {check.rule_id: check for check in result.checks}
        assert checks["b_value"].actual == b_value
        assert checks["dwi_te"].status == checks["dwi_tr"].status == "GREEN"


@pytest.mark.parametrize(
    "phase_interval,phase_count,has_timestamps,expected",
    [(15, 10, True, "GREEN"), (15, 9, True, "RED"), (16, 10, True, "RED"),
     (15, 10, False, "GRAY")],
)
def test_pirads_evaluates_dce_timing_per_series(
    image, phase_interval, phase_count, has_timestamps, expected,
):
    snapshot = load_protocol(PIRADS_REFERENCE)
    image.ImageType = ["ORIGINAL", "PRIMARY"]
    image.SeriesDescription = "DCE T1"
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.ImagePositionPatient = [0, 0, 0]
    image.PixelSpacing = [1, 1]
    image.SliceThickness = image.SpacingBetweenSlices = 3
    image.RepetitionTime, image.EchoTime = 100, 5
    start = datetime(2026, 1, 1, 23, 59)
    records = []
    for phase in range(phase_count):
        member = deepcopy(image)
        member.SOPInstanceUID = generate_uid()
        member.TemporalPositionIdentifier = phase + 1
        if has_timestamps:
            acquired = start + timedelta(seconds=phase * phase_interval)
            member.AcquisitionDate = acquired.strftime("%Y%m%d")
            member.AcquisitionTime = acquired.strftime("%H%M%S")
        records.extend(parse_dataset(member))
    groups = group_acquisitions(tuple(records))
    acquisitions = tuple(evaluate(group, snapshot) for group in groups)
    assert all(result.sequence_id == "DCE_T1" for result in acquisitions)
    for rule_id in ("dce_tr", "dce_te"):
        assert next(c for c in acquisitions[0].checks if c.rule_id == rule_id).status == "RED"
    timing = next(
        check for check in evaluate_study_rules(
            snapshot.protocol, acquisitions, groups, finalized=True,
        ) if check.kind == "dynamic_timing"
    )
    assert timing.status == expected


def test_pirads_compares_axial_planes_without_requiring_equal_slice_spacing(image):
    snapshot = load_protocol(PIRADS_REFERENCE)
    image.ImageType = ["ORIGINAL", "PRIMARY"]
    image.SeriesDescription = "Axial T2"
    image.ImagePositionPatient = [0, 0, 0]
    image.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    image.PixelSpacing = [1, 1]
    image.SliceThickness = image.SpacingBetweenSlices = 3
    t1 = deepcopy(image)
    t1.SOPInstanceUID = generate_uid()
    t1.SeriesInstanceUID = generate_uid()
    t1.SeriesDescription = "Axial T1 pre-contrast"
    t1.SliceThickness = t1.SpacingBetweenSlices = 4
    dwi = deepcopy(t1)
    dwi.SOPInstanceUID = generate_uid()
    dwi.SeriesInstanceUID = generate_uid()
    dwi.SeriesDescription = "Independent DWI"
    dwi.DiffusionBValue = 1400
    dwi.ImageOrientationPatient = [1, 0, 0, 0, 0, 1]
    groups = group_acquisitions(
        parse_dataset(image) + parse_dataset(t1) + parse_dataset(dwi)
    )
    results = tuple(evaluate(group, snapshot) for group in groups)
    assert {result.sequence_id for result in results} == {"T2_AXIAL", "T1_AXIAL", "DWI_HIGH_B"}
    alignment = next(
        check for check in evaluate_study_rules(snapshot.protocol, results, groups, finalized=True)
        if check.kind == "geometry_alignment"
    )
    assert alignment.status == "ORANGE"
    assert set(alignment.details["mismatches"]) == {"DWI_HIGH_B"}
    assert alignment.details["checked"]["T1_AXIAL"]["angle_degrees"] == 0


@pytest.mark.parametrize("extension", ["json", "yaml", "yml"])
def test_load_and_hash_are_format_independent(tmp_path, protocol_data, extension):
    path = tmp_path / f"protocol.{extension}"
    path.write_text(
        json.dumps(protocol_data) if extension == "json" else yaml.safe_dump(protocol_data),
        encoding="utf-8",
    )
    snapshot = load_protocol(path)
    assert snapshot == ProtocolSnapshot.create(Protocol.model_validate(protocol_data))
    with pytest.raises(FrozenInstanceError):
        snapshot.content = "changed"
    with pytest.raises(ValidationError):
        snapshot.protocol.version = "changed"


def test_load_rejects_unavailable_image_check(tmp_path, protocol_data):
    protocol_data["sequences"][0]["image_required"] = True
    protocol_data["sequences"][0]["image_checks"] = ["low_snr", "typo"]
    path = tmp_path / "protocol.yml"
    path.write_text(yaml.safe_dump(protocol_data), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown image check IDs: typo"):
        load_protocol(path)


@pytest.mark.parametrize(
    "mutation",
    [
        "unit",
        "unknown_field",
        "numeric_string",
        "wrong_components",
        "bounds",
        "half_warning",
        "narrow_warning",
        "negative_tolerance",
        "unknown_tolerance",
        "mixed_operators",
        "duplicate_sequence",
        "duplicate_rule",
        "duplicate_order",
        "names_only",
        "one_signal",
        "not_demo",
        "nan",
        "boolean_value",
        "boolean_bound",
        "boolean_order",
        "false_string",
        "wrong_expected_type",
        "no_count",
        "extra_count",
        "unknown_key",
        "text_range",
    ],
)
def test_invalid_protocol_is_rejected(protocol_data, mutation):
    sequence = protocol_data["sequences"][0]
    rule = sequence["parameters"][0]
    constraint = rule["constraint"]
    if mutation == "unit":
        rule["unit"] = "s"
    elif mutation == "unknown_field":
        rule["field"] = "TR_typo"
    elif mutation == "numeric_string":
        constraint["minimum"] = "3500"
    elif mutation == "wrong_components":
        rule["field"], rule["unit"] = "PixelSpacing", "mm"
    elif mutation == "bounds":
        constraint["minimum"] = 9000
    elif mutation == "half_warning":
        del constraint["warning_maximum"]
    elif mutation == "narrow_warning":
        constraint["warning_minimum"] = 4000
    elif mutation == "negative_tolerance":
        sequence["parameters"][1]["constraint"]["tolerance"] = -1
    elif mutation == "unknown_tolerance":
        sequence["parameters"][1]["constraint"]["tolerance_kind"] = "guess"
    elif mutation == "mixed_operators":
        constraint["value"] = 4000
    elif mutation in {"duplicate_sequence", "duplicate_order"}:
        extra = deepcopy(sequence)
        if mutation == "duplicate_order":
            extra["sequence_id"] = "OTHER"
        else:
            extra["order"] = 2
        protocol_data["sequences"].append(extra)
    elif mutation == "duplicate_rule":
        sequence["parameters"].append(deepcopy(rule))
    elif mutation == "names_only":
        sequence["identifiers"][0] = {
            "field": "ProtocolName",
            "constraint": {"kind": "exact", "value": "T2"},
        }
    elif mutation == "one_signal":
        sequence["identifiers"].pop()
    elif mutation == "not_demo":
        protocol_data["mode"] = "CLINICAL"
    elif mutation == "nan":
        constraint["minimum"] = float("nan")
    elif mutation == "boolean_value":
        rule["constraint"] = {"kind": "exact", "value": True}
    elif mutation == "boolean_bound":
        constraint["minimum"] = True
    elif mutation == "boolean_order":
        sequence["order"] = True
    elif mutation == "false_string":
        sequence["image_required"] = "false"
    elif mutation == "wrong_expected_type":
        rule["constraint"] = {"kind": "exact", "value": "4000"}
    elif mutation == "no_count":
        sequence["completion"] = {"mode": "expected_count"}
    elif mutation == "extra_count":
        sequence["completion"] = {"mode": "explicit", "expected_members": 3}
    elif mutation == "unknown_key":
        protocol_data["hidden_limit"] = 100
    else:
        rule["field"], rule["unit"] = "Modality", None
    with pytest.raises(ValidationError):
        Protocol.model_validate(protocol_data)


@pytest.mark.parametrize(
    "extension,content",
    [
        ("json", '{"mode":"DEMO","mode":"DEMO"}'),
        ("yaml", "mode: DEMO\nmode: DEMO\n"),
        ("yaml", "mode: !!python/object/apply:os.system [echo forbidden]\n"),
    ],
)
def test_unsafe_or_duplicate_key_files_rejected(tmp_path, extension, content):
    path = tmp_path / f"bad.{extension}"
    path.write_text(content, encoding="utf-8")
    with pytest.raises((ValueError, yaml.YAMLError)):
        load_protocol(path)


def test_snapshot_and_manager_pin_active_study(protocol_data):
    first = ProtocolSnapshot.create(Protocol.model_validate(protocol_data))
    manager = ProtocolManager()
    manager.register(first)
    manager.select("SYNTHETIC", "1-demo")
    assert manager.begin("1.2.3") == first
    changed = deepcopy(protocol_data)
    changed["display_name"] = "Changed"
    with pytest.raises(ValueError, match="cannot change"):
        manager.register(ProtocolSnapshot.create(Protocol.model_validate(changed)))
    changed["version"] = "2-demo"
    second = ProtocolSnapshot.create(Protocol.model_validate(changed))
    manager.register(second)
    with pytest.raises(RuntimeError, match="active examination"):
        manager.select("SYNTHETIC", "2-demo")
    assert manager.begin("1.2.3") == first
    manager.end("1.2.3")
    manager.select("SYNTHETIC", "2-demo")
    assert manager.begin("1.2.4") == second


def test_shipped_demo_loads():
    from pathlib import Path

    snapshot = load_protocol(Path("tests/fixtures/protocols/demo_mr.yaml"))
    assert snapshot.protocol.mode == "DEMO"


def test_snapshot_tampering_is_rejected(protocol_data):
    snapshot = ProtocolSnapshot.create(Protocol.model_validate(protocol_data))
    with pytest.raises(ValueError, match="checksum"):
        ProtocolSnapshot(snapshot.content + " ", snapshot.sha256)


def test_oversized_configuration_rejected_before_parsing(tmp_path):
    path = tmp_path / "too-large.yaml"
    path.write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match="1 MiB"):
        load_protocol(path)


def test_duplicate_identifier_signal_rejected(protocol_data):
    sequence = protocol_data["sequences"][0]
    sequence["identifiers"][1] = deepcopy(sequence["identifiers"][0])
    with pytest.raises(ValidationError, match="distinct metadata"):
        Protocol.model_validate(protocol_data)
