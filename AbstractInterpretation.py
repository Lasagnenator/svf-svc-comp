from abc import abstractmethod

from pysvf import ICFG, ICFGNode
from typing import List, Dict, Set, Optional
import pysvf
import re
import faulthandler
faulthandler.enable()
from util import *
import pysvf
from pysvf import IntervalValue, AddressValue, AbstractValue, AbstractState
import sys
from pysvf.enums import CopyKind, OpCode, Predicate
from shared_aux_maps import SharedAuxMap
from shared_post_states import SharedPostTrace

from enum import Enum

class AllocationCount(Enum):
    ZERO = 0
    ONE = 1
    MANY = 2

class Lifetime(Enum):
    ALLOCATED = 1
    MAY_FREED = 2
    FREED = 3

class PointerInit(Enum):
    """Initialization state for pointer SSA values and pointer-typed cells."""
    INITIALIZED = 1
    MAYBE_INITIALIZED = 2
    UNINITIALIZED = 3

class UnknownException(Exception):
    def __init__(self, msg: str):
        super().__init__(msg)
        self.msg = msg

    def __str__(self) -> str:
        return self.msg

class AnalysisIncomplete(Exception):
    """The verdict can only be Unknown, so the analysis stops early."""

class WTOCycleDepth:
    def __init__(self):
        self._heads: List[ICFGNode] = []

    def add(self, head: ICFGNode):
        self._heads.append(head)

    def __iter__(self):
        return iter(self._heads)

    def __str__(self):
        return f"{self._heads}"

    def __repr__(self):
        return f"{self._heads}"

    def compare(self, other: 'WTOCycleDepth') -> int:
        # A depth is ordered before its descendants, but sibling depths are incomparable.
        for this_head, other_head in zip(self._heads, other._heads):
            if this_head != other_head:
                return 2
        if len(self._heads) < len(other._heads):
            return -1
        if len(self._heads) > len(other._heads):
            return 1
        return 0

    def __lt__(self, other):
        return self.compare(other) == -1

    def __le__(self, other):
        return self.compare(other) <= 0

    def __eq__(self, other):
        if not isinstance(other, WTOCycleDepth):
            return NotImplemented
        return self.compare(other) == 0

    def __ge__(self, other):
        return self.compare(other) in (0, 1)

    def __gt__(self, other):
        return self.compare(other) == 1



class ICFGWTOComp:
    def __init__(self, node: ICFGNode):
        self.node = node


    def getICFGNode(self) -> ICFGNode:
        return self.node

    @abstractmethod
    def accept(self, visitor):
        pass


class ICFGWTONode(ICFGWTOComp):
    def __init__(self, node: ICFGNode):
        self.node = node

    def accept(self, visitor):
        visitor.visitNode(self)


class ICFGWTOCycle(ICFGWTOComp):
    def __init__(self, head: ICFGWTONode, components: List[ICFGWTOComp]):
        self.head = head
        self.components = components

    def accept(self, visitor):
        visitor.visit(self)


class ICFGWTO:

    class WTOCycleDepthBuilder:
        def __init__(self, node_to_wto_cycle_depth):
            self.wto_cycle_depth = WTOCycleDepth()
            self.node_to_wto_cycle_depth = node_to_wto_cycle_depth

        def visit(self, cycle: ICFGWTOCycle):
            head = cycle.head.getICFGNode()
            previous_cycle_depth = self.wto_cycle_depth
            self.node_to_wto_cycle_depth[head] = self.wto_cycle_depth
            self.wto_cycle_depth = WTOCycleDepth()
            self.wto_cycle_depth.add(head)
            for component in cycle.components:
                component.accept(self)
            self.wto_cycle_depth = previous_cycle_depth

        def visitNode(self, node: ICFGWTONode):
            self.node_to_wto_cycle_depth[node.getICFGNode()] = self.wto_cycle_depth


    def __init__(self, graph: ICFG, entry: ICFGNode):
        self.graph = graph
        self.entry = entry
        self.components: List[ICFGWTOComp] = []
        self.all_components : Set[ICFGWTOComp] = set()
        self.head_ref_to_cycle: Dict[ICFGNode, ICFGWTOCycle] = {}
        self.node_to_depth: Dict[ICFGNode, int] = {}

        self._num = 0
        self._CDN: Dict[ICFGNode, int] = {}
        self._stack: List[ICFGNode] = []

    def init(self):
        self.visit(self.entry, self.components)
        self._CDN.clear()
        self._stack.clear()
        self.build_node_to_depth()


    def component(self, node: ICFGNode) -> ICFGWTOCycle:
        partition = []
        for succ in self.get_successors(node):
            if self._CDN.get(succ, 0) == 0:
                self.visit(succ, partition)
        head = ICFGWTONode(node)
        ptr = ICFGWTOCycle(head, partition)
        self.head_ref_to_cycle[node] = ptr
        return ptr


    def visit(self, node: ICFGNode, components: List[ICFGWTOComp]):
        frames = []

        def enter(n, output):
            self._stack.append(n)
            self._num += 1
            self._CDN[n] = self._num
            frames.append({
                "node": n,
                "components": output,
                "head": self._num,
                "loop": False,
                "successors": self.get_successors(n),
                "index": 0,
                "phase": "visit"
            })
        def update_head(frame, value):
            if value <= frame["head"]:
                frame["head"] = value
                frame["loop"] = True

        enter(node, components)

        while frames:
            frame = frames[-1]
            current = frame["node"]

            if frame["phase"] == "visit":
                if frame["index"] < len(frame["successors"]):
                    succ = frame["successors"][frame["index"]]
                    frame["index"] += 1

                    succ_dfn = self._CDN.get(succ, 0)
                    if succ_dfn == 0:
                        enter(succ, frame["components"])
                    else:
                        update_head(frame, succ_dfn)

                    continue
                if frame["head"] == self._CDN[current]:
                    self._CDN[current] = 0x7fffffff
                    element = self._stack.pop()

                    if frame["loop"]:
                        while element != current:
                            self._CDN[element] = 0
                            element = self._stack.pop()
                        frame["phase"] = "component"
                        frame["partition"] = []
                        frame["successors"] = self.get_successors(current)
                        frame["index"] = 0
                        continue
                    else:
                        frame["components"].insert(
                            0, ICFGWTONode(current)
                        )

            elif frame["phase"] == "component":
                if frame["index"] < len(frame["successors"]):
                    succ = frame["successors"][frame["index"]]
                    frame["index"] += 1

                    if self._CDN.get(succ, 0) == 0:
                        enter(succ, frame["partition"])

                    continue
                cycle = ICFGWTOCycle(
                    ICFGWTONode(current),
                    frame["partition"]
                )

                self.head_ref_to_cycle[current] = cycle
                frame["components"].insert(0, cycle)
            completed = frames.pop()

            if frames:
                parent = frames[-1]
                if parent["phase"] == "visit":
                    update_head(parent, completed["head"])

            else:
                return completed["head"]

    def get_successors(self, node: ICFGNode) -> List[ICFGNode]:
        successors = []
        if isinstance(node, pysvf.CallICFGNode):
            return [node.getRetICFGNode()]
        else:
            for e in node.getOutEdges():
                if not e.isIntraCFGEdge() or node.getFun() != e.getDstNode().getFun():
                    continue
                else:
                    successors.append(e.getDstNode())
        return successors


    def build_node_to_depth(self):
        builder = self.WTOCycleDepthBuilder(self.node_to_depth)
        for component in self.components:
            component.accept(builder)


    def __str__(self):
        return f"ICFGWTO: {self.components}"



class AbstractExecutionHelper:
    """
    A helper class for abstract execution, providing functionality for bug reporting,
    managing GEP object offsets, and other utilities.
    """

    def __init__(self, svfir: pysvf.SVFIR, ae_manager: pysvf.AbstractInterpretation):
        """
        Initialize member variables.
        """
        # Map a GEP objVar to its offset from the base address
        # Example: alloca [i32*10] x; lhs = gep x, 3
        # gep_obj_offset_from_base[lhs] = [12, 12]
        self.gep_obj_offset_from_base = {}

        # Map to store exception information for each ICFGNode
        self.node_to_bug_info = {}
        self.svfir = svfir
        self.ae_manager = ae_manager

        self.bug_reports = {
            "Buffer Overflow": [],
            "Null Pointer Dereference": [],
            "Invalid Pointer Dereference": [],
            "Use After Free": [],
            "Double Free": [],
            "Memory Leak": [],
            "Bad Free": []
        }

    def _register_bug(self, category: str, node, msg: str):
        """Internal helper to ensure all bugs are recorded consistently."""
        self.node_to_bug_info[node] = msg
        self.bug_reports[category].append((node, msg))

    def reportBufOverflow(self, node, msg):
        self._register_bug("Buffer Overflow", node, msg)

    def reportNullDereference(self, node, msg):
        self._register_bug("Null Pointer Dereference", node, msg)

    def reportInvalidDereference(self, node, msg):
        self._register_bug("Invalid Pointer Dereference", node, msg)

    def reportUseAfterFree(self, node, msg):
        self._register_bug("Use After Free", node, msg)

    def reportDoubleFree(self, node, msg):
        self._register_bug("Double Free", node, msg)

    def reportMemoryLeak(self, node, msg):
        self._register_bug("Memory Leak", node, msg)

    def reportBadFree(self, node, msg):
        self._register_bug("Bad Free", node, msg)

    def printReport(self):

        total_bugs = len(self.node_to_bug_info)
        if total_bugs == 0:
            log("No memory safety violations detected. Program is safe!", category=Log.MEMORY)
            log("=======================================================\n", category=Log.MEMORY)
            return

        log(f"Total Memory Safety Violations Found: {total_bugs}\n", category=Log.MEMORY)

        for category, reports in self.bug_reports.items():
            if len(reports) > 0:
                log(f"###################### {category} ({len(reports)} found) ######################", category=Log.MEMORY)
                log("---------------------------------------------", category=Log.MEMORY)
                for node, msg in reports:
                    log(f"{node}: {msg}", category=Log.MEMORY)
                    log("---------------------------------------------", category=Log.MEMORY)
                log("", category=Log.MEMORY)


    def updateGepObjOffsetFromBase(self, abstractState: pysvf.AbstractState, gepAddrs: pysvf.AddressValue, objAddrs: pysvf.AddressValue, offset: pysvf.IntervalValue):
        """
        Update the GEP object offset from the base address.

        :param gepAddrs: List of GEP address values.
        :param objAddrs: List of object address values.
        :param offset: IntervalValue representing the offset.
        """
        for obj_addr in objAddrs:
            obj_id = abstractState.getIDFromAddr(obj_addr)
            obj = self.svfir.getGNode(obj_id)
            if isinstance(obj, pysvf.BaseObjVar):
                for gep_addr in gepAddrs:
                    gep_obj = abstractState.getIDFromAddr(gep_addr)
                    gep_obj_var = self.svfir.getGNode(gep_obj)
                    self.addToGepObjOffsetFromBase(gep_obj_var, offset)
            elif isinstance(obj, pysvf.GepObjVar):
                obj_var = obj
                for gep_addr in gepAddrs:
                    gep_obj = abstractState.getIDFromAddr(gep_addr)
                    gep_obj_var = self.svfir.getGNode(gep_obj)
                    if self.hasGepObjOffsetFromBase(obj_var):
                        obj_offset_from_base = self.getGepObjOffsetFromBase(obj_var)
                        # Ensure gep_obj_var has not been written before
                        if not self.hasGepObjOffsetFromBase(gep_obj_var):
                            self.addToGepObjOffsetFromBase(gep_obj_var, obj_offset_from_base + offset)
                    else:
                        raise AssertionError("gepRhsObjVar has no gepObjOffsetFromBase")


    @staticmethod
    def _getBufferObjectId(state: AbstractState, pointer: pysvf.SVFVar) -> Optional[int]:
        value = state.getVar(pointer.getId())
        if not value.isAddr() or len(value.getAddrs()) != 1:
            return None
        addr = next(iter(value.getAddrs()))
        if addr == 0 or state.isNullMem(addr) or state.isBlackHoleObjAddr(addr):
            return None
        return state.getIDFromAddr(addr)

    @staticmethod
    def _getBufferElementType(buffer_type: Optional[pysvf.SVFType]) -> Optional[pysvf.SVFType]:
        if buffer_type is not None and buffer_type.isArrayTy():
            buffer_type = buffer_type.asArrayType().getTypeOfElement()
        return buffer_type if buffer_type is not None and buffer_type.isSingleValueTy() else None

    def handleMemcpy(self, abstractState: pysvf.AbstractState, dst: pysvf.SVFVar,
                     src: pysvf.SVFVar, len: pysvf.IntervalValue, start_idx: int, node):
        """
        Handle a memcpy operation in the abstract state.
        """
        dstId = dst.getId()
        srcId = src.getId()
        # A GEP index selects a field, not necessarily a byte. Only copy
        # fields when both buffers have a known, matching element width.
        widths = []
        for pointer in (src, dst):
            if not isinstance(pointer, pysvf.ValVar):
                return
            buffer_type = pointer.getType()
            if buffer_type.isPointerTy():
                obj_id = self._getBufferObjectId(abstractState, pointer)
                if obj_id is None:
                    return
                buffer_type = self.svfir.getBaseObject(obj_id).getType()
            elem_type = self._getBufferElementType(buffer_type)
            if elem_type is None:
                return
            widths.append(elem_type.getByteSize())
        elemSize = widths[0]
        if not elemSize or elemSize != widths[1] or start_idx % elemSize:
            return
        start_idx //= elemSize
        size = len.lb().getNumeral()
        range_val = size // elemSize
        if abstractState.inVarToAddrsTable(dstId) and abstractState.inVarToAddrsTable(srcId):
            self.ae_manager.updateAbsState(node, abstractState)
            for index in range(range_val):
                expr_src = self.ae_manager.getGepObjAddrs(node, src, pysvf.IntervalValue(index))
                expr_dst = self.ae_manager.getGepObjAddrs(node, dst, pysvf.IntervalValue(index + start_idx))
                for addr_src in expr_src:
                    for addr_dst in expr_dst:
                        objId = abstractState.getIDFromAddr(addr_src)
                        if objId in abstractState.getLocToVal():
                            lhs = abstractState.load(addr_src)
                            abstractState.store(addr_dst, lhs)


    def getStrlen(self, abstractState, strValue, node):
        """
        Calculate the length of a string in the abstract state.

        :param abstractState: The abstract state containing variable information.
        :param strValue: The SVF variable representing the string.
        :return: An IntervalValue representing the string length.
        """
        unknown = pysvf.IntervalValue(0, pysvf.Options.max_field_limit())
        obj_id = self._getBufferObjectId(abstractState, strValue)
        if obj_id is None:
            return unknown

        base = self.svfir.getBaseObject(obj_id)
        elem_type = self._getBufferElementType(base.getType())
        if (elem_type is None or not elem_type.isIntegerType() or elem_type.getByteSize() != 1
                or not base.isConstantByteSize()):
            return unknown

        obj = self.svfir.getGNode(obj_id)
        start = obj.getConstantFieldIdx() if isinstance(obj, pysvf.GepObjVar) else 0
        end = min(base.getByteSizeOfObj(), base.getMaxFieldOffsetLimit())
        self.ae_manager.updateAbsState(node, abstractState)
        zero = pysvf.BoundedInt(0)
        for index in range(end - start):
            addrs = self.ae_manager.getGepObjAddrs(node, strValue, pysvf.IntervalValue(index))
            if len(addrs) != 1:
                break
            val = abstractState.load(next(iter(addrs)))
            if not val.isInterval():
                break
            char = val.getInterval()
            if char.is_zero():
                return pysvf.IntervalValue(index)
            if char.isBottom() or char.lb() <= zero <= char.ub():
                break
        return unknown

    def addToGepObjOffsetFromBase(self, obj, offset):
        """
        Add a GEP object variable and its offset from the base address.

        :param obj: The GEP object variable.
        :param offset: The offset as an IntervalValue.
        """
        self.gep_obj_offset_from_base[obj] = offset

    def hasGepObjOffsetFromBase(self, obj):
        """
        Check if a GEP object variable has an offset from the base address.

        :param obj: The GEP object variable.
        :return: True if the offset exists, False otherwise.
        """
        return obj in self.gep_obj_offset_from_base

    def getGepObjOffsetFromBase(self, obj):
        """
        Get the offset of a GEP object variable from the base address.

        :param obj: The GEP object variable.
        :return: The offset as an IntervalValue.
        :raises AssertionError: If the object is not found.
        """
        if obj not in self.gep_obj_offset_from_base:
            raise AssertionError(f"Object {obj} not found in gep_obj_offset_from_base")
        else:
            return self.gep_obj_offset_from_base[obj]


class AbstractExecution:
    def __init__(self, pag: pysvf.SVFIR):
        self.svfir = pag
        self.icfg = pag.getICFG()
        self.call_site_stack = []
        self.func_to_wto = {}
        self.recursive_funs = set()
        self.pre_abs_trace = {}
        self.post_abs_trace = SharedPostTrace(self._can_pack_post_state)
        self.retired_post_nodes = set()
        self.ae_manager = pysvf.AbstractInterpretation.getAEInstance()
        self.buf_overflow_helper = AbstractExecutionHelper(self.svfir, self.ae_manager)
        self.assert_points = set()
        self.integer_cmp_moduli = {}
        self.integer_cast_moduli = {}
        self.widen_delay = 3
        self.addressMask = 0x7f000000
        self.flippedAddressMask = (self.addressMask^0xffffffff)


        #mem safety stuff
        #this is used to map allocated memory to its state, ALLOCATED, and FREED
        self.node_to_alloc_state = {}

        # Lifetime abstract state before/after each ICFG node.
        # node -> {base_obj_id: Lifetime}. This refines SVF's native
        # freed-address set, which becomes a coarse may-be-dead set after joins.
        self.pre_lifetime_trace = {}
        self.post_lifetime_trace = {}

        # Stack objects owned by each function, loop
        # SVF exposes the ownership, but
        # the Python analysis must expire those objects at function exit.
        self.function_to_stack_obj_ids = {}
        self.loop_stack_objects = {}
        self.scope_exit_objects = {}

        # Pointer offsets share immutable entries between node states.
        # This is because the current SVF architecture collapsed the array
        # So arry[10]; p = &array[2] and q = &p[3] will cause p, q and array to be the same Object ID
        # Cannot make p an ObjectID array + offset because it may cause address collision
        self.pre_ptr_offset_trace = {}   # node -> SharedAuxMap of AbstractValue offsets
        self.post_ptr_offset_trace = {}  # node -> {var_id: IntervalValue}

        # Track the byte extent of stores only for programs that can havoc memory.
        try:
            self.svfir.getFunObjVar("__VERIFIER_nondet_memory")
        except RuntimeError:
            self.nondet_cell_ranges = None
        else:
            self.nondet_cell_ranges = {}

        # Pointer initialization is deliberately separate from AbstractValue.
        # A top interval can mean analysis imprecision; it must not be confused
        # with a load from a pointer slot that has no reaching store.
        # Positive keys are SSA variable IDs; negative keys are memory-object IDs.
        self.pre_pointer_init_trace = {}
        self.post_pointer_init_trace = {}

        # Allocation abstract state before/after each ICFG node
        self.pre_alloc_count_trace = {}
        self.post_alloc_count_trace = {}

        # Allocation abstract state before/after each ICFG node
        self.pre_alloc_count_trace = {}
        self.post_alloc_count_trace = {}

        # Dynamic byte size intervals for heap and variable-length stack objects: base_obj_id -> IntervalValue
        # Joined over every allocation seen, so it over-approximates each state's size.
        self.alloc_size_trace: Dict[int, pysvf.IntervalValue] = {}

        # Checks reached while a loop is still being widened see an unstable state.
        # They are queued here and replayed once the outermost loop has stabilised.
        # key -> (check function, args)
        self._in_widening_phase = False
        self.deferred_checks = {}

        # For calls whose body is skipped, analogous to skipped_states
        self.skipped_lifetime_states = {}
        self.skipped_pointer_init_states = {}

        ###SVF SV-COMP-ADDITION
        # storing results here for now, feel free to replace or update how we store it
        self.results = {}
        self.results["reach"] = []
        self.results["bufferoverflow"] = []

        # Stores dropped paths
        self.results["incomplete"] = []
        # Stores possible (unproven) memory errors
        self.results["memory_gaps"] = []
        # Possible memory errors in global initialisers, kept apart so reachability can ignore them
        self.results["global_memory_gaps"] = []
        # Set by svf_run for memory properties, where any gap already means Unknown
        self.stop_on_gap = False
        # Functions actually entered
        self.visited = set()
        # Nodes handleICFGNode visited and proved infeasible.
        self.infeasible_nodes = set()
        # (node, result var) of comparisons we had no model for; deduped
        self.unmodelled_cmps = set()
        # Nodes that reached the merge with no predecessor state.
        self.orphan_nodes = set()
        # Stores unreachable nodes -> nodes proven dead
        self.unreachable_nodes = set()
        # Ret node -> state carried over from its call node when the function body is not analysed.
        self.skipped_states = {}

        self.results["memoryleak"] = []
        self.results["nulldereference"] = []
        self.results["useafterfree"] = []
        self.results["doublefree"] = []
        self.results["badfree"] = []
        self.results["invaliddereference"] = []

        self.threshold_widening = False

    """
    Initialize the WTO (Weak topological order) for each function.
    """
    def initWto(self):
        callgraphScc = pysvf.getCallGraphSCC()
        for node in self.svfir.getCallGraph().getNodes():
            if callgraphScc.isInCycle(node.getId()):
                self.recursive_funs.add(node.getFunction())
            fun = node.getFunction()
            assert isinstance(fun, pysvf.FunObjVar)
            if fun.isDeclaration():
                continue
            wto = ICFGWTO(self.icfg, self.icfg.getFunEntryICFGNode(fun))
            wto.init()
            self.func_to_wto[fun] = wto

        # Build mapping from cycle head nodes to their corresponding cycles
        self.cycle_head_to_cycle = {}

        #Recursively extract ALL cycles, including nested inner loops
        def extract_cycles(components):
            for comp in components:
                if isinstance(comp, ICFGWTOCycle):
                    self.cycle_head_to_cycle[comp.head.node] = comp
                    extract_cycles(comp.components)

        for fun, wto in self.func_to_wto.items():
            extract_cycles(wto.components)


    """
    Placeholder for additional documentation or functionality.
    """
    def getVirtualMemAddress(self, idx: int) -> int:
        return self.addressMask + idx

    def addNativeFreedObject(self, abstract_state, base_obj):
        """Add an object's base address to SVF's coarse may-be-dead set."""
        if base_obj is None:
            return
        address = self.getVirtualMemAddress(base_obj.getId())
        abstract_state.addToFreedAddrs(address)
        self.post_abs_trace.freed_candidates.add(address)

    def nativeObjectMayBeDead(self, abstract_state, addr, base_obj) -> bool:
        """Query both an exact address and its base in SVF's native set."""
        if abstract_state.isFreedMem(addr):
            return True
        return abstract_state.isFreedMem(
            self.getVirtualMemAddress(base_obj.getId())
        )

    def getBaseObjectFromAddress(self, abstract_state, addr):
        """Resolve a base object, including addresses already marked freed.

        SVF may map a freed virtual address to a sentinel ID. The virtual
        address still encodes the original object ID in its low bits.
        """
        obj_id = abstract_state.getIDFromAddr(addr)
        base_obj = self.svfir.getBaseObject(obj_id)
        if base_obj is not None and (base_obj.isHeap() or base_obj.isStack()):
            return base_obj

        encoded_obj_id = int(addr) & self.flippedAddressMask
        encoded_base = self.svfir.getBaseObject(encoded_obj_id)
        if encoded_base is not None:
            return encoded_base
        return base_obj

    def expireStackObjectsAtFunctionExit(self, exit_node):
        """End the lifetime of stack objects owned by the exiting function."""
        function = exit_node.getFun()
        abstract_state = self.post_abs_trace[exit_node]
        lifetime_state = self.post_lifetime_trace[exit_node]

        for obj_id in self.function_to_stack_obj_ids.get(function, set()):
            base_obj = self.svfir.getBaseObject(obj_id)
            if base_obj is None:
                continue
            lifetime_state[obj_id] = Lifetime.FREED
            self.addNativeFreedObject(abstract_state, base_obj)

    @staticmethod
    def getSourceLine(node):
        if node is None:
            return None

        loc_str = str(node.getSourceLoc())
        if not loc_str:
            return None

        try:
            #sample input: { "ln": 21, "cl": 6, "fl": "/tmp/tmpbvra0hxa.c" }
            value_str = loc_str.split(':')[1].split(',')[0].strip()
            return int(value_str)
        except (IndexError, ValueError, AttributeError):
            return None

    def collectCycleNodes(self, cycle):
        """Collect the ICFG nodes in a WTO cycle, including nested cycles."""
        nodes = {cycle.head.node}

        for component in cycle.components:
            if isinstance(component, ICFGWTONode):
                nodes.add(component.node)
            elif isinstance(component, ICFGWTOCycle):
                nodes.update(self.collectCycleNodes(component))

        return nodes

    def registerLoopStackObjects(self, cycle):
        """Associate loop-local stack objects with edges leaving the loop.

        LLVM commonly hoists alloca instructions to the function entry, so the
        object's declaration source line is compared with the WTO loop's source
        range instead of checking where the AddrStmt appears in the ICFG.
        """
        cycle_nodes = self.collectCycleNodes(cycle)
        loop_lines = {
            line for line in (
                self.getSourceLine(node) for node in cycle_nodes
            ) if line is not None
        }
        if not loop_lines:
            return

        first_line = min(loop_lines)
        last_line = max(loop_lines)
        function = cycle.head.node.getFun()
        loop_objects = set()

        for obj_id in self.function_to_stack_obj_ids.get(function, set()):
            base_obj = self.svfir.getBaseObject(obj_id)
            if base_obj is None or not base_obj.isStack():
                continue

            declaration_line = self.getSourceLine(base_obj.getICFGNode())
            if (
                declaration_line is not None
                and first_line <= declaration_line <= last_line
            ):
                loop_objects.add(obj_id)

        self.loop_stack_objects[cycle] = loop_objects

        for source in cycle_nodes:
            for edge in source.getOutEdges():
                destination = edge.getDstNode()
                if destination not in cycle_nodes:
                    self.scope_exit_objects.setdefault(
                        (source, destination), set()
                    ).update(loop_objects)

    @staticmethod
    def joinPointerOffset(old, incoming):
        if old.equals(incoming):
            return old
        merged = old.clone()
        merged.join_with(incoming)
        return merged

    @staticmethod
    def joinPointerInit(lhs: PointerInit, rhs: PointerInit) -> PointerInit:
        if lhs == rhs:
            return lhs
        return PointerInit.MAYBE_INITIALIZED

    def joinPointerInitPredecessors(self, states):
        """Join feasible predecessor maps; absence conservatively means initialized.

        This makes UNINITIALIZED a must fact. If just one feasible predecessor
        lacks that fact, the result is MAYBE_INITIALIZED rather than a bug claim.
        """
        if not states:
            return {}
        keys = set().union(*(state.keys() for state in states))
        result = {}
        for key in keys:
            value = states[0].get(key, PointerInit.INITIALIZED)
            for state in states[1:]:
                value = self.joinPointerInit(
                    value, state.get(key, PointerInit.INITIALIZED)
                )
            if value != PointerInit.INITIALIZED:
                result[key] = value
        return result

    def pointerInitState(self, node, key: int) -> PointerInit:
        return self.post_pointer_init_trace.get(node, {}).get(
            key, PointerInit.INITIALIZED
        )

    def setPointerInitState(self, node, key: int, value: PointerInit):
        state = self.post_pointer_init_trace.setdefault(node, {})
        if value == PointerInit.INITIALIZED:
            state.pop(key, None)
        else:
            state[key] = value

    @staticmethod
    def isPointerTyped(var) -> bool:
        try:
            var_type = var.getType()
            return var_type is not None and var_type.isPointerTy()
        except Exception:
            return False


    """
    Handle the global ICFG node by initializing its abstract state and updating it based on its statements.

    This function performs the following steps:
    1. Initializes the abstract state for the global ICFG node in both pre- and post-abstract traces.
    2. Sets the initial value of variable 0 to an address value of 0.
    3. Iterates through all statements in the global ICFG node and updates the abstract state accordingly.
    """
    def handleGlobalNode(self):
        global_node = self.icfg.getGlobalICFGNode()

        self.post_abs_trace[global_node] = AbstractState()
        self.pre_abs_trace[global_node] = self.post_abs_trace[global_node]
        self.post_abs_trace[global_node][0]  = AbstractValue(AddressValue(set()))

        self.pre_lifetime_trace[global_node] = SharedAuxMap()
        self.post_lifetime_trace[global_node] = SharedAuxMap()

        self.pre_ptr_offset_trace[global_node] = SharedAuxMap()
        self.post_ptr_offset_trace[global_node] = SharedAuxMap()
        self.pre_pointer_init_trace[global_node] = {}
        self.post_pointer_init_trace[global_node] = {}

        global_state = self.post_abs_trace[self.icfg.getGlobalICFGNode()]
        global_state[0] = AbstractValue(AddressValue(set()))

        for var_id, var in self.svfir:
            if var.isValVar():
                val_var = var.asValVar()
                if val_var.isConstNullPtrValVar():
                    global_state[var_id] = AbstractValue(AddressValue(pysvf.NullMemAddr))
                elif val_var.isConstIntValVar():
                    c = val_var.asConstIntValVar()
                    numeral = c.getSExtValue()
                    if numeral == -1 and c.getZExtValue() == 1:
                        numeral = 1
                    global_state[var_id] = AbstractValue(IntervalValue(numeral, numeral))

        for stmt in self.icfg.getGlobalICFGNode().getSVFStmts():
            self.updateAbsState(stmt)


    """
    Handle the WTO (Weak Topological Order) components.
    This function iterates through the WTO components and handles them based on their type.
    It calls the appropriate helper function for each component, such as handle_singleton_wto or handleCycleWto.
    """
    def handleWtoComponents(self, wtoComps):
        for comp in wtoComps:
            if isinstance(comp, ICFGWTONode):
                # Unwrap the node before passing it
                self.handleICFGNode(comp.node)
            elif isinstance(comp, ICFGWTOCycle):
                # Call the correct cycle handler
                self.handleICFGCycle(comp)

    """
    Handle a function in the ICFG using WTO components and worklist algorithm.

    This function processes a function by:
    1. Building a set of WTO components for the function
    2. Using a worklist algorithm to process nodes in topological order
    3. Handling cycles and singleton nodes appropriately
    4. Managing the flow between different components
    """
    def handleFunction(self, funEntry: pysvf.ICFGNode):
        fun = funEntry.getFun()
        if fun is not None:
            self.visited.add(fun.getName())

        wto = self.func_to_wto.get(fun)
        if not wto:
            return
        if (fun.getName() == "main" and not fun.hasAddressTaken()
                and fun not in self.recursive_funs and not self.call_site_stack):
            self.handleMainWithRetirement(wto.components)
        else:
            # Structurally delegate all traversal to the WTO components
            self.handleWtoComponents(wto.components)

    def handleMainWithRetirement(self, components):
        """Keep state through its final reader in main's top-level WTO schedule."""
        positions = {}
        witness_inputs = {edge.getSrcNode() for head in self.cycle_head_to_cycle
                          for edge in head.getInEdges()}
        for index, component in enumerate(components):
            nodes = (self.collectCycleNodes(component) if isinstance(component, ICFGWTOCycle)
                     else (component.node,))
            positions.update((node, index) for node in nodes)

        retire_after = {}
        for node, position in positions.items():
            if isinstance(node, (pysvf.CallICFGNode, pysvf.FunEntryICFGNode, pysvf.FunExitICFGNode)):
                continue
            if node in witness_inputs or node in self.cycle_head_to_cycle:
                continue
            consumers = [edge.getDstNode() for edge in node.getOutEdges()]
            if any(consumer not in positions for consumer in consumers):
                continue
            last_use = max([position, *(positions[consumer] for consumer in consumers)])
            retire_after.setdefault(last_use, []).append(node)

        for index, component in enumerate(components):
            self.handleWtoComponents((component,))
            for node in retire_after.get(index, ()):
                if self.post_abs_trace.pop(node, None) is not None:
                    self.retired_post_nodes.add(node)
                for trace in (self.pre_lifetime_trace, self.post_lifetime_trace,
                              self.pre_ptr_offset_trace, self.post_ptr_offset_trace,
                              self.pre_pointer_init_trace, self.post_pointer_init_trace,
                              self.pre_alloc_count_trace, self.post_alloc_count_trace,
                              self.node_to_alloc_state, self.skipped_states,
                              self.skipped_lifetime_states, self.skipped_pointer_init_states,
                              getattr(self, "skipped_ptr_offset_states", {}),
                              getattr(self, "skipped_alloc_count_states", {}),
                              getattr(self, "skipped_alloc_states", {})):
                    trace.pop(node, None)

    """
    Get the next nodes of a given ICFG node.

    This function returns the successor nodes of a given ICFG node by examining
    its outgoing edges. It handles both intra-procedural edges and call-return edges.

    :param node: The ICFG node whose successors are to be found
    :type node: pysvf.ICFGNode
    :return: List of successor nodes
    :rtype: List[pysvf.ICFGNode]
    """
    def getNextNodes(self, node: pysvf.ICFGNode) -> List[pysvf.ICFGNode]:
        out_edges = []
        for edge in node.getOutEdges():
            dst = edge.getDstNode()
            if dst.getFun() == node.getFun():
                out_edges.append(dst)

        # Handle call-return edges
        if isinstance(node, pysvf.CallICFGNode):
            ret_node = node.getRetICFGNode()
            out_edges.append(ret_node)

        return out_edges

    """
    Get the next nodes of a cycle.

    This function returns the next nodes of a cycle by iterating through the cycle's components.
    The next nodes of a cycle are the next nodes of the cycle nodes (including cycle head and cycle components)
    that are located outside the cycle.

    Inner cycles are skipped because their next nodes cannot be outside the outer cycle.
    Only the next nodes of cycle nodes that point to nodes outside the cycle are included in cycleNext.

    :param cycle: The WTO cycle whose next nodes are to be found
    :type cycle: ICFGWTOCycle
    :return: List of next nodes that are outside the cycle
    :rtype: List[pysvf.ICFGNode]
    """
    def getNextNodesOfCycle(self, cycle: ICFGWTOCycle) -> List[pysvf.ICFGNode]:
        cycle_nodes = set()

        # Recursively collect every single node inside the entire cycle structure
        def collect_nodes(c: ICFGWTOCycle):
            cycle_nodes.add(c.head.node)
            for comp in c.components:
                if isinstance(comp, ICFGWTONode):
                    cycle_nodes.add(comp.node)
                elif isinstance(comp, ICFGWTOCycle):
                    collect_nodes(comp)

        collect_nodes(cycle)

        out_edges = []

        # Any edge coming from a node inside the cycle pointing to a node
        # OUTSIDE the cycle is a valid exit path.
        for node in cycle_nodes:
            for next_node in self.getNextNodes(node):
                if next_node not in cycle_nodes:
                    out_edges.append(next_node)

        return out_edges


    """
    Handle a singleton WTO
    This function handles a node in the ICFG by merging the abstract states of its predecessors,
    updating the abstract state based on the node's statements, and handling stub functions.
    It also checks if the abstract state has reached a fixpoint and returns the result.
    Return true means the abstract state has changed
    Return false means the abstract state has reached a fixpoint or is infeasible

    """
    def _can_pack_post_state(self, node):
        return (not isinstance(node, (pysvf.CallICFGNode, pysvf.GlobalICFGNode))
                and node not in self.cycle_head_to_cycle)

    def handleICFGNode(self, node: pysvf.ICFGNode):
        self.post_abs_trace.compact()
        is_feasible, pre_state = self.mergeStatesFromPredecessors(node)
        # Invariant export only reads pre-states at loop heads.
        if node in self.cycle_head_to_cycle:
            self.pre_abs_trace[node] = pre_state

        if isinstance(node, pysvf.CallICFGNode):
            callNode = node.asCall()
            # An indirect call SVF could not resolve has no callee
            callee = callNode.getCalledFunction()
            if (
                is_feasible
                and callee is not None
                and callee.getName() in ("reach_error", "__VERIFIER_error")
                and (True, callNode) not in self.results["reach"]
            ):
                self.results["reach"].append((True, callNode))

        if not is_feasible:
            self.infeasible_nodes.add(node)
            self.post_abs_trace.pop(node, None)
            if node in self.ae_manager:
                self.ae_manager.getAbsState(node).clear()
            return False

        self.infeasible_nodes.discard(node)

        last_as = self.post_abs_trace[node] if node in self.post_abs_trace else None
        last_lifetime = self.post_lifetime_trace[node].copy() if node in self.post_lifetime_trace else None
        last_alloc_count = self.post_alloc_count_trace[node].copy() if node in self.post_alloc_count_trace else None
        last_pointer_init = self.post_pointer_init_trace.get(node, {}).copy()

        last_ptr_offsets = self.post_ptr_offset_trace.get(node)
        if last_ptr_offsets is not None:
            last_ptr_offsets = last_ptr_offsets.copy()

        self.post_abs_trace[node] = pre_state
        self.post_lifetime_trace[node] = self.pre_lifetime_trace[node].copy()
        self.post_alloc_count_trace[node] = self.pre_alloc_count_trace.get(node, {}).copy()
        self.post_pointer_init_trace[node] = self.pre_pointer_init_trace.get(node, {}).copy()

        self.post_ptr_offset_trace[node] = self.pre_ptr_offset_trace[node].copy()

        try:
            self.ae_manager.updateAbsState(node, pre_state)
        except Exception:
            pass

        for stmt in node.getSVFStmts():
            self.updateAbsState(stmt)

        # Preserve returned pointer values, but expire storage owned by the
        # callee before its exit state flows back to the caller.
        if isinstance(node, pysvf.FunExitICFGNode):
            self.expireStackObjectsAtFunctionExit(node)

        # Save the completed post-state into the C++ manager.
        self.ae_manager.updateAbsState(
            node,
            self.post_abs_trace[node]
        )

        if isinstance(node, pysvf.CallICFGNode):
            self.handleCallSite(node)

        # Native helpers have consumed this state. The post-state retained above
        # seeds them again on the next visit.
        self.ae_manager.getAbsState(node).clear()

        abs_unchanged = (last_as is not None and self.post_abs_trace[node] == last_as)
        lifetime_unchanged = (last_lifetime is not None and self.post_lifetime_trace[node] == last_lifetime)
        alloc_count_unchanged = (last_alloc_count is not None and self.post_alloc_count_trace[node] == last_alloc_count)
        pointer_init_unchanged = (
            last_pointer_init == self.post_pointer_init_trace[node]
        )

        ptr_offsets_unchanged = True
        if last_ptr_offsets is None or len(last_ptr_offsets) != len(self.post_ptr_offset_trace[node]):
            ptr_offsets_unchanged = False
        elif not last_ptr_offsets.shares_root(self.post_ptr_offset_trace[node]):
            for k, v in self.post_ptr_offset_trace[node].items():
                old_v = last_ptr_offsets.get(k)
                if old_v is None or not old_v.getInterval().equals(v.getInterval()):
                    ptr_offsets_unchanged = False
                    break

        if (abs_unchanged and lifetime_unchanged and alloc_count_unchanged
                and ptr_offsets_unchanged and pointer_init_unchanged):
            return False

        return True
    """
    Handle a call site in the control flow graph

    This function processes a call site by updating the abstract state, handling the called function,
    and managing the call stack. It resumes the execution state after the function call.
    return void
    """

    ###SVF SV-COMP-ADDITION
    # The SV-COMP verification harness only. Anything absent records a gap, so the verdict
    # degrades to Unknown.
    SAFE_EXTERNALS = {
        "abort", "exit", "_exit", "_Exit", "quick_exit",
        "__assert_fail", "__assert", "__assert_perror_fail",
        "reach_error", "__VERIFIER_error",
    }

    # Externals that write to a stream and never to program memory. The
    # exception is printf("%n"), which SV-COMP tasks do not use. Anything that writes
    # through a pointer argument (sprintf, snprintf, memcpy, scanf) must stay out.
    PURE_EXTERNALS = {
        "printf", "fprintf", "vprintf", "vfprintf", "puts", "fputs", "putchar",
        "fputc", "putc", "fflush", "perror", "fopen", "fclose", "feof", "ferror",
        "fileno", "getchar", "fgetc", "getc", "ungetc", "setbuf", "setvbuf",
        "srand", "time", "clock", "sleep", "usleep", "getpid", "getppid", "getuid",
        "isatty", "strerror", "localeconv", "setlocale",
        "isalnum", "isalpha", "isascii", "isblank", "iscntrl", "isdigit", "isgraph",
        "islower", "isprint", "ispunct", "isspace", "isupper", "isxdigit",
        "tolower", "toupper",
        "llvm.lifetime.start", "llvm.lifetime.end", "llvm.dbg.declare", "llvm.dbg.value",
        "llvm.dbg.label", "llvm.stacksave", "llvm.stackrestore", "llvm.assume",
        "llvm.expect", "llvm.objectsize", "llvm.prefetch", "llvm.pcmarker",
    }

    # The SV-COMP harness writes every input constraint as assume_abort_if_not(cond):
    # the callee aborts unless cond holds, so any continuation in the caller implies it
    # did.
    ASSUME_HELPERS = {"assume_abort_if_not", "__VERIFIER_assume"}

    # Memory functions, modelled assuming the program is memory safe
    MEMORY_EXTERNALS = (
        "malloc", "llvm.stacksave", "llvm.stackrestore",
        "llvm.memcpy", "llvm.memmove", "llvm.memset",
        "memcpy", "memmove", "memset", "bzero", "explicit_bzero",
    )

    LIBC_STRING_EXTERNALS = {
        "strlen", "strnlen", "strcpy", "strncpy", "strcat", "strncat",
        "strcmp", "strncmp", "strcasecmp", "strncasecmp",
        "strchr", "strrchr", "strstr", "strpbrk", "strspn", "strcspn",
        "memcmp", "bcmp", "memchr", "memrchr",
        "strdup", "strndup", "__strdup",
        "atoi", "atol", "atoll", "strtol", "strtoul", "strtoll", "strtoull",
        "abs", "labs", "llabs",
    }

    # stacksave and stackrestore have suffix, matched by prefix
    # to cover overload suffixes (.p0, .i32).
    def isMemoryExternal(self, fun_name: str) -> bool:
        return any(fun_name == name or fun_name.startswith(name + ".")
                   for name in self.MEMORY_EXTERNALS)

    def _checkExternalBufferAccess(self, node: pysvf.CallICFGNode, ptr_id: int, access_len_iv: Optional[pysvf.IntervalValue]):
        """Validate pointer safety and optional byte length access on an external call argument."""
        self.checkMemorySafety(node, ptr_id)

        # Without a usable length, check just the first byte.
        width = pysvf.IntervalValue(1, 1)
        if (access_len_iv is not None and not access_len_iv.isTop()
                and not self.intervalIsEmpty(access_len_iv)
                and not access_len_iv.ub().is_infinity and int(access_len_iv.ub()) > 0):
            width = pysvf.IntervalValue(max(1, int(access_len_iv.lb())), int(access_len_iv.ub()))
        self.checkBufferOverflow(node, ptr_id, width)

    def handleNondetMemory(self, node: pysvf.CallICFGNode):
        """Havoc tracked cells overlapping the possible destination byte range."""
        state = self.post_abs_trace[node]
        pointer, size = node.getActualParms()
        length = state.getVar(size.getId())
        length = length.getInterval() if length.isInterval() else IntervalValue.top()
        if length.is_zero():
            self.resumeAfterUnanalysedCall(node)
            return

        dst = state.getVar(pointer.getId())
        offsets = self.post_ptr_offset_trace[node]
        offset = offsets.get(pointer.getId())
        displacement = offset.getInterval() if offset is not None and offset.isInterval() else None
        bases = {}
        unknown_destination = not dst.isAddr() or dst.isInterval() or dst.getAddrs().empty()
        if not unknown_destination:
            for address in dst.getAddrs():
                if address == 0 or state.isNullMem(address):
                    continue
                if state.isBlackHoleObjAddr(address):
                    unknown_destination = True
                    break
                base = self.getBaseObjectFromAddress(state, address)
                if base is None:
                    unknown_destination = True
                    break
                base_id = base.getId()
                if displacement is None and state.getIDFromAddr(address) == base_id:
                    bases.setdefault(base_id, IntervalValue(0, 0))
                else:
                    bases[base_id] = displacement

        self._checkExternalBufferAccess(node, pointer.getId(), length)
        for obj_id, value in state.getLocToVal().items():
            obj = self.svfir.getGNode(obj_id)
            if not isinstance(obj, (pysvf.BaseObjVar, pysvf.GepObjVar)):
                continue
            base = self.svfir.getBaseObject(obj_id)
            if base is None or base.isConstDataOrConstGlobal():
                continue
            if not unknown_destination and (base.getId() not in bases or not self.nondetWriteOverlaps(
                    obj, base, bases[base.getId()], length)):
                continue

            if value.isAddr() or obj.getType().isPointerTy():
                # A partial or conditional write may preserve an old target.
                addresses = {pysvf.NullMemAddr, pysvf.BlackHoleObjAddr}
                if value.isAddr():
                    addresses.update(value.getAddrs())
                reset = AbstractValue(AddressValue(addresses))
                if value.isInterval():
                    reset.join_with(AbstractValue(IntervalValue.top()))
            else:
                reset = AbstractValue(IntervalValue.top())
            address = self.getVirtualMemAddress(obj_id)
            state.store(address, reset)
            canonical_key = -self._getCanonicalMemObjId(state, address)
            if reset.isAddr():
                self.setPointerInitState(node, canonical_key, PointerInit.MAYBE_INITIALIZED)
            for key in {-address, canonical_key}:
                if reset.isAddr() or key in offsets:
                    offsets[key] = AbstractValue(IntervalValue.top())
        self.resumeAfterUnanalysedCall(node)

    def nondetWriteOverlaps(self, obj, base, displacement, length):
        if displacement is None or self.intervalIsEmpty(displacement) or self.intervalIsEmpty(length):
            return True
        if (displacement.lb().is_infinity or displacement.ub().is_infinity
                or length.lb().is_infinity or length.ub().is_infinity or int(length.lb()) < 0):
            return True
        if obj == base:
            # A base cell can summarize the entire object, including its fields.
            extent = self._getObjByteSizeInterval(base)
            if extent is None or extent.ub().is_infinity:
                return True
            lower, end = 0, int(extent.ub())
        else:
            # Use offsets of actual stores. Merely forming a byte pointer can
            # produce an SVF field ID that does not match that byte position.
            stored_bytes = self.nondet_cell_ranges.get(obj.getId())
            if stored_bytes is None or stored_bytes.lb().is_infinity or stored_bytes.ub().is_infinity:
                return True
            lower, end = int(stored_bytes.lb()), int(stored_bytes.ub()) + 1
        return int(displacement.lb()) < end and lower < int(displacement.ub()) + int(length.ub())

    def handleMemoryCall(self, node: pysvf.CallICFGNode, fun_name: str):
        abstract_state = self.post_abs_trace.get(node)
        ptr_offsets = self.post_ptr_offset_trace[node]
        parms = node.getActualParms()

        if abstract_state is not None and len(parms) >= 1:
            dst_var = parms[0]
            dst_id = dst_var.getId()

            if fun_name in ("bzero", "explicit_bzero") and len(parms) >= 2:
                len_val = abstract_state.getVar(parms[1].getId())
                len_iv = len_val.getInterval() if len_val.isInterval() else None
                self._checkExternalBufferAccess(node, dst_id, len_iv)
            elif (fun_name == "memset" or fun_name.startswith("llvm.memset")) and len(parms) >= 3:
                len_val = abstract_state.getVar(parms[2].getId())
                len_iv = len_val.getInterval() if len_val.isInterval() else None
                self._checkExternalBufferAccess(node, dst_id, len_iv)
                val_arg = abstract_state.getVar(parms[1].getId())
                if (
                    val_arg.isInterval()
                    and val_arg.getInterval().is_zero()
                    and abstract_state.inVarToAddrsTable(dst_id)
                ):
                    for addr in abstract_state.getVar(dst_id).getAddrs():
                        if addr != 0 and not abstract_state.isNullMem(addr):
                            abstract_state.store(
                                addr,
                                pysvf.AbstractValue(pysvf.IntervalValue(0, 0)),
                            )
                    self.ae_manager.updateAbsState(node, abstract_state)
            elif (fun_name in ("memcpy", "memmove") or fun_name.startswith("llvm.memcpy") or fun_name.startswith("llvm.memmove")) and len(parms) >= 3:
                src_var = parms[1]
                src_id = src_var.getId()
                len_val = abstract_state.getVar(parms[2].getId())
                len_iv = len_val.getInterval() if len_val.isInterval() else None
                self._checkExternalBufferAccess(node, dst_id, len_iv)
                self._checkExternalBufferAccess(node, src_id, len_iv)

                if len_iv is not None and not len_iv.isTop() and not self.intervalIsEmpty(len_iv) and int(len_iv.ub()) <= 64:
                    try:
                        self.buf_overflow_helper.handleMemcpy(abstract_state, dst_var, src_var, len_iv, 0, node)
                    except Exception:
                        pass

                # Propagate pointer offsets stored inside src memory to dst memory
                if abstract_state.getVar(dst_id).isAddr() and abstract_state.getVar(src_id).isAddr():
                    src_mem_off = None
                    for s_addr in abstract_state.getVar(src_id).getAddrs():
                        if s_addr == 0 or abstract_state.isNullMem(s_addr):
                            continue
                        s_key = -self._getCanonicalMemObjId(abstract_state, s_addr)
                        off = ptr_offsets.get(s_key) or ptr_offsets.get(-s_addr)
                        if off is not None:
                            src_mem_off = off.clone() if src_mem_off is None else src_mem_off
                            if src_mem_off is not off:
                                src_mem_off.join_with(off)
                    if src_mem_off is not None:
                        for d_addr in abstract_state.getVar(dst_id).getAddrs():
                            if d_addr == 0 or abstract_state.isNullMem(d_addr):
                                continue
                            d_key = -self._getCanonicalMemObjId(abstract_state, d_addr)
                            ptr_offsets[d_key] = src_mem_off.clone()
                            ptr_offsets[-d_addr] = src_mem_off.clone()

        self.resumeAfterUnanalysedCall(node)

        # C library memcpy, memmove, and memset return the destination pointer (arg 0)
        ret = node.getRetICFGNode()
        if ret is not None and ret.getActualRet() is not None and len(parms) >= 1 and fun_name in ("memcpy", "memmove", "memset"):
            lhs_id = ret.getActualRet().getId()
            dst_id = parms[0].getId()
            if abstract_state is not None:
                abstract_state[lhs_id] = abstract_state.getVar(dst_id).clone()
                if ret in self.skipped_states:
                    self.skipped_states[ret][lhs_id] = abstract_state[lhs_id].clone()
                if dst_id in ptr_offsets:
                    ptr_offsets[lhs_id] = ptr_offsets[dst_id].clone()
                    if hasattr(self, "skipped_ptr_offset_states") and ret in self.skipped_ptr_offset_states:
                        self.skipped_ptr_offset_states[ret][lhs_id] = ptr_offsets[lhs_id].clone()

    def handleLibcStringCall(self, node: pysvf.CallICFGNode, fun_name: str):
        """Model standard libc string, memory comparison, and integer conversion calls."""
        abstract_state = self.post_abs_trace.get(node)
        ptr_offsets = self.post_ptr_offset_trace[node]
        parms = node.getActualParms()
        ret = node.getRetICFGNode()
        lhs_id = ret.getActualRet().getId() if (ret is not None and ret.getActualRet() is not None) else None

        if abstract_state is None:
            self.resumeAfterUnanalysedCall(node)
            return

        # 1. Dereference & bounds checks on pointer operands
        if fun_name in ("strlen", "strnlen", "atoi", "atol", "atoll", "strdup", "strndup", "__strdup") and len(parms) >= 1:
            self._checkExternalBufferAccess(node, parms[0].getId(), None)
        elif fun_name in ("strtol", "strtoul", "strtoll", "strtoull") and len(parms) >= 1:
            self._checkExternalBufferAccess(node, parms[0].getId(), None)
            if len(parms) >= 2:
                endptr_id = parms[1].getId()
                endptr_val = abstract_state.getVar(endptr_id)
                if endptr_val.isAddr():
                    non_null = [a for a in endptr_val.getAddrs() if a != 0 and not abstract_state.isNullMem(a)]
                    if non_null:
                        self._checkExternalBufferAccess(node, endptr_id, None)
                        for a in non_null:
                            abstract_state.store(a, abstract_state.getVar(parms[0].getId()).clone())
                            c_key = -self._getCanonicalMemObjId(abstract_state, a)
                            ptr_offsets[c_key] = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
                            ptr_offsets[-a] = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
        elif fun_name in ("strcpy", "strcat") and len(parms) >= 2:
            dst_id, src_id = parms[0].getId(), parms[1].getId()
            self._checkExternalBufferAccess(node, dst_id, None)
            self._checkExternalBufferAccess(node, src_id, None)
            try:
                src_len = self.buf_overflow_helper.getStrlen(abstract_state, parms[1], node)
                if not src_len.isTop() and int(src_len.ub()) < pysvf.Options.max_field_limit():
                    # Include +1 byte for the null terminator
                    total_written = src_len + pysvf.IntervalValue(1, 1)
                    if fun_name == "strcat":
                        dst_len = self.buf_overflow_helper.getStrlen(abstract_state, parms[0], node)
                        if not dst_len.isTop() and int(dst_len.ub()) < pysvf.Options.max_field_limit():
                            total_written = dst_len + total_written
                    self._checkExternalBufferAccess(node, dst_id, total_written)
            except Exception:
                pass
        elif fun_name in ("strncpy", "strncat") and len(parms) >= 3:
            dst_id, src_id = parms[0].getId(), parms[1].getId()
            n_val = abstract_state.getVar(parms[2].getId())
            n_iv = n_val.getInterval() if n_val.isInterval() else None
            self._checkExternalBufferAccess(node, dst_id, n_iv)
            self._checkExternalBufferAccess(node, src_id, None)
        elif fun_name in ("strcmp", "strcasecmp", "strstr", "strpbrk", "strspn", "strcspn") and len(parms) >= 2:
            self._checkExternalBufferAccess(node, parms[0].getId(), None)
            self._checkExternalBufferAccess(node, parms[1].getId(), None)
        elif fun_name in ("strncmp", "strncasecmp", "memcmp", "bcmp") and len(parms) >= 3:
            n_val = abstract_state.getVar(parms[2].getId())
            n_iv = n_val.getInterval() if n_val.isInterval() else None
            if fun_name in ("memcmp", "bcmp"):
                self._checkExternalBufferAccess(node, parms[0].getId(), n_iv)
                self._checkExternalBufferAccess(node, parms[1].getId(), n_iv)
            else:
                self._checkExternalBufferAccess(node, parms[0].getId(), None)
                self._checkExternalBufferAccess(node, parms[1].getId(), None)
        elif fun_name in ("strchr", "strrchr") and len(parms) >= 2:
            self._checkExternalBufferAccess(node, parms[0].getId(), None)
        elif fun_name in ("memchr", "memrchr") and len(parms) >= 3:
            n_val = abstract_state.getVar(parms[2].getId())
            n_iv = n_val.getInterval() if n_val.isInterval() else None
            self._checkExternalBufferAccess(node, parms[0].getId(), n_iv)

        # 2. Compute abstract return value and pointer offset
        ret_val = None
        ret_offset = None

        if fun_name in ("strlen", "strnlen", "strspn", "strcspn") and len(parms) >= 1:
            if fun_name == "strlen":
                try:
                    str_iv = self.buf_overflow_helper.getStrlen(abstract_state, parms[0], node)
                    ret_val = pysvf.AbstractValue(str_iv)
                except Exception:
                    ret_val = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
            else:
                ret_val = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
        elif fun_name in ("strcpy", "strncpy", "strcat", "strncat") and len(parms) >= 1:
            dst_id = parms[0].getId()
            ret_val = abstract_state.getVar(dst_id).clone()
            if dst_id in ptr_offsets:
                ret_offset = ptr_offsets[dst_id].clone()
        elif fun_name in ("strchr", "strrchr", "strstr", "strpbrk", "memchr", "memrchr") and len(parms) >= 1:
            s_id = parms[0].getId()
            s_val = abstract_state.getVar(s_id)
            if s_val.isAddr():
                addrs = set(s_val.getAddrs())
                addrs.add(pysvf.NullMemAddr)
                ret_val = pysvf.AbstractValue(pysvf.AddressValue(addrs))
                base_off = ptr_offsets.get(s_id)
                lb = int(base_off.getInterval().lb()) if (base_off and base_off.isInterval() and not base_off.getInterval().isTop()) else 0
                ret_offset = pysvf.AbstractValue(pysvf.IntervalValue(max(0, lb), pysvf.Options.max_field_limit()))
        elif fun_name in ("strdup", "strndup", "__strdup") and lhs_id is not None:
            # Model heap allocation for duplicated string
            if node not in self.node_to_alloc_state:
                self.node_to_alloc_state[node] = {}
            heap_obj_id = None
            for n in (node, ret):
                if n is None:
                    continue
                for st in n.getSVFStmts():
                    if isinstance(st, pysvf.AddrStmt):
                        heap_obj_id = st.getRHSVarID()
                        break
                if heap_obj_id is not None:
                    break
            if heap_obj_id is not None:
                alloc_addr = self.getVirtualMemAddress(heap_obj_id)
                ret_val = pysvf.AbstractValue(pysvf.AddressValue(alloc_addr))
                ret_offset = pysvf.AbstractValue(pysvf.IntervalValue(0, 0))
                self.post_lifetime_trace[node][heap_obj_id] = Lifetime.ALLOCATED
                self.node_to_alloc_state[node][heap_obj_id] = alloc_addr
                self.alloc_size_trace[heap_obj_id] = pysvf.IntervalValue(1, pysvf.Options.max_field_limit())
        elif fun_name in ("abs", "labs", "llabs") and len(parms) >= 1:
            arg_val = abstract_state.getVar(parms[0].getId())
            if arg_val.isInterval() and not arg_val.getInterval().isTop() and not self.intervalIsEmpty(arg_val.getInterval()):
                iv = arg_val.getInterval()
                zero = pysvf.BoundedInt(0)
                if iv.lb() >= zero:
                    ret_val = pysvf.AbstractValue(iv.clone())
                elif iv.ub() <= zero and not iv.lb().is_infinity:
                    ret_val = pysvf.AbstractValue(pysvf.IntervalValue(-int(iv.ub()), -int(iv.lb())))
                else:
                    ret_val = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
            else:
                ret_val = pysvf.AbstractValue(pysvf.IntervalValue(0, pysvf.Options.max_field_limit()))
        else:
            ret_val = pysvf.AbstractValue(pysvf.IntervalValue.top())

        self.resumeAfterUnanalysedCall(node)

        if lhs_id is not None and ret_val is not None:
            abstract_state[lhs_id] = ret_val.clone()
            if ret in self.skipped_states:
                self.skipped_states[ret][lhs_id] = ret_val.clone()
            if ret_offset is not None:
                ptr_offsets[lhs_id] = ret_offset.clone()
                if hasattr(self, "skipped_ptr_offset_states") and ret in self.skipped_ptr_offset_states:
                    self.skipped_ptr_offset_states[ret][lhs_id] = ret_offset.clone()

    def computeUnreachableNodes(self):
        """Nodes with no live path in: every incoming edge comes from an unreachable node.
        Starts from the infeasible nodes and propagates forward. Analysed nodes are excluded.
        """
        reached = self.post_abs_trace.keys() | self.retired_post_nodes
        unreachable = self.infeasible_nodes - reached
        # Nodes with no in-edges are unreachable unless they're a walk start point.
        # Add them to the starting set, since propagation can't discover them.
        for node in self.icfg.getNodes():
            if node in reached or node in unreachable:
                continue
            if isinstance(node, (pysvf.FunEntryICFGNode, pysvf.GlobalICFGNode)):
                continue
            if not list(node.getInEdges()):
                unreachable.add(node)
        worklist = list(unreachable)
        while worklist:
            node = worklist.pop()
            successors = [edge.getDstNode() for edge in node.getOutEdges()]
            if isinstance(node, pysvf.CallICFGNode):
                successors.append(node.getRetICFGNode())
            for dst in successors:
                if dst is None or dst in reached or dst in unreachable:
                    continue
                if self.isUnreachableGiven(dst, unreachable):
                    unreachable.add(dst)
                    worklist.append(dst)
        return unreachable

    def isUnreachableGiven(self, node: pysvf.ICFGNode, unreachable) -> bool:
        """True when every way of arriving at `node` is already known unreachable."""
        if isinstance(node, pysvf.RetICFGNode):
            call = node.getCallICFGNode()
            if call is not None and call in unreachable:
                return True
        in_edges = list(node.getInEdges())
        return bool(in_edges) and all(e.getSrcNode() in unreachable for e in in_edges)

    def finaliseGaps(self):
        """Turn the deferred orphans into gaps, keeping only those that are not proofs."""
        self.unreachable_nodes = self.computeUnreachableNodes()
        reached = self.post_abs_trace.keys() | self.retired_post_nodes
        for block in self.orphan_nodes:
            if block in reached:
                continue  # a later iteration gave it a state after all
            if isinstance(block, pysvf.RetICFGNode) and block.getCallICFGNode() in self.unreachable_nodes:
                continue
            pending = [edge.getSrcNode() for edge in block.getInEdges()
                       if edge.getSrcNode() not in reached
                       and edge.getSrcNode() not in self.unreachable_nodes]
            if pending:
                self.recordGap(f"node {block.getId()} has {len(pending)} "
                               f"unanalysed predecessor(s)")

    def recordGap(self, reason: str):
        """Record that the analysis gave up"""
        self.results["incomplete"].append(reason)

    def recordMemoryGap(self, reason: str, node: Optional[pysvf.ICFGNode] = None):
        """Record a memory error that may happen but is not proven"""
        # Global initialisers are compiler-generated constants, so a gap there comes from
        # lost offsets rather than from the program's own memory accesses.
        if node is not None and node.getId() == self.icfg.getGlobalICFGNode().getId():
            self.results["global_memory_gaps"].append(reason)
        else:
            self.results["memory_gaps"].append(reason)

    def stopIfMemoryRun(self):
        """Stop at a dropped call in a memory run: its verdict is already Unknown."""
        if self.stop_on_gap:
            raise AnalysisIncomplete(self.results["incomplete"][-1])

    def markCallNeverReturns(self, node: pysvf.CallICFGNode):
        """The callee cannot return, so the code after the call is unreachable, not missing."""
        ret = node.getRetICFGNode()
        if ret is not None and ret not in self.post_abs_trace:
            self.infeasible_nodes.add(ret)

    def resumeAfterUnanalysedCall(self, node: pysvf.CallICFGNode):
        """Continue analysis past a call whose body we didn't analyse.

        Stages the caller's state for the ret node, with the return value set to top
        (callee's result unknown). Stored in `skipped_states`, not the trace, since a
        pre-filled trace entry would look like a fixpoint and stop the walk.
        """
        ret = node.getRetICFGNode()
        if ret is None or node not in self.post_abs_trace:
            return
        state = self.post_abs_trace[node].clone()
        actual_ret = ret.getActualRet()
        if actual_ret is not None:
            state[actual_ret.getId()] = AbstractValue(IntervalValue.top())
        self.skipped_states[ret] = state
        self.skipped_lifetime_states[ret] = (
            self.post_lifetime_trace.get(node, {}).copy()
        )
        self.skipped_pointer_init_states[ret] = (
            self.post_pointer_init_trace.get(node, {}).copy()
        )
        if not hasattr(self, "skipped_ptr_offset_states"):
            self.skipped_ptr_offset_states = {}
        if not hasattr(self, "skipped_alloc_count_states"):
            self.skipped_alloc_count_states = {}
        if not hasattr(self, "skipped_alloc_states"):
            self.skipped_alloc_states = {}
        self.skipped_ptr_offset_states[ret] = self.post_ptr_offset_trace[node].copy()
        self.skipped_alloc_count_states[ret] = (
            self.post_alloc_count_trace.get(node, {}).copy()
        )
        self.skipped_alloc_states[ret] = (
            self.node_to_alloc_state.get(node, {}).copy()
        )

    def restageSkippedCall(self, node: pysvf.ICFGNode):
        """Refresh a skipped call's staged ret state after widening/narrowing at a loop head,
        so the loop body sees the widened state instead of the first iteration's.
        """
        if not isinstance(node, pysvf.CallICFGNode):
            return
        ret = node.getRetICFGNode()
        if ret is None or ret not in self.skipped_states:
            return
        actual_ret = ret.getActualRet()
        staged = self.skipped_states[ret]
        ret_val = None
        if actual_ret is not None and staged.inVarToValTable(actual_ret.getId()):
            ret_val = staged[actual_ret.getId()].clone()
        self.resumeAfterUnanalysedCall(node)
        if ret_val is not None:
            self.skipped_states[ret][actual_ret.getId()] = ret_val

    def cmpVarBehind(self, var, depth: int = 4):
        """Walk back through value-preserving copies to the comparison that produced `var`.
        Returns None if no comparison is found (no narrowing is possible).

        Used by applyAssumption for ASSUME_HELPERS such as __VERIFIER_assume(x < 5). Clang
        widens the i1 compare to the parameter's type, so the call argument is a CopyStmt
        rather than a CmpStmt. zext of an i1 is 0 or 1 and sext is 0 or -1, so in both cases
        "argument is non-zero" is exactly "the comparison held".
        """
        for _ in range(depth):
            if var is None:
                return None
            edges = var.getInEdges()
            if not edges:
                return None
            edge = edges[0]
            if isinstance(edge, pysvf.CmpStmt):
                return var
            if isinstance(edge, pysvf.CopyStmt) and (
                    edge.isZext() or edge.isSext() or edge.isValueCopy()):
                var = edge.getRHSVar()
                continue
            return None
        return None

    def applyAssumption(self, node: pysvf.CallICFGNode) -> bool:
        """Apply an assume helper's constraint to the *caller's* state.
        Returns False when the assumption cannot hold, i.e. the helper aborts on every
        path in, so the code after the call is dead.
        """
        if node not in self.post_abs_trace:
            # Fail safe case
            return True
        parms = node.getActualParms()
        if len(parms) != 1:
            return True
        cmp_var = self.cmpVarBehind(parms[0])
        if cmp_var is None:
            # Not a comparison we can take apart -- an already-widened flag, a phi merge
            # from `&&` (3.4), or a call result. Sound, just no narrowing.
            return True
        if self.refineOnBranch(cmp_var, 1, self.post_abs_trace[node]):
            return True
        self.markCallNeverReturns(node)
        return False

    def handleCallSite(self, node: pysvf.CallICFGNode):
        callee = node.getCalledFunction()

        # Handle Indirect Calls
        if callee is None:
            has_indirect = False
            for edge in node.getOutEdges():
                # Identify interprocedural call edges
                if not edge.isIntraCFGEdge() and node.getFun() and edge.getDstNode().getFun() != node.getFun():
                    target_func = edge.getDstNode().getFun()
                    if target_func:
                        has_indirect = True
                        target_name = target_func.getName()

                        # Break indirect cycles using absolute string identity
                        if target_name not in self.call_site_stack:
                            self.call_site_stack.append(target_name)
                            self.handleFunction(self.svfir.getICFG().getFunEntryICFGNode(target_func))
                            self.call_site_stack.pop()
                        else:
                            self.recordGap(f"recursive indirect function body not analysed: {target_name}")
                            self.resumeAfterUnanalysedCall(node)

            if not has_indirect:
                # Unresolved indirect call: there is no callee to walk, so this is a dropped path
                # rather than a no-op and recorded.
                self.recordGap(f"unresolved indirect call at node {node.getId()}")
                self.resumeAfterUnanalysedCall(node)
                if node.getRetICFGNode() and node.getRetICFGNode().getActualRet():
                    lhs_id = node.getRetICFGNode().getActualRet().getId()
                    self.post_abs_trace[node][lhs_id] = pysvf.AbstractValue(pysvf.IntervalValue.top())
            return

        # Handle Direct Calls
        fun_name = callee.getName()

        # Narrow the caller before the body is walked; the body is then analysed as usual,
        # because the return node takes its state from the callee's exit.
        if fun_name in self.ASSUME_HELPERS and not self.applyAssumption(node):
            return

        if fun_name in ["OVERFLOW", "svf_assert", "svf_assert_eq"]:
            self.handleStubFunction(node)
        elif fun_name == "__VERIFIER_nondet_memory" and len(node.getActualParms()) == 2:
            self.handleNondetMemory(node)
        elif fun_name in ["nd", "rand"] or fun_name.startswith("__VERIFIER_nondet_"):
            if node.getRetICFGNode() and node.getRetICFGNode().getActualRet():
                lhs_id = node.getRetICFGNode().getActualRet().getId()
                if fun_name in ("__VERIFIER_nondet_bool", "__VERIFIER_nondet__Bool"):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue(0, 1))
                elif fun_name in ("__VERIFIER_nondet_uchar", "__VERIFIER_nondet_unsigned_char"):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue(0, 255))
                elif fun_name in ("__VERIFIER_nondet_char",):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue(-128, 127))
                elif fun_name in ("__VERIFIER_nondet_ushort",):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue(0, 65535))
                elif fun_name in ("__VERIFIER_nondet_short",):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue(-32768, 32767))
                elif fun_name in ("__VERIFIER_nondet_uint", "__VERIFIER_nondet_ulong", "__VERIFIER_nondet_size_t"):
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue.top())
                else:
                    self.post_abs_trace[node][lhs_id] = AbstractValue(IntervalValue.top())
            self.resumeAfterUnanalysedCall(node)
            if node.getRetICFGNode() and node.getRetICFGNode().getActualRet():
                lhs_id = node.getRetICFGNode().getActualRet().getId()
                self.skipped_states[node.getRetICFGNode()][lhs_id] = self.post_abs_trace[node][lhs_id].clone()
        elif fun_name in ["mem_insert", "str_insert", "malloc", "free", "calloc", "realloc", "alloca", "__builtin_alloca"]:
            self.updateStateOnExtCall(node)
        elif fun_name in self.LIBC_STRING_EXTERNALS:
            self.handleLibcStringCall(node, fun_name)
        elif pysvf.isExtCall(callee):
            # The body is never walked, so the callee's exit gets no state,
            # deal with it here.
            if fun_name in self.SAFE_EXTERNALS:
                self.markCallNeverReturns(node)
            elif fun_name in self.ASSUME_HELPERS:
                # applyAssumption has already applied to the caller's state: resume with it, no gap.
                self.resumeAfterUnanalysedCall(node)
            elif fun_name in self.PURE_EXTERNALS or any(fun_name.startswith(p + ".") for p in self.PURE_EXTERNALS):
                self.resumeAfterUnanalysedCall(node)
            elif self.isMemoryExternal(fun_name):
                self.handleMemoryCall(node, fun_name)
            elif any(fun_name.startswith("__builtin_" + s) for s in self.LIBC_STRING_EXTERNALS):
                clean_name = fun_name[len("__builtin_"):]
                self.handleLibcStringCall(node, clean_name)
            elif fun_name.startswith("__builtin_object_size"):
                self.resumeAfterUnanalysedCall(node)
            else:
                self.recordGap(f"external call not modelled: {fun_name}")
                self.resumeAfterUnanalysedCall(node)
        # Break direct recursive cycles using absolute string identity
        elif callee in self.recursive_funs or fun_name in self.call_site_stack:
            self.recordGap(f"recursive function body not analysed: {fun_name}")
            self.resumeAfterUnanalysedCall(node)
            return
        else:
            fun_entry = self.svfir.getICFG().getFunEntryICFGNode(callee)
            old_entry_state = self.post_abs_trace.get(fun_entry)
            old_entry_lifetime = self.post_lifetime_trace.get(fun_entry, {}).copy() if fun_entry in self.post_lifetime_trace else None
            old_entry_alloc_count = self.post_alloc_count_trace.get(fun_entry, {}).copy() if fun_entry in self.post_alloc_count_trace else None
            old_entry_pointer_init = self.post_pointer_init_trace.get(fun_entry, {}).copy() if fun_entry in self.post_pointer_init_trace else None
            old_entry_offsets = self.post_ptr_offset_trace.get(fun_entry)
            if old_entry_offsets is not None:
                old_entry_offsets = old_entry_offsets.copy()

            # Fast-path: Only analyze the callee if the incoming state shifted across any domain
            is_feasible, merged_as = self.mergeStatesFromPredecessors(fun_entry)
            if not is_feasible:
                return

            new_entry_lifetime = self.pre_lifetime_trace.get(fun_entry, {})
            new_entry_alloc_count = self.pre_alloc_count_trace.get(fun_entry, {})
            new_entry_offsets = self.pre_ptr_offset_trace.get(fun_entry, {})
            new_entry_pointer_init = self.pre_pointer_init_trace.get(fun_entry, {})

            offsets_changed = (
                old_entry_offsets is None
                or len(old_entry_offsets) != len(new_entry_offsets)
                or any(
                    k not in old_entry_offsets
                    or (v.isInterval() and old_entry_offsets[k].isInterval() and not v.getInterval().equals(old_entry_offsets[k].getInterval()))
                    for k, v in new_entry_offsets.items()
                )
            )

            if (
                old_entry_state is None
                or merged_as != old_entry_state
                or old_entry_lifetime != new_entry_lifetime
                or old_entry_alloc_count != new_entry_alloc_count
                or old_entry_pointer_init != new_entry_pointer_init
                or offsets_changed
            ):
                self.call_site_stack.append(fun_name)
                self.handleFunction(fun_entry)
                self.call_site_stack.pop()

    """
    Handle stub functions such as 'svf_assert' and 'OVERFLOW'.

    This function processes specific stub functions in the program's control flow graph (CFG)
    to validate assertions or detect buffer overflows. It performs the following tasks:

    1. For 'svf_assert':
       - Adds the call node to the set of assertion points.
       - Checks the abstract state of the argument to determine if the assertion is valid.
       - If the assertion is invalid or unsatisfiable, raises an error.

    2. For 'OVERFLOW':
       - Adds the call node to the set of assertion points.
       - Checks if the right-hand side (RHS) value is an address.
       - Iterates through the addresses to calculate the access offset and compare it
         with the object size to detect buffer overflows.
       - If a buffer overflow is detected, records the overflow node and prints a success message.
       - If no overflow is detected, raises an error.

    :param call_node: The call node representing the stub function in the CFG.
    :type call_node: pysvf.CallICFGNode
    """
    def handleStubFunction(self, callNode: pysvf.CallICFGNode):
        # Get the callee function associated with the call site
        if callNode.getCalledFunction().getName() == "svf_assert":
            self.assert_points.add(callNode)
            # If the condition is false, the program is infeasible
            arg0 = callNode.getArgument(0).getId()
            abstract_state = self.post_abs_trace[callNode]

            # Check if the interval for the argument is infinite
            if abstract_state[arg0].getInterval().isTop():
                raise AssertionError(f"svf_assert Fail. {callNode}")
            else:
                if (abstract_state[arg0].getInterval().equals(IntervalValue(1, 1)) or
                        abstract_state[arg0].getInterval().equals(IntervalValue(-1, -1))):
                    log(f"The assertion ({callNode}) is successfully verified!!", category=Log.TRACE)
                else:
                    raise AssertionError(f"The assertion ({callNode}) is unsatisfiable!!")

        elif callNode.getCalledFunction().getName() == "OVERFLOW":
            # If the condition is false, the program is infeasible
            self.assert_points.add(callNode)
            arg0 = callNode.getArgument(0).getId()
            arg1 = callNode.getArgument(1).getId()

            abstract_state = self.post_abs_trace[callNode]
            gep_rhs_val = abstract_state[arg0]

            # Check if the RHS value is an address
            if gep_rhs_val.isAddr():
                overflow = False
                for addr in gep_rhs_val.getAddrs():
                    access_offset = abstract_state[arg1].getInterval().getIntNumeral()
                    obj_id = abstract_state.getIDFromAddr(addr)
                    gep_lhs_obj_var = self.svfir.getGNode(obj_id).asGepObjVar()
                    size = self.svfir.getBaseObject(obj_id).getByteSizeOfObj()

                    if self.buf_overflow_helper.hasGepObjOffsetFromBase(gep_lhs_obj_var):
                        overflow = (
                                int(self.buf_overflow_helper.getGepObjOffsetFromBase(gep_lhs_obj_var).ub())
                                + access_offset >= size
                        )
                        if overflow:
                            log("obj len: {}, you want to access: {}.".format(size, access_offset), category=Log.MEMORY)
                    else:
                        raise AssertionError("Pointer not found in gepObjOffsetFromBase")

                if overflow:
                    log("Your implementation successfully detected the buffer overflow", category=Log.MEMORY)
                else:
                    raise AssertionError(f"Your implementation failed to detect the buffer overflow! {callNode}")
            else:
                log(f"Your implementation failed to detect the buffer overflow! {callNode}")
                assert False
    """
    Join Lifetime
    """
    def joinLifetime(self, lhs: Lifetime, rhs: Lifetime) -> Lifetime:
        if lhs == rhs:
            return lhs

        # disagreement means the object may or may not be freed
        return Lifetime.MAY_FREED

    """
    Join Allocation
    """
    def joinAllocCount(self, lhs: AllocationCount,
                   rhs: AllocationCount) -> AllocationCount:

        if lhs == rhs:
            return lhs

        if lhs == AllocationCount.MANY or rhs == AllocationCount.MANY:
            return AllocationCount.MANY

        # ZERO ⊔ ONE means there may be zero or one allocation.
        # With this small domain, conservatively promote it.
        return AllocationCount.MANY

    def joinAllocCountMaps(self, dst, src):
        for obj_id, src_count in src.items():
            if obj_id not in dst:
                dst[obj_id] = src_count
            else:
                dst[obj_id] = self.joinAllocCount(dst[obj_id], src_count)

    """
    Merge abstract states from the predecessors of a given ICFG node.

    This function collects and combines the abstract states from all incoming edges
    of the specified ICFG node. It ensures that the abstract state of the current node
    is consistent with the states of its predecessors. The merging process involves
    joining the abstract states from all valid incoming edges.

    Steps:
    1. Initialize an empty abstract state and a counter for valid incoming edges.
    2. Iterate through all incoming edges of the given block:
       - If the source node of the edge has a post-abstract state, process the edge.
       - For intra-procedural edges with conditions, check branch feasibility.
       - If the branch is feasible, join the source's abstract state with the current state.
       - For inter-procedural or unconditional edges, directly join the source's state.
    3. If no valid incoming edges are found, print an error and return failure.
    4. Return a tuple indicating whether the merge was successful and the merged abstract state.

    :param block: The ICFG node whose predecessors' states are to be merged.
    :type block: pysvf.ICFGNode
    :return: A tuple (is_feasible, merged_state), where:
             - is_feasible (bool): True if at least one predecessor exists, False otherwise.
             - merged_state (AbstractState): The resulting merged abstract state.
    """
    def mergeStatesFromPredecessors(self, block: pysvf.ICFGNode):
        in_edge_num = 0
        unanalysed_preds = 0
        abstract_state = pysvf.AbstractState()

        merged_alloc_state = {}
        merged_lifetime = SharedAuxMap()
        merged_alloc_count = {}
        merged_ptr_offsets = SharedAuxMap()
        feasible_pointer_init_states = []
        preserved_caller_pointer_init = {}

        common_vars = None
        first_feasible_state = None

        is_ret_node = isinstance(block, pysvf.RetICFGNode)
        call_node = block.getCallICFGNode() if is_ret_node else None

        callee_analyzed = False
        if is_ret_node:
            for edge in block.getInEdges():
                src = edge.getSrcNode()
                if isinstance(src, pysvf.FunExitICFGNode) and src in self.post_abs_trace:
                    callee_analyzed = True
                    break

        for edge in block.getInEdges():
            src = edge.getSrcNode()

            if is_ret_node and src == call_node and callee_analyzed:
                continue

            if src in self.retired_post_nodes:
                raise RuntimeError(f"Retired state {src.getId()} still needed by {block.getId()}")

            if src in self.post_abs_trace:
                src_alloc = self.node_to_alloc_state.get(src, {})
                src_lifetime = self.post_lifetime_trace.get(src, {})
                src_alloc_count = self.post_alloc_count_trace.get(src, {})
                src_ptr_offsets = self.post_ptr_offset_trace[src]
                src_pointer_init = self.post_pointer_init_trace.get(src, {})

                src_state = self.post_abs_trace[src]
                exiting_objects = self.scope_exit_objects.get((src, block))
                if exiting_objects:
                    src_lifetime = src_lifetime.copy()
                    for obj_id in exiting_objects:
                        if obj_id in src_lifetime:
                            src_lifetime[obj_id] = Lifetime.MAY_FREED

                edge_feasible = False
                state_for_intersect = src_state

                if isinstance(edge, pysvf.IntraCFGEdge):
                    if edge.getCondition():
                        tmp_es = src_state.clone()
                        tmp_offsets = src_ptr_offsets.copy()
                        self.post_ptr_offset_trace[src] = tmp_offsets

                        try:
                            feasible = self.isBranchFeasible(edge, tmp_es)
                        finally:
                            self.post_ptr_offset_trace[src] = src_ptr_offsets

                        if feasible:
                            abstract_state.joinWith(tmp_es)
                            merged_ptr_offsets.merge(tmp_offsets, self.joinPointerOffset)
                            in_edge_num += 1
                            edge_feasible = True
                            state_for_intersect = tmp_es

                    else:
                        abstract_state.joinWith(src_state)
                        merged_ptr_offsets.merge(src_ptr_offsets, self.joinPointerOffset)
                        in_edge_num += 1
                        edge_feasible = True
                else:
                    abstract_state.joinWith(src_state)
                    merged_ptr_offsets.merge(src_ptr_offsets, self.joinPointerOffset)
                    in_edge_num += 1
                    edge_feasible = True

                if edge_feasible:
                    feasible_pointer_init_states.append(src_pointer_init.copy())
                    for obj_id, addr in src_alloc.items():
                        merged_alloc_state[obj_id] = addr
                    merged_lifetime.merge(src_lifetime, self.joinLifetime)
                    self.joinAllocCountMaps(merged_alloc_count, src_alloc_count)

                    if first_feasible_state is None:
                        first_feasible_state = state_for_intersect
                    else:
                        if common_vars is None:
                            common_vars = set(first_feasible_state.getVarToVal())
                        common_vars.intersection_update(state_for_intersect.getVarToVal())

            elif edge.getSrcNode() not in self.infeasible_nodes:
                unanalysed_preds += 1

        # Enforce intersection for local variables (Test 1 Fix)
        # We must NOT intersect LocToVal, as that deletes heap states from conditionally executed paths.
        if in_edge_num > 1 and common_vars is not None:
            cleaned_state = pysvf.AbstractState()

            # Keep all memory locations (union semantics for memory are correct)
            for obj_id, val in abstract_state.getLocToVal().items():
                cleaned_state.store(obj_id, val.clone())

            # Extract variables required by Phi statements at this merge block
            phi_op_vars = set()
            phi_node = block
            phi_nodes_seen = set()
            while phi_node not in phi_nodes_seen:
                phi_nodes_seen.add(phi_node)
                phis = [stmt for stmt in phi_node.getSVFStmts() if isinstance(stmt, pysvf.PhiStmt)]
                if not phis:
                    break
                for phi in phis:
                    for operand in range(phi.getOpVarNum()):
                        phi_op_vars.add(phi.getOpVar(operand).getId())
                successors = list(phi_node.getOutEdges())
                if len(successors) != 1:
                    break
                edge = successors[0]
                if not isinstance(edge, pysvf.IntraCFGEdge) or edge.getCondition() is not None:
                    break
                successor = edge.getDstNode()
                if successor.getFun() != block.getFun() or len(list(successor.getInEdges())) != 1:
                    break
                phi_node = successor

            # Filter variables: keep if in common_vars, a phi operand, or a global/constant/heap
            for var_id, val in abstract_state.getVarToVal().items():
                if var_id in common_vars or var_id in phi_op_vars:
                    cleaned_state[var_id] = val.clone()
                else:
                    var = self.svfir.getGNode(var_id)
                    if not hasattr(var, 'getFunction') or var.getFunction() is None:
                        cleaned_state[var_id] = val.clone()

            abstract_state = cleaned_state

        # Strip caller-local variables at FunEntryICFGNode (Test 2 Fix)
        if isinstance(block, pysvf.FunEntryICFGNode) and in_edge_num > 0:
            filtered_state = pysvf.AbstractState()
            callee_fun = block.getFun()

            for obj_id, val in abstract_state.getLocToVal().items():
                filtered_state.store(obj_id, val.clone())

            for var_id, val in abstract_state.getVarToVal().items():
                var = self.svfir.getGNode(var_id)
                # Keep if it's a global/constant/heap, OR if it belongs to the callee
                if not hasattr(var, 'getFunction') or var.getFunction() is None or var.getFunction() == callee_fun:
                    filtered_state[var_id] = val.clone()

            abstract_state = filtered_state

        # Preserve caller-local variable states across analyzed calls (RetICFGNode Fix)
        if is_ret_node and callee_analyzed and call_node is not None and call_node in self.post_abs_trace:
            caller_state = self.post_abs_trace[call_node]
            for var_id, val in caller_state.getVarToVal().items():
                if not abstract_state.inVarToValTable(var_id):
                    abstract_state[var_id] = val.clone()
            for k, v in self.post_ptr_offset_trace.get(call_node, {}).items():
                if k not in merged_ptr_offsets:
                    merged_ptr_offsets[k] = v.clone()
            for obj_id, addr in self.node_to_alloc_state.get(call_node, {}).items():
                if obj_id not in merged_alloc_state:
                    merged_alloc_state[obj_id] = addr
            for obj_id, lt in self.post_lifetime_trace.get(call_node, {}).items():
                if obj_id not in merged_lifetime:
                    merged_lifetime[obj_id] = lt
            for obj_id, ac in self.post_alloc_count_trace.get(call_node, {}).items():
                if obj_id not in merged_alloc_count:
                    merged_alloc_count[obj_id] = ac

            # Caller-local pointer facts must survive the call/return edge.
            preserved_caller_pointer_init = self.post_pointer_init_trace.get(
                call_node, {}
            ).copy()

        if block in self.skipped_states:
            if first_feasible_state is not None and common_vars is None:
                common_vars = set(first_feasible_state.getVarToVal())
            abstract_state.joinWith(self.skipped_states[block])
            merged_lifetime.merge(self.skipped_lifetime_states[block], self.joinLifetime)
            merged_ptr_offsets.merge(self.skipped_ptr_offset_states[block], self.joinPointerOffset)
            if hasattr(self, "skipped_alloc_count_states"):
                self.joinAllocCountMaps(merged_alloc_count, self.skipped_alloc_count_states.get(block, {}))
            if hasattr(self, "skipped_alloc_states"):
                for obj_id, addr in self.skipped_alloc_states.get(block, {}).items():
                    merged_alloc_state[obj_id] = addr
            feasible_pointer_init_states.append(
                self.skipped_pointer_init_states.get(block, {}).copy()
            )
            in_edge_num += 1

        if in_edge_num == 0:
            log(f"No predecessors for block {block.getId()}", category=Log.TRACE)
            if unanalysed_preds:
                self.orphan_nodes.add(block)
            return (False, None)

        self.node_to_alloc_state[block] = merged_alloc_state
        self.pre_lifetime_trace[block] = merged_lifetime
        self.pre_alloc_count_trace[block] = merged_alloc_count
        self.pre_ptr_offset_trace[block] = merged_ptr_offsets
        merged_pointer_init = self.joinPointerInitPredecessors(
            feasible_pointer_init_states
        )
        merged_pointer_init.update(preserved_caller_pointer_init)

        # Do not carry unrelated caller SSA facts into a callee. CallPE transfer
        # below obtains the actual argument fact directly from its call node.
        if isinstance(block, pysvf.FunEntryICFGNode):
            callee_fun = block.getFun()
            filtered_init = {}
            for key, value in merged_pointer_init.items():
                if key < 0:
                    filtered_init[key] = value
                    continue
                var = self.svfir.getGNode(key)
                if (not hasattr(var, 'getFunction') or var.getFunction() is None
                        or var.getFunction() == callee_fun):
                    filtered_init[key] = value
            merged_pointer_init = filtered_init

        self.pre_pointer_init_trace[block] = merged_pointer_init

        return (True, abstract_state)


    def isBranchFeasible(self, intraEdge: pysvf.IntraCFGEdge, abstractState:  pysvf.AbstractState) -> bool :
        cmp_var = intraEdge.getCondition()
        if cmp_var is None:
            return True
        condition = abstractState.getVar(cmp_var.getId())
        successor = intraEdge.getSuccessorCondValue()
        if condition.isInterval():
            feasible_values = condition.getInterval().clone()
            feasible_values.meet_with(IntervalValue(successor, successor))
            # meet_with yields an inverted interval, not bottom, for disjoint operands.
            if self.intervalIsEmpty(feasible_values):
                return False
        # Also narrow the cmp operands, not just the i1 result; False = dead branch.
        return self.refineOnBranch(cmp_var, successor, abstractState)


    # Floats absent deliberately: with NaN, !(a < b) is not (a >= b).
    NEGATED_ICMP = {
        Predicate.ICMP_SLT: Predicate.ICMP_SGE, Predicate.ICMP_SGE: Predicate.ICMP_SLT,
        Predicate.ICMP_SLE: Predicate.ICMP_SGT, Predicate.ICMP_SGT: Predicate.ICMP_SLE,
        Predicate.ICMP_ULT: Predicate.ICMP_UGE, Predicate.ICMP_UGE: Predicate.ICMP_ULT,
        Predicate.ICMP_ULE: Predicate.ICMP_UGT, Predicate.ICMP_UGT: Predicate.ICMP_ULE,
        Predicate.ICMP_EQ: Predicate.ICMP_NE, Predicate.ICMP_NE: Predicate.ICMP_EQ,
    }
    UNSIGNED_ICMP = {Predicate.ICMP_ULT, Predicate.ICMP_ULE,
                     Predicate.ICMP_UGT, Predicate.ICMP_UGE}
    SIGNED_ICMP = {Predicate.ICMP_SLT, Predicate.ICMP_SLE,
                   Predicate.ICMP_SGT, Predicate.ICMP_SGE}
    ORDERED_ICMP = SIGNED_ICMP | UNSIGNED_ICMP
    STRICT_ICMP = {Predicate.ICMP_SLT, Predicate.ICMP_SGT,
                   Predicate.ICMP_ULT, Predicate.ICMP_UGT}
    GREATER_ICMP = {Predicate.ICMP_SGT, Predicate.ICMP_SGE,
                    Predicate.ICMP_UGT, Predicate.ICMP_UGE}

    @staticmethod
    def intervalIsEmpty(iv: pysvf.IntervalValue) -> bool:
        # IntervalValue(5, 4).isBottom() is False, so compare the bounds directly.
        return iv.isBottom() or iv.lb() > iv.ub()

    def refineOnBranch(self, cmp_var, successor: int, abstract_state) -> bool:
        """Narrow the cmp operands given this edge was taken; False if that makes it infeasible."""
        in_edges = cmp_var.getInEdges()
        if len(in_edges) == 0:
            return True
        cmp = in_edges[0]
        if not isinstance(cmp, pysvf.CmpStmt):
            return True
        try:
            predicate = Predicate(int(cmp.getPredicate()))
        except ValueError:
            return True
        if predicate not in self.NEGATED_ICMP:
            # float or unrecognised predicate: no refinement
            return True
        if successor == 0:
            predicate = self.NEGATED_ICMP[predicate]
        elif successor != 1:
            return True

        op0, op1 = cmp.getOpVar(0), cmp.getOpVar(1)
        id0, id1 = op0.getId(), op1.getId()
        v0, v1 = abstract_state.getVar(id0), abstract_state.getVar(id1)
        node = cmp.getICFGNode()

        # --- Pointer Refinement Logic ---
        if v0.isAddr() or v1.isAddr():
            addr_id = id0 if v0.isAddr() else id1
            other_v = v1 if v0.isAddr() else v0

            is_other_null = False
            if other_v.isAddr() and len(other_v.getAddrs()) == 1 and (0 in other_v.getAddrs() or pysvf.NullMemAddr in other_v.getAddrs()):
                is_other_null = True
            elif other_v.isInterval() and other_v.getInterval().is_zero():
                is_other_null = True

            if is_other_null:
                addr_val = abstract_state.getVar(addr_id)
                addrs = set(addr_val.getAddrs())

                if predicate == Predicate.ICMP_EQ:
                    if 0 in addrs or pysvf.NullMemAddr in addrs:
                        null_val = 0 if 0 in addrs else pysvf.NullMemAddr
                        abstract_state[addr_id] = pysvf.AbstractValue(pysvf.AddressValue(null_val))
                        self.refineLoadedCell(op0 if addr_id == id0 else op1, cmp, pysvf.AddressValue(null_val), abstract_state)
                    else:
                        return False
                elif predicate == Predicate.ICMP_NE:
                    addrs.discard(0)
                    addrs.discard(pysvf.NullMemAddr)
                    if len(addrs) == 0:
                        return False
                    abstract_state[addr_id] = pysvf.AbstractValue(pysvf.AddressValue(addrs))
                    self.refineLoadedCell(op0 if addr_id == id0 else op1, cmp, pysvf.AddressValue(addrs), abstract_state)
            elif v0.isAddr() and v1.isAddr():
                addrs0 = set(v0.getAddrs())
                addrs1 = set(v1.getAddrs())
                if pysvf.BlackHoleObjAddr in addrs0 or pysvf.BlackHoleObjAddr in addrs1:
                    return True
                common_bases = addrs0.intersection(addrs1)

                # Different objects cannot be equal.
                if predicate == Predicate.ICMP_EQ and not common_bases:
                    return False

                # Different objects are definitely unequal.
                # Do not compare their offsets.
                if predicate == Predicate.ICMP_NE and not common_bases:
                    return True

                if predicate == Predicate.ICMP_NE and len(addrs0) == 1 and addrs0 == addrs1:
                    if node in self.post_ptr_offset_trace:
                        off0 = self.post_ptr_offset_trace[node].get(id0)
                        off1 = self.post_ptr_offset_trace[node].get(id1)

                        if off0 and off1 and off0.isInterval() and off1.isInterval():
                            if (
                                off0.getInterval().is_numeral()
                                and off0.getInterval().equals(off1.getInterval())
                            ):
                                return False

            # Pointer Offset Narrowing for Pointer Comparisons (e.g. ptr1 < ptr2) ---
            # skip unless both point to the same single object
            same_object = (v0.isAddr() and v1.isAddr() and len(v0.getAddrs()) == 1
                           and set(v0.getAddrs()) == set(v1.getAddrs()))

            if same_object and node in self.post_ptr_offset_trace:
                ptr_offsets = self.post_ptr_offset_trace[node]
                off0 = ptr_offsets.get(id0)
                off1 = ptr_offsets.get(id1)

                if off0 and off1 and off0.isInterval() and off1.isInterval():
                    # Mathematically slice the offset intervals based on the comparison
                    refined_pair = self.refineIntervalPair(predicate, off0.getInterval(), off1.getInterval())
                    if refined_pair is not None:
                        r0, r1 = refined_pair
                        if self.intervalIsEmpty(r0) or self.intervalIsEmpty(r1):
                            return False # Mathematically dead branch

                        ptr_offsets[id0] = pysvf.AbstractValue(r0)
                        ptr_offsets[id1] = pysvf.AbstractValue(r1)

                        # Apply back to stack memory to ensure the loop doesn't re-explode next iteration
                        self.refineLoadedCellOffset(op0, cmp, r0, ptr_offsets, abstract_state)
                        self.refineLoadedCellOffset(op1, cmp, r1, ptr_offsets, abstract_state)

            return True

        # --- Original Interval Refinement Logic ---
        if not (v0.isInterval() and v1.isInterval()):
            return True

        i0, i1 = v0.getInterval(), v1.getInterval()
        if self.intervalIsEmpty(i0) or self.intervalIsEmpty(i1):
            return True

        if predicate in self.ORDERED_ICMP:
            refined_pair = self.refineIntegerOrder(cmp, predicate, i0, i1)
        else:
            refined_pair = self.refineIntegerEquality(cmp, predicate, i0, i1)
        if refined_pair is None:
            return True
        r0, r1 = refined_pair
        if self.intervalIsEmpty(r0) or self.intervalIsEmpty(r1):
            return False

        for var, var_id, refined, original in ((op0, id0, r0, i0), (op1, id1, r1, i1)):
            if refined == original:
                continue
            abstract_state[var_id] = pysvf.AbstractValue(refined)
            self.refineLoadedCell(var, cmp, refined, abstract_state)
        return True


    def refineLoadedCellOffset(self, var, cmp, refined, ptr_offsets, abstract_state):
        """Helper to write the narrowed offset back to the stack pointer cell."""
        in_edges = var.getInEdges()
        if len(in_edges) == 0:
            return
        load = in_edges[0]
        if not isinstance(load, pysvf.LoadStmt):
            return
        if not self.loadReachesCmpUnmodified(load, cmp):
            return

        pointer = abstract_state.getVar(load.getRHSVarID())
        if not pointer.isAddr():
            return

        addrs = list(pointer.getAddrs())
        if len(addrs) != 1 or self.needsWeakUpdate(abstract_state, addrs):
            return

        # Write the narrowed offset back to both raw and canonical memory key trackers
        mem_key = -addrs[0]
        canon_key = -self._getCanonicalMemObjId(abstract_state, addrs[0])
        ptr_offsets[mem_key] = pysvf.AbstractValue(refined)
        ptr_offsets[canon_key] = pysvf.AbstractValue(refined)

    def refineIntervalPair(
        self, predicate: Predicate, i0: IntervalValue, i1: IntervalValue
    ) -> Optional[tuple[IntervalValue, IntervalValue]]:
        """Given `i0 <predicate> i1` holds, return narrowed (i0, i1), or None."""
        one = pysvf.BoundedInt(1)
        lo0, hi0, lo1, hi1 = i0.lb(), i0.ub(), i1.lb(), i1.ub()

        if predicate in (Predicate.ICMP_SLT, Predicate.ICMP_ULT):      # i0 < i1
            return (IntervalValue(lo0, min(hi0, hi1 - one)),
                    IntervalValue(max(lo1, lo0 + one), hi1))
        if predicate in (Predicate.ICMP_SLE, Predicate.ICMP_ULE):      # i0 <= i1
            return (IntervalValue(lo0, min(hi0, hi1)),
                    IntervalValue(max(lo1, lo0), hi1))
        if predicate in (Predicate.ICMP_SGT, Predicate.ICMP_UGT):      # i0 > i1
            return (IntervalValue(max(lo0, lo1 + one), hi0),
                    IntervalValue(lo1, min(hi1, hi0 - one)))
        if predicate in (Predicate.ICMP_SGE, Predicate.ICMP_UGE):      # i0 >= i1
            return (IntervalValue(max(lo0, lo1), hi0),
                    IntervalValue(lo1, min(hi1, hi0)))
        if predicate == Predicate.ICMP_EQ:        # both sides collapse to the overlap
            meet = i0.clone()
            meet.meet_with(i1)
            return (meet, meet.clone())
        if predicate == Predicate.ICMP_NE:
            # An interval has no hole, so only trim a bound against a singleton.
            n0, n1 = i0.clone(), i1.clone()
            if lo1 == hi1:
                if lo0 == lo1:
                    n0 = IntervalValue(lo0 + one, hi0)
                elif hi0 == hi1:
                    n0 = IntervalValue(lo0, hi0 - one)
            if lo0 == hi0:
                if lo1 == lo0:
                    n1 = IntervalValue(lo1 + one, hi1)
                elif hi1 == hi0:
                    n1 = IntervalValue(lo1, hi1 - one)
            return (n0, n1)
        return None

    def loadReachesCmpUnmodified(self, load, cmp, max_steps: int = 8) -> bool:
        """True when `load` reaches `cmp` on one straight-line chain with no intervening store."""
        load_node, node = load.getICFGNode(), cmp.getICFGNode()
        stmts = list(node.getSVFStmts())
        try:
            upto = stmts.index(cmp)
        except ValueError:
            return False
        if any(isinstance(st, pysvf.StoreStmt) for st in stmts[:upto]):
            return False
        steps = 0
        while node != load_node:
            if steps >= max_steps:
                return False
            in_edges = list(node.getInEdges())
            # More than one predecessor is a merge: the loaded value may be stale.
            if len(in_edges) != 1 or not isinstance(in_edges[0], pysvf.IntraCFGEdge):
                return False
            node = in_edges[0].getSrcNode()
            if node != load_node and any(isinstance(st, pysvf.StoreStmt)
                                        for st in node.getSVFStmts()):
                return False
            steps += 1
        tail = list(load_node.getSVFStmts())
        try:
            after = tail.index(load) + 1
        except ValueError:
            return False
        return not any(isinstance(st, pysvf.StoreStmt) for st in tail[after:])

    def refineLoadedCell(self, var, cmp, refined, abstract_state):
        """Also narrow the memory cell the compared value was loaded from. At -O0 each use
        re-loads it, so narrowing only the loaded value would be lost."""
        in_edges = var.getInEdges()
        if len(in_edges) == 0:
            return
        load = in_edges[0]
        if not isinstance(load, pysvf.LoadStmt):
            return
        if not self.loadReachesCmpUnmodified(load, cmp):
            return
        pointer = abstract_state.getVar(load.getRHSVarID())
        if not pointer.isAddr():
            return
        addrs = list(pointer.getAddrs())
        # A single SVF address can represent multiple concrete cells. The
        # comparison constrains the one loaded value, not the whole summary.
        if len(addrs) != 1 or self.needsWeakUpdate(abstract_state, addrs):
            return
        abstract_state.store(addrs[0], AbstractValue(refined))





    def ensureAllAssertsValidated(self):
        svf_assert_to_be_verified = 0
        overflow_assert_to_be_verified = 0

        for node in self.svfir.getICFG().getNodes():
            if isinstance(node, pysvf.CallICFGNode):
                called_function = node.getCalledFunction()
                if called_function:
                    function_name = called_function.getName()
                    if function_name in ["svf_assert", "OVERFLOW"]:
                        if function_name == "svf_assert":
                            svf_assert_to_be_verified += 1
                        elif function_name == "OVERFLOW":
                            overflow_assert_to_be_verified += 1
                        else:
                            pass

                        if node not in self.assert_points:
                            raise AssertionError(
                                f"The stub function callsite (svf_assert or OVERFLOW) has not been checked: {node}"
                            )

        assert overflow_assert_to_be_verified <= len(self.buf_overflow_helper.node_to_bug_info), \
            "The number of stub asserts (ground truth) should <= the number of overflow reported"




    """
    Perform the main analysis of the program.

    This function initializes the Weak Topological Order (WTO) for all functions,
    processes the global ICFG node, and analyzes the main function if it exists.
    It ensures that the abstract states are properly initialized and updated
    throughout the analysis.

    Steps:
    1. Initialize the WTO for all functions in the program.
    2. Process the global ICFG node to initialize its abstract state.
    3. If the main function exists:
       - Initialize its arguments as top to represent all possible inputs.
       - Process its WTO components to analyze its control flow.
    """
    def analyse(self):
        log("Entering Debugging")
        self.initWto()
        self.handleGlobalNode()
        # Process the main function if it exists
        main_fun = self.svfir.getFunObjVar("main")
        if main_fun:
            # Arguments of main are initialized as top to represent all possible inputs
            for i in range(main_fun.arg_size()):
                as_state = self.pre_abs_trace[self.icfg.getGlobalICFGNode()]
                as_state[main_fun.getArg(i).getId()] = IntervalValue.top()

            self.handleFunction(self.icfg.getFunEntryICFGNode(main_fun))

            self.finaliseGaps()
            reached = self.post_abs_trace.keys() | self.retired_post_nodes

            # Filter out any bugs recorded on nodes that turned out to be infeasible after narrowing
            for key in ("bufferoverflow", "nulldereference", "invaliddereference", "useafterfree", "doublefree", "badfree"):
                self.results[key] = [
                    n for n in self.results[key]
                    if (n.getICFGNode() if isinstance(n, pysvf.SVFStmt) else n) in reached
                    and (n.getICFGNode() if isinstance(n, pysvf.SVFStmt) else n) not in self.infeasible_nodes
                ]

            #Memory Leak Detection at Program Exit
            main_exit = None
            for node in self.icfg.getNodes():
                if node.isFunExit() and node.getFun() == main_fun:
                    main_exit = node
                    break

            if main_exit and main_exit in self.post_abs_trace and main_exit not in self.infeasible_nodes:
                final_alloc_state = self.node_to_alloc_state.get(main_exit, {})
                final_abstract_state = self.post_abs_trace.get(main_exit, pysvf.AbstractState())
                final_lifetime_state = self.post_lifetime_trace.get(main_exit,{})

                for obj_id, addr in final_alloc_state.items():
                    # Check if the allocated address was ever natively freed
                    lifetime = final_lifetime_state.get(obj_id, Lifetime.ALLOCATED)

                    if lifetime == Lifetime.ALLOCATED:
                        msg = (
                            f"Memory Leak detected: Object {obj_id} "
                            f"(Address {addr}) was never freed."
                        )
                        self.buf_overflow_helper.reportMemoryLeak(main_exit, msg)
                        self.results["memoryleak"].append(obj_id)
                    elif lifetime == Lifetime.MAY_FREED:
                        self.recordMemoryGap(f"Object {obj_id} may be leaked (MAY_FREED at exit)")
            else:
                log("Warning: Could not locate the exit node for the main function.")
        else:
            assert False, "Main function not found"
        self.ensureAllAssertsValidated()

        if self.results["incomplete"]:
            log(f"INCOMPLETE GAPS ({len(self.results['incomplete'])}): {self.results['incomplete']}")

        self.buf_overflow_helper.printReport()


    """
    Update the abstract state based on the given statement.
    This function updates the abstract state based on the given statement.
    """
    def updateAbsState(self, stmt:pysvf.SVFStmt):
        if isinstance(stmt, pysvf.AddrStmt):
            self.updateStateOnAddr(stmt)
        elif isinstance(stmt, pysvf.BinaryOPStmt):
            self.updateStateOnBinary(stmt)
        elif isinstance(stmt, pysvf.CmpStmt):
            self.updateStateOnCmp(stmt)
        elif isinstance(stmt, pysvf.LoadStmt):
            self.updateStateOnLoad(stmt)
        elif isinstance(stmt, pysvf.StoreStmt):
            self.updateStateOnStore(stmt)
        elif isinstance(stmt, pysvf.CopyStmt):
            self.updateStateOnCopy(stmt)
        elif isinstance(stmt, pysvf.GepStmt):
            self.updateStateOnGep(stmt)
        #phi
        elif isinstance(stmt, pysvf.PhiStmt):
            self.updateStateOnPhi(stmt)
        # callpe
        elif isinstance(stmt, pysvf.CallPE):
            self.updateStateOnCall(stmt)
        # retpe
        elif isinstance(stmt, pysvf.RetPE):
            self.updateStateOnRet(stmt)
        #select
        elif isinstance(stmt, pysvf.SelectStmt):
            self.updateStateOnSelect(stmt)
        elif isinstance(stmt, pysvf.UnaryOPStmt) or isinstance(stmt, pysvf.BranchStmt):
            pass
        else:
            raise AssertionError("Unhandled statement type")

    """
    Initialize an object variable in the abstract state.

    This function determines the initial abstract value for a given object variable
    based on its type and properties. It handles various types of object variables,
    including constants, global variables, and complex structures, and assigns
    appropriate abstract values such as intervals or addresses.

    Steps:
    1. Retrieve the base object associated with the given object variable.
    2. Check the type of the object variable:
       - For constant integer or floating-point variables, return their exact value as an interval.
       - For null pointers, return an interval representing zero.
       - For global variables, return an address value based on a virtual memory address.
       - For constant arrays or structures, return a top interval to represent unknown values.
    3. For other types of object variables, return an address value based on a virtual memory address.

    :param obj_var: The object variable to initialize.
    :type obj_var: pysvf.ObjVar
    :return: The initialized abstract value for the object variable.
    :rtype: pysvf.AbstractValue
    """
    def initObjVar(self, objVar: pysvf.ObjVar):
        try:
            var_id = objVar.getId()
            obj = self.svfir.getBaseObject(var_id).asBaseObjVar()
            if obj.isConstDataObjVar() or obj.isConstantArray() or obj.isConstantStruct():
                if isinstance(objVar, pysvf.ConstIntObjVar):
                    numeral = objVar.getSExtValue()
                    # 1 bit int fix boolean
                    if numeral == -1 and objVar.getZExtValue() == 1:
                        numeral = 1
                    return IntervalValue(numeral, numeral)

                elif isinstance(objVar, pysvf.ConstFPObjVar):
                    native_state = pysvf.AbstractState()
                    native_state.initObjVar(objVar)
                    return native_state[objVar.getId()].getInterval().clone()

                elif isinstance(objVar, pysvf.ConstNullPtrObjVar):
                    return AddressValue(pysvf.NullMemAddr)

                elif isinstance(objVar, pysvf.GlobalObjVar):
                    return AddressValue(self.getVirtualMemAddress(var_id))

                elif obj.isConstantArray() or obj.isConstantStruct():
                    return IntervalValue.top()
                else:
                    return IntervalValue.top()
            else:
                return AddressValue(self.getVirtualMemAddress(var_id))
        except UnknownException as e:
            log(f"pysvf: Unsupported operation with {repr(e)}.")
            log_exception(e)
            raise


    def updateStateOnAddr(self, addr: pysvf.AddrStmt):
        ## Lecture week 8 algorithm
        # Get node from addr
        node = addr.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        assert isinstance(abstract_state, AbstractState)
        # Create an object variable
        mem_object = self.initObjVar(addr.getRHSVar().asObjVar())
        abstract_state[addr.getRHSVarID()] = AbstractValue(mem_object)
        abstract_state[addr.getLHSVarID()] = abstract_state[addr.getRHSVarID()]

        # Register stack storage in the precise lifetime map. The native SVF
        # state only records addresses after they may have died.
        base_obj = self.svfir.getBaseObject(addr.getRHSVarID())
        if base_obj is not None and base_obj.isStack():
            obj_id = base_obj.getId()
            owner = base_obj.getFunction()
            if owner is None:
                owner = node.getFun()
            self.function_to_stack_obj_ids.setdefault(owner, set()).add(obj_id)
            self.post_lifetime_trace[node][obj_id] = Lifetime.ALLOCATED

            if not base_obj.isConstantByteSize() or base_obj.getByteSizeOfObj() == 0:
                size_iv = self.getDynamicAllocaByteSize(addr, base_obj, abstract_state)
                if size_iv is None:
                    try:
                        self.ae_manager.updateAbsState(node, abstract_state)
                        alloca_size = self.ae_manager.getAllocaInstByteSize(addr)
                        if alloca_size > 0:
                            size_iv = pysvf.IntervalValue(alloca_size, alloca_size)
                    except Exception:
                        pass
                if size_iv is not None:
                    if obj_id in self.alloc_size_trace:
                        self.alloc_size_trace[obj_id].join_with(size_iv)
                    else:
                        self.alloc_size_trace[obj_id] = size_iv

        ## Tracking pointers offset
        ptr_offsets = self.post_ptr_offset_trace[node]
        ptr_offsets[addr.getLHSVarID()] = AbstractValue(pysvf.IntervalValue(0, 0))
        self.setPointerInitState(
            node, addr.getLHSVarID(), PointerInit.INITIALIZED
        )


    def getDynamicAllocaByteSize(self, addr: pysvf.AddrStmt, base_obj, abstract_state) -> Optional[pysvf.IntervalValue]:
        """Byte size of a variable-length alloca: element size * product of the
        array-size operands (LLVM `alloca T, %n`), or None if it cannot be bounded."""
        try:
            dims = addr.getArrSize()
            elem_type = base_obj.getType()
            elem_size = elem_type.getByteSize() if elem_type is not None else 0
        except Exception:
            return None
        if not dims or elem_size <= 0:
            return None

        size_iv = pysvf.IntervalValue(elem_size, elem_size)
        for dim in dims:
            dim_id = dim.getId()
            if not abstract_state.inVarToValTable(dim_id):
                return None
            dim_val = abstract_state.getVar(dim_id)
            if not dim_val.isInterval() or self.intervalIsEmpty(dim_val.getInterval()):
                return None
            size_iv = size_iv * dim_val.getInterval()

        # A negative size is undefined behaviour; only non-negative sizes can be allocated.
        zero = pysvf.BoundedInt(0)
        if size_iv.ub() < zero:
            return None
        if size_iv.lb() < zero:
            size_iv = pysvf.IntervalValue(zero, size_iv.ub())
        return size_iv

    def integerCmpModulus(self, cmp):
        res_id = cmp.getResId()
        if res_id not in self.integer_cmp_moduli:
            # PySVF exposes the allocation size of a type, not its LLVM bit
            # width. For example, i1 and i8 both occupy a byte.
            match = re.search(r"= icmp \w+ i([1-9][0-9]*)\b", cmp.getRes().toString())
            width = int(match[1]) if match else 0
            self.integer_cmp_moduli[res_id] = 1 << width if 0 < width <= 64 else None
        return self.integer_cmp_moduli[res_id]

    @staticmethod
    def integerResidueRanges(interval, modulus, bias=0):
        """At most two sorted ranges of residues, with an optional sign-bit bias."""
        lower, upper = interval.lb(), interval.ub()
        if not lower.is_infinity and not upper.is_infinity:
            low, high = int(lower) + bias, int(upper) + bias
            first_period, first = divmod(low, modulus)
            last_period, last = divmod(high, modulus)
            if first_period == last_period:
                return ((first, last),)
            if high - low < modulus - 1:
                return ((0, last), (first, modulus - 1))
        return ((0, modulus - 1),)

    @staticmethod
    def restrictIntegerInterval(interval, modulus, minimum, maximum, bias=0):
        """Narrow the original interval to the hull of the allowed residues."""
        if minimum > maximum:
            return IntervalValue.bottom()
        lower, upper = interval.lb(), interval.ub()
        first = None
        last = None
        if not lower.is_infinity:
            period, residue = divmod(int(lower) + bias, modulus)
            first = (period * modulus + max(residue, minimum) if residue <= maximum
                     else (period + 1) * modulus + minimum)
            first -= bias
        if not upper.is_infinity:
            period, residue = divmod(int(upper) + bias, modulus)
            last = (period * modulus + min(residue, maximum) if residue >= minimum
                    else (period - 1) * modulus + maximum)
            last -= bias
        if first is not None and last is not None and first > last:
            return IntervalValue.bottom()
        # PySVF cannot store an endpoint outside the signed 64-bit domain.
        if first is not None and first < 1 << 63:
            lower = pysvf.BoundedInt(first)
        if last is not None and last >= -(1 << 63):
            upper = pysvf.BoundedInt(last)
        return IntervalValue(lower, upper)

    def refineIntegerOrder(self, cmp, predicate, lhs, rhs):
        modulus = self.integerCmpModulus(cmp)
        if modulus is None or not (lhs.is_int() and rhs.is_int()):
            return None
        bias = modulus // 2 if predicate in self.SIGNED_ICMP else 0
        reverse = predicate in self.GREATER_ICMP
        if reverse:
            lhs, rhs = rhs, lhs
        strict = predicate in self.STRICT_ICMP
        lo = self.integerResidueRanges(lhs, modulus, bias)[0][0]
        hi = self.integerResidueRanges(rhs, modulus, bias)[-1][1]
        left = self.restrictIntegerInterval(lhs, modulus, 0, hi - strict, bias)
        right = self.restrictIntegerInterval(rhs, modulus, lo + strict, modulus - 1, bias)
        return (right, left) if reverse else (left, right)

    def integerOrder(self, cmp, predicate, lhs, rhs):
        modulus = self.integerCmpModulus(cmp)
        if (modulus is None or not (lhs.is_int() and rhs.is_int())
                or self.intervalIsEmpty(lhs) or self.intervalIsEmpty(rhs)):
            return IntervalValue(0, 1)
        # Rotating the residues by the sign bit puts signed values in order.
        bias = modulus // 2 if predicate in self.SIGNED_ICMP else 0
        if predicate in self.GREATER_ICMP:
            lhs, rhs = rhs, lhs
        strict = predicate in self.STRICT_ICMP
        left = self.integerResidueRanges(lhs, modulus, bias)
        right = self.integerResidueRanges(rhs, modulus, bias)
        lo0, hi0 = left[0][0], left[-1][1]
        lo1, hi1 = right[0][0], right[-1][1]
        return IntervalValue(int(hi0 + strict <= lo1), int(lo0 + strict <= hi1))

    def equalityModulus(self, cmp, lhs, rhs):
        """Use ordinary interval equality where distinct integers cannot alias modulo the width."""
        if not (lhs.is_int() and rhs.is_int()):
            return None
        modulus = self.integerCmpModulus(cmp)
        if modulus is None:
            return None
        lower, upper = min(lhs.lb(), rhs.lb()), max(lhs.ub(), rhs.ub())
        if not lower.is_infinity and not upper.is_infinity and int(upper) - int(lower) < modulus:
            return None
        return modulus

    def integerEquality(self, cmp, predicate, lhs, rhs):
        equal = predicate == Predicate.ICMP_EQ
        if self.intervalIsEmpty(lhs) or self.intervalIsEmpty(rhs):
            return IntervalValue(0, 1)
        modulus = self.equalityModulus(cmp, lhs, rhs)
        if modulus is None:
            return lhs.eq_interval(rhs) if equal else lhs.ne_interval(rhs)
        left, right = self.integerResidueRanges(lhs, modulus), self.integerResidueRanges(rhs, modulus)
        may_equal = any(max(lo0, lo1) <= min(hi0, hi1) for lo0, hi0 in left for lo1, hi1 in right)
        must_equal = len(left) == 1 and left == right and left[0][0] == left[0][1]
        if equal:
            return IntervalValue(int(must_equal), int(may_equal))
        return IntervalValue(int(not may_equal), int(not must_equal))

    def refineIntegerEquality(self, cmp, predicate, lhs, rhs):
        modulus = self.equalityModulus(cmp, lhs, rhs)
        if modulus is None:
            return self.refineIntervalPair(predicate, lhs, rhs)
        left, right = self.integerResidueRanges(lhs, modulus), self.integerResidueRanges(rhs, modulus)
        if predicate == Predicate.ICMP_NE:
            return (self.excludeEqualResidue(lhs, right, modulus),
                    self.excludeEqualResidue(rhs, left, modulus))
        r0, r1 = IntervalValue.bottom(), IntervalValue.bottom()
        for lo0, hi0 in left:
            for lo1, hi1 in right:
                lower, upper = max(lo0, lo1), min(hi0, hi1)
                if lower <= upper:
                    r0.join_with(self.restrictIntegerInterval(lhs, modulus, lower, upper))
                    r1.join_with(self.restrictIntegerInterval(rhs, modulus, lower, upper))
        return r0, r1

    def excludeEqualResidue(self, interval, other_ranges, modulus):
        if len(other_ranges) != 1 or other_ranges[0][0] != other_ranges[0][1]:
            return interval
        value = other_ranges[0][0]
        narrowed = self.restrictIntegerInterval(interval, modulus, 0, value - 1)
        narrowed.join_with(self.restrictIntegerInterval(interval, modulus, value + 1, modulus - 1))
        return narrowed

    @staticmethod
    def valueKind(value) -> str:
        if value.isInterval():
            return "interval"
        if value.isAddr():
            return "address"
        return "unset"

    def unmodelledCompare(self, node, cmp, v0, v1):
        """A comparison we have no model for: an interval against an address, an operand
        that was never written, or a predicate missing from the chain.
        """
        if (
                    cmp.getPredicate() == Predicate.ICMP_UGT
                    and v0.isAddr()
                    and v1.isInterval()
                    and v1.getInterval().is_numeral()
                    and v1.getInterval().lb() == pysvf.BoundedInt(-4095)
                ):
                    return IntervalValue(0, 1)
        key = (node.getId(), cmp.getResId())
        if key not in self.unmodelled_cmps:
            self.unmodelled_cmps.add(key)
            self.recordGap(f"unmodelled comparison at node {node.getId()}: "
                           f"{self.valueKind(v0)} vs {self.valueKind(v1)}")
        return IntervalValue(0, 1)

    def updateStateOnCmp(self, cmp: pysvf.CmpStmt):
        node = cmp.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        assert isinstance(abstract_state, AbstractState)
        op0 = cmp.getOpVar(0)
        op1 = cmp.getOpVar(1)
        res = cmp.getResId()

        # Both guards below require the two operands to be the *same* kind.
        v0 = abstract_state.getVar(op0.getId())
        v1 = abstract_state.getVar(op1.getId())
        if v0.isInterval() and v1.isInterval():
            ###SVF SV-COMP-ADDITION
            # Was IntervalValue(0) -- "definitely false"; [0,1] is the sound default.
            res_val = IntervalValue(0, 1)

        #Check both op0 and op1 instead of just op0
        is_op0_int = abstract_state.getVar(op0.getId()).isInterval()
        is_op1_int = abstract_state.getVar(op1.getId()).isInterval()
        is_op0_addr = abstract_state.getVar(op0.getId()).isAddr()
        is_op1_addr = abstract_state.getVar(op1.getId()).isAddr()

        if is_op0_int and is_op1_int:
            res_val = IntervalValue(0)
            lhs = abstract_state[op0.getId()].getInterval()
            rhs = abstract_state[op1.getId()].getInterval()
            predicate = cmp.getPredicate()
            if predicate in (Predicate.ICMP_EQ, Predicate.ICMP_NE):
                res_val = self.integerEquality(cmp, predicate, lhs, rhs)
            elif predicate in self.ORDERED_ICMP:
                res_val = self.integerOrder(cmp, predicate, lhs, rhs)
            elif predicate in (Predicate.FCMP_OEQ, Predicate.FCMP_UEQ):
                res_val = lhs.eq_interval(rhs)
            elif predicate in (Predicate.FCMP_ONE, Predicate.FCMP_UNE):
                res_val = lhs.ne_interval(rhs)
            elif predicate in (Predicate.FCMP_OGT, Predicate.FCMP_UGT):
                res_val = (lhs  > rhs)
            elif predicate in (Predicate.FCMP_OGE, Predicate.FCMP_UGE):
                res_val = (lhs >= rhs)
            elif predicate in (Predicate.FCMP_OLT, Predicate.FCMP_ULT):
                res_val = (lhs < rhs)
            elif predicate in (Predicate.FCMP_OLE, Predicate.FCMP_ULE):
                res_val = (lhs <= rhs)
            elif predicate == Predicate.FCMP_FALSE:
                res_val = IntervalValue(0,0)
            elif predicate == Predicate.FCMP_TRUE:
                res_val = IntervalValue(1,1)
            abstract_state[res] = AbstractValue(res_val)
        elif v0.isAddr() and v1.isAddr():
            lhs = abstract_state[op0.getId()]
            rhs = abstract_state[op1.getId()]
            predicate = cmp.getPredicate()

            if pysvf.BlackHoleObjAddr in lhs.getAddrs() or pysvf.BlackHoleObjAddr in rhs.getAddrs():
                res_val = IntervalValue(0, 1)

            elif predicate in [Predicate.ICMP_EQ, Predicate.FCMP_OEQ, Predicate.FCMP_UEQ]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(lhs.equals(rhs))
                else:
                    if lhs.getAddrs().hasIntersect(rhs.getAddrs()):
                        res_val = IntervalValue.top()
                    else:
                        res_val = IntervalValue(0)

            elif predicate in [Predicate.ICMP_NE, Predicate.FCMP_ONE, Predicate.FCMP_UNE]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(not lhs.equals(rhs))
                else:
                    if lhs.getAddrs().hasIntersect(rhs.getAddrs()):
                        res_val = IntervalValue.top()
                    else:
                        res_val = IntervalValue(1)

            elif predicate in [Predicate.ICMP_UGT, Predicate.ICMP_SGT, Predicate.FCMP_OGT, Predicate.FCMP_UGT]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(next(iter(lhs.getAddrs())) > next(iter(rhs.getAddrs())))
                else:
                    res_val = IntervalValue.top()

            elif predicate in [Predicate.ICMP_UGE, Predicate.ICMP_SGE, Predicate.FCMP_OGE, Predicate.FCMP_UGE]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(next(iter(lhs.getAddrs())) >= next(iter(rhs.getAddrs())))
                else:
                    res_val = IntervalValue.top()

            elif predicate in [Predicate.ICMP_ULT, Predicate.ICMP_SLT, Predicate.FCMP_OLT, Predicate.FCMP_ULT]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(next(iter(lhs.getAddrs())) < next(iter(rhs.getAddrs())))
                else:
                    res_val = IntervalValue.top()

            elif predicate in [Predicate.ICMP_ULE, Predicate.ICMP_SLE, Predicate.FCMP_OLE, Predicate.FCMP_ULE]:
                if len(lhs.getAddrs()) == 1 and len(rhs.getAddrs()) == 1:
                    res_val = IntervalValue(next(iter(lhs.getAddrs())) <= next(iter(rhs.getAddrs())))
                else:
                    res_val = IntervalValue.top()

            elif predicate == Predicate.FCMP_FALSE:
                res_val = IntervalValue(0, 0)

            elif predicate == Predicate.FCMP_TRUE:
                res_val = IntervalValue(1, 1)

            # Mixed operand type compare, marked
            else:
                res_val = self.unmodelledCompare(node, cmp, v0, v1)

            abstract_state[res] = AbstractValue(res_val)
        else:
            # Mixed operand type compare, marked
            abstract_state[res] = AbstractValue(
                self.unmodelledCompare(node, cmp, v0, v1))



    def updateStateOnCall(self, call: pysvf.CallPE):
        node = call.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        result = None
        result_offset = None
        init_states = []

        for index in range(call.getOpVarNum()):
            call_node = call.getOpCallICFGNode(index)
            if call_node in self.post_abs_trace:
                actual_id = call.getOpVarId(index)
                val = self.post_abs_trace[call_node].getVar(actual_id)
                init_states.append(
                    self.post_pointer_init_trace.get(call_node, {}).get(
                        actual_id, PointerInit.INITIALIZED
                    )
                )

                if result is None:
                    result = val
                else:
                    if result is not val:
                        result = result.clone()
                        result.join_with(val)

                if call_node in self.post_ptr_offset_trace:
                    off_val = self.post_ptr_offset_trace[call_node].get(actual_id)
                    if off_val is not None:
                        if result_offset is None:
                            result_offset = off_val
                        else:
                            if result_offset is not off_val:
                                result_offset = result_offset.clone()
                                result_offset.join_with(off_val)

        abstract_state[call.getResId()] = result if result is not None else pysvf.AbstractValue(pysvf.IntervalValue.top())

        if result_offset is not None:
            ptr_offsets[call.getResId()] = result_offset
        if init_states:
            init_result = init_states[0]
            for init_state in init_states[1:]:
                init_result = self.joinPointerInit(init_result, init_state)
            self.setPointerInitState(node, call.getResId(), init_result)


    def updateStateOnRet(self, ret: pysvf.RetPE):
        node = ret.getICFGNode()
        if node in self.skipped_states:
            return

        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        rhs_id = ret.getRHSVarID()
        lhs_id = ret.getLHSVarID()

        # Propagate Return Value. An unanalysed callee (e.g. a nondet stub) has no return value.
        if abstract_state.inVarToValTable(rhs_id) or abstract_state.inVarToAddrsTable(rhs_id):
            abstract_state[lhs_id] = abstract_state.getVar(rhs_id).clone()
        self.setPointerInitState(
            node, lhs_id, self.pointerInitState(node, rhs_id)
        )

        # Propagate Return Pointer Offsets
        if rhs_id in ptr_offsets:
            ptr_offsets[lhs_id] = ptr_offsets[rhs_id].clone()



    def updateStateOnSelect(self, select: pysvf.SelectStmt):
        node = select.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        res = select.getResId()
        tval = select.getTrueValue().getId()
        fval = select.getFalseValue().getId()
        cond = select.getCondition().getId()
        cond_value = abstract_state.getVar(cond)
        if cond_value.isInterval():
            condition = cond_value.getInterval()
            if condition.is_zero():
                abstract_state[res] = abstract_state.getVar(fval).clone()
                if fval in ptr_offsets:
                    ptr_offsets[res] = ptr_offsets[fval].clone()
                self.setPointerInitState(
                    node, res, self.pointerInitState(node, fval)
                )
                return
            if condition.is_numeral():
                abstract_state[res] = abstract_state.getVar(tval).clone()
                if tval in ptr_offsets:
                    ptr_offsets[res] = ptr_offsets[tval].clone()
                self.setPointerInitState(
                    node, res, self.pointerInitState(node, tval)
                )
                return

        # Merge both execution paths
        result = abstract_state.getVar(tval).clone()
        result.join_with(abstract_state.getVar(fval))
        abstract_state[res] = result

        t_off = ptr_offsets.get(tval)
        f_off = ptr_offsets.get(fval)

        res_off = None
        if t_off is not None:
            res_off = t_off.clone()
        if f_off is not None:
            if res_off is None:
                res_off = f_off.clone()
            else:
                res_off.join_with(f_off)

        if res_off is not None:
            ptr_offsets[res] = res_off
        self.setPointerInitState(
            node,
            res,
            self.joinPointerInit(
                self.pointerInitState(node, tval),
                self.pointerInitState(node, fval),
            ),
        )



    """
    Calculate the access offset for a given object ID and GEP statement.

    This function determines the offset of a memory access relative to the base address
    of an object. It handles different types of objects, including base objects, sub-objects
    of aggregate objects, and dummy objects. The offset is calculated using the abstract
    state and helper functions.

    :param obj_id: The ID of the object being accessed.
    :type obj_id: int
    :param gep: The GEP (GetElementPtr) statement representing the memory access.
    :type gep: pysvf.GepStmt
    :return: The calculated access offset as an IntervalValue.
    :rtype: pysvf.IntervalValue
    """
    def _getGepByteOffset(self, gep: pysvf.GepStmt) -> pysvf.IntervalValue:
        """Return a GEP byte offset without violating SVF's typed-GEP precondition.

        SVF also creates synthetic GEP statements while modelling external APIs.
        Those statements do not have a source pointee type, and
        AbstractInterpretation::getGepByteOffset eventually calls
        AccessPath::computeConstantByteOffset, which aborts the process when the
        type is missing.  An unknown offset is conservative for these GEPs: keep
        the derived pointer targets, but do not claim a precise byte position.
        """
        node = gep.getICFGNode()
        node_id = node.getId() if node is not None else "unknown"

        try:
            src_pointee_type = gep.getSrcPointeeType()
        except Exception:
            src_pointee_type = None

        # The binding also reports no pointee type for some node-0 bookkeeping
        # GEPs that SVF can evaluate.  The aborting ExternalAPI form is the
        # untyped GEP attached to the modelled external call site.
        is_external_api_gep = (
            src_pointee_type is None
            and isinstance(node, pysvf.CallICFGNode)
        )
        if is_external_api_gep:
            reason = (
                f"Cannot compute byte offset for untyped ExternalAPI GEP "
                f"at node {node_id}"
            )
            if reason not in self.results["incomplete"]:
                self.recordGap(reason)
            return pysvf.IntervalValue.top()

        return self.ae_manager.getGepByteOffset(gep)

    def getAccessOffset(self, objId: int, gep: pysvf.GepStmt) -> pysvf.IntervalValue:
        obj = self.svfir.getGNode(objId)
        abstract_state = self.post_abs_trace[gep.getICFGNode()]

        # Field-insensitive base object
        if isinstance(obj, pysvf.BaseObjVar):
            # Get base size
            self.ae_manager.updateAbsState(gep.getICFGNode(), abstract_state)
            access_offset = self._getGepByteOffset(gep)
            return access_offset

        # A sub-object of an aggregate object
        elif isinstance(obj, pysvf.GepObjVar):
            access_offset = (
                    self.buf_overflow_helper.getGepObjOffsetFromBase(obj)
                    + self._getGepByteOffset(gep)
            )
            return access_offset

        else:
            assert isinstance(obj, pysvf.DummyObjVar), "What other types of object?"
            return pysvf.IntervalValue.top()



    #TODO : Implement the state updates for Copy, Binary, Store, Load, Gep, Phi
    # TODO: your code starts from here
    def _getCanonicalMemObjId(self, abstract_state: pysvf.AbstractState, addr: int) -> int:
        """Resolve a virtual memory address to a canonical memory object ID for offset tracking."""
        try:
            obj_id = abstract_state.getIDFromAddr(addr)
            obj = self.svfir.getGNode(obj_id)
            if isinstance(obj, pysvf.GepObjVar):
                base_obj = self.svfir.getBaseObject(obj_id)
                if base_obj is not None and (base_obj.isHeap() or base_obj.isFieldInsensitive() or not base_obj.isConstantByteSize()):
                    return base_obj.getId()
            return obj_id
        except Exception:
            return int(addr) & self.flippedAddressMask

    def updatePointerOffsetOnGep(
        self,
        gep: pysvf.GepStmt,
        increment: Optional[pysvf.IntervalValue] = None,
    ):
        """Record the LHS pointer's accumulated byte offset for a GEP."""
        node = gep.getICFGNode()
        lhs = gep.getLHSVarID()
        rhs = gep.getRHSVarID()
        ptr_offsets = self.post_ptr_offset_trace[node]

        if increment is None:
            increment = self._getGepByteOffset(gep)
        old_offset = ptr_offsets.get(rhs)
        if old_offset is not None and old_offset.isInterval():
            base_offset = old_offset.getInterval()
        else:
            # Default to [0, 0] if the base pointer is a valid address with no prior offset entry
            rhs_val = self.post_abs_trace[node].getVar(rhs)
            base_offset = pysvf.IntervalValue(0, 0) if rhs_val.isAddr() else pysvf.IntervalValue.top()

        ptr_offsets[lhs] = pysvf.AbstractValue(base_offset + increment)

    def updatePointerOffsetOnLoad(self, load: pysvf.LoadStmt, loaded: pysvf.AbstractValue):
        node = load.getICFGNode()
        lhs = load.getLHSVarID()
        rhs = load.getRHSVarID()

        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        # Loading an integer: result has no pointer offset.
        if not loaded.isAddr():
            ptr_offsets.pop(lhs, None)
            return

        merged_offset = None

        # RHS points to the memory cell containing the pointer.
        for memory_address in abstract_state.getVar(rhs).getAddrs():
            if memory_address == 0 or abstract_state.isNullMem(memory_address):
                continue
            canon_key = -self._getCanonicalMemObjId(abstract_state, memory_address)
            stored_offset = ptr_offsets.get(canon_key)
            if stored_offset is None:
                stored_offset = ptr_offsets.get(-memory_address)

            if stored_offset is None:
                # Infer [0, 0] if all loaded addresses are base objects without prior GEP offsets
                inferred = pysvf.IntervalValue(0, 0)
                for l_addr in loaded.getAddrs():
                    if l_addr == 0 or abstract_state.isNullMem(l_addr):
                        continue
                    try:
                        l_obj = self.svfir.getGNode(abstract_state.getIDFromAddr(l_addr))
                        if isinstance(l_obj, pysvf.GepObjVar) and self.buf_overflow_helper.hasGepObjOffsetFromBase(l_obj):
                            inferred = self.buf_overflow_helper.getGepObjOffsetFromBase(l_obj)
                    except Exception:
                        pass
                stored_offset = pysvf.AbstractValue(inferred)

            if merged_offset is None:
                merged_offset = stored_offset.clone()
            else:
                merged_offset.join_with(stored_offset)

        # Store the new offset, [0, 0] if loaded is a valid base pointer
        ptr_offsets[lhs] = (
            merged_offset
            if merged_offset is not None
            else pysvf.AbstractValue(pysvf.IntervalValue(0, 0))
        )

    def updateStateOnGep(self, gep: pysvf.GepStmt):
        ## Week 8 Lecture Algorithms
        node = gep.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        assert isinstance(abstract_state, AbstractState)

        lhs = gep.getLHSVarID()
        rhs = gep.getRHSVarID()
        self.setPointerInitState(
            node, lhs, self.pointerInitState(node, rhs)
        )

        if not abstract_state.getVar(rhs).isAddr():
            abstract_state[lhs] = pysvf.AbstractValue(
                pysvf.IntervalValue.top()
            )
            self.post_ptr_offset_trace[node][lhs] = (
                pysvf.AbstractValue(pysvf.IntervalValue.top())
            )
            return

        self.ae_manager.updateAbsState(node, abstract_state)

        # Compute this once.  Synthetic ExternalAPI GEPs have no pointee type,
        # so the helper returns Top and deliberately avoids SVF's aborting API.
        offset = self._getGepByteOffset(gep)

        # Create SVF's symbolic address for the derived pointer.
        gep_addresses = self.ae_manager.getGepObjAddrs(
            node,
            gep.getRHSVar(),
            self.ae_manager.getGepElementIndex(gep)
        )

        if len(gep_addresses) == 0:
            # Fallback to the RHS base addresses when C++ getGepObjAddrs returns empty
            base = abstract_state.getVar(rhs)
            if not offset.is_zero() and any(addr == 0 or abstract_state.isNullMem(addr)
                                            for addr in base.getAddrs()):
                # With no symbolic target, a nonzero offset from null is not
                # known to be null. Keep both null and unknown address outcomes.
                gep_addresses = base.getAddrs().clone()
                gep_addresses.join_with(AddressValue({pysvf.NullMemAddr, pysvf.BlackHoleObjAddr}))
                abstract_state[lhs] = AbstractValue(gep_addresses)
            else:
                abstract_state[lhs] = base.clone()
        else:
            abstract_state[lhs] = pysvf.AbstractValue(gep_addresses)
            try:
                self.buf_overflow_helper.updateGepObjOffsetFromBase(
                    abstract_state,
                    gep_addresses,
                    abstract_state.getVar(rhs).getAddrs(),
                    offset,
                )
            except Exception:
                # This cache only improves precision; the pointer value and its
                # conservative offset trace have already been updated safely.
                pass

        self.updatePointerOffsetOnGep(gep, offset)

    #TODO: your code starts from here
    def updateStateOnStore(self, store: pysvf.StoreStmt):
        node = store.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        lhs = store.getLHSVarID() # Memory location
        rhs = store.getRHSVarID() # Value being stored
        rhs_init = self.pointerInitState(node, rhs)

        self.checkMemorySafety(node, lhs)
        width = self.accessWidth(store.getRHSVar())
        self.checkBufferOverflow(node, lhs, width)

        if abstract_state.getVar(lhs).isAddr():
            value = abstract_state[rhs]
            needs_weak = self.needsWeakUpdate(abstract_state, abstract_state[lhs].getAddrs())
            target_addrs = list(abstract_state[lhs].getAddrs())

            if self.nondet_cell_ranges is not None:
                offset = ptr_offsets.get(lhs)
                stored_bytes = (offset.getInterval() + IntervalValue(0, width - 1)
                                if offset is not None and offset.isInterval() else IntervalValue.top())
                for address in target_addrs:
                    obj_id = abstract_state.getIDFromAddr(address)
                    if obj_id in self.nondet_cell_ranges:
                        self.nondet_cell_ranges[obj_id].join_with(stored_bytes)
                    else:
                        self.nondet_cell_ranges[obj_id] = stored_bytes.clone()

            if needs_weak:
                value = value.clone()
                for addr in abstract_state[lhs].getAddrs():
                    if abstract_state.getIDFromAddr(addr) in abstract_state.getLocToVal():
                        value.join_with(abstract_state.load(addr))

            self.ae_manager.updateAbsState(node, abstract_state)
            self.ae_manager.storeValue(store.getLHSVar(), value, node)
            self.post_abs_trace[node] = self.ae_manager.getAbsState(node).clone()
            abstract_state = self.post_abs_trace[node]

            # --- Pointer Offset Memory Tracking (Raw + Canonical Object Keys) ---
            rhs_var = abstract_state.getVar(rhs)
            offset_val = ptr_offsets.get(rhs)
            if rhs_var.isAddr() and offset_val is None:
                offset_val = pysvf.AbstractValue(pysvf.IntervalValue(0, 0))

            if rhs_var.isAddr() and offset_val is not None:
                for addr in abstract_state.getVar(lhs).getAddrs():
                    if addr == 0 or abstract_state.isNullMem(addr):
                        continue
                    raw_key = -addr
                    canon_key = -self._getCanonicalMemObjId(abstract_state, addr)
                    for key in {raw_key, canon_key}:
                        if needs_weak and key in ptr_offsets:
                            merged = ptr_offsets[key].clone()
                            merged.join_with(offset_val)
                            ptr_offsets[key] = merged
                        else:
                            ptr_offsets[key] = offset_val.clone()
            else:
                # Strong update: clear offset if storing a non-pointer
                if not needs_weak:
                    for addr in abstract_state.getVar(lhs).getAddrs():
                        if addr == 0 or abstract_state.isNullMem(addr):
                            continue
                        raw_key = -addr
                        canon_key = -self._getCanonicalMemObjId(abstract_state, addr)
                        ptr_offsets.pop(raw_key, None)
                        ptr_offsets.pop(canon_key, None)

            # Preserve initialization provenance for pointer values stored in
            # memory. Only pointer-typed RHS values participate in this domain.
            if self.isPointerTyped(store.getRHSVar()):
                for addr in target_addrs:
                    if addr == 0 or abstract_state.isNullMem(addr):
                        continue
                    key = -self._getCanonicalMemObjId(abstract_state, addr)
                    stored_state = rhs_init
                    if needs_weak:
                        stored_state = self.joinPointerInit(
                            self.pointerInitState(node, key), rhs_init
                        )
                    self.setPointerInitState(node, key, stored_state)

    def needsWeakUpdate(self, abstract_state, addrs) -> bool:
        """ Update when exact location is unknown: adds its value to what the
        state already holds, instead of replacing it
            Example
            int a[10];      // one cell for the whole array
            a[0] = 7;
            a[i] = 0;       // strong: a is {0}, so a[0] == 7 looks impossible
                            // weak:   a is [0, 7], which is correct

        A weak update is needed when:
        - the pointer has several possible targets, so only one of them is written;
        - the object is on the heap: one object per malloc site stands for every block
          that site returns (e.g. every node of a list built in a loop);
        - the object is field-insensitive, so all its elements share one cell;
        - the object has no constant size (a VLA), so it is also kept as one cell.
        """
        if len(addrs) > 1:
            return True
        for addr in addrs:
            if abstract_state.isNullMem(addr) or abstract_state.isBlackHoleObjAddr(addr):
                continue
            base = self.svfir.getBaseObject(abstract_state.getIDFromAddr(addr))
            if base is not None and (base.isHeap() or base.isFieldInsensitive()
                                     or not base.isConstantByteSize()):
                return True
        return False

    #TODO: your code starts from here
    # Find the comparison predicates in "class BinaryOPStmt:OpCode" under SVF/svf/include/SVFIR/SVFStatements.h
    # You are required to handle predicates (The program is assumed to have signed ints and also interger-overflow-free),
    # including Add, FAdd, Sub, FSub, Mul, FMul, SDiv, FDiv, UDiv, SRem, FRem, URem, Xor, And, Or, AShr, Shl, LShr
    def _resolveIntervalOperand(self, abstract_state: pysvf.AbstractState, var: pysvf.SVFVar) -> Optional[pysvf.IntervalValue]:
        """Extract an IntervalValue from abstract_state or fall back to SVFIR constant metadata."""
        v = abstract_state.getVar(var.getId())
        if v.isInterval():
            return v.getInterval()
        if var.isValVar():
            val_var = var.asValVar()
            if val_var.isConstIntValVar():
                c = val_var.asConstIntValVar().getSExtValue()
                if c == -1 and val_var.asConstIntValVar().getZExtValue() == 1:
                    c = 1
                return IntervalValue(c, c)
        if var.isObjVar():
            obj_var = var.asObjVar()
            if isinstance(obj_var, pysvf.ConstIntObjVar):
                c = obj_var.getSExtValue()
                return IntervalValue(c, c)
        return None

    def updateStateOnBinary(self, binary: pysvf.BinaryOPStmt):
        try:
            node = binary.getICFGNode()
            abstract_state = self.post_abs_trace[node]
            ptr_offsets = self.post_ptr_offset_trace[node]
            lhs = binary.getResId()
            op1 = binary.getOpVar(0)
            op2 = binary.getOpVar(1)
            opcode = binary.getOpcode()

            v1 = abstract_state.getVar(op1.getId())
            v2 = abstract_state.getVar(op2.getId())
            iv1 = self._resolveIntervalOperand(abstract_state, op1)
            iv2 = self._resolveIntervalOperand(abstract_state, op2)

            # 1. Pointer + Integer / Integer + Pointer / Pointer - Integer arithmetic
            if v1.isAddr() and iv2 is not None and opcode in (OpCode.Add, OpCode.Sub):
                abstract_state[lhs] = v1.clone()
                base_off_val = ptr_offsets.get(op1.getId())
                base_off = base_off_val.getInterval() if (base_off_val and base_off_val.isInterval()) else IntervalValue(0, 0)
                new_off = (base_off + iv2) if opcode == OpCode.Add else (base_off - iv2)
                ptr_offsets[lhs] = AbstractValue(new_off)
                self.setPointerInitState(
                    node, lhs, self.pointerInitState(node, op1.getId())
                )
                return

            if iv1 is not None and v2.isAddr() and opcode == OpCode.Add:
                abstract_state[lhs] = v2.clone()
                base_off_val = ptr_offsets.get(op2.getId())
                base_off = base_off_val.getInterval() if (base_off_val and base_off_val.isInterval()) else IntervalValue(0, 0)
                ptr_offsets[lhs] = AbstractValue(iv1 + base_off)
                self.setPointerInitState(
                    node, lhs, self.pointerInitState(node, op2.getId())
                )
                return

            # 2. Pointer - Pointer difference (e.g. p - q on the same base object)
            if v1.isAddr() and v2.isAddr() and opcode == OpCode.Sub:
                off1 = ptr_offsets.get(op1.getId())
                off2 = ptr_offsets.get(op2.getId())
                addrs1 = set(v1.getAddrs())
                addrs2 = set(v2.getAddrs())
                if len(addrs1) == 1 and addrs1 == addrs2 and off1 and off2 and off1.isInterval() and off2.isInterval():
                    abstract_state[lhs] = AbstractValue(off1.getInterval() - off2.getInterval())
                else:
                    abstract_state[lhs] = AbstractValue(IntervalValue.top())
                ptr_offsets.pop(lhs, None)
                return

            # 3. Uninitialized or non-interval fallback: relax to Top without tainting path completeness
            if iv1 is None or iv2 is None:
                if v1.isAddr() and not v2.isAddr():
                    abstract_state[lhs] = v1.clone()
                    ptr_offsets[lhs] = AbstractValue(IntervalValue.top())
                    self.setPointerInitState(
                        node, lhs, self.pointerInitState(node, op1.getId())
                    )
                elif v2.isAddr() and not v1.isAddr() and opcode == OpCode.Add:
                    abstract_state[lhs] = v2.clone()
                    ptr_offsets[lhs] = AbstractValue(IntervalValue.top())
                    self.setPointerInitState(
                        node, lhs, self.pointerInitState(node, op2.getId())
                    )
                else:
                    abstract_state[lhs] = AbstractValue(IntervalValue.top())
                    ptr_offsets.pop(lhs, None)
                return

            val1 = iv1
            val2 = iv2
            if self.intervalIsEmpty(val1) or self.intervalIsEmpty(val2):
                abstract_state[lhs] = AbstractValue(IntervalValue.top())
                return

            result = IntervalValue(0)
            if opcode == OpCode.Add or opcode == OpCode.FAdd:
                result = val1 + val2
            elif opcode == OpCode.Sub or opcode == OpCode.FSub:
                result = val1 - val2
            elif opcode == OpCode.Mul or opcode == OpCode.FMul:
                result = val1 * val2
            elif opcode == OpCode.UDiv or opcode == OpCode.SDiv or opcode == OpCode.FDiv:
                if val2.isTop() or (val2.ub() >= pysvf.BoundedInt(0) and val2.lb() <= pysvf.BoundedInt(0)):
                    result = IntervalValue.top()
                else:
                    result = val1 / val2
            elif opcode == OpCode.SRem or opcode == OpCode.FRem or opcode == OpCode.URem:
                if val2.isTop() or (val2.ub() >= pysvf.BoundedInt(0) and val2.lb() <= pysvf.BoundedInt(0)):
                    result = IntervalValue.top()
                else:
                    result = val1 % val2
            elif opcode == OpCode.Xor:
                result = val1 ^ val2
            elif opcode == OpCode.Or:
                result = val1 | val2
            elif opcode == OpCode.And:
                result = val1 & val2
            elif opcode == OpCode.Shl:
                result = val1 << val2
            elif opcode == OpCode.LShr or opcode == OpCode.AShr:
                result = val1 >> val2
            else:
                result = IntervalValue.top()
            abstract_state[lhs] = AbstractValue(result)
            ptr_offsets.pop(lhs, None)
        except UnknownException as e:
            log(f"pysvf: Unsupported operation with {repr(e)}.")
            log_exception(e)
            raise


    def loadAbstractValue(self, load: pysvf.LoadStmt) -> pysvf.AbstractValue:
        """Load through the RHS pointer, using TOP when SVF returns no useful value."""
        node = load.getICFGNode()
        loaded = self.ae_manager.loadValue(load.getRHSVar(), node)

        if (
            not loaded.isAddr()
            and (
                not loaded.isInterval()
                or self.intervalIsEmpty(loaded.getInterval())
            )
        ):
            return pysvf.AbstractValue(pysvf.IntervalValue.top())

        return loaded


    #TODO: your code starts from here
    def updateStateOnLoad(self, load: pysvf.LoadStmt):
        node = load.getICFGNode()
        abstract_state = self.post_abs_trace[node]

        lhs = load.getLHSVarID()
        rhs = load.getRHSVarID()

        loaded_init = PointerInit.INITIALIZED
        if self.isPointerTyped(load.getLHSVar()):
            ptr = abstract_state.getVar(rhs)
            states = []
            if ptr.isAddr():
                for addr in ptr.getAddrs():
                    if addr == 0 or abstract_state.isNullMem(addr):
                        continue
                    key = -self._getCanonicalMemObjId(abstract_state, addr)
                    if key in self.post_pointer_init_trace.get(node, {}):
                        states.append(self.pointerInitState(node, key))
                    else:
                        obj_id = abstract_state.getIDFromAddr(addr)
                        states.append(
                            PointerInit.INITIALIZED
                            if obj_id in abstract_state.getLocToVal()
                            else PointerInit.UNINITIALIZED
                        )
            if states:
                loaded_init = states[0]
                for state in states[1:]:
                    loaded_init = self.joinPointerInit(loaded_init, state)

        # Memory-safety checks before dereferencing RHS
        self.checkMemorySafety(node, rhs)
        self.checkBufferOverflow(node, rhs, self.accessWidth(load.getLHSVar()))

        # Invalid/non-pointer RHS: conservatively make result unknown
        if not abstract_state.getVar(rhs).isAddr():
            abstract_state[lhs] = pysvf.AbstractValue(pysvf.IntervalValue.top())
            self.setPointerInitState(node, lhs, loaded_init)
            return

        self.ae_manager.updateAbsState(node, abstract_state)

        loaded = self.loadAbstractValue(load)
        abstract_state[lhs] = loaded
        self.setPointerInitState(node, lhs, loaded_init)
        self.updatePointerOffsetOnLoad(load, loaded)

    def integerCastInterval(self, copy, kind, interval):
        if self.intervalIsEmpty(interval):
            return IntervalValue.bottom()
        if not interval.is_int():
            return IntervalValue.top()

        result_id = copy.getLHSVarID()
        if result_id not in self.integer_cast_moduli:
            # Use the LLVM width, including for non-byte-sized types such as i7.
            match = re.search(
                r"= (?:trunc|zext|sext)(?: (?:nuw|nsw|nneg))* i([1-9][0-9]*)\b"
                r"[^\n]*? to i([1-9][0-9]*)\b(?=,|\s*\{|\s*$)",
                copy.getLHSVar().toString(),
            )
            width = int(match[2 if kind == CopyKind.TRUNC else 1]) if match else 0
            self.integer_cast_moduli[result_id] = 1 << width if 0 < width <= 64 else None
        modulus = self.integer_cast_moduli[result_id]
        if modulus is None:
            return IntervalValue.top()

        # i1 values used directly in branches use the numeric encoding 0/1.
        signed = kind == CopyKind.SEXT or (kind == CopyKind.TRUNC and modulus > 2)
        bias = modulus // 2 if signed else 0
        ranges = self.integerResidueRanges(interval, modulus, bias)
        lower, upper = ranges[0][0] - bias, ranges[-1][1] - bias
        if upper >= 1 << 63:
            return IntervalValue.top()
        return IntervalValue(lower, upper)

    def updateStateOnCopy(self, copy: pysvf.CopyStmt):
        node = copy.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        lhs = copy.getLHSVarID()
        rhs = copy.getRHSVarID()

        rhs_val = abstract_state.getVar(rhs)
        kind = copy.getCopyKind()
        if kind in (CopyKind.ZEXT, CopyKind.SEXT, CopyKind.TRUNC) and rhs_val.isInterval():
            abstract_state[lhs] = AbstractValue(self.integerCastInterval(copy, kind, rhs_val.getInterval()))
        elif not (copy.isZext() or copy.isSext() or copy.isValueCopy()) and rhs_val.isInterval():
            iv = rhs_val.getInterval()
            lhs_type = copy.getLHSVar().getType()
            byte_size = lhs_type.getByteSize() if lhs_type else 0
            if byte_size > 0 and not iv.isBottom():
                max_val = (1 << (byte_size * 8 - 1)) - 1
                min_val = -(1 << (byte_size * 8 - 1))
                if iv.lb() < pysvf.BoundedInt(min_val) or iv.ub() > pysvf.BoundedInt(max_val):
                    abstract_state[lhs] = AbstractValue(IntervalValue(min_val, max_val))
                else:
                    abstract_state[lhs] = rhs_val.clone()
            else:
                abstract_state[lhs] = rhs_val.clone()
        else:
            abstract_state[lhs] = rhs_val.clone() if (rhs_val.isInterval() or rhs_val.isAddr()) else rhs_val
        if rhs in ptr_offsets:
            ptr_offsets[lhs] = ptr_offsets[rhs].clone()
        self.setPointerInitState(
            node, lhs, self.pointerInitState(node, rhs)
        )


    # TODO: your code starts from here
    def updateStateOnPhi(self, phi: pysvf.PhiStmt):
        node = phi.getICFGNode()
        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace[node]

        lhs = phi.getResId()
        result = None
        result_offset = None
        result_init = None

        for i in range(phi.getOpVarNum()):
            op_var = phi.getOpVar(i)
            def_node = op_var.getICFGNode()
            if def_node is not None and def_node in self.infeasible_nodes:
                continue

            op_id = op_var.getId()
            op_val = abstract_state.getVar(op_id)
            op_init = self.pointerInitState(node, op_id)
            result_init = (
                op_init if result_init is None
                else self.joinPointerInit(result_init, op_init)
            )

            if op_val.isInterval() or op_val.isAddr():
                if result is None:
                    result = op_val
                else:
                    if result is not op_val:
                        result = result.clone()
                        result.join_with(op_val)

                if op_id in ptr_offsets:
                    off_val = ptr_offsets[op_id]
                    if result_offset is None:
                        result_offset = off_val
                    else:
                        if result_offset is not off_val:
                            result_offset = result_offset.clone()
                            result_offset.join_with(off_val)

        if result is not None:
            abstract_state[lhs] = result
        if result_offset is not None:
            ptr_offsets[lhs] = result_offset
        if result_init is not None:
            self.setPointerInitState(node, lhs, result_init)

    """
    Detect buffer overflows in the given statement.

    TODO: handle GepStmt `lhs = rhs + off` and detect buffer overflow
    Step 1: For each `obj in pts(rhs)`, get the size of allocated baseobj (entire mem object) via `obj_size = svfir->getBaseObj(objId)->getByteSizeOfObj();`
    There is a buffer overflow if `accessOffset.ub() >= obj_size`, where accessOffset is obtained via `getAccessOffset`
    Step 2: invoke `reportBufOverflow` with the current ICFGNode if an overflow is detected

    :param stmt: The statement to analyze for buffer overflows.
    :type stmt: pysvf.SVFStmt
    """
    def _getObjByteSizeInterval(self, base_obj: pysvf.BaseObjVar) -> Optional[pysvf.IntervalValue]:
        """Return the byte size of base_obj as an IntervalValue, or None if unknown."""
        obj_id = base_obj.getId()
        if obj_id in self.alloc_size_trace:
            iv = self.alloc_size_trace[obj_id]
            if not iv.isBottom() and not self.intervalIsEmpty(iv):
                return iv
        if base_obj.isConstantByteSize():
            sz = base_obj.getByteSizeOfObj()
            if sz > 0:
                return pysvf.IntervalValue(sz, sz)
        sz = base_obj.getByteSizeOfObj()
        if sz > 0:
            return pysvf.IntervalValue(sz, sz)
        return None

    @staticmethod
    def accessWidth(var) -> int:
        """Bytes read or written through a load/store of `var`, from its LLVM type."""
        try:
            size = var.getType().getByteSize()
            return size if size > 0 else 1
        except Exception:
            return 1

    def deferCheck(self, key, check, *args):
        """Queue a check whose state is not yet stable; see replayDeferredChecks."""
        self.deferred_checks.setdefault(key, (check, args))

    def replayDeferredChecks(self):
        """Run queued checks against the stabilised post-states.

        Called once the outermost loop reaches its fixpoint. That covers the loop's
        own nodes and every callee node analysed during it.
        """
        pending = self.deferred_checks
        self.deferred_checks = {}
        for check, args in pending.values():
            check(*args)

    def checkBufferOverflow(self, node: pysvf.ICFGNode, ptr_id: int, access_width: int | IntervalValue = 1):
        """Check that the bytes [offset, offset + access_width) lie inside every
        object ptr_id may point to. access_width is an int or an IntervalValue."""
        if node not in self.post_abs_trace:
            return
        if not isinstance(access_width, pysvf.IntervalValue):
            access_width = pysvf.IntervalValue(access_width, access_width)
        if self._in_widening_phase:
            self.deferCheck(("bounds", node.getId(), ptr_id, str(access_width)),
                            self.checkBufferOverflow, node, ptr_id, access_width.clone())
            return

        abstract_state = self.post_abs_trace[node]
        ptr_offsets = self.post_ptr_offset_trace.get(node, {})
        ptr_val = abstract_state.getVar(ptr_id)

        if not ptr_val.isAddr():
            return

        offset_val = ptr_offsets.get(ptr_id)
        if offset_val and offset_val.isInterval():
            current_offset = offset_val.getInterval()
        else:
            current_offset = pysvf.IntervalValue(0, 0)

        if self.intervalIsEmpty(current_offset):
            return

        addrs = [a for a in ptr_val.getAddrs() if a != 0 and not abstract_state.isNullMem(a)]
        if not addrs:
            return

        must_overflow = True
        may_overflow = False
        zero = pysvf.BoundedInt(0)

        for addr in addrs:
            try:
                base_obj = self.getBaseObjectFromAddress(abstract_state, addr)
                if not base_obj:
                    must_overflow = False
                    continue

                size_iv = self._getObjByteSizeInterval(base_obj)

                # Dynamic array fallback check (VLA / mallocs with unknown size)
                if size_iv is None or size_iv.isTop():
                    must_overflow = False
                    self.recordMemoryGap(
                        f"Cannot verify access to dynamically sized object "
                        f"{base_obj.getId()} at node {node.getId()}; "
                        f"pointer offset is {current_offset}",
                        node,
                    )
                    continue

                # The access covers [offset, offset + width); its end is exclusive.
                end_offset = current_offset + access_width

                # Definite overflow if:
                # 1) upper bound of offset is negative (definite underflow), OR
                # 2) even the smallest access ends past the largest object size
                if not current_offset.isTop() and (
                    current_offset.ub() < zero
                    or (not size_iv.ub().is_infinity and end_offset.lb() > size_iv.ub())
                ):
                    may_overflow = True
                # Possible overflow if:
                # 1) offset is Top, OR
                # 2) lower bound of offset is negative, OR
                # 3) the largest access ends past the smallest object size
                elif (
                    current_offset.isTop()
                    or current_offset.lb() < zero
                    or end_offset.ub().is_infinity
                    or end_offset.ub() > size_iv.lb()
                ):
                    must_overflow = False
                    may_overflow = True
                else:
                    must_overflow = False
            except RuntimeError:
                must_overflow = False
                continue

        if must_overflow:
            msg = f"Buffer overflow detected. Accessing offset {current_offset} with width {access_width}"
            self.buf_overflow_helper.reportBufOverflow(node, msg)
            if node not in self.results["bufferoverflow"]:
                self.results["bufferoverflow"].append(node)
        elif may_overflow:
            self.recordMemoryGap(f"May buffer overflow at node {node.getId()} with offset {current_offset}", node)

    def bufOverflowDetection(self, stmt: pysvf.SVFStmt):
        if not isinstance(stmt.getICFGNode(), pysvf.CallICFGNode):
            if isinstance(stmt, pysvf.GepStmt):
                abstract_state = self.post_abs_trace[stmt.getICFGNode()]
                lhs = stmt.getLHSVarID()
                rhs = stmt.getRHSVarID()

                try:
                    self.ae_manager.updateAbsState(stmt.getICFGNode(), abstract_state)
                    offset = self._getGepByteOffset(stmt)
                    self.buf_overflow_helper.updateGepObjOffsetFromBase(
                        abstract_state, abstract_state[lhs].getAddrs(), abstract_state[rhs].getAddrs(), offset
                    )
                except Exception:
                    pass

                for addr in abstract_state[rhs].getAddrs():
                    if addr == 0 or abstract_state.isNullMem(addr):
                        continue
                    obj_id = abstract_state.getIDFromAddr(addr)

                    try:
                        obj = self.svfir.getGNode(obj_id)

                        base_obj = self.svfir.getBaseObject(obj_id)
                        access_offset = self.getAccessOffset(obj_id, stmt)
                        obj_size = base_obj.getByteSizeOfObj()

                        if not base_obj:
                            continue

                        if isinstance(access_offset, pysvf.IntervalValue) and not access_offset.isBottom():
                            # Explicitly flag completely unconstrained offsets (`Top`) from elements like rand()
                            if access_offset.isTop() or int(access_offset.ub()) >= obj_size:
                                msg = "Buffer overflow detected. Objsize: {}, but try to access offset {}".format(obj_size, access_offset)
                                self.buf_overflow_helper.reportBufOverflow(stmt.getICFGNode(), msg)
                                self.results["bufferoverflow"].append(stmt)
                    except RuntimeError:
                        continue

    """
    Handle external function calls and update the abstract state.

    This function processes specific external function calls, such as `mem_insert` and `str_insert`,
    to ensure that buffer overflows are detected and prevented. It checks the constraints on the
    buffer size and access offsets based on the function arguments.

    TODO: Steps:
    1. For `mem_insert`:
       - Validate that the buffer size is greater than or equal to the sum of the position and data size.
    2. For `str_insert`:
       - Validate that the buffer size is greater than or equal to the sum of the position and the length of the string.

    :param ext_call_node: The call node representing the external function call.
    :type ext_call_node: pysvf.CallICFGNode
    """
    def updateStateOnExtCall(self, extCallNode: pysvf.CallICFGNode):
        # Get function name
        func_name = extCallNode.getCalledFunction().getName()

        # Initialize the alloc state for this node if not exists
        if extCallNode not in self.node_to_alloc_state:
            self.node_to_alloc_state[extCallNode] = {}

        # Handle external calls
        # TODO: handle external calls
        # void mem_insert(void *buffer, const void *data, size_t data_size, size_t position);
        if func_name == "mem_insert":
            # void mem_insert(void *buffer, const void *data, size_t data_size, size_t position);
            # Check sizeof(buffer) >= position + data_size
            abstract_state = self.post_abs_trace[extCallNode]
            assert isinstance(abstract_state, AbstractState)
            buffer_id = extCallNode.getArgument(0).getId()
            position_id = extCallNode.getArgument(3).getId()
            data_size_id = extCallNode.getArgument(2).getId()

            for addr in abstract_state[buffer_id].getAddrs():
                obj_id = abstract_state.getIDFromAddr(addr)
                obj_size = self.svfir.getBaseObject(obj_id).getByteSizeOfObj()
                access_offset = abstract_state[position_id].getInterval() + abstract_state[data_size_id].getInterval()

                if int(access_offset.ub()) > obj_size:
                    msg = "Buffer overflow detected. Objsize: {}, but try to access offset {}".format(obj_size, access_offset)
                    self.buf_overflow_helper.reportBufOverflow(extCallNode, msg)
                else:
                    self.buf_overflow_helper.handleMemcpy(abstract_state, extCallNode.getArgument(0), extCallNode.getArgument(1), abstract_state[data_size_id].getInterval(), abstract_state[position_id].getInterval().getIntNumeral(), extCallNode)
        # TODO: handle external calls
        # void str_insert(void *buffer, const void *data, size_t position);
        elif func_name == "str_insert":
            # void str_insert(void *buffer, const void *data, size_t position);
            # Check sizeof(buffer) >= position + strlen(data)
            abstract_state = self.post_abs_trace[extCallNode]
            buffer_id = extCallNode.getArgument(0).getId()
            position_id = extCallNode.getArgument(2).getId()
            strlen = self.buf_overflow_helper.getStrlen(abstract_state, extCallNode.getArgument(1), extCallNode)

            for addr in abstract_state[buffer_id].getAddrs():
                obj_id = abstract_state.getIDFromAddr(addr)
                obj_size = self.svfir.getBaseObject(obj_id).getByteSizeOfObj()
                access_offset = abstract_state[position_id].getInterval() + strlen

                if int(access_offset.ub()) > obj_size:
                    msg = f"Buffer overflow detected. Objsize: {obj_size}, but try to access offset {access_offset}"
                    self.buf_overflow_helper.reportBufOverflow(extCallNode, msg)
                else:
                    self.buf_overflow_helper.handleMemcpy(abstract_state, extCallNode.getArgument(0), extCallNode.getArgument(1), strlen, abstract_state[position_id].getInterval().getIntNumeral(), extCallNode)

        elif func_name in ["malloc", "calloc", "realloc", "alloca", "__builtin_alloca"]:
            abstract_state = self.post_abs_trace[extCallNode]
            ptr_offsets = self.post_ptr_offset_trace[extCallNode]
            if func_name == "realloc" and extCallNode.getActualParms():
                old_arg_id = extCallNode.getArgument(0).getId()
                old_arg_val = abstract_state[old_arg_id]
                if old_arg_val.isAddr():
                    for old_addr in old_arg_val.getAddrs():
                        if old_addr != 0 and not abstract_state.isNullMem(old_addr):
                            old_obj_id = abstract_state.getIDFromAddr(old_addr)
                            old_base = self.svfir.getBaseObject(old_obj_id)
                            if old_base is not None and old_base.isHeap():
                                lifetime = self.post_lifetime_trace[extCallNode]
                                # Failure leaves the original allocation live.
                                # Keep its contents and do not mark it natively freed.
                                if lifetime.get(old_base.getId()) != Lifetime.FREED:
                                    lifetime[old_base.getId()] = Lifetime.MAY_FREED

            if extCallNode.getRetICFGNode() is None or extCallNode.getRetICFGNode().getActualRet() is None:
                self.resumeAfterUnanalysedCall(extCallNode)
                return
            lhs_id = extCallNode.getRetICFGNode().getActualRet().getId()

            ptr_offsets[lhs_id] = pysvf.AbstractValue(pysvf.IntervalValue(0, 0))

            heap_obj_id = None
            ret_node = extCallNode.getRetICFGNode()
            target_node_ids = {extCallNode.getId()}
            if ret_node is not None:
                target_node_ids.add(ret_node.getId())

            # 0. Check if updateStateOnAddr already assigned an address to lhs_id
            if abstract_state.getVar(lhs_id).isAddr():
                for a in abstract_state.getVar(lhs_id).getAddrs():
                    if a != 0 and not abstract_state.isNullMem(a):
                        heap_obj_id = abstract_state.getIDFromAddr(a)
                        break

            # 1. Check AddrStmts directly attached to CallICFGNode or RetICFGNode
            if heap_obj_id is None:
                for n in (extCallNode, ret_node):
                    if n is None:
                        continue
                    for st in n.getSVFStmts():
                        if isinstance(st, pysvf.AddrStmt):
                            heap_obj_id = st.getRHSVarID()
                            break
                    if heap_obj_id is not None:
                        break

            # 2. Fallback: scan SVFIR for any object associated with this call site
            if heap_obj_id is None:
                for var_id, var in self.svfir:
                    if var.isObjVar():
                        b_obj = self.svfir.getBaseObject(var_id)
                        if b_obj is not None and b_obj.getICFGNode() is not None:
                            if b_obj.getICFGNode().getId() in target_node_ids:
                                heap_obj_id = b_obj.getId()
                                break

            if heap_obj_id is not None:
                # 3. Mint the address and assign it to the return variable
                alloc_addr = self.getVirtualMemAddress(heap_obj_id)
                addresses = {alloc_addr}
                if func_name in ("malloc", "calloc", "realloc"):
                    addresses.add(pysvf.NullMemAddr)
                abstract_state[lhs_id] = pysvf.AbstractValue(pysvf.AddressValue(addresses))

                # Compute dynamic allocation byte size interval
                alloc_size_iv = pysvf.IntervalValue.top()
                parms = extCallNode.getActualParms()
                if func_name in ("malloc", "alloca", "__builtin_alloca") and len(parms) >= 1:
                    arg0_val = abstract_state.getVar(parms[0].getId())
                    if arg0_val.isInterval():
                        alloc_size_iv = arg0_val.getInterval().clone()
                elif func_name == "calloc" and len(parms) >= 2:
                    arg0_val = abstract_state.getVar(parms[0].getId())
                    arg1_val = abstract_state.getVar(parms[1].getId())
                    if arg0_val.isInterval() and arg1_val.isInterval():
                        alloc_size_iv = arg0_val.getInterval() * arg1_val.getInterval()
                elif func_name == "realloc" and len(parms) >= 2:
                    arg1_val = abstract_state.getVar(parms[1].getId())
                    if arg1_val.isInterval():
                        alloc_size_iv = arg1_val.getInterval().clone()

                if heap_obj_id not in self.alloc_size_trace:
                    self.alloc_size_trace[heap_obj_id] = alloc_size_iv
                else:
                    self.alloc_size_trace[heap_obj_id].join_with(alloc_size_iv)

                lifetime_state = self.post_lifetime_trace[extCallNode]
                lifetime_state[heap_obj_id] = Lifetime.ALLOCATED

                alloc_count_state = self.post_alloc_count_trace[extCallNode]
                old_count = alloc_count_state.get(heap_obj_id, AllocationCount.ZERO)
                if old_count == AllocationCount.ZERO:
                    alloc_count_state[heap_obj_id] = AllocationCount.ONE
                else:
                    alloc_count_state[heap_obj_id] = AllocationCount.MANY

                # 4. Register stack ownership for alloca, or heap leak tracking for malloc/calloc/realloc
                if func_name in ("alloca", "__builtin_alloca"):
                    owner = extCallNode.getFun()
                    if owner is not None:
                        self.function_to_stack_obj_ids.setdefault(owner, set()).add(heap_obj_id)
                else:
                    self.node_to_alloc_state[extCallNode][heap_obj_id] = alloc_addr

            self.resumeAfterUnanalysedCall(extCallNode)
            if heap_obj_id is not None and extCallNode.getRetICFGNode() in self.skipped_states:
                self.skipped_states[extCallNode.getRetICFGNode()][lhs_id] = abstract_state[lhs_id].clone()
                self.skipped_ptr_offset_states[extCallNode.getRetICFGNode()][lhs_id] = ptr_offsets[lhs_id].clone()

        elif func_name == "free":
            abstract_state = self.post_abs_trace[extCallNode]
            lifetime_state = self.post_lifetime_trace[extCallNode]
            alloc_count_state = self.post_alloc_count_trace[extCallNode]
            ptr_offsets = self.post_ptr_offset_trace[extCallNode]

            arg_id = extCallNode.getArgument(0).getId()
            arg_val = abstract_state[arg_id]

            # Check against the state before this free; the transfer below changes it.
            if self._in_widening_phase:
                self.deferCheck(("free", extCallNode.getId()), self.replayFreeCheck, extCallNode)
            else:
                self.checkFree(extCallNode, abstract_state, lifetime_state, ptr_offsets)

            offset = self.freeOffset(ptr_offsets, arg_id)
            if offset.isTop() or int(offset.lb()) != 0 or int(offset.ub()) != 0:
                # A free not known to be at offset 0 is reported above; leave the state as is.
                self.resumeAfterUnanalysedCall(extCallNode)
                return

            if arg_val.isAddr():
                addrs = list(arg_val.getAddrs())
                non_null_addrs = [a for a in addrs if a != 0 and not abstract_state.isNullMem(a)]
                is_unique_target = (len(addrs) == 1 and len(non_null_addrs) == 1)

                for addr in addrs:
                    #free(NULL) is fine
                    if addr == 0 or abstract_state.isNullMem(addr):
                        continue

                    base_obj = self.getBaseObjectFromAddress(abstract_state, addr)
                    if base_obj is None or not base_obj.isHeap():
                        continue

                    base_id = base_obj.getId()

                    lifetime = lifetime_state.get(base_id, Lifetime.ALLOCATED)
                    alloc_count = alloc_count_state.get(base_id, AllocationCount.ONE)

                    if lifetime == Lifetime.FREED:
                        continue

                    if alloc_count == AllocationCount.ONE and is_unique_target:
                        # Strong update
                        lifetime_state[base_id] = Lifetime.FREED

                    else:
                        # Weak update
                        lifetime_state[base_id] = Lifetime.MAY_FREED

                    # SVF's native set is deliberately coarse: after a join it
                    # means possibly freed. The dictionary above retains the
                    # definite-versus-maybe distinction.
                    self.addNativeFreedObject(abstract_state, base_obj)

            self.resumeAfterUnanalysedCall(extCallNode)

    @staticmethod
    def freeOffset(ptr_offsets, arg_id) -> pysvf.IntervalValue:
        offset_val = ptr_offsets.get(arg_id)
        if offset_val and offset_val.isInterval():
            return offset_val.getInterval()
        return pysvf.IntervalValue(0, 0)

    def checkFree(self, node: pysvf.CallICFGNode, abstract_state, lifetime_state, ptr_offsets):
        """Report invalid, non-heap and double frees for free(arg) at node.

        lifetime_state must be the lifetime map from before this free. This only
        reports; the free's effect on the state is applied by updateStateOnExtCall.
        """
        arg_id = node.getArgument(0).getId()
        arg_val = abstract_state[arg_id]

        offset = self.freeOffset(ptr_offsets, arg_id)
        if not offset.isTop() and (int(offset.lb()) > 0 or int(offset.ub()) < 0):
            msg = f"Bad Free detected: Attempting to free inner pointer at offset {offset}"
            self.buf_overflow_helper.reportBadFree(node, msg)
            if node not in self.results["badfree"]:
                self.results["badfree"].append(node)
            return
        elif offset.isTop() or int(offset.lb()) != 0 or int(offset.ub()) != 0:
            self.recordMemoryGap(f"May bad free at offset {offset}")
            return

        if not arg_val.isAddr():
            return
        addrs = list(arg_val.getAddrs())
        non_null_addrs = [a for a in addrs if a != 0 and not abstract_state.isNullMem(a)]
        is_unique_target = (len(addrs) == 1 and len(non_null_addrs) == 1)

        for addr in non_null_addrs:
            # Resolves addresses SVF has already marked freed back to their object.
            base_obj = self.getBaseObjectFromAddress(abstract_state, addr)

            if base_obj is None or not base_obj.isHeap():
                if is_unique_target:
                    msg = f"Free_Memory_Not_on_Heap: Attempting to free non-heap address {addr}"
                    self.buf_overflow_helper.reportBadFree(node, msg)
                    if node not in self.results["badfree"]:
                        self.results["badfree"].append(node)
                else:
                    self.recordMemoryGap(f"May free non-heap address {addr}")
                continue

            lifetime = lifetime_state.get(base_obj.getId(), Lifetime.ALLOCATED)
            if lifetime == Lifetime.FREED:
                if is_unique_target:
                    msg = f"Double free detected on address {addr}"
                    self.buf_overflow_helper.reportDoubleFree(node, msg)
                    if node not in self.results["doublefree"]:
                        self.results["doublefree"].append(node)
                else:
                    self.recordMemoryGap(f"May double free on address {addr}")
            elif lifetime == Lifetime.MAY_FREED:
                self.recordMemoryGap(f"May double free on MAY_FREED address {addr}")

    def replayFreeCheck(self, node: pysvf.CallICFGNode):
        """Deferred checkFree, using the stabilised state from before the free."""
        if node not in self.post_abs_trace:
            return
        self.checkFree(node, self.post_abs_trace[node],
                       self.pre_lifetime_trace.get(node, {}),
                       self.post_ptr_offset_trace.get(node, {}))



    """
    Handle ICFG nodes in a cycle using widening and narrowing operators.

    This function implements abstract interpretation for cycles in the ICFG using widening and narrowing
    operators to ensure termination. It processes all ICFG nodes within a cycle and implements
    widening-narrowing iteration to reach fixed points twice: once for widening (to ensure termination)
    and once for narrowing (to improve precision).

    :param cycle: The WTO cycle containing ICFG nodes to be processed
    :type cycle: ICFGWTOCycle
    """
    def loopThresholds(self, function):
        if not self.threshold_widening:
            return ()
        if not hasattr(self, '_loop_thresholds'):
            constants = {}
            for node in self.icfg.getNodes():
                owner = node.getFun()
                if owner is None:
                    continue
                for statement in node.getSVFStmts():
                    if not isinstance(statement, pysvf.CmpStmt) or statement.getPredicate() not in self.NEGATED_ICMP:
                        continue
                    for index in range(statement.getOpVarNum()):
                        value = statement.getOpVar(index)
                        if isinstance(value, (pysvf.ConstIntValVar, pysvf.ConstIntObjVar)):
                            number = int(value.getSExtValue())
                            constants.setdefault(owner.getName(), set()).update(
                                bound for bound in (number - 1, number, number + 1)
                                if -(1 << 63) <= bound < (1 << 63))
            self._loop_thresholds = {
                name: tuple(pysvf.BoundedInt(number) for number in sorted(values))
                for name, values in constants.items()}
            self._threshold_integer_ids = {}
        return self._loop_thresholds.get(function.getName(), ()) if function is not None else ()

    @staticmethod
    def thresholdInterval(previous, current, widened, thresholds):
        if previous.isBottom() or current.isBottom() or not previous.is_int() or not current.is_int():
            return widened
        lower = min(previous.lb(), current.lb())
        upper = max(previous.ub(), current.ub())
        if widened.lb() > lower or widened.ub() < upper:
            return widened
        lower_choices = [bound for bound in thresholds if bound <= lower]
        upper_choices = [bound for bound in thresholds if bound >= upper]
        lower = max(widened.lb(), lower_choices[-1]) if lower_choices else widened.lb()
        upper = min(widened.ub(), upper_choices[0]) if upper_choices else widened.ub()
        return pysvf.IntervalValue(lower, upper)

    def widenLoopState(self, previous, current, thresholds):
        widened = previous.widening(current)
        if not thresholds:
            return widened
        statistics = self.results.setdefault('threshold_widening', {
            'widenings': 0, 'refined_intervals': 0, 'threshold_count_max': 0})
        statistics['widenings'] += 1
        statistics['threshold_count_max'] = max(statistics['threshold_count_max'], len(thresholds))
        tables = ((False, previous.getVarToVal(), current.getVarToVal(), widened.getVarToVal()),
                  (True, previous.getLocToVal(), current.getLocToVal(), widened.getLocToVal()))
        for memory, old_table, new_table, result_table in tables:
            for identifier, value in result_table.items():
                old_value, new_value = old_table.get(identifier), new_table.get(identifier)
                if (old_value is None or new_value is None or not value.isInterval()
                        or not old_value.isInterval() or not new_value.isInterval()):
                    continue
                variable_id = previous.getIDFromAddr(identifier) if memory else identifier
                if variable_id not in self._threshold_integer_ids:
                    variable = self.svfir.getGNode(variable_id)
                    var_type = (variable.getType()
                                if isinstance(variable, (pysvf.ValVar, pysvf.BaseObjVar, pysvf.GepObjVar))
                                else None)
                    self._threshold_integer_ids[variable_id] = var_type is not None and var_type.isIntegerType()
                if not self._threshold_integer_ids[variable_id]:
                    continue
                interval = self.thresholdInterval(old_value.getInterval(), new_value.getInterval(), value.getInterval(), thresholds)
                if not interval.equals(value.getInterval()):
                    statistics['refined_intervals'] += 1
                    if memory:
                        widened.store(identifier, pysvf.AbstractValue(interval))
                    else:
                        widened[identifier] = pysvf.AbstractValue(interval)
        return widened

    def handleICFGCycle(self, cycle: ICFGWTOCycle):
        self.registerLoopStackObjects(cycle)
        head = cycle.head.node
        thresholds = self.loopThresholds(head.getFun())
        increasing = True
        iteration = 0
        narrowing_iters = 0
        MAX_WIDENING = 25
        MAX_NARROWING = 5
        widen_delay = self.widen_delay
        prev_widening_flag = getattr(self, "_in_widening_phase", False)

        # Keep _in_widening_phase True for the ENTIRE fixpoint computation (both widening and narrowing)
        # so that intermediate un-narrowed [0, +oo] states never record spurious gaps.
        self._in_widening_phase = True

        while True:
            # 1. Snapshot previous state
            pre_iteration_as = self.post_abs_trace[head].clone() if (iteration > 0 and head in self.post_abs_trace) else None
            pre_iteration_lifetime = self.post_lifetime_trace.get(head, {}).copy() if iteration > 0 else {}
            pre_iteration_pointer_init = self.post_pointer_init_trace.get(head, {}).copy() if iteration > 0 else {}

            pre_iteration_ptr_offsets = {}
            if iteration > 0 and head in self.post_ptr_offset_trace:
                pre_iteration_ptr_offsets = self.post_ptr_offset_trace[head].copy()

            # 2. Evaluate head node
            self.handleICFGNode(head)

            if head not in self.post_abs_trace:
                if head not in self.infeasible_nodes:
                    self.recordGap(f"cycle head {head.getId()} had no feasible state")
                break

            cur_iteration_as = self.post_abs_trace[head]
            cur_iteration_lifetime = self.post_lifetime_trace.get(head, {}).copy()
            cur_iteration_pointer_init = self.post_pointer_init_trace.get(head, {}).copy()
            cur_iteration_ptr_offsets = self.post_ptr_offset_trace.get(head, {})

            # 3. Widening / Narrowing Logic
            if iteration > 0 and pre_iteration_as is not None:
                if increasing:
                    if iteration >= widen_delay:
                        # --- WIDENING PHASE ---
                        self.post_abs_trace[head] = self.widenLoopState(pre_iteration_as, cur_iteration_as, thresholds)

                        ptr_stable = (len(pre_iteration_ptr_offsets) == len(cur_iteration_ptr_offsets))

                        for vid, cur_val in list(cur_iteration_ptr_offsets.items()):
                            pre_val = pre_iteration_ptr_offsets.get(vid)
                            if pre_val is None or not pre_val.isInterval() or not cur_val.isInterval():
                                self.post_ptr_offset_trace[head][vid] = pysvf.AbstractValue(pysvf.IntervalValue.top())
                                ptr_stable = False
                                continue

                            pre_iv = pre_val.getInterval()
                            cur_iv = cur_val.getInterval()

                            if pre_iv.equals(cur_iv):
                                continue

                            top_iv = pysvf.IntervalValue.top()
                            new_lb = pre_iv.lb() if cur_iv.lb() >= pre_iv.lb() else top_iv.lb()
                            new_ub = pre_iv.ub() if cur_iv.ub() <= pre_iv.ub() else top_iv.ub()
                            widened_iv = pysvf.IntervalValue(new_lb, new_ub)

                            self.post_ptr_offset_trace[head][vid] = pysvf.AbstractValue(widened_iv)
                            if not pre_iv.equals(widened_iv):
                                ptr_stable = False
                    else:
                        ptr_stable = (len(pre_iteration_ptr_offsets) == len(cur_iteration_ptr_offsets)) and all(
                            vid in pre_iteration_ptr_offsets and cur_val.getInterval().equals(pre_iteration_ptr_offsets[vid].getInterval())
                            for vid, cur_val in cur_iteration_ptr_offsets.items()
                        )

                    self.restageSkippedCall(head)
                    abs_stable = (self.post_abs_trace[head] == pre_iteration_as)
                    lifetime_stable = (cur_iteration_lifetime == pre_iteration_lifetime)
                    pointer_init_stable = (
                        cur_iteration_pointer_init == pre_iteration_pointer_init
                    )

                    stable = (abs_stable and lifetime_stable and ptr_stable
                              and pointer_init_stable)
                    if stable or iteration >= MAX_WIDENING:
                        if not stable:
                            # Not a post-fixpoint, so the loop's states may miss executions.
                            self.recordGap(f"widening of cycle at node {head.getId()} "
                                           f"stopped after {iteration} iterations without stabilising")
                        increasing = False
                        narrowing_iters = 0

                else:
                    # --- NARROWING PHASE ---
                    self.post_abs_trace[head] = pre_iteration_as.narrowing(cur_iteration_as)

                    ptr_stable = (len(pre_iteration_ptr_offsets) == len(cur_iteration_ptr_offsets))
                    for vid, cur_val in list(cur_iteration_ptr_offsets.items()):
                        pre_val = pre_iteration_ptr_offsets.get(vid)
                        if pre_val is not None and pre_val.isInterval() and cur_val.isInterval():
                            pre_iv = pre_val.getInterval()
                            cur_iv = cur_val.getInterval()
                            narrowed_iv = pre_iv.clone()
                            narrowed_iv.meet_with(cur_iv)
                            self.post_ptr_offset_trace[head][vid] = pysvf.AbstractValue(narrowed_iv)
                            if not pre_iv.equals(narrowed_iv):
                                ptr_stable = False

                    self.restageSkippedCall(head)
                    abs_stable = (self.post_abs_trace[head] == pre_iteration_as)
                    lifetime_stable = (cur_iteration_lifetime == pre_iteration_lifetime)
                    pointer_init_stable = (
                        cur_iteration_pointer_init == pre_iteration_pointer_init
                    )

                    if (abs_stable and lifetime_stable and ptr_stable
                            and pointer_init_stable):
                        break

                    narrowing_iters += 1
                    if narrowing_iters >= MAX_NARROWING:
                        break

            # 4. Evaluate sub-components cleanly using the WTO structure
            self.handleWtoComponents(cycle.components)

            iteration += 1

        self._in_widening_phase = prev_widening_flag
        # Once the outermost loop is stable, run the checks its fixpoint deferred,
        # including those from callees analysed inside it, without re-running transfers.
        if not self._in_widening_phase:
            self.replayDeferredChecks()


    def checkMemorySafety(self, node: pysvf.ICFGNode, ptr_id: int):
        if node not in self.post_abs_trace:
            return
        if self._in_widening_phase:
            self.deferCheck(("deref", node.getId(), ptr_id),
                            self.checkMemorySafety, node, ptr_id)
            return

        abstract_state = self.post_abs_trace[node]
        lifetime_state = self.post_lifetime_trace.get(node, {})
        ptr_val = abstract_state.getVar(ptr_id)
        init_state = self.pointerInitState(node, ptr_id)

        if init_state == PointerInit.UNINITIALIZED:
            msg = "Invalid dereference of a definitely uninitialized pointer."
            self.buf_overflow_helper.reportInvalidDereference(node, msg)
            if node not in self.results["invaliddereference"]:
                self.results["invaliddereference"].append(node)
            return
        if init_state == PointerInit.MAYBE_INITIALIZED:
            self.recordMemoryGap(
                f"May dereference an uninitialized pointer at node {node.getId()}"
            )
            return

        # Grab the underlying SVFVar directly from the IR
        ptr_var = self.svfir.getGNode(ptr_id)

        # 1. Catch Raw Constant Nulls directly from the IR
        # Check if it's a ValVar and specifically a ConstNullPtrValVar
        if ptr_var.isValVar() and ptr_var.asValVar().isConstNullPtrValVar():
            msg = "Null pointer dereference detected (Raw Constant)."
            self.buf_overflow_helper.reportNullDereference(node, msg)
            self.results["nulldereference"].append(node)
            return

        # 2. An interval or unknown target cannot establish pointer validity.
        if ptr_val.isInterval() or (ptr_val.isAddr() and pysvf.BlackHoleObjAddr in ptr_val.getAddrs()):
            if ptr_val.isInterval() and not ptr_val.isAddr() and ptr_val.getInterval().is_zero():
                msg = "Null pointer dereference detected (Interval 0)."
                self.buf_overflow_helper.reportNullDereference(node, msg)
                self.results["nulldereference"].append(node)
                return
            self.recordMemoryGap(
                f"Cannot establish pointer validity at node {node.getId()}: "
                f"{ptr_val}"
            )
            return

        # 3. Use After Free & Null Address Check
        if ptr_val.isAddr():
            addrs = ptr_val.getAddrs()
            if len(addrs) == 0:
                self.recordMemoryGap(
                    f"No known pointer targets at node {node.getId()}"
                )
                return

            # MUST-Alias Check: Are ALL possible addresses NULL?
            is_definitely_null = True
            may_be_null = False
            for addr in addrs:
                if addr != 0 and not abstract_state.isNullMem(addr):
                    is_definitely_null = False
                else:
                    may_be_null = True

            if is_definitely_null:
                msg = "Null pointer dereference detected (Must be Address 0)."
                self.buf_overflow_helper.reportNullDereference(node, msg)
                self.results["nulldereference"].append(node)
                return
            elif may_be_null:
                self.recordMemoryGap(f"May null pointer dereference at node {node.getId()}")

            # Lifetime check for both heap and stack objects.
            # The dictionary is a three-state domain;
            # SVF's native freed set is a coarse may-be-dead signal that travels
            # with AbstractState.
            is_definitely_dead = True
            may_be_dead = False
            has_lifetime_addr = False

            for addr in addrs:
                if addr == 0 or abstract_state.isNullMem(addr):
                    is_definitely_dead = False
                    continue

                base_obj = self.getBaseObjectFromAddress(abstract_state, addr)

                if base_obj is None:
                    is_definitely_dead = False
                    continue

                if not base_obj.isHeap() and not base_obj.isStack():
                    is_definitely_dead = False
                    continue

                # Get the current object lifetime
                # his can check if an object (is it is on Stack) out of scope or not
                # Out of scope could refer to out of a functions
                has_lifetime_addr = True

                lifetime = lifetime_state.get(base_obj.getId(), Lifetime.ALLOCATED)
                native_may_be_dead = self.nativeObjectMayBeDead(
                    abstract_state, addr, base_obj
                )

                if lifetime != Lifetime.FREED:
                    is_definitely_dead = False
                if (
                    lifetime in (Lifetime.FREED, Lifetime.MAY_FREED)
                    or native_may_be_dead
                ):
                    may_be_dead = True

            if has_lifetime_addr and is_definitely_dead:
                msg = f"Invalid dereference of expired/freed addresses {addrs}."
                if node not in self.results["useafterfree"]:
                    self.buf_overflow_helper.reportUseAfterFree(node, msg)
                    self.results["useafterfree"].append(node)
            elif has_lifetime_addr and may_be_dead:
                self.recordMemoryGap(
                    f"May dereference expired/freed storage at node {node.getId()}"
                )
