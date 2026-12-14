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
class ReachabilityRegressionTests(unittest.TestCase):
    def run_reachability(self, source):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "program.c"
            path.write_text(source)
            result = subprocess.run(
                [sys.executable, str(root / "svf_run.py"), "--prop", str(root / "tests/unreach-call.prp"),
                 "--witness", str(path.with_suffix(".yml")), str(path)],
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()[-1], result.stderr

    def assert_reachability_verdict(self, verdict, log, *, reachable):
        allowed = ("REACH Incorrect", "Unknown") if reachable else ("REACH Correct",)
        self.assertIn(verdict, allowed, log)

    def test_integer_comparisons_use_the_operand_bit_width(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
int main(void) {
    unsigned long long low = 1, high = 1ULL << 63, max = ~0ULL;
    if (high < low || low >= high || max <= high || high > max) reach_error();

    unsigned _BitInt(7) a = 63, b = 64;
    ++a;
    if (a < b || a > b || a != b) reach_error();

    int negative = -1, positive = 1;
    if (negative >= positive) reach_error();
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_unsigned_branches_narrow_across_the_signed_boundary(self):
        verdict, log = self.run_reachability("""
extern int __VERIFIER_nondet_int(void);
void reach_error(void) {}
int main(void) {
    unsigned x = __VERIFIER_nondet_int() ? ~0U : 0U;
    if (x < 2U && x > 0) reach_error();
    if (x >= 2U && x != ~0U) reach_error();
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_integer_promotions_preserve_high_bits(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
int main(void) {
    unsigned char byte = 255;
    int negative = -1;
    unsigned long long wide = 1;
    if ((int)byte != 255 || !(negative < byte) || negative < wide) reach_error();
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_integer_truncation_uses_exact_bit_width(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
int main(void) {
    unsigned value = 257;
    unsigned char byte = value;
    if (byte != 1) reach_error();

    value = 197;
    unsigned _BitInt(7) a = value;
    signed _BitInt(7) b = value;
    if ((unsigned)a != 69 || (int)b != -59) reach_error();
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_signed_comparison_reinterprets_unsigned_arithmetic_result(self):
        for condition, reachable in (("(int)u < 0", True), ("(int)u >= 0", False)):
            with self.subTest(condition=condition):
                verdict, log = self.run_reachability(f"""
void reach_error(void) {{}}
int main(void) {{
    unsigned u = 0x7fffffffU;
    ++u;
    if ({condition}) reach_error();
}}
""")
                self.assert_reachability_verdict(verdict, log, reachable=reachable)

    def test_signed_branches_narrow_values_on_both_sides_of_sign_bit(self):
        verdict, log = self.run_reachability("""
extern int __VERIFIER_nondet_int(void);
void reach_error(void) {}
int main(void) {
    unsigned u = __VERIFIER_nondet_int() ? 0x7ffffffdU : 0x7fffffffU;
    u += 2;
    if ((int)u < 0) {
        if (u <= 0x7fffffffU) reach_error();
    } else if (u > 0x7fffffffU) {
        reach_error();
    }
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_unsigned_loop_can_reach_high_bit_value(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
int main(void) {
    for (unsigned i = 0; i < 0xfffffffeU; ++i) {
        if (i == 0xfffffffdU) reach_error();
    }
}
""")
        self.assert_reachability_verdict(verdict, log, reachable=True)

    def test_nondet_memory_changes_overlapping_bytes_only(self):
        for condition, reachable in (
            ("pair.first != 1", True),
            ("pair.second != 2 || unrelated != 3", False),
        ):
            with self.subTest(condition=condition):
                verdict, log = self.run_reachability(f"""
extern void __VERIFIER_nondet_memory(void *, unsigned long);
void reach_error(void) {{}}
int unrelated = 3;
int main(void) {{
    struct {{ int first, second; }} pair;
    pair.first = 1;
    pair.second = 2;
    __VERIFIER_nondet_memory((char *)&pair.first + 1, 1);
    __VERIFIER_nondet_memory(&unrelated, 0);
    if ({condition}) reach_error();
}}
""")
                self.assert_reachability_verdict(verdict, log, reachable=reachable)

    def test_heap_allocations_can_fail_and_stack_allocations_cannot(self):
        for expression, reachable in (
            ("malloc(16)", True),
            ("calloc(4, 4)", True),
            ("realloc(0, 16)", True),
            ("alloca(16)", False),
            ("__builtin_alloca(16)", False),
        ):
            with self.subTest(expression=expression):
                verdict, log = self.run_reachability(f"""
#include <stdlib.h>
#include <alloca.h>
void reach_error(void) {{}}
int main(void) {{
    void *p = {expression};
    if (!p) reach_error();
}}
""")
                self.assert_reachability_verdict(verdict, log, reachable=reachable)

    def test_failed_realloc_preserves_contents(self):
        verdict, log = self.run_reachability("""
#include <stdlib.h>
void reach_error(void) {}
int main(void) {
    int *p = malloc(sizeof(*p));
    if (!p) return 0;
    *p = 7;
    int *q = realloc(p, 2 * sizeof(*p));
    if (!q && *p != 7) reach_error();
}
""")
        self.assertEqual(verdict, "REACH Correct", log)

    def test_missing_gep_target_does_not_make_nonzero_offset_null(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
void *counter;
int main(void) {
    counter++;
    if (counter) reach_error();
}
""")
        self.assert_reachability_verdict(verdict, log, reachable=True)
        if verdict == "Unknown":
            self.assertRegex(log, r"AE feasible reach_error nodes\s*:\s*\[\d+")
            self.assertIn("Coverage gaps recorded: 0", log)

    def test_backwards_byte_gep_does_not_prune_list_sentinel_exit(self):
        for offset in ("(unsigned long)&((struct entry *)0)->link",
                       "__builtin_offsetof(struct entry, link)"):
            with self.subTest(offset=offset):
                verdict, log = self.run_reachability(f"""
void reach_error(void) {{}}
struct list {{ struct list *next; }};
struct entry {{ int value; struct list link; }};
struct list head = {{ &head }};

int contains(void) {{
    struct list *link = head.next;
    struct entry *entry = (void *)((char *)link - {offset});
    while (&entry->link != &head) {{
        if (entry->value) return 1;
        link = entry->link.next;
        entry = (void *)((char *)link - {offset});
    }}
    return 0;
}}

int main(void) {{
    if (!contains()) reach_error();
}}
""")
                self.assert_reachability_verdict(verdict, log, reachable=True)
                if verdict == "Unknown":
                    self.assertRegex(log, r"AE feasible reach_error nodes\s*:\s*\[\d+")

    def test_unknown_store_forgets_memory_without_a_coverage_gap(self):
        verdict, log = self.run_reachability("""
void reach_error(void) {}
int main(void) {
    unsigned char bytes[2];
    bytes[0] = 0;
    unsigned char *p = &bytes[1];
    p[-1] = 1;
    if (bytes[0] != 0) reach_error();
}
""")
        self.assert_reachability_verdict(verdict, log, reachable=True)
        if verdict == "Unknown":
            self.assertRegex(log, r"AE feasible reach_error nodes\s*:\s*\[\d+")
            self.assertIn("Coverage gaps recorded: 0", log)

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
        verdict, log = self.run_reachability(source)
        self.assert_reachability_verdict(verdict, log, reachable=True)
        if verdict == "Unknown":
            self.assertRegex(log, r"AE feasible reach_error nodes\s*:\s*\[\d+")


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
