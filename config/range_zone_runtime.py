"""Offline, immutable T2 settings. No environment or production config imports."""
from dataclasses import dataclass
import re

_CONFIG_VERSION = "rz-audit-v1"


@dataclass(frozen=True)
class ShadowProfile:
    enabled: bool = False
    mode: str = "off"
    config_hash: str = ""
    approved_hashes: tuple[str, ...] = ()
    t1_go: bool = False
    model_version: str = "m15-v1"
    capacity: int = 64
    version: str = _CONFIG_VERSION

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.t1_go) is not bool:
            raise ValueError("RZ_FLAGS")
        if self.mode not in ("off", "shadow") or self.enabled != (self.mode == "shadow"):
            raise ValueError("RZ_MODE")
        if self.version != _CONFIG_VERSION or self.model_version != "m15-v1":
            raise ValueError("RZ_VERSION")
        if type(self.capacity) is not int or not 1 <= self.capacity <= 4096:
            raise ValueError("RZ_QUEUE_SIZE")
        if self.enabled and (not self.t1_go or not re.fullmatch("[0-9a-f]{64}", self.config_hash)
                or type(self.approved_hashes) is not tuple or self.config_hash not in self.approved_hashes):
            raise ValueError("RZ_UNAPPROVED")
