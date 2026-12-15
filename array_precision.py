"""Discharge SVF reachability sites in counted loops over local int arrays.

Summaries describe initialized index ranges, not the aggregate interval of an
array. Scalar induction variables and array indices are affine in the iteration
number. Clang supplies expression structure; SVF supplies the actual call
targets and the complete set of error sites that the proof must discharge.
"""

from dataclasses import dataclass
import operator
import re
from pathlib import Path

import pysvf

from invariants import parse_source_location, read_clang_ast


class Inconclusive(Exception):
    pass


def require(condition):
    if not condition:
        raise Inconclusive


def children(node):
    return node.get("inner", [])


def unwrap(node):
    while node["kind"] == "ParenExpr" or (
        node["kind"] == "ImplicitCastExpr"
        and node["castKind"] in {"LValueToRValue", "ArrayToPointerDecay", "FunctionToPointerDecay"}
    ):
        node, = children(node)
    return node


def reference(node, kind="VarDecl"):
    node = unwrap(node)
    require(node["kind"] == "DeclRefExpr" and node["referencedDecl"]["kind"] == kind)
    return node["referencedDecl"]


def statement_list(node):
    return children(node) if node["kind"] == "CompoundStmt" else [node]


def source_position(code, node):
    offset = node["range"]["begin"].get("offset")
    require(type(offset) is int and 0 <= offset < len(code))
    return code.count(b"\n", 0, offset) + 1, offset - code.rfind(b"\n", 0, offset)


class ReachSites:
    """Resolve source calls against the compiled ICFG and account for its error sites."""

    def __init__(self, pag, source, code):
        self.code = code
        self.calls = {}
        self.error_sites = set()
        self.error_callers = set()
        source_names = (source, Path(source).name)
        for node in pag.getICFG().getNodes():
            if not isinstance(node, pysvf.CallICFGNode):
                continue
            caller = node.getFun().getName() if node.getFun() else None
            if caller == "reach_error":
                continue  # reaching this function is already a violation
            callee = node.getCalledFunction()
            require(callee is not None)
            target = callee.getName()
            require(target != "__VERIFIER_error")
            if target == "reach_error":
                self.error_sites.add(node.getId())
                self.error_callers.add(caller)
            location = parse_source_location(node.getSourceLoc())
            # SVF can report either the compiler input path or its basename.
            if location and location.get("fl") in source_names:
                key = (caller, location.get("ln"), location.get("cl"), target)
                self.calls.setdefault(key, []).append(node.getId())
        require(self.error_sites)

    def resolve(self, call, caller):
        callee = reference(children(call)[0], "FunctionDecl")["name"]
        sites = self.calls[(caller, *source_position(self.code, call), callee)]
        require(len(sites) == 1)
        return callee, sites[0]


@dataclass(frozen=True)
class Affine:
    base: int
    step: int = 0

    def at(self, iteration):
        return self.base + self.step * iteration

    def bounds(self, count):
        last = self.at(count - 1)
        return min(self.base, last), max(self.base, last)

    def compose(self, index):
        return Affine(self.at(index.base), self.step * index.step)


@dataclass(frozen=True)
class Expression:
    operation: str
    args: tuple
    size: int = 1

    def compose(self, index):
        return Expression(self.operation, tuple(
            arg.compose(index) if isinstance(arg, (Affine, Expression)) else arg for arg in self.args
        ), self.size)


class ArrayProof:
    def __init__(self, sites, guards):
        self.sites = sites
        self.guards = guards
        self.proved_sites = set()
        self.scalars = {}
        self.sizes = {}
        self.arrays = {}
        self.fresh = 0
        self.loop_facts = []
        self.count = 1
        self.in_place = None

    def compare(self, operation, left, right):
        if left == right:
            return operation in ("==", "<=", ">=")
        if isinstance(left, Affine) and isinstance(right, Affine):
            difference = Affine(left.base - right.base, left.step - right.step)
            lo, hi = difference.bounds(self.count)
            return {"==": lo == hi == 0, "!=": lo > 0 or hi < 0, "<": hi < 0,
                    "<=": hi <= 0, ">": lo > 0, ">=": lo >= 0}[operation]
        return False

    def checked(self, value):
        lo, hi = value.bounds(self.count)
        require(-(1 << 31) <= lo <= hi < (1 << 31))
        return value

    def subscript(self, node):
        require(node["kind"] == "ArraySubscriptExpr" and node["type"]["qualType"] == "int")
        array, index = children(node)
        identifier = reference(array)["id"]
        index = self.value(index)
        require(isinstance(index, Affine))
        lo, hi = index.bounds(self.count)
        require(0 <= lo and hi < self.sizes[identifier])
        return identifier, index, lo, hi

    def value(self, node):
        node = unwrap(node)
        kind = node["kind"]
        require(node["type"]["qualType"] == "int")
        if kind == "IntegerLiteral":
            return self.checked(Affine(int(node["value"])))
        if kind == "DeclRefExpr":
            return self.scalars[reference(node)["id"]]
        if kind == "ArraySubscriptExpr":
            identifier, index, lo, hi = self.subscript(node)
            if self.in_place and identifier == self.in_place[0]:
                require(index == self.in_place[1])
            for start, end, value in reversed(self.arrays[identifier]):
                if hi < start or lo >= end:
                    continue
                require(start <= lo and hi < end)
                return value.compose(Affine(index.base - start, index.step))
        if kind == "CallExpr":
            callee, _ = self.sites.resolve(node, "main")
            require(len(children(node)) == 1 and callee == "__VERIFIER_nondet_int")
            self.fresh += 1
            return Expression("input", (self.fresh, Affine(0, int(self.count > 1))))
        if kind == "BinaryOperator" and node["opcode"] in {"+", "-", "*"}:
            left, right = map(self.value, children(node))
            op = node["opcode"]
            if isinstance(left, Affine) and isinstance(right, Affine):
                if op == "*":
                    require(not left.step or not right.step)
                    return self.checked(Affine(left.base * right.base, left.base * right.step + left.step * right.base))
                apply = operator.add if op == "+" else operator.sub
                return self.checked(Affine(apply(left.base, right.base), apply(left.step, right.step)))
            # Keep the expression, not a mathematical interval for machine arithmetic.
            size = 1 + getattr(left, "size", 1) + getattr(right, "size", 1)
            require(size <= 64)
            return Expression(op, (left, right), size)
        raise Inconclusive

    def declare(self, node):
        for declaration in children(node):
            require(declaration["kind"] == "VarDecl" and not declaration.get("storageClass"))
            identifier = declaration["id"]
            kind = declaration["type"]["qualType"]
            initial = children(declaration)
            require(not any(child["kind"].endswith("Attr") for child in initial))
            if array := re.fullmatch(r"int\[(\d+)\]", kind):
                require(not initial)
                self.sizes[identifier] = int(array[1])
                self.arrays[identifier] = []
            else:
                require(kind == "int")
                if initial:
                    value, = initial
                    self.scalars[identifier] = self.value(value)

    def assignment(self, node):
        require(node["kind"] == "BinaryOperator" and node["opcode"] == "=")
        return children(node)

    def scalar_assignment(self, target, value):
        declaration = reference(target)
        identifier = declaration["id"]
        require(declaration["type"]["qualType"] == "int" and identifier not in self.sizes)
        self.scalars[identifier] = value

    def check_guard(self, node):
        if node["kind"] == "IfStmt":
            condition, failure = children(node)
            sites = failure_sites(failure, "main", self.sites)
            negate = True
        else:
            callee, _ = self.sites.resolve(node, "main")
            sites = self.guards[callee]
            _, condition = children(node)
            negate = False
        condition = unwrap(condition)
        if condition["kind"] == "UnaryOperator" and condition["opcode"] == "!":
            condition = unwrap(children(condition)[0])
            negate = not negate
        require(condition["kind"] == "BinaryOperator" and condition["opcode"] in {"==", "!=", "<", "<=", ">", ">="})
        left, right = map(self.value, children(condition))
        operation = condition["opcode"]
        if negate:
            operation = {"==": "!=", "!=": "==", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}[operation]
        require(self.compare(operation, left, right))
        self.proved_sites.update(sites)

    def update(self, node):
        node = unwrap(node)
        if node["kind"] == "UnaryOperator" and node["opcode"] in {"++", "--"}:
            operand, = children(node)
            variable = reference(operand)
            require(variable["type"]["qualType"] == "int")
            return variable, 1 if node["opcode"] == "++" else -1
        if node["kind"] == "CompoundAssignOperator" and node["opcode"] in {"+=", "-="}:
            target, increment = children(node)
            op = node["opcode"][0]
        else:
            target, expression = self.assignment(node)
            expression = unwrap(expression)
            require(expression["kind"] == "BinaryOperator" and expression["opcode"] in {"+", "-"})
            operand, increment = children(expression)
            require(reference(operand)["id"] == reference(target)["id"])
            op = expression["opcode"]
        increment = unwrap(increment)
        variable = reference(target)
        require(variable["type"]["qualType"] == "int" and increment["kind"] == "IntegerLiteral")
        increment = self.value(increment).base
        return variable, increment if op == "+" else -increment

    def loop(self, node):
        has_init = False
        if node["kind"] == "ForStmt":
            init, condition_variable, guard, increment, body = children(node)
            require(not condition_variable)
            if init:
                has_init = True
                if init["kind"] == "DeclStmt":
                    require(all(child["type"]["qualType"] == "int" for child in children(init)))
                    self.declare(init)
                else:
                    target, value = self.assignment(init)
                    self.scalar_assignment(target, self.value(value))
            body = statement_list(body) + [increment]
        else:
            guard, body = children(node)
            body = statement_list(body)
        guard = unwrap(guard)
        require(guard["kind"] == "BinaryOperator" and guard["opcode"] in {"<", "<="})
        counter, bound = children(guard)
        variable = reference(counter)
        require(variable["type"]["qualType"] == "int")
        counter = variable["id"]
        limit = self.value(bound)
        require(isinstance(limit, Affine) and not limit.step)
        updates = {}
        end = len(body)
        while end:
            try:
                variable, step = self.update(body[end - 1])
            except Inconclusive:
                break
            identifier = variable["id"]
            require(identifier not in updates)
            updates[identifier] = (variable["name"], step)
            end -= 1
        require(counter in updates and updates[counter][1] > 0)
        require(not any(child["kind"] in {"ArraySubscriptExpr", "CallExpr"} or (
            child["kind"] == "DeclRefExpr" and child["referencedDecl"]["id"] in updates
        ) for child in walk(bound)))
        first = self.scalars[counter]
        require(isinstance(first, Affine) and not first.step)
        distance = limit.base + (guard["opcode"] == "<=") - first.base
        stride = updates[counter][1]
        iterations = max(0, (distance + stride - 1) // stride)
        if not iterations:
            return
        self.count = iterations + 1
        before = self.scalars.copy()
        terms = {}
        for identifier, (_, step) in updates.items():
            start = before[identifier]
            require(isinstance(start, Affine) and not start.step)
            terms[identifier] = self.checked(Affine(start.base, step))
        self.scalars.update(terms)
        self.count = iterations
        # A single contiguous write can be summarized, including in-place
        # elementwise updates. An in-place read at a different index may see a
        # previous iteration's write and is not covered by this summary.
        if end == 1 and body[0]["kind"] == "BinaryOperator":
            target, expression = self.assignment(body[0])
            identifier, index, lo, hi = self.subscript(target)
            require(index.step == 1 or iterations == 1)
            self.in_place = (identifier, index)
            try:
                value = self.value(expression)
            except Inconclusive:
                lo, value = self.recurrence(identifier, index, expression)
            self.in_place = None
            self.arrays[identifier].append((lo, hi + 1, value))
        else:
            for item in body[:end]:
                require(item["kind"] in {"CallExpr", "IfStmt"})
                self.check_guard(item)
        self.count = 1
        self.scalars.update((identifier, Affine(value.at(iterations))) for identifier, value in terms.items())

        if has_init:
            return  # the facts hold after the initializer, not before the for statement

        name, _ = updates[counter]
        final = terms[counter].at(iterations)
        facts = [f"({name} >= {first.base} && {name} <= {final})"]
        for identifier, (other, step) in updates.items():
            if identifier != counter and stride == 1:
                facts.append(f"((long long){other} == {terms[identifier].base}LL + "
                             f"({step}LL * ((long long){name} - {first.base}LL)))")
        self.loop_facts.append((node, " && ".join(facts)))

    def recurrence(self, identifier, index, expression):
        """Solve a[i] = a[i-1] +/- constant from the initialized base case."""
        expression = unwrap(expression)
        require(index.step == 1 and index.base > 0 and expression["kind"] == "BinaryOperator"
                and expression["opcode"] in {"+", "-"} and expression["type"]["qualType"] == "int")
        read, increment = map(unwrap, children(expression))
        require(increment["kind"] == "IntegerLiteral")
        source, previous, _, _ = self.subscript(read)
        require(source == identifier and previous == Affine(index.base - 1, 1))
        step = self.value(increment).base
        if expression["opcode"] == "-":
            step = -step
        for start, end, value in reversed(self.arrays[identifier]):
            if start <= previous.base < end:
                seed = value.compose(Affine(previous.base - start))
                require(isinstance(seed, Affine))
                # Include the unchanged seed, so the next loop can read the
                # entire initialized range using a single affine expression.
                self.checked(Affine(seed.base + step, step))
                return previous.base, Affine(seed.base, step)
        raise Inconclusive

    def statement(self, node):
        kind = node["kind"]
        if kind == "DeclStmt":
            self.declare(node)
        elif kind in ("ForStmt", "WhileStmt"):
            self.loop(node)
        elif kind in {"CallExpr", "IfStmt"}:
            self.check_guard(node)
        else:
            target, expression = self.assignment(node)
            target = unwrap(target)
            value = self.value(expression)
            if target["kind"] == "DeclRefExpr":
                self.scalar_assignment(target, value)
            else:
                identifier, _, lo, hi = self.subscript(target)
                self.arrays[identifier].append((lo, hi + 1, value))


def walk(node):
    yield node
    for child in children(node):
        if child:
            yield from walk(child)


def generated_nondet(node, body, input_size):
    require(node["loc"]["offset"] >= input_size and node["type"]["qualType"] in {"int ()", "int (void)"})
    declaration, result = children(body)
    require(declaration["kind"] == "DeclStmt" and result["kind"] == "ReturnStmt")
    local, = children(declaration)
    returned, = children(result)
    require(local["kind"] == "VarDecl" and local["type"]["qualType"] == "int"
            and not children(local) and not local.get("storageClass")
            and reference(returned)["id"] == local["id"])


def failure_sites(failure, caller, sites):
    require(all(node["kind"] in {"CompoundStmt", "LabelStmt", "CallExpr", "ImplicitCastExpr", "DeclRefExpr"}
                for node in walk(failure)))
    calls = []
    for node in walk(failure):
        if node["kind"] == "CallExpr":
            require(len(children(node)) == 1)
            calls.append(sites.resolve(node, caller))
    require([name for name, _ in calls] in (["reach_error"], ["reach_error", "abort"]))
    return {calls[0][1]}


def guard_sites(function, body, sites):
    param, = (child for child in children(function) if child["kind"] == "ParmVarDecl")
    require(param["type"]["qualType"] == "int")
    guard, = children(body)
    require(guard["kind"] == "IfStmt")
    condition, failure = children(guard)
    condition = unwrap(condition)
    require(condition["kind"] == "UnaryOperator" and condition["opcode"] == "!")
    operand, = children(condition)
    require(reference(operand, "ParmVarDecl")["id"] == param["id"])
    return failure_sites(failure, function["name"], sites)


def main_body(tree, input_size, sites):
    definitions = {}
    for node in children(tree):
        require(node["kind"] in {"FunctionDecl", "TypedefDecl", "RecordDecl", "EnumDecl", "StaticAssertDecl"})
        if node["kind"] == "FunctionDecl":
            # An attribute on a definition can change entry, calls or return
            # semantics. Accept only plain function definitions in this proof.
            if any(child["kind"] == "CompoundStmt" for child in children(node)):
                require(not any(child["kind"].endswith("Attr") for child in children(node)))
            require(not any(child["kind"] in {"AliasAttr", "AsmLabelAttr", "IFuncAttr"}
                            for child in children(node)))
            for child in children(node):
                if child["kind"] == "CompoundStmt":
                    if node["name"] == "__VERIFIER_nondet_int":
                        generated_nondet(node, child, input_size)
                        continue
                    require(node["name"] not in definitions)
                    definitions[node["name"]] = (node, child)
    guards = {}
    for name, (function, body) in definitions.items():
        if name in {"main", "reach_error"}:
            continue
        require(name in sites.error_callers)
        guards[name] = guard_sites(function, body, sites)
    main, body = definitions["main"]
    require(not any(child["kind"] == "ParmVarDecl" for child in children(main)))
    require(main["type"]["qualType"] in {"int ()", "int (void)"})
    names = [child["name"] for child in walk(body) if child["kind"] == "VarDecl"]
    require(len(names) == len(set(names)))
    return children(body), guards


def refine_arrays(pag, filename, working_source, input_size, bits):
    """Return proven loop invariants, or None if this fragment cannot prove safety."""
    try:
        tree, code = read_clang_ast(working_source, (f"-m{bits}",))
        sites = ReachSites(pag, working_source, code)
        body, guards = main_body(tree, input_size, sites)
        proof = ArrayProof(sites, guards)
        for index, statement in enumerate(body):
            if statement["kind"] == "ReturnStmt":
                require(index == len(body) - 1)
                value, = children(statement)
                proof.value(value)
            else:
                proof.statement(statement)
        require(proof.sizes and proof.proved_sites == sites.error_sites)
        facts = []
        for loop, fact in proof.loop_facts:
            begin = loop["range"]["begin"]
            offset = begin.get("offset")
            if type(offset) is int and 0 <= offset < input_size and not begin.get("includedFrom"):
                line = code.count(b"\n", 0, offset) + 1
                column = len(code[code.rfind(b"\n", 0, offset) + 1:offset].decode("utf-8")) + 1
                facts.append(dict(type="loop_invariant", file_name=filename, function="main",
                                  value=fact, line=line, column=column))
        return facts
    except (Inconclusive, KeyError, ValueError, OSError, RecursionError):
        return None
