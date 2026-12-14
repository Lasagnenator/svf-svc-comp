import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from array_precision import refine_arrays


class ArrayRefinementDispatchTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("clang-21"), "requires clang-21")
    def test_attempts_proof_after_both_reachability_unknown_paths(self):
        from AbstractInterpretation import UnknownException
        from property_evaluation import DecisionStatus, PropertyDecision
        from svf_run import run_svf
        from util import Property

        config = SimpleNamespace(prop=Property.REACH_SAFETY, prop_file_path="tests/unreach-call.prp",
                                 input_file_path="input.c", bits="32")
        for error in (None, UnknownException("unsupported operation")):
            with self.subTest(error=error):
                session = SimpleNamespace(pag=object(), ae=Mock(results={}), source_path="compiled.c", input_size=12)
                session.ae.analyse.side_effect = error
                with (patch("svf_run.analysis_session", return_value=nullcontext(session)),
                      patch("svf_run.evaluate_property", return_value=PropertyDecision(DecisionStatus.UNKNOWN, "Unknown")),
                      patch("svf_run.log_exception"), patch("svf_run.export_witness"),
                      patch("array_precision.refine_arrays", return_value=None) as refine,
                      redirect_stdout(StringIO()) as output):
                    run_svf(config)
                refine.assert_called_once_with(session.pag, "input.c", "compiled.c", 12, "32")
                self.assertEqual(output.getvalue(), "Unknown\n")


@unittest.skipUnless(shutil.which("clang-21"), "requires clang-21")
class ReachabilityMemoryTests(unittest.TestCase):
    def test_branch_does_not_narrow_other_objects_at_the_same_allocation_site(self):
        source = """
extern void *malloc(unsigned long);
extern int __VERIFIER_nondet_int(void);
extern void abort(void);
struct node { int data; struct node *next; };
void reach_error(void) { abort(); }
struct node *allocate(void) {
    struct node *p = malloc(sizeof(*p));
    if (!p) abort();
    return p;
}
int main(void) {
    struct node *tail = allocate();
    tail->data = 0;
    struct node *head = allocate();
    head->data = __VERIFIER_nondet_int();
    head->next = tail;
    if (head->data == 1 && head->next->data != 1) reach_error();
    return 0;
}
"""
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "heap_summary.c"
            path.write_text(source)
            result = subprocess.run(
                [sys.executable, str(root / "svf_run.py"), "--prop", str(root / "tests/unreach-call.prp"),
                 "--witness", str(path.with_suffix(".yml")), str(path)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines()[-1], "Unknown", result.stderr)
            self.assertRegex(result.stderr, r"AE feasible reach_error nodes\s*:\s*\[\d+")


@unittest.skipUnless(shutil.which("clang-21"), "requires clang-21")
class ArrayPrecisionTests(unittest.TestCase):
    def prove(self, body, wrapper="void check(int value) { if (!value) { reach_error(); abort(); } }\n"):
        from analysis_session import Configuration, analysis_session
        from util import Property

        source = (
            "extern void abort(void); extern int __VERIFIER_nondet_int(void);\n"
            "void reach_error(void) { abort(); }\n"
            f"{wrapper}int main(void) {{ {body} return 0; }}\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "program.c"
            path.write_text(source)
            config = Configuration(str(path), "tests/unreach-call.prp", Property.REACH_SAFETY,
                                   str(path.with_suffix(".yml")), "2.0", "64", False)
            with analysis_session(config) as session:
                return refine_arrays(session.pag, str(path), session.source_path, session.input_size, "64")

    def test_strided_array_copy_proves_equality_and_exports_index_relationship(self):
        body = """
            int a[60], b[20], i, j;
            for (i=0; i<60; i++) a[i]=__VERIFIER_nondet_int();
            i=1; j=0;
            while (j<20) { b[j]=a[i]; i=i+3; j++; }
            for (j=0; j<20; j++) check(b[j]==a[3*j+1]);
        """
        self.assertIn("3LL", self.prove(body)[0]["value"])
        self.assertIsNone(self.prove(body.replace("3*j+1", "3*j+2")))

    def test_recurrence_and_in_place_update(self):
        body = """
            int a[25], i=1;
            a[0]=7;
            while (i<25) { a[i]=a[i-1]+1; i++; }
            for (i=0; i<25; i++) a[i]=a[i]+i;
            for (i=0; i<25; i++) if (a[i]!=2*i+7) reach_error();
        """
        self.assertIsNotNone(self.prove(body, ""))
        self.assertIsNone(self.prove(body.replace("a[i]+i", "a[i+1]+i"), ""))

    def test_rejects_uninitialized_element_and_mutating_bound(self):
        self.assertIsNone(self.prove("""
            int a[4], i=0;
            while (i<3) { a[i]=0; i++; }
            check(a[3]==0);
        """))
        self.assertIsNone(self.prove("""
            int a[4], n=4, i=0;
            while (i<n) { a[i]=0; i++; n--; }
            check(a[3]==0);
        """))

    def test_rejects_unmodeled_control_flow_and_signed_counter_overflow(self):
        self.assertIsNone(self.prove("""
            int a[1], i=0;
            while (i<1) { a[i]=0; if (a[i]) reach_error(); i++; }
            check(a[0]==0);
        """))
        self.assertIsNone(self.prove("""
            int a[1], i=2147483647;
            a[0]=0;
            while (i<=2147483647) { check(a[0]==0); i++; }
        """))

    def test_does_not_trust_assertion_name_or_ignore_another_error_site(self):
        self.assertIsNone(self.prove("""
            int a[1]; a[0]=0; __VERIFIER_assert(a[0]==0);
        """, "void __VERIFIER_assert(int value) { if (value) reach_error(); }\n"))
        self.assertIsNone(self.prove("""
            int a[1]; a[0]=0; check(a[0]==0); reach_error();
        """))
