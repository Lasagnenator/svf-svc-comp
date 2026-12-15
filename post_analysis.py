"""Condition-based refinements of inconclusive base-analysis decisions."""

from analysis_session import AnalysisSession, Configuration
from property_evaluation import DecisionStatus, PropertyDecision
from util import Log, Property, log


def refine_decision(config: Configuration, session: AnalysisSession, decision: PropertyDecision) -> PropertyDecision:
    if config.prop is not Property.REACH_SAFETY or decision.status is not DecisionStatus.UNKNOWN:
        return decision

    from array_precision import refine_arrays

    facts = refine_arrays(session.pag, config.input_file_path, session.source_path,
                          session.input_size, config.bits)
    if facts is not None:
        log("Proved reachability safety using affine array-loop summaries.", category=Log.REACH)
        return PropertyDecision(DecisionStatus.CORRECT, "REACH Correct", loop_invariants=facts)

    return decision
