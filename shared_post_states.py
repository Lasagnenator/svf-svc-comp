"""Share cold post-states when the process approaches its memory budget."""

from collections import OrderedDict
import os
import resource
from weakref import WeakValueDictionary

import pysvf


class SharedValue:
    __slots__ = ("value", "__weakref__")

    def __init__(self, value):
        # Map values can borrow storage owned by the native state.
        self.value = value.clone()


class SharedBlock:
    __slots__ = ("entries", "__weakref__")

    def __init__(self, entries):
        self.entries = entries


class PostStateSnapshot:
    __slots__ = ("variables", "cells", "freed")

    def __init__(self, variables, cells, freed):
        self.variables = variables
        self.cells = cells
        self.freed = freed

    def restore(self):
        state = pysvf.AbstractState()
        for block in self.variables:
            for identifier, value in block.entries:
                state[identifier] = value.value
        for block in self.cells:
            for address, value in block.entries:
                state.store(address, value.value)
        for address in self.freed:
            state.addToFreedAddrs(address)
        return state


class SharedPostTrace(dict):
    """Keep recent states mutable and pack older states only under pressure."""

    def __init__(self, can_pack):
        super().__init__()
        self.can_pack = can_pack
        self.hot = OrderedDict()
        self.values = WeakValueDictionary()
        self.blocks = WeakValueDictionary()
        self.recent_blocks = (WeakValueDictionary(), WeakValueDictionary())
        self.freed_candidates = set()
        self.visits = 0
        self.restored_nodes = set()
        limit, _ = resource.getrlimit(resource.RLIMIT_AS)
        if limit == resource.RLIM_INFINITY:
            limit = 5 * 1024**3
        self.high_water = int(limit * 0.30)
        self.emergency = int(limit * 0.85)
        self.page_size = os.sysconf("SC_PAGE_SIZE")

    def __setitem__(self, node, state):
        super().__setitem__(node, state)
        if self.can_pack(node):
            self.hot[node] = None
            self.hot.move_to_end(node)

    def __getitem__(self, node):
        state = super().__getitem__(node)
        if isinstance(state, PostStateSnapshot):
            state = state.restore()
            self.restored_nodes.add(node)
            self[node] = state
        elif node in self.hot:
            self.hot.move_to_end(node)
        return state

    def get(self, node, default=None):
        return self[node] if node in self else default

    def pop(self, node, default=None):
        self.hot.pop(node, None)
        self.restored_nodes.discard(node)
        return super().pop(node, default)

    def _share_blocks(self, entries, recent):
        blocks = []
        group = []
        previous_bucket = None
        for identifier, value in sorted(entries):
            bucket = identifier // 128
            if group and bucket != previous_bucket:
                blocks.append(self._intern_group(group, recent, previous_bucket))
                group.clear()
            previous_bucket = bucket
            group.append((identifier, value))
        if group:
            blocks.append(self._intern_group(group, recent, previous_bucket))
        return tuple(blocks)

    def _intern_group(self, group, recent, bucket):
        # Adjacent states often differ in only one block. Compare against the
        # previous block before formatting and interning each individual value.
        previous = recent.get(bucket)
        if previous is not None and len(previous.entries) == len(group) and all(
            key == old_key and old.value.equals(value)
            for (key, value), (old_key, old) in zip(group, previous.entries)
        ):
            return previous

        entries = []
        for identifier, value in group:
            key = str(value)
            shared = self.values.get(key)
            if shared is None or not shared.value.equals(value):
                shared = SharedValue(value)
                self.values[key] = shared
            entries.append((identifier, shared))
        entries = tuple(entries)
        block = self.blocks.get(entries)
        if block is None:
            block = SharedBlock(entries)
            self.blocks[entries] = block
        recent[bucket] = block
        return block

    def compact(self):
        self.visits += 1
        if self.visits % 32 or len(self.hot) <= 256:
            return
        # RLIMIT_AS measures virtual address space. On systems without procfs,
        # leave the trace dense rather than guessing from peak RSS.
        try:
            with open("/proc/self/statm") as stats:
                address_space = int(stats.readline().split()[0]) * self.page_size
        except OSError:
            return
        if address_space < self.high_water:
            return

        emergency = address_space >= self.emergency
        count = min(256 if emergency else 64, len(self.hot) - 256)
        candidates = []
        for node in self.hot:
            if emergency or node not in self.restored_nodes:
                candidates.append(node)
                if len(candidates) == count:
                    break
        for node in candidates:
            self.hot.pop(node)
            state = super().__getitem__(node)
            cells = [(state.getVirtualMemAddress(identifier), value)
                     for identifier, value in state.getLocToVal().items()]
            # store() ignores sentinel addresses, so they cannot be restored.
            if any(state.isNullMem(address) or state.isBlackHoleObjAddr(address)
                   for address, _ in cells):
                continue
            variables = state.getVarToVal()
            # SVF compares real bounds with a tolerance. Keep real-valued
            # states dense rather than interning near-equal bounds.
            if any(value.getInterval().is_real() for value in variables.values()) or any(
                value.getInterval().is_real() for _, value in cells
            ):
                continue
            snapshot = PostStateSnapshot(
                self._share_blocks(variables.items(), self.recent_blocks[0]),
                self._share_blocks(cells, self.recent_blocks[1]),
                tuple(address for address in self.freed_candidates if state.isFreedMem(address)),
            )
            super().__setitem__(node, snapshot)
