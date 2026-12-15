"""Compile an input and manage the native resources for one analysis run."""

from argparse import Namespace
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
import subprocess
import tempfile
from typing import Generator, Any, TextIO

import pysvf

import nondet
from AbstractInterpretation import AbstractExecution
from util import Log, log, get_property, Property


@dataclass(frozen=True)
class AnalysisSession:
    """Resources borrowed for the duration of the analysis_session block."""

    pag: pysvf.SVFIR
    ae: AbstractExecution
    input_line_count: int
    source_path: str
    input_size: int


@dataclass
class Configuration:
    """Overall configuration of the tool"""
    input_file_path: str
    prop_file_path: str
    prop: Property
    witness_file_path: str
    witness_format: str
    bits: str
    claim_reach_violations: bool


class ClangError(RuntimeError):
    def __init__(self, message: str, returncode: int = 1):
        super().__init__(message)
        self.returncode = returncode


class SVFSetupError(RuntimeError):
    """PySVF could not build or expose the PAG."""


class AESetupError(RuntimeError):
    """The abstract execution engine could not be initialized."""


def get_configuration(args: Namespace) -> Configuration:
    return Configuration(
        input_file_path=args.c_file,
        prop_file_path=args.prop,
        prop=get_property(args.prop),
        witness_file_path=args.witness,
        witness_format=args.witness_format,
        bits=args.bits,
        claim_reach_violations=args.claim_reach_violations
    )


def _compile_input(input_path: str | Path, llvm_path: str, bits: str,
                   working_source: TextIO) -> tuple[int, int]:
    with open(input_path) as source:
        c_code = source.read()
    generated_code = c_code + nondet.generate_nondet(c_code)

    working_source.write(generated_code)
    working_source.flush()
    log("Generated file:", category=Log.SETUP)
    log(generated_code, category=Log.SETUP)

    # Older SV-COMP tasks need these diagnostics demoted and a higher bracket limit.
    command = [
        "clang-21", f"-m{bits}", "-S", "-O0", "-fno-discard-value-names",
        "-g", "-emit-llvm", "-Wno-error=int-conversion",
        "-Wno-error=implicit-function-declaration",
        "-Wno-error=incompatible-function-pointer-types", "-fbracket-depth=1024",
        "-o", llvm_path, working_source.name,
    ]
    log(f"Running clang with command: {' '.join(command)}", category=Log.SETUP)
    try:
        returncode = subprocess.run(command).returncode
    except OSError as exc:
        raise ClangError(f"Could not run clang-21: {exc}") from exc

    log(f"Clang exited with code {returncode}.", category=Log.SETUP)
    if returncode != 0:
        raise ClangError(f"Clang failed to output {llvm_path}.", returncode)

    # Witnesses must not point into the appended nondet definitions.
    return len(c_code.splitlines()), len(c_code.encode())


@contextmanager
def analysis_session(
    config: Configuration,
    threshold_widening: bool = False,
    stop_on_gap: bool = False,
) -> Generator[AnalysisSession, Any, None]:
    """Prepare AE without running it; keep the PAG live through witness export.

    PySVF owns process-global native state, so sessions must not overlap.
    Do not use the PAG, AE, or native-backed results after leaving the block.
    """
    with ExitStack() as stack:
        llvm_file = stack.enter_context(tempfile.NamedTemporaryFile(suffix=".ll"))
        source = stack.enter_context(tempfile.NamedTemporaryFile("w", suffix=".c"))
        input_line_count, input_size = _compile_input(
            config.input_file_path, llvm_file.name, config.bits, source)

        try:
            pysvf.buildSVFModule([llvm_file.name])
            # A successful build owns native state even if getPAG() fails.
            stack.callback(pysvf.releasePAG)
            pag = pysvf.getPAG()
        except Exception as exc:
            raise SVFSetupError("Could not load the PySVF module.") from exc

        try:
            ae = AbstractExecution(pag)
            ae.threshold_widening = threshold_widening
            ae.stop_on_gap = stop_on_gap
        except Exception as exc:
            raise AESetupError("Could not initialize abstract execution.") from exc

        yield AnalysisSession(pag, ae, input_line_count, source.name, input_size)
