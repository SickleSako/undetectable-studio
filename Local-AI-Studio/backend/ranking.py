"""Single ordering for all generation and rollback decisions. Higher is better."""

from dataclasses import dataclass


def candidate_rank(issues, human_prob, target_human_prob=0.82, fluency=0, copy_rate=0):
    hp = -1.0 if human_prob is None else float(human_prob)
    return (not issues, hp >= target_human_prob, hp, -fluency, -copy_rate)


@dataclass(frozen=True)
class Candidate:
    text: str
    human_prob: float | None
    ai_prob: float | None
    verdict: str | None
    word_delta: int
    issues: tuple
    fluency: int = 0
    copy_rate: float = 0
    tps: float = 0
    round: int = 0

    def rank(self, target):
        return candidate_rank(self.issues, self.human_prob, target, self.fluency, self.copy_rate)

    def preview(self):
        return dict(
            text=self.text,
            human_prob=self.human_prob,
            ai_prob=self.ai_prob,
            verdict=self.verdict,
            word_delta=self.word_delta,
            preservation_ok=not self.issues,
            issues=list(self.issues),
        )
