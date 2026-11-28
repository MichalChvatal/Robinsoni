"""Safe YAML/JSON loading and immutable, examination-bound protocol snapshots."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..analysis.image_quality import default_registry
from .models import Protocol


def unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate configuration key")
        result[key] = value
    return result


class UniqueSafeLoader(yaml.SafeLoader):
    pass


def yaml_mapping(loader, node):
    loader.flatten_mapping(node)
    return unique_mapping(loader.construct_pairs(node, deep=True))


UniqueSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, yaml_mapping)


@dataclass(frozen=True)
class ProtocolSnapshot:
    """The stored canonical JSON string is immutable, including its nested contents."""

    content: str
    sha256: str

    def __post_init__(self):
        if hashlib.sha256(self.content.encode()).hexdigest() != self.sha256:
            raise ValueError("Protocol snapshot checksum mismatch")
        Protocol.model_validate_json(self.content)

    @classmethod
    def create(cls, protocol: Protocol) -> "ProtocolSnapshot":
        data = protocol.model_dump(mode="json")
        if protocol.prostate_checks is None:
            del data["prostate_checks"]
        if not protocol.study_identifiers:
            del data["study_identifiers"]
        if not protocol.overall_from_requirements_only:
            del data["overall_from_requirements_only"]
        for sequence in data["sequences"]:
            for field in ("any_identifiers", "preferred_identifiers"):
                if not sequence[field]:
                    del sequence[field]
            for rule in sequence["parameters"]:
                if rule["skip_when"] is None:
                    del rule["skip_when"]
        if data["study_rules"]:
            if not data["study_rules"]["dynamic_timing"]:
                del data["study_rules"]["dynamic_timing"]
            for rule in data["study_rules"]["geometry_alignments"]:
                if rule["plane_angle_tolerance_degrees"] is None:
                    del rule["plane_angle_tolerance_degrees"]
        content = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return cls(content, hashlib.sha256(content.encode()).hexdigest())

    @property
    def protocol(self) -> Protocol:
        return Protocol.model_validate_json(self.content)


def load_protocol(path: Path) -> ProtocolSnapshot:
    """Load at most 1 MiB; reject unsafe YAML tags and duplicate YAML/JSON keys."""
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Protocol file exceeds 1 MiB")
    text = raw.decode("utf-8-sig")
    if path.suffix.lower() == ".json":
        data = json.loads(text, object_pairs_hook=unique_mapping)
    elif path.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.load(text, Loader=UniqueSafeLoader)
    else:
        raise ValueError("Protocol must use YAML or JSON")
    protocol = Protocol.model_validate(data)
    configured_detectors = {
        check for sequence in protocol.sequences for check in sequence.image_checks
    }
    supported_detectors = {detector.detector_id for detector in default_registry().detectors}
    unknown = configured_detectors - supported_detectors
    if unknown:
        raise ValueError(f"Unknown image check IDs: {', '.join(sorted(unknown))}")
    return ProtocolSnapshot.create(protocol)


def load_protocol_candidates(path: Path) -> tuple[ProtocolSnapshot, ...]:
    """A file selects a single candidate. A directory provides a clinical catalogue."""
    if not path.is_dir():
        return (load_protocol(path),)
    paths = sorted((*path.glob("*.yaml"), *path.glob("*.yml")))
    snapshots = tuple(load_protocol(candidate) for candidate in paths)
    if not snapshots or any(
        snapshot.protocol.mode != "CLINICAL" or not snapshot.protocol.study_identifiers
        for snapshot in snapshots
    ):
        raise ValueError("Protocol directory requires identifiable clinical protocols")
    return snapshots


class ProtocolManager:
    """In-process protocol selection; persistent examination binding follows in stage 5."""

    def __init__(self):
        self._versions: dict[tuple[str, str], ProtocolSnapshot] = {}
        self._active: dict[str, ProtocolSnapshot] = {}
        self._selected: ProtocolSnapshot | None = None

    def register(self, snapshot: ProtocolSnapshot) -> None:
        protocol = snapshot.protocol
        key = (protocol.protocol_id, protocol.version)
        old = self._versions.get(key)
        if old is not None and old.sha256 != snapshot.sha256:
            raise ValueError("An existing protocol version cannot change content")
        self._versions[key] = snapshot

    def select(self, protocol_id: str, version: str) -> None:
        snapshot = self._versions[(protocol_id, version)]
        if self._active and self._selected != snapshot:
            raise RuntimeError("Cannot change selected protocol during an active examination")
        self._selected = snapshot

    def begin(self, study_uid: str) -> ProtocolSnapshot:
        if not study_uid.strip():
            raise ValueError("Study identity is required")
        if study_uid in self._active:
            return self._active[study_uid]
        if self._selected is None:
            raise RuntimeError("No active protocol selected")
        self._active[study_uid] = self._selected
        return self._selected

    def end(self, study_uid: str) -> None:
        del self._active[study_uid]
