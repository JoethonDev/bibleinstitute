"""Small stdlib value objects required by the pinned deterministic timing core."""
from dataclasses import dataclass, field

@dataclass(slots=True)
class BreakCandidate:
    start_seconds: float
    end_seconds: float
    reason: str
    confidence: float
    evidence: str

@dataclass(slots=True)
class LectureTimingResult:
    lecture_start_seconds: float
    lecture_end_seconds: float
    overall_confidence: float
    breaks: list[BreakCandidate] = field(default_factory=list)
    ambiguities: list[str] = field(default_factory=list)
    detected_languages: list[str] = field(default_factory=list)

@dataclass(slots=True)
class TimingValidation:
    valid: bool
    auto_process: bool
    errors: list[str]
    warnings: list[str]
