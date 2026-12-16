"""Shared helpers for flattening Skolengo evaluation-service payloads.

Split out from `sensor.py` so `coordinator.py` can also flatten evaluations
(to detect new grades and fire events) without a circular import.
"""
from __future__ import annotations

from .colors import normalize_color, normalize_mastery_level


def _iter_evaluation_results(evaluation: dict) -> list[dict]:
    """Normalize `evaluation.evaluationResult(s)` to a flat list.

    The API doc names this relationship "evaluationResult" (singular),
    but it can still resolve to a list of result records.
    """
    result_data = evaluation.get("evaluationResult")
    if result_data is None:
        return evaluation.get("evaluationResults") or []
    if isinstance(result_data, list):
        return result_data
    return [result_data]


def apply_skill_level_labels(evaluation_services: list[dict], level_labels: dict[str, str]) -> None:
    """Replace raw skill mastery-level codes with the school's own labels.

    `/evaluations-settings` -> `skillsSetting.skillAcquisitionLevels` carries
    the establishment's own configured label for each level code (schools
    can and do customize the wording), which is more accurate than our
    generic fallback translation in `normalize_mastery_level()`. Mutates
    `evaluation_services` in place so both `flatten_evaluations()` call
    sites (coordinator event-diffing and sensor display) pick it up.
    Codes not present in `level_labels` (e.g. the settings fetch failed or
    is flaky for this school) are left untouched, so `flatten_evaluations()`
    still falls back to the generic translation for them.
    """
    if not level_labels:
        return
    for evaluation_service in evaluation_services:
        for evaluation in evaluation_service.get("evaluations") or []:
            for result in _iter_evaluation_results(evaluation):
                for skill_result in result.get("subSkillsEvaluationResults") or []:
                    level = skill_result.get("level")
                    if level in level_labels:
                        skill_result["level"] = level_labels[level]


def flatten_evaluations(evaluation_services: list[dict]) -> list[dict]:
    """Flatten evaluation-services -> evaluations into one list.

    Skolengo doesn't separate "grades" (numeric) from "evaluations"
    (skill-based) the way Pronote does: a single `evaluation` resource
    can carry either a numeric `mark` or a set of skill levels,
    depending on the school's grading system, so both are surfaced
    here under one unified list.
    """
    items: list[dict] = []
    for evaluation_service in evaluation_services:
        subject = evaluation_service.get("subject") or {}
        subject_student_average = evaluation_service.get("studentAverage")
        subject_class_average = evaluation_service.get("average")
        subject_coefficient = evaluation_service.get("coefficient")
        teachers = [
            f"{t.get('firstName', '')} {t.get('lastName', '')}".strip()
            for t in (evaluation_service.get("teachers") or [])
        ]
        for evaluation in evaluation_service.get("evaluations") or []:
            mark = None
            skills = []
            for result in _iter_evaluation_results(evaluation):
                if result.get("nonEvaluationReason") is None and isinstance(
                    result.get("mark"), (int, float)
                ):
                    mark = float(result["mark"])
                for skill_result in result.get("subSkillsEvaluationResults") or []:
                    level = normalize_mastery_level(skill_result.get("level"))
                    skill = (skill_result.get("subSkill") or {}).get("shortLabel")
                    if level or skill:
                        skills.append({"skill": skill, "level": level})
            items.append(
                {
                    "id": evaluation.get("id"),
                    "subject": subject.get("label"),
                    "subject_color": normalize_color(subject.get("color")),
                    # `topic` is the name the portal and the app display
                    # (e.g. "participation 2"); `title` is the assignment
                    # code (e.g. "Dev. 18/11/26~3E3"), kept as `code`.
                    "title": evaluation.get("topic") or evaluation.get("title"),
                    "code": evaluation.get("title") if evaluation.get("topic") else None,
                    "date": evaluation.get("dateTime"),
                    "mark": mark,
                    "scale": evaluation.get("scale"),
                    "coefficient": evaluation.get("coefficient"),
                    "class_average": evaluation.get("average"),
                    "skills": skills,
                    "teachers": teachers,
                    # Skolengo's own officially-computed average for this
                    # subject over the period (coefficient-weighted by the
                    # school, not by us) -- see `_official_average()` in
                    # sensor.py.
                    "subject_student_average": subject_student_average,
                    "subject_class_average": subject_class_average,
                    "subject_coefficient": subject_coefficient,
                    # Tagged by the coordinator (one fetch per period) so
                    # the sensors/cards can offer a per-period breakdown.
                    "period_id": evaluation_service.get("_period_id"),
                }
            )
    return items


def format_grade_message(item: dict) -> str:
    """Human-readable one-liner for a flattened evaluation, used as the
    `message` of `new_grade` events so automations don't have to branch on
    numeric vs skill-based evaluations.

    Numeric: "Espagnol : 17/20 - Moyenne classe : 12.7 (Contrôle 2)".
    Skill-based (no mark): "Mathématiques : Calculer : Maîtrise
    satisfaisante, Raisonner : Maîtrise fragile (Évaluation 3)".
    """
    parts = [f"{item.get('subject') or 'Évaluation'} :"]
    mark = item.get("mark")
    if mark is not None:
        mark_text = f"{mark:g}/{item.get('scale') or 20:g}"
        parts.append(mark_text)
        if item.get("class_average") is not None:
            parts.append(f"- Moyenne classe : {item['class_average']}")
    else:
        skills = [
            f"{s['skill']} : {s['level']}" if s.get("skill") and s.get("level")
            else (s.get("level") or s.get("skill"))
            for s in item.get("skills") or []
        ]
        skills = [s for s in skills if s]
        parts.append(", ".join(skills) if skills else "évaluation par compétences")
    title = item.get("title")
    if title:
        parts.append(f"({title})")
    return " ".join(parts)
