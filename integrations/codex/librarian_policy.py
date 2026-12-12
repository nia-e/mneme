"""Finite per-operation work envelopes for the async librarian's three roles.

Usage is telemetry, not admission policy. No session, packet or day can spend
these limits: each operation bounds its own input, output, time and native work.
"""
from dataclasses import dataclass
from collections.abc import Mapping
import re

# Match mneme-config's device defaults. An explicitly configured model is
# never a preference list: old adapters continue using their exact pin.
MODEL = "gpt-6.2-sol"
READER_MODELS = (MODEL, "gpt-6.1-sol")
DEFAULT_EFFORT = "medium"
EFFORTS = ("low", "medium", "high")
# Shared worker lifetime and maximum idle-maintenance refresh interval.
IDLE_SECONDS = 300
# Host-side decoded work, shared across selected owners in one native round.
# This is a ceiling, not a target or model context allowance. Native transport
# and bridge decoding both count; effort still governs prompts, time and tokens.
NATIVE_READ_BYTES = 512 * 1024
# Selector prompt/answer bytes, native I/O seconds and provider output tokens.
# The last field preserves the shipped Claude per-call output ceiling (including
# provider reasoning), independently of the tighter serialized-answer byte cap.
# It is not an estimate of usage, a quota shared by jobs, or a billing guarantee.
_PRESETS = (
    (8192, 2048, 10.0, 10000),
    (12288, 4096, 15.0, 20000),
    (24576, 8192, 20.0, 40000),
)

@dataclass(frozen=True, slots=True)
class LibrarianBudget:
    # Defaults are an explicit convenience for pure, offline contract fixtures.
    # Configured jobs MUST use resolve(); it never supplies these defaults.
    model: str = MODEL
    effort: str = DEFAULT_EFFORT
    assessor: str = "codex"

    def __post_init__(self):
        if type(self.assessor) is not str or self.assessor not in ("codex", "claude_code"):
            raise ValueError("assessor must explicitly select codex or claude_code")
        if self.assessor == "codex":
            if type(self.model) is not str or self.model not in READER_MODELS:
                raise ValueError(f"reader_model must explicitly select {' or '.join(READER_MODELS)}; "
                                 "reprepare async configuration")
        elif (type(self.model) is not str or len(self.model) > 128
              or re.fullmatch(r"claude-(?:[a-z][a-z0-9]*-)+[0-9][a-z0-9-]*", self.model) is None):
            raise ValueError("reader_model must explicitly select a full Claude model ID, not an alias")
        if type(self.effort) is not str or self.effort not in EFFORTS:
            raise ValueError("librarian_effort must explicitly select low, medium, or high")

    def _value(self, index):
        return _PRESETS[EFFORTS.index(self.effort)][index]

    selector_prompt_bytes = property(lambda self: self._value(0))
    selector_answer_bytes = property(lambda self: self._value(1))
    # Optional recorder hints reuse prompt work room; source evidence keeps its
    # independent authored ceiling. This is a byte allowance, not a note quota.
    recording_hint_bytes = property(lambda self: self.selector_prompt_bytes)
    routing_prompt_bytes = property(lambda self: min(self.selector_prompt_bytes, 12 * 1024))
    routing_answer_bytes = property(lambda self: min(self.selector_answer_bytes, 4096))
    stewardship_prompt_bytes = property(lambda self: self.selector_prompt_bytes)
    stewardship_answer_bytes = property(lambda self: self.selector_answer_bytes)
    native_seconds = property(lambda self: self._value(2))
    native_read_bytes = property(lambda self: NATIVE_READ_BYTES)
    assessment_output_tokens = property(lambda self: self._value(3))

    def overlap_window(self, authored_room):
        """Optimistic summary-only capacity under current native API ceilings.

        Charge a minimum projection plus its array separator. Real
        cards, readback envelopes and optional history cost more; preparation
        and collection must charge their actual serialized bytes.
        """
        minimum_projection_bytes = len(b'{"id":"overlap001","kind":"episode","summary":"x"}') + 1
        capacity = min(256, max(0, min(authored_room, self.recording_hint_bytes,
                                     self.native_read_bytes)) // minimum_projection_bytes)
        return {"k": min(64, capacity), "max_nodes": capacity, "depth": 0}


def native_settings(background):
    """Only omitted optional native fields receive defaults, not malformed pins."""
    model, effort = background.get("model"), background.get("effort")
    return (MODEL if model is None else model, DEFAULT_EFFORT if effort is None else effort)


def resolve(config):
    """Constructor-checked policy; missing, legacy or coerced fields fail closed."""
    if isinstance(config, Mapping):
        model, effort = config.get("reader_model"), config.get("librarian_effort")
        assessor = config.get("assessor", "codex")
    else:
        model = getattr(config, "reader_model", None)
        effort = getattr(config, "librarian_effort", None)
        assessor = getattr(config, "assessor", "codex")
    return LibrarianBudget(model, effort, assessor)
