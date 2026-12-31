"""Single ordering for all generation and rollback decisions. Higher is better."""

from dataclasses import dataclass


def candidate_rank(
    issues, human_prob, target_human_prob=0.82, fluency=0, copy_rate=0,
    meaning_score=1.0, ai_tells=0, judge_verdict="approve",
):
    hp = -1.0 if human_prob is None else float(human_prob)
    valid = not issues and judge_verdict != "reject"
    return (valid, hp >= target_human_prob, hp, -ai_tells, meaning_score, -fluency, -copy_rate)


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
    meaning_score: float = 1.0
    ai_tells: int = 0
    judge_verdict: str = "approve"
    judge_reasons: tuple = ()
    preserved_human: bool = False

    def rank(self, target):
        return candidate_rank(
            self.issues, self.human_prob, target, self.fluency, self.copy_rate,
            self.meaning_score, self.ai_tells, self.judge_verdict,
        )

    def preview(self):
        return dict(
            text=self.text,
            human_prob=self.human_prob,
            ai_prob=self.ai_prob,
            verdict=self.verdict,
            word_delta=self.word_delta,
            preservation_ok=not self.issues and self.judge_verdict != "reject",
            meaning_score=self.meaning_score,
            ai_tell_count=self.ai_tells,
            judge_verdict=self.judge_verdict,
            judge_reasons=list(self.judge_reasons),
            issues=list(self.issues),
        )
