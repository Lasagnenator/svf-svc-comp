"""
Run unit tests with:
python -m unittest tests.test_tester -v
"""

import csv
import importlib.util
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import generate_witness
import invariants
import violations
import yaml

from tests import tester


ROOT = Path(__file__).resolve().parents[1]
TESTER_PATH = ROOT / "tests" / "tester.py"


class SharedStateTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("pysvf"), "PySVF is not installed")
    def test_selective_packing_round_trip_keeps_restored_state_hot(self):
        code = """
import sys
from pysvf import AbstractState, AbstractValue, IntervalValue
from shared_post_states import PostStateSnapshot, SharedPostTrace

trace = SharedPostTrace(lambda node: True)
trace.emergency = sys.maxsize
trace.high_water = sys.maxsize
state = AbstractState()
address = state.getVirtualMemAddress(24)
freed = state.getVirtualMemAddress(25)
state[1] = AbstractValue(IntervalValue(2, 4))
state.store(address, AbstractValue(IntervalValue(7)))
state.addToFreedAddrs(freed)
trace.freed_candidates.add(freed)
for index in range(400):
    trace[index] = state.clone()
for _ in range(32):
    trace.compact()
assert not isinstance(dict.__getitem__(trace, 0), PostStateSnapshot)
trace.high_water = 0
for _ in range(32):
    trace.compact()
assert isinstance(dict.__getitem__(trace, 0), PostStateSnapshot)
restored = trace[0]
assert restored == state and restored.isFreedMem(freed)
restored[1] = AbstractValue(IntervalValue(6))
assert trace[1] == state
for _ in range(32):
    trace.compact()
assert trace[0] is restored

# Native store() cannot recreate a null-memory cell made by load().
sentinel = state.clone()
sentinel.load(AbstractState.getVirtualMemAddress(0))
trace = SharedPostTrace(lambda node: True)
trace.high_water = 0
trace[0] = sentinel
for index in range(1, 330):
    trace[index] = state.clone()
for _ in range(32):
    trace.compact()
assert trace[0] is sentinel
assert isinstance(dict.__getitem__(trace, 1), PostStateSnapshot)
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(importlib.util.find_spec("pysvf"), "PySVF is not installed")
    def test_offset_join_does_not_mutate_shared_predecessors(self):
        # Keep SVF's native allocations out of the tester's parent process.
        code = """
from AbstractInterpretation import AbstractExecution, AbstractValue, IntervalValue
from shared_aux_maps import SharedAuxMap

first = SharedAuxMap()
first[-1] = AbstractValue(IntervalValue(2))
second = first.copy()
second[-1] = AbstractValue(IntervalValue(3))
merged = SharedAuxMap()
merged.merge(first, AbstractExecution.joinPointerOffset)
assert merged.shares_root(first)
merged.merge(second, AbstractExecution.joinPointerOffset)
assert first[-1].equals(AbstractValue(IntervalValue(2)))
assert second[-1].equals(AbstractValue(IntervalValue(3)))
assert merged[-1].equals(AbstractValue(IntervalValue(2, 3)))
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_copy_delete_and_merge_with_colliding_keys(self):
        from shared_aux_maps import SharedAuxMap

        original = SharedAuxMap()
        original[-1] = 1
        original[63] = 2
        branch = original.copy()
        self.assertEqual(branch.pop(-1), 1)
        branch[127] = 3
        branch[0] = 4

        original.merge(branch, max)
        self.assertEqual(len(original), 4)
        self.assertEqual(original, {-1: 1, 63: 2, 127: 3, 0: 4})
        self.assertEqual(branch, {63: 2, 127: 3, 0: 4})
        self.assertIsNone(branch.pop(-1))


class WitnessExportTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('clang-21'), 'clang-21 is not installed')
    def test_ast_uses_physical_positions_and_operator_kinds(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            source.write_text(
                '#line 400 "logical.c"\nint main(void) {\n'
                '  int x = 0, y = 0; volatile int value = 0;\n'
                ' \twhile (1) { x += 1; }\n  do { y--; } while (1);\n}\n')
            loops = invariants._source_loops(source)
            self.assertEqual([(loop['line'], loop['column']) for loop in loops], [(4, 3), (5, 3)])
            self.assertEqual([loop['allowed_names'] for loop in loops], [{'x', 'y'}, {'x', 'y'}])

    @mock.patch.object(invariants.subprocess, 'run')
    def test_failed_ast_dump_is_skipped(self, run):
        for failure in (FileNotFoundError('clang-21'),
                        SimpleNamespace(returncode=1, stdout=''),
                        SimpleNamespace(returncode=0, stdout='not JSON')):
            run.side_effect = failure if isinstance(failure, Exception) else None
            run.return_value = failure
            self.assertEqual(invariants._source_loops('program.c'), [])

    @unittest.skipUnless(shutil.which('clang-21'), 'clang-21 is not installed')
    def test_loop_coordinates_and_stable_variables(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "program.c"
            source.write_text(
                "void escape(int *);\nint main(void) {\n"
                "  int i = 0, x = 0, y = 0;\n  escape(&y);\n"
                "  for (i = 0; 1; i++) {\n    x;\n  }\n}\n")
            loop, = invariants._source_loops(source)
            self.assertEqual((loop['line'], loop['column']), (5, 3))
            self.assertEqual(loop['allowed_names'], {'i', 'x'})
            head = mock.Mock()
            head.getSourceLoc.return_value = '{"ln": 6, "cl": 5, "fl": "temporary.c"}'
            head.getFun.return_value.getName.return_value = 'main'
            head.getInEdges.return_value = []
            state = object()
            analysis = SimpleNamespace(cycle_head_to_cycle={head: None}, pre_abs_trace={head: state})
            with mock.patch.object(invariants, 'invariant_at', return_value='(x == 0)') as render:
                entry, = invariants.extract_loop_invariants(analysis, None, str(source))
            self.assertEqual((entry['line'], entry['column']), (5, 3))
            render.assert_called_once_with(head, state, None, None, {'i', 'x'}, 5, [])

    def test_only_variables_defined_on_every_incoming_edge_are_exported(self):
        def state(*objects):
            return SimpleNamespace(getLocToVal=lambda: dict.fromkeys(objects))

        # Object 1 is uninitialised on loop entry, so only the back edge holds a value for it.
        self.assertEqual(invariants._defined_on_every_edge([state(2), state(1, 2)]), {2})
        # An edge that was never reached has no state and constrains nothing.
        self.assertEqual(invariants._defined_on_every_edge([None, state(1, 2)]), {1, 2})
        self.assertEqual(invariants._defined_on_every_edge([None]), set())

    @unittest.skipUnless(shutil.which('clang-21') and importlib.util.find_spec('pysvf'),
                         'clang-21 and pysvf are needed to run the analysis')
    def test_real_analysis_exports_a_valid_loop_invariant(self):
        # The other export tests stub out the analysis. This one runs it for real, so a
        # change to AbstractExecution that empties or corrupts the loop-head state fails
        # here rather than silently producing empty or invalid witnesses.
        program = (
            'extern void abort(void);\n'
            'extern void __assert_fail(const char *, const char *, unsigned int, const char *);\n'
            'void reach_error() { __assert_fail("0", "program.c", 3, "reach_error"); }\n'
            'void __VERIFIER_assert(int cond) {\n'
            '  if (!(cond)) {\n'
            '    ERROR: {reach_error();abort();}\n'
            '  }\n'
            '}\n'
            'int main() {\n'
            '  int i = 0;\n'
            '  int limit = 10;\n'
            '  int last;\n'
            '  while (i < limit) {\n'
            '    last = i;\n'
            '    i = i + 1;\n'
            '  }\n'
            '  __VERIFIER_assert(limit == 10);\n'
            '  return 0;\n'
            '}\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            witness = Path(directory) / 'witness.yml'
            source.write_text(program)
            process = subprocess.run(
                [sys.executable, str(ROOT / 'svf_run.py'),
                 '--prop', str(ROOT / 'tests' / 'unreach-call.prp'),
                 '--witness', str(witness), str(source)],
                capture_output=True, text=True, timeout=300)
            output = process.stdout + process.stderr
            self.assertIn('REACH Correct', output, output[-2000:])
            invariant, = (entry['invariant'] for entry in yaml.safe_load(witness.read_text())[0]['content'])
        self.assertEqual((invariant['location']['line'], invariant['location']['column']), (13, 3))
        self.assertIn('(limit == 10)', invariant['value'])
        # The loop counter is modified in the loop but defined on entry, so it is kept.
        self.assertIn('(i >= 0)', invariant['value'])
        # last is uninitialised on entry; only the back edge has a value for it.
        self.assertNotIn('last', invariant['value'])

    @unittest.skipUnless(shutil.which('clang-21') and importlib.util.find_spec('pysvf'),
                         'clang-21 and pysvf are needed to run the analysis')
    def test_real_analysis_ignores_a_callers_variable_of_the_same_name(self):
        # main's tmp is still in the state inside count(), where tmp names count's own
        # uninitialised local, so exporting main's value there would be invalid.
        program = (
            'void count(void);\n'
            'int main() {\n'
            '  int tmp = 1;\n'
            '  count();\n'
            '  return tmp;\n'
            '}\n'
            'void count(void) {\n'
            '  int tmp;\n'
            '  int i = 0;\n'
            '  while (i < 3) {\n'
            '    tmp = i;\n'
            '    i = i + 1;\n'
            '  }\n'
            '}\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            witness = Path(directory) / 'witness.yml'
            source.write_text(program)
            process = subprocess.run(
                [sys.executable, str(ROOT / 'svf_run.py'),
                 '--prop', str(ROOT / 'tests' / 'unreach-call.prp'),
                 '--witness', str(witness), str(source)],
                capture_output=True, text=True, timeout=300)
            output = process.stdout + process.stderr
            self.assertIn('REACH Correct', output, output[-2000:])
            invariant, = (entry['invariant'] for entry in yaml.safe_load(witness.read_text())[0]['content'])
        self.assertEqual((invariant['location']['line'], invariant['location']['function']), (10, 'count'))
        self.assertIn('(i >= 0)', invariant['value'])
        self.assertNotIn('tmp', invariant['value'])

    def test_missing_locations_and_unparsed_source_are_skipped(self):
        head = mock.Mock()
        analysis = SimpleNamespace(cycle_head_to_cycle={head: None}, pre_abs_trace={})
        with mock.patch.object(invariants, '_source_loops', return_value=[]):
            for location in ('', '{"ln": 0}', '{"ln": 1}', '{"ln": 1, "cl": 0}'):
                head.getSourceLoc.return_value = location
                self.assertEqual(invariants.extract_loop_invariants(analysis, None, 'missing.c'), [])
        self.assertEqual(invariants._source_loops('/nonexistent/witness-source.c'), [])

    def test_incomplete_invariant_records_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            source.write_text('int main(void) { while (1) {} }\n')
            witness = Path(directory) / 'witness.yml'
            record = {'type': 'loop_invariant', 'file_name': str(source), 'line': 1,
                      'column': 18, 'function': 'main', 'value': '1'}
            incomplete = [None] + [record | {key: None} for key in ('line', 'column', 'function', 'value')]
            generate_witness.write_witness(
                incomplete + [record], [str(source)], 'G ! call(reach_error())', str(witness))
            entry, = yaml.safe_load(witness.read_text())
            self.assertEqual(entry['metadata']['format_version'], '2.0')
            self.assertEqual(len(entry['content']), 1)
            location = entry['content'][0]['invariant']['location']
            self.assertEqual(location, {'file_name': str(source), 'line': 1, 'column': 18, 'function': 'main'})

    def test_violation_witness_renders_segments_and_shares_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            source.write_text('int main(void) { return 0; }\n')
            violation, correctness = Path(directory) / 'violation.yml', Path(directory) / 'correctness.yml'
            name = str(source)
            segments = [
                [{'type': 'branching', 'action': 'avoid', 'constraint': True, 'file_name': name, 'line': 2},
                 {'type': 'branching', 'constraint': False, 'file_name': name, 'line': 3, 'column': 3}],
                [{'type': 'assumption', 'constraint': 'v == 0', 'file_name': name, 'line': 4,
                  'column': 3, 'function': 'main'}],
                [{'type': 'target', 'file_name': name, 'line': 5, 'column': 5, 'function': 'main'}],
            ]
            generate_witness.write_violation_witness(
                segments, [name], 'G ! call(reach_error())', str(violation), data_model='ILP32')
            generate_witness.write_witness([], [name], 'G ! call(reach_error())', str(correctness))
            entry, = yaml.safe_load(violation.read_text())
            other, = yaml.safe_load(correctness.read_text())

        self.assertEqual(entry['entry_type'], 'violation_sequence')
        self.assertEqual(entry['metadata']['format_version'], '2.0')
        self.assertEqual(entry['metadata']['task']['data_model'], 'ILP32')
        self.assertEqual(list(entry['metadata']), list(other['metadata']))
        self.assertEqual(entry['content'], [
            {'segment': [
                {'waypoint': {'type': 'branching', 'action': 'avoid', 'constraint': {'value': 'true'},
                              'location': {'file_name': name, 'line': 2}}},
                {'waypoint': {'type': 'branching', 'action': 'follow', 'constraint': {'value': 'false'},
                              'location': {'file_name': name, 'line': 3, 'column': 3}}}]},
            {'segment': [
                {'waypoint': {'type': 'assumption', 'action': 'follow',
                              'constraint': {'value': 'v == 0', 'format': 'c_expression'},
                              'location': {'file_name': name, 'line': 4, 'column': 3, 'function': 'main'}}}]},
            {'segment': [
                {'waypoint': {'type': 'target', 'action': 'follow',
                              'location': {'file_name': name, 'line': 5, 'column': 5, 'function': 'main'}}}]},
        ])

    def test_memory_findings_map_to_the_violated_subproperty(self):
        self.assertEqual(violations.memory_violation({'useafterfree': [1]}), ('useafterfree', 'valid-deref'))
        self.assertEqual(violations.memory_violation({'bufferoverflow': [1]}), ('bufferoverflow', 'valid-deref'))
        self.assertEqual(violations.memory_violation({'memoryleak': [7], 'doublefree': [1]}),
                         ('doublefree', 'valid-free'))
        self.assertEqual(violations.memory_violation({'badfree': [1]}), ('badfree', 'valid-free'))
        self.assertEqual(violations.memory_violation({'memoryleak': [7]}), ('memoryleak', 'valid-memtrack'))
        self.assertIsNone(violations.memory_violation({'bufferoverflow': [], 'reach': [(True, None)]}))

        prp = (ROOT / 'tests' / 'valid-memsafety.prp').read_text()
        self.assertEqual(violations.specification_for(prp, 'valid-deref'),
                         'CHECK( init(main()), LTL(G valid-deref) )')
        self.assertEqual(violations.specification_for(prp, 'valid-memtrack'),
                         'CHECK( init(main()), LTL(G valid-memtrack) )')
        # A property file without the subproperty is kept whole, e.g. valid-memcleanup.prp.
        self.assertEqual(violations.specification_for(prp, 'valid-memcleanup'), prp.strip())

    def test_leaks_target_the_statement_before_main_exits(self):
        def node(location, function='main'):
            site = mock.Mock()
            site.getSourceLoc.return_value = location
            site.getFun.return_value.getName.return_value = function
            return site

        exit_node = node('function ret: { "ln": 2, "file": "tmp.c" }')
        exit_node.getInEdges.return_value = [SimpleNamespace(getSrcNode=lambda: node('{"ln": 9, "cl": 3}'))]
        self.assertEqual(violations.memory_segments([4, 5], exit_node, 'program.c'),
                         [[{'type': 'target', 'file_name': 'program.c', 'line': 9, 'column': 3,
                            'function': 'main'}]])
        deref = node('{"ln": 6, "cl": 5}')
        self.assertEqual(violations.memory_segments([deref], exit_node, 'program.c')[0][0]['line'], 6)
        self.assertIsNone(violations.memory_segments([4], None, 'program.c'))

    @unittest.skipUnless(shutil.which('clang-21') and importlib.util.find_spec('pysvf'),
                         'clang-21 and pysvf are needed to run the analysis')
    def test_use_after_free_writes_a_valid_deref_violation_witness(self):
        program = (
            '#include <stdlib.h>\n'
            'int main() {\n'
            '  int *p = malloc(sizeof(int)); if (!p) abort();\n'
            '  free(p);\n'
            '  *p = 1;\n'
            '  return 0;\n'
            '}\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            witness = Path(directory) / 'witness.yml'
            source.write_text(program)
            process = subprocess.run(
                [sys.executable, str(ROOT / 'svf_run.py'),
                 '--prop', str(ROOT / 'tests' / 'valid-memsafety.prp'),
                 '--witness', str(witness), str(source)],
                capture_output=True, text=True, timeout=300)
            output = process.stdout + process.stderr
            # A use after free is an invalid dereference, not an invalid free.
            self.assertIn('MEMORY Incorrect(valid-deref)', output, output[-2000:])
            entry, = yaml.safe_load(witness.read_text())
        self.assertEqual(entry['entry_type'], 'violation_sequence')
        self.assertEqual(entry['metadata']['task']['specification'], 'CHECK( init(main()), LTL(G valid-deref) )')
        target, = entry['content'][0]['segment']
        self.assertEqual((target['waypoint']['type'], target['waypoint']['location']['line']), ('target', 5))

    def test_reach_error_target_prefers_cfl_reachable_then_earliest_site(self):
        def site(node_id, location, function='main'):
            node = mock.Mock()
            node.getId.return_value = node_id
            node.getSourceLoc.return_value = location
            node.getFun.return_value.getName.return_value = function
            return node

        early = site(1, '{"ln": 8, "cl": 5, "fl": "tmp.c"}')
        late = site(2, '{"ln": 20, "cl": 7, "fl": "tmp.c"}', 'check')
        results = [(True, late), (True, early), (False, site(3, '{"ln": 2, "cl": 3}')),
                   (True, site(4, '{"ln": 1}')), (True, None), (True, site(5, '{"ln": 99, "cl": 1}'))]
        self.assertEqual(violations.reach_error_segments(results, set(), 'program.c', max_line=50),
                         [[{'type': 'target', 'file_name': 'program.c', 'line': 8, 'column': 5,
                            'function': 'main'}]])
        self.assertEqual(violations.reach_error_segments(results, {2}, 'program.c', max_line=50),
                         [[{'type': 'target', 'file_name': 'program.c', 'line': 20, 'column': 7,
                            'function': 'check'}]])
        # Infeasible sites, sites without a column and appended code never become the target.
        self.assertIsNone(violations.reach_error_segments(results[2:], set(), 'program.c', max_line=50))

    @unittest.skipUnless(shutil.which('clang-21') and importlib.util.find_spec('pysvf'),
                         'clang-21 and pysvf are needed to run the analysis')
    def test_claimed_violation_writes_a_target_witness(self):
        program = (
            'extern void abort(void);\n'
            'extern void __assert_fail(const char *, const char *, unsigned int, const char *);\n'
            'void reach_error() { __assert_fail("0", "program.c", 3, "reach_error"); }\n'
            'extern int __VERIFIER_nondet_int(void);\n'
            'int main() {\n'
            '  int x = __VERIFIER_nondet_int();\n'
            '  if (x == 5) {\n'
            '    reach_error();\n'
            '  }\n'
            '  return 0;\n'
            '}\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            witness = Path(directory) / 'witness.yml'
            source.write_text(program)
            process = subprocess.run(
                [sys.executable, str(ROOT / 'svf_run.py'), '--claim-reach-violations',
                 '--prop', str(ROOT / 'tests' / 'unreach-call.prp'),
                 '--witness', str(witness), str(source)],
                capture_output=True, text=True, timeout=300)
            output = process.stdout + process.stderr
            self.assertIn('REACH Incorrect', output, output[-2000:])
            entry, = yaml.safe_load(witness.read_text())
        self.assertEqual(entry['entry_type'], 'violation_sequence')
        self.assertEqual(entry['content'], [{'segment': [{'waypoint': {
            'type': 'target', 'action': 'follow',
            'location': {'file_name': str(source), 'line': 8, 'column': 5, 'function': 'main'}}}]}])

    def test_malformed_violation_witness_raises_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'program.c'
            source.write_text('int main(void) { return 0; }\n')
            witness = Path(directory) / 'witness.yml'
            name = str(source)
            target = {'type': 'target', 'file_name': name, 'line': 1}
            step = {'type': 'assumption', 'constraint': 'x > 0', 'file_name': name, 'line': 1}
            malformed = {
                'no segments': [],
                'empty segment': [[], [target]],
                'last segment is not the target': [[step]],
                'target before the last segment': [[target], [target]],
                'follow before the end of a segment': [[step, target]],
                'segment ends with avoid': [[step | {'action': 'avoid'}], [target]],
                'target with a constraint': [[target | {'constraint': 'x > 0'}]],
                'assumption without a constraint': [[step | {'constraint': None}], [target]],
                'branching on a string': [[{'type': 'branching', 'constraint': 'yes',
                                            'file_name': name, 'line': 1}], [target]],
                'line below 1': [[target | {'line': 0}]],
                'file that is not an input': [[target | {'file_name': 'other.c'}]],
                'unknown type': [[step | {'type': 'loop'}], [target]],
            }
            for case, segments in malformed.items():
                with self.subTest(case):
                    with self.assertRaises(ValueError):
                        generate_witness.write_violation_witness(
                            segments, [name], 'G ! call(reach_error())', str(witness))
                    self.assertFalse(witness.exists())

    def test_wrapper_reports_missing_columns_without_starting_cpachecker(self):
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / 'witness.yml'
            witness.write_text(yaml.safe_dump([{'entry_type': 'invariant_set', 'content': [
                {'invariant': {'location': {'file_name': 'program.c', 'line': 1}}}]}]))
            with mock.patch.dict('os.environ', {'CPACHECKER_HOME': directory}):
                home = Path(directory)
                (home / 'bin').mkdir()
                (home / 'bin' / 'cpachecker').symlink_to('/bin/false')
                result = subprocess.run(
                    [str(ROOT / 'tests' / 'validate_witness.sh'), str(witness), 'program.c', 'prop.prp', '64'],
                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('explicit positive invariant line and column', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            witness.write_text(yaml.safe_dump([{'entry_type': 'invariant_set', 'content': [
                {'invariant': {'location': {'file_name': 'program.c', 'line': 1, 'column': 1}}}]}]))
            with mock.patch.dict('os.environ', {'CPACHECKER_HOME': directory}):
                result = subprocess.run(
                    [str(ROOT / 'tests' / 'validate_witness.sh'), str(witness), 'program.c', 'prop.prp', '64'],
                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('explicit invariant function name', result.stderr)
            self.assertNotIn('Traceback', result.stderr)


class TesterUnitTests(unittest.TestCase):
    def test_peak_memory_is_per_run_and_captured_by_poll(self):
        command = [sys.executable, "-c", "pass"]
        with (tester.MeasuredPopen(command) as polled,
              tester.MeasuredPopen(command) as waited):
            real_wait4 = tester.os.wait4
            rss_units_per_mib = 1024 ** 2 if sys.platform == "darwin" else 1024
            rss_by_pid = {polled.pid: 128 * rss_units_per_mib,
                          waited.pid: 12 * rss_units_per_mib}

            def wait4_with_controlled_rss(pid, flags):
                reaped_pid, status, usage = real_wait4(pid, flags)
                if reaped_pid:
                    # Keep real reaping and exit status; RSS can depend on the parent.
                    usage = SimpleNamespace(ru_maxrss=rss_by_pid[reaped_pid])
                return reaped_pid, status, usage

            with mock.patch.object(tester.os, "wait4", side_effect=wait4_with_controlled_rss) as wait4:
                deadline = time.monotonic() + 10
                while polled.poll() is None:
                    if time.monotonic() >= deadline:
                        self.fail("child did not exit while polling")
                    time.sleep(0.01)
                wait4.assert_called_with(polled.pid, tester.os.WNOHANG)
                self.assertEqual(polled.returncode, 0)
                self.assertEqual(waited.wait(timeout=10), 0)
                self.assertEqual(polled.peak_memory_mib, 128.0)
                self.assertEqual(waited.peak_memory_mib, 12.0)

    def make_task(self, identity, property_name="reach", data_model="LP64", expected=True):
        return tester.Task(
            identity, Path(f"/corpus/c/group/{identity}.yml"),
            f"c/group/{identity}.yml", (f"{identity}.c",),
            "../properties/unreach-call.prp", property_name, expected, data_model, None,
        )

    def test_score_matrix(self):
        self.assertEqual(tester.SCORE[(True, "true")], 2)
        self.assertEqual(tester.SCORE[(False, "false")], 1)
        self.assertEqual(tester.SCORE[(True, "false")], -16)
        self.assertEqual(tester.SCORE[(False, "true")], -32)

    def test_sampling_is_exact_deterministic_and_order_independent(self):
        tasks = [
            self.make_task(f"task-{index}", data_model="ILP32" if index % 2 else "LP64",
                           expected=index % 3 != 0)
            for index in range(101)
        ]
        first = tester.sample_tasks(tasks, 1, "seed")
        second = tester.sample_tasks(list(reversed(tasks)), 1, "seed")
        other_seed = tester.sample_tasks(tasks, 1, "other")
        self.assertEqual(len(first), 2)
        self.assertEqual([task.run_id for task in first], [task.run_id for task in second])
        self.assertNotEqual([task.run_id for task in first], [task.run_id for task in other_seed])

    def test_seed_affects_tied_stratum_allocation(self):
        tasks = [
            self.make_task("lp64-true", data_model="LP64", expected=True),
            self.make_task("lp64-false", data_model="LP64", expected=False),
            self.make_task("ilp32-true", data_model="ILP32", expected=True),
            self.make_task("ilp32-false", data_model="ILP32", expected=False),
        ]
        choices = {
            tester.sample_tasks(tasks, 1, str(seed))[0].stratum
            for seed in range(20)
        }
        self.assertGreater(len(choices), 1)

    def test_sample_count_is_exact_and_represents_every_property(self):
        tasks = [
            self.make_task(f"reach-{index}", "reach") for index in range(20)
        ] + [
            self.make_task(f"safety-{index}", "safety") for index in range(5)
        ] + [
            self.make_task(f"cleanup-{index}", "cleanup") for index in range(2)
        ]
        selected = tester.sample_tasks(tasks, None, "seed", count=7)
        self.assertEqual(len(selected), 7)
        self.assertEqual({task.property_name for task in selected}, {"reach", "safety", "cleanup"})

    def test_small_sample_count_selects_deterministic_property_subset(self):
        tasks = [
            self.make_task("reach", "reach"),
            self.make_task("safety", "safety"),
            self.make_task("cleanup", "cleanup"),
        ]
        first = tester.sample_tasks(tasks, None, "seed", count=2)
        second = tester.sample_tasks(list(reversed(tasks)), None, "seed", count=2)
        self.assertEqual([task.run_id for task in first], [task.run_id for task in second])
        self.assertEqual(len({task.property_name for task in first}), 2)

    def test_sample_count_larger_than_population_is_rejected(self):
        tasks = [self.make_task("only")]
        with self.assertRaisesRegex(ValueError, "exceeds population"):
            tester.sample_tasks(tasks, None, "seed", count=2)

    def test_sample_and_sample_count_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            tester.build_parser().parse_args([
                "/corpus", "/tool", "--reach", "--sample", "1%", "--sample-count", "5"
            ])

    def test_output_classification_requires_clean_exit(self):
        clean = tester.classify("REACH Correct\n", "", 0, False)
        crashed = tester.classify("REACH Correct\n", "traceback", 1, False)
        conflicting = tester.classify("REACH Correct\nREACH Incorrect\n", "", 0, False)
        self.assertEqual(clean[:2], ("true", "result"))
        self.assertEqual(crashed[:2], ("unknown", "tool_error"))
        self.assertEqual(crashed[4], "nonzero_exit")
        self.assertEqual(conflicting[4], "invalid_output")

    def test_sample_validation(self):
        self.assertEqual(tester.parse_sample("1%"), 1)
        self.assertEqual(tester.parse_sample("0.5"), 0.5)
        with self.assertRaises(Exception):
            tester.parse_sample("0%")

    def test_multi_input_task_is_reported_as_unsupported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            yaml_path = root / "task.yml"
            yaml_path.write_text("")
            task = tester.Task(
                "multi", yaml_path, "c/group/task.yml", ("one.c", "two.c"),
                "property.prp", "reach", True, "LP64", None)
            args = SimpleNamespace(svf_root=root, cpu_limit=1, wall_limit=1,
                                   memory_limit_mib=64)
            result = tester.run_task(task, args, root)
            self.assertEqual(result.classification, "unsupported")
            self.assertIsNone(result.peak_memory_mib)
            self.assertEqual(result.error_code, "MULTIPLE_INPUTS")
            self.assertIsNotNone(result.error_message)
            assert result.error_message is not None
            self.assertIn("declares 2", result.error_message)
            self.assertIn("svf_run.py", result.rerun_command)
            self.assertIn("one.c", result.rerun_command)

    def test_supported_properties_and_data_models_are_score_eligible(self):
        ilp32 = self.make_task("ilp32", data_model="ILP32")
        safety = self.make_task("safety", property_name="safety")
        cleanup = self.make_task("cleanup", property_name="cleanup")
        self.assertTrue(tester.score_eligible(ilp32))
        self.assertTrue(tester.score_eligible(safety))
        self.assertTrue(tester.score_eligible(cleanup))

    def categorised(self, task, category):
        return tester.Task(
            task.run_id, task.yaml_path, task.yaml_relative, task.input_files,
            task.property_file, task.property_name, task.expected, task.data_model,
            task.subproperty, category)

    def test_category_sampling_represents_each_leaf_when_possible(self):
        tasks = [
            self.categorised(self.make_task(f"a-{index}"), "C.unreach-call.A")
            for index in range(10)
        ] + [
            self.categorised(self.make_task(f"b-{index}"), "C.unreach-call.B")
            for index in range(10)
        ]
        selected = tester.sample_tasks(tasks, None, "seed", count=2)
        self.assertEqual({task.category for task in selected},
                         {"C.unreach-call.A", "C.unreach-call.B"})

    def test_classify_extracts_reported_subproperty(self):
        plain = tester.classify("REACH Correct\n", "", 0, False)
        tagged = tester.classify("MEMORY Incorrect(valid-deref)\n", "", 0, False)
        self.assertEqual(plain[0], "true")
        self.assertEqual(plain[6], "unreach-call")
        self.assertEqual(tagged[0], "false")
        self.assertEqual(tagged[6], "valid-deref")

    @mock.patch("tests.tester.subprocess.Popen")
    def test_false_answer_runs_configured_validator(self, run):
        task = self.categorised(self.make_task("arrays"), "C.unreach-call.Arrays")
        run.return_value.returncode = 0
        run.return_value.communicate.return_value = ("witness confirmed", "")
        args = SimpleNamespace(validation_results={},
                               validator_command="validate {witness} {input}",
                               validation_wall_limit=5)
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / "witness.graphml"
            witness.write_text("<graphml/>")
            validation = tester.validate_witness(
                task, "false", args, witness, ["input.c"], "property.prp")
        self.assertEqual(validation, "correct")
        run.assert_called_once()

    @mock.patch("tests.tester.subprocess.Popen")
    def test_true_answer_without_witness_requirement_skips_validator(self, run):
        task = self.categorised(self.make_task("arrays"), "C.unreach-call.Arrays")
        args = SimpleNamespace(validation_results={},
                               validator_command="validate {witness}",
                               validation_wall_limit=5)
        validation = tester.validate_witness(
            task, "true", args, Path("missing.graphml"), ["input.c"], "property.prp")
        self.assertEqual(validation, "not-required")
        run.assert_not_called()

    def test_normalized_score_weights_leaf_categories_equally(self):
        first = self.categorised(self.make_task("first"), "A")
        second = self.categorised(self.make_task("second", expected=False), "B")
        results = [
            SimpleNamespace(category="A", score=2, answer="true",
                            expected=True, classification="result"),
            SimpleNamespace(category="B", score=1, answer="false",
                            expected=False, classification="result"),
        ]
        summary = tester.summarize(results, 2, [first, second], 0)
        self.assertEqual(summary["normalized_score"], 3)

    def test_verdict_metrics_pool_counts_and_exclude_unfinished_runs(self):
        arrays = "C.unreach-call.Arrays"
        loops = "C.unreach-call.Loops"
        heap = "C.valid-memsafety.Heap"
        juliet = "C.valid-memsafety.Juliet"
        cases = [
            (arrays, "true", "result"),
            (arrays, "false", "result"),
            (arrays, "unknown", "timeout"),
            (loops, "true", "result"),
            (heap, "unknown", "unsupported"),
            (heap, "unknown", "unknown"),
            (juliet, None, None),  # Selected, but not completed.
        ]
        selected = [self.categorised(self.make_task(str(i)), category)
                    for i, (category, _, _) in enumerate(cases)]
        results = [SimpleNamespace(category=category, answer=answer, expected=True,
                                   classification=classification, score=0)
                   for category, answer, classification in cases if answer is not None]
        metrics = tester.summarize(results, len(selected), selected, 0,
                                   interrupted=True)["verdict_metrics"]
        self.assertEqual(metrics["overall"], {
            "completed": 6, "verdicts": 3, "correct": 2,
            "coverage_percent": 50.0, "accuracy_percent": 200 / 3,
        })
        self.assertEqual(metrics["by_meta_category"]["reachsafety"]["coverage_percent"], 75.0)
        self.assertEqual(metrics["by_meta_category"]["reachsafety"]["accuracy_percent"], 200 / 3)
        self.assertEqual(metrics["by_category"][arrays]["accuracy_percent"], 50.0)
        self.assertEqual(metrics["by_meta_category"]["memsafety"]["coverage_percent"], 0.0)
        self.assertIsNone(metrics["by_category"][heap]["accuracy_percent"])
        self.assertIsNone(metrics["by_category"][juliet]["coverage_percent"])
        self.assertIsNone(metrics["by_category"][juliet]["accuracy_percent"])

    @mock.patch("tests.tester.subprocess.Popen")
    def test_validator_checks_optional_witnesses_and_preserves_spaces(self, run):
        run.return_value.returncode = 0
        run.return_value.communicate.return_value = ("confirmed", "")
        args = SimpleNamespace(validator_command="validate {witness} {input} {property} {bits}")
        for category in (None, "C.unreach-call.Arrays"):
            task = self.categorised(self.make_task("safe"), category)
            with self.subTest(category=category), tempfile.TemporaryDirectory() as directory:
                witness = Path(directory) / "witness with spaces.yml"
                witness.write_text("[]")
                self.assertEqual(tester.validate_witness(
                    task, "true", args, witness, ["input with spaces.c"], "property.prp"), "correct")
                self.assertEqual(run.call_args.args[0], [
                    "validate", str(witness), "input with spaces.c", "property.prp", "64"])
                run.return_value.communicate.assert_called_with(timeout=300)
                self.assertIn("confirmed", witness.with_suffix(".validation.log").read_text())

    @mock.patch("tests.tester.os.killpg")
    @mock.patch("tests.tester.subprocess.Popen")
    def test_validator_timeout_kills_process_group(self, run, killpg):
        run.return_value.pid = 123
        run.return_value.returncode = 0
        run.return_value.communicate.side_effect = [
            subprocess.TimeoutExpired("validate", 90), ("", "")]
        args = SimpleNamespace(validator_command="validate {witness}")
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / "witness.yml"
            witness.write_text("[]")
            validation = tester.validate_witness(
                self.make_task("unsafe"), "false", args, witness, ["input.c"], "property.prp")
            self.assertEqual(validation, "unconfirmed")
            self.assertIn("timeout after 90s", witness.with_suffix(".validation.log").read_text())
        killpg.assert_called_once_with(123, tester.signal.SIGKILL)
        self.assertEqual(run.return_value.communicate.call_args_list[0], mock.call(timeout=90))

    def test_validator_defaults_to_cpachecker_when_installed(self):
        args = SimpleNamespace(no_validate=False, validator_command=None)
        command = tester.resolve_validator_command(args, {"CPACHECKER_HOME": "/opt/cpa"})
        self.assertEqual(command, tester.DEFAULT_VALIDATOR_COMMAND)

    def test_validator_is_none_without_cpachecker(self):
        args = SimpleNamespace(no_validate=False, validator_command=None)
        self.assertIsNone(tester.resolve_validator_command(args, {}))

    def test_explicit_validator_command_overrides_default(self):
        args = SimpleNamespace(no_validate=False, validator_command="other {witness}")
        command = tester.resolve_validator_command(args, {"CPACHECKER_HOME": "/opt/cpa"})
        self.assertEqual(command, "other {witness}")

    def test_no_validate_disables_default_validator(self):
        args = SimpleNamespace(no_validate=True, validator_command=None)
        self.assertIsNone(
            tester.resolve_validator_command(args, {"CPACHECKER_HOME": "/opt/cpa"}))

    def test_summary_reports_fraction_of_generated_witnesses(self):
        task = self.make_task("safe")
        results = [SimpleNamespace(
            category=None, property="reach", score=2, answer="true", expected=True, classification="result",
            witness_path=path, witness_validation=status)
            for path, status in (("one.yml", "correct"), ("two.yml", "unconfirmed"),
                                 (None, "not-required"))]
        summary = tester.summarize(results, 3, [task] * 3, 0)
        self.assertEqual(summary["witness_validation"], {
            "generated": 2, "confirmed": 1, "confirmation_fraction": 0.5,
        })


class TesterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.corpus = self.base / "corpus"
        self.group = self.corpus / "c" / "group"
        self.properties = self.corpus / "c" / "properties"
        self.tool = self.base / "tool"
        self.results = self.base / "results"
        self.group.mkdir(parents=True)
        self.properties.mkdir(parents=True)
        self.tool.mkdir()
        (self.properties / "unreach-call.prp").write_text(
            "CHECK( init(main()), LTL(G ! call(reach_error())) )\n")
        (self.tool / "svf_run.py").write_text(
            """import pathlib
import sys
import time

name = pathlib.Path(sys.argv[-1] if sys.argv[-1].endswith('.c') else sys.argv[1]).stem
if name == 'error':
    print('ERROR(AE)')
    print("AttributeError: AbstractState has no attribute 'getElementIndex'", file=sys.stderr)
    raise SystemExit(1)
if name == 'timeout':
    time.sleep(10)
answers = {
    'correct_true': 'REACH Correct',
    'correct_false': 'REACH Incorrect',
    'wrong_false': 'REACH Incorrect',
    'wrong_true': 'REACH Correct',
    'mem_match': 'MEMORY Incorrect(valid-deref)',
    'mem_mismatch': 'MEMORY Incorrect(valid-free)',
    'mem_missing': 'MEMORY Incorrect',
    'mem_unspecified': 'MEMORY Incorrect(valid-free)',
    'mem_missed': 'MEMORY Correct',
    'cleanup_match': 'CLEANUP Incorrect',
}
print(answers[name])
""")
        cases = [
            ("correct_true", True),
            ("correct_false", False),
            ("wrong_false", True),
            ("wrong_true", False),
            ("error", True),
        ]
        for name, expected in cases:
            (self.group / f"{name}.c").write_text("int main(void) { return 0; }\n")
            (self.group / f"{name}.yml").write_text(
                "format_version: '2.0'\n"
                f"input_files: '{name}.c'\n"
                "properties:\n"
                "  - property_file: ../properties/unreach-call.prp\n"
                f"    expected_verdict: {str(expected).lower()}\n"
                "options:\n"
                "  data_model: LP64\n")
        (self.corpus / "c" / "Alpha.set").write_text(
            "# exact and glob entries\n\n"
            "group/correct_*.yml\n"
            "group/correct_true.yml\n")
        (self.corpus / "c" / "Beta.set").write_text(
            "group/wrong_false.yml\n")

    def tearDown(self):
        self.temp.cleanup()

    def test_end_to_end_score_and_error_artifacts(self):
        csv_path = self.base / "results.csv"
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--results-dir", str(self.results), "--output", str(csv_path)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        summary = json.loads((self.results / "summary.json").read_text())
        records = [json.loads(line) for line in (self.results / "results.jsonl").read_text().splitlines()]
        self.assertEqual(summary["score"], -45)
        self.assertEqual(summary["maximum_selected_score"], 8)
        self.assertEqual(summary["counts"], {"correct": 2, "wrong": 2, "tool_error": 1})
        metrics = summary["verdict_metrics"]
        self.assertEqual(metrics["overall"], {
            "completed": 5, "verdicts": 4, "correct": 2,
            "coverage_percent": 80.0, "accuracy_percent": 50.0,
        })
        self.assertEqual(metrics["by_category"], {"reach": metrics["overall"]})
        self.assertEqual(metrics["by_meta_category"], {})
        self.assertIn("Overall: coverage 80.0% (4/5), accuracy 50.0% (2/4)", process.stdout)
        self.assertIn("reach: coverage 80.0% (4/5), accuracy 50.0% (2/4)", process.stdout)
        self.assertEqual(len(records), 5)
        for record in records:
            self.assertGreater(record["peak_memory_mib"], 0)
            self.assertIn("peak_memory_mib:", Path(record["log_path"]).read_text())
        self.assertIn("MiB peak RSS", process.stdout)
        with csv_path.open() as stream:
            csv_records = list(csv.DictReader(stream))
        self.assertEqual([float(record["peak_memory_mib"]) for record in csv_records],
                         [record["peak_memory_mib"] for record in records])
        error = next(record for record in records if record["classification"] == "tool_error")
        self.assertEqual(error["error_code"], "ERROR(AE)")
        self.assertIn("getElementIndex", error["error_message"])
        self.assertIn("getElementIndex", Path(error["log_path"]).read_text())

    def test_memory_subproperties_affect_score_and_accuracy(self):
        cases = {
            "mem_match": ("valid-deref", "valid-deref", "result", 1),
            "mem_mismatch": ("valid-deref", "valid-free", "wrong_subproperty", -16),
            "mem_missing": ("valid-deref", None, "wrong_subproperty", -16),
            "mem_unspecified": (None, "valid-free", "result", 1),
            "mem_missed": ("valid-deref", None, "result", -32),
            "cleanup_match": ("valid-memcleanup", "valid-memcleanup", "result", 1),
        }
        for name, (expected, _, _, _) in cases.items():
            prop = "valid-memcleanup" if name.startswith("cleanup") else "valid-memsafety"
            (self.properties / f"{prop}.prp").touch()
            (self.group / f"{name}.c").write_text("int main(void) { return 0; }\n")
            (self.group / f"{name}.yml").write_text(
                "format_version: '2.0'\n"
                f"input_files: '{name}.c'\n"
                "properties:\n"
                f"  - property_file: ../properties/{prop}.prp\n"
                "    expected_verdict: false\n"
                + (f"    subproperty: {expected}\n" if expected else "")
                + "options:\n  data_model: LP64\n")

        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--safety", "--cleanup", "--no-validate", "--results-dir", str(self.results)],
            text=True, capture_output=True,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        records = {Path(record["task_file"]).stem: record for record in map(
            json.loads, (self.results / "results.jsonl").read_text().splitlines())}
        self.assertEqual(records.keys(), cases.keys())
        for name, (expected, reported, classification, score) in cases.items():
            with self.subTest(name=name):
                record = records[name]
                self.assertEqual(record["answer"], "true" if name == "mem_missed" else "false")
                self.assertEqual(record["subproperty"], expected)
                self.assertEqual(record["reported_subproperty"], reported)
                self.assertEqual(record["classification"], classification)
                self.assertEqual(record["score"], score)
                if classification == "wrong_subproperty":
                    self.assertIn(f"expected memory subproperty {expected}, reported {reported or 'none'}",
                                  record["error_message"])

        summary = json.loads((self.results / "summary.json").read_text())
        self.assertEqual(summary["score"], -61)
        self.assertEqual(summary["counts"], {"correct": 3, "wrong": 3})
        self.assertEqual(summary["verdict_metrics"]["overall"]["accuracy_percent"], 50.0)
        self.assertEqual(summary["verdict_metrics"]["overall"]["coverage_percent"], 100.0)
        self.assertEqual(summary["correct_answers"]["not_required_false"], 3)
        self.assertEqual(process.stdout.count("WRONG_SUBPROPERTY"), 2)

    def test_dry_run_sampling_writes_replayable_manifest(self):
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--sample", "1%", "--seed", "stable", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = json.loads((self.results / "manifest.json").read_text())
        self.assertEqual(manifest["population"], 5)
        self.assertEqual(len(manifest["selected"]), 1)
        self.assertFalse((self.results / "results.jsonl").exists())

    def test_nonempty_results_directory_is_rejected(self):
        self.results.mkdir()
        (self.results / "old.jsonl").write_text("stale\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--dry-run", "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("results directory is not empty", process.stderr)

    def test_nested_tasks_are_discovered(self):
        nested = self.group / "nested"
        nested.mkdir()
        (nested / "nested.c").write_text("int main(void) { return 0; }\n")
        (nested / "nested.yml").write_text(
            "format_version: '2.0'\n"
            "input_files: 'nested.c'\n"
            "properties:\n"
            "  - property_file: ../../properties/unreach-call.prp\n"
            "    expected_verdict: true\n"
            "options:\n"
            "  data_model: LP64\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--specific", "nested.yml", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = json.loads((self.results / "manifest.json").read_text())
        self.assertEqual(manifest["population"], 1)
        self.assertEqual(manifest["selected"][0]["yaml_relative"], "c/group/nested/nested.yml")

    def test_auxiliary_yaml_without_task_schema_is_ignored(self):
        nested = self.group / "original" / "config"
        nested.mkdir(parents=True)
        (nested / "generator.yml").write_text("name: generator\ntasks: []\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--dry-run", "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = json.loads((self.results / "manifest.json").read_text())
        self.assertEqual(manifest["population"], 5)
        self.assertEqual(manifest["discovery_errors"], [])

    def test_set_files_select_union_and_deduplicate_tasks(self):
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--set", "Alpha", "--set", "Beta.set", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = json.loads((self.results / "manifest.json").read_text())
        self.assertEqual(manifest["population"], 3)
        self.assertEqual(manifest["set_selectors"], ["Alpha", "Beta.set"])
        self.assertEqual(manifest["set_yaml_count_before_deduplication"], 4)
        self.assertEqual(manifest["set_yaml_count"], 3)
        self.assertEqual(manifest["set_duplicate_count"], 1)
        self.assertEqual(
            [entry["path"] for entry in manifest["set_files"]],
            ["c/Alpha.set", "c/Beta.set"],
        )

    def test_set_selector_glob_resolves_multiple_sets(self):
        resolved = tester.resolve_set_files(self.corpus, ["*.set"])
        self.assertEqual([path.name for path in resolved], ["Alpha.set", "Beta.set"])

    def test_unmatched_set_entry_is_rejected_before_results_creation(self):
        (self.corpus / "c" / "Broken.set").write_text("group/missing-*.yml\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--set", "Broken", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("pattern matches nothing", process.stderr)
        self.assertFalse(self.results.exists())

    def test_witness_validation_set_is_explicitly_rejected(self):
        witness_set = self.corpus / "c" / "CorrectnessWitnesses.set"
        witness_set.write_text("group/correct_true.yml\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--set", "CorrectnessWitnesses", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("witness-validation set is not supported", process.stderr)
        self.assertFalse(self.results.exists())

    def test_set_selection_precedes_specific_filter(self):
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--set", "Alpha", "--specific", "correct_false", "--dry-run",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = json.loads((self.results / "manifest.json").read_text())
        self.assertEqual(manifest["population"], 1)
        self.assertEqual(manifest["selected"][0]["yaml_relative"], "c/group/correct_false.yml")

    def test_wall_timeout_is_classified_and_logged(self):
        (self.group / "timeout.c").write_text("int main(void) { return 0; }\n")
        (self.group / "timeout.yml").write_text(
            "format_version: '2.0'\n"
            "input_files: 'timeout.c'\n"
            "properties:\n"
            "  - property_file: ../properties/unreach-call.prp\n"
            "    expected_verdict: true\n")
        process = subprocess.run(
            [sys.executable, str(TESTER_PATH), str(self.corpus), str(self.tool),
             "--reach", "--specific", "timeout.yml", "--wall-limit", "1",
             "--results-dir", str(self.results)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        record = json.loads((self.results / "results.jsonl").read_text())
        self.assertEqual(record["classification"], "timeout")
        self.assertEqual(record["termination_reason"], "wall_timeout")
        self.assertEqual(record["score"], 0)
        self.assertGreater(record["peak_memory_mib"], 0)


if __name__ == "__main__":
    unittest.main()
