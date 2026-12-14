#! /usr/bin/env python3

import argparse
import importlib.metadata

from util import *
from AbstractInterpretation import AnalysisIncomplete, UnknownException

from analysis_session import get_configuration, analysis_session, Configuration, ClangError, SVFSetupError, AESetupError
from property_evaluation import DecisionStatus, PropertyDecision, evaluate_property
from witness_export import export_witness

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--bits", choices=["32","64"], help="bit width", default="64")
    parser.add_argument("--prop", help="property file", default=None)
    # Time limit is unused right now. It is still passed in by the competition.
    parser.add_argument("--time-limit", type=int, default=-1, help="SVF time limit")
    parser.add_argument("--claim-reach-violations", action="store_true",
                        help="report a violation whenever the abstract state says reach_error "
                             "is feasible. Off by default: abstract feasibility is not proof of "
                             "a concrete path, and the witness carries no trace to confirm it.")
    parser.add_argument("--witness", default="witness.yml", help="witness output")
    parser.add_argument("--witness-format", default="2.0", choices=["2.0", "2.1", "2.2"], help="witness format version")
    parser.add_argument("c_file", help="input C file in SV-Comp format")

    args, extra = parser.parse_known_args()

    log(f"SVF-SVC Version {VERSION}", category=Log.SETUP)
    log(f"PySVF Version {importlib.metadata.version('pysvf')}", category=Log.SETUP)
    log(f"Arguments: {args}", category=Log.SETUP)
    log(f"Extra unknown arguments: {extra}", category=Log.SETUP)

    try:
        config = get_configuration(args)
        run_svf(config)
    except ClangError as exc:
        log_exception(exc)
        fail("ERROR(CLANG)", exc.returncode)
    except SVFSetupError as exc:
        log_exception(exc)
        fail("ERROR(SVF)")
    except AESetupError as exc:
        log_exception(exc)
        fail("ERROR(AE_SETUP)")
    except Exception as exc:
        # Something really bad happened.
        log_exception(exc)
        log("!!! Uncaught exception. Check traceback. !!!")
        fail("ERROR(UNSPECIFIED)")


def run_svf(config: Configuration):
    threshold_widening = config.prop == Property.REACH_SAFETY
    stop_on_gap = config.prop in (Property.MEM_SAFETY, Property.MEM_CLEANUP)

    with analysis_session(config, threshold_widening, stop_on_gap) as session:
        try:
            session.ae.analyse()
        except (AnalysisIncomplete, UnknownException) as exc:
            if config.prop is not Property.REACH_SAFETY:
                report_unknown(exc)
                return
            log_exception(exc)
            decision = PropertyDecision(DecisionStatus.UNKNOWN, "Unknown")
        except Exception as exc:
            log_exception(exc)
            fail("ERROR(AE)")
        else:
            decision = evaluate_property(config, session)

        if config.prop is Property.REACH_SAFETY and decision.status is DecisionStatus.UNKNOWN:
            from array_precision import refine_arrays

            facts = refine_arrays(session.pag, config.input_file_path, session.source_path,
                                  session.input_size, config.bits)
            if facts is not None:
                log("Proved reachability safety using affine array-loop summaries.", category=Log.REACH)
                decision = PropertyDecision(DecisionStatus.CORRECT, "REACH Correct", loop_invariants=facts)
        print(decision.verdict)
        export_witness(config, session, decision)
    # Do NOT access session objects outside the `with` block.


if __name__ == "__main__":
    main()
