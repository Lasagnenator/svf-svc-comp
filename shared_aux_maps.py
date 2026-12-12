"""Copy-on-write maps for per-node pointer offsets and object lifetimes."""

_BUCKET_COUNT = 64
_EMPTY_BUCKETS = ({},) * _BUCKET_COUNT
_MISSING = object()


class SharedAuxMap:
    """Copies share a root. Values must be treated as immutable once inserted."""

    __slots__ = ("_buckets", "_size")

    def __init__(self, buckets=_EMPTY_BUCKETS, size=0):
        self._buckets = buckets
        self._size = size

    def copy(self):
        return SharedAuxMap(self._buckets, self._size)

    def shares_root(self, other):
        return isinstance(other, SharedAuxMap) and self._buckets is other._buckets

    def __len__(self):
        return self._size

    def __contains__(self, key):
        return key in self._buckets[key % _BUCKET_COUNT]

    def __getitem__(self, key):
        return self._buckets[key % _BUCKET_COUNT][key]

    def __setitem__(self, key, value):
        index = key % _BUCKET_COUNT
        old = self._buckets[index]
        previous = old.get(key, _MISSING)
        if previous is value:
            return
        bucket = old.copy()
        bucket[key] = value
        self._replace_bucket(index, bucket)
        self._size += previous is _MISSING

    def _replace_bucket(self, index, bucket):
        self._buckets = self._buckets[:index] + (bucket,) + self._buckets[index + 1:]

    def __eq__(self, other):
        if isinstance(other, SharedAuxMap):
            return self._buckets == other._buckets
        if isinstance(other, dict):
            return dict(self.items()) == other
        return NotImplemented

    def get(self, key, default=None):
        return self._buckets[key % _BUCKET_COUNT].get(key, default)

    def items(self):
        return (item for bucket in self._buckets for item in bucket.items())

    def pop(self, key, default=None):
        index = key % _BUCKET_COUNT
        old = self._buckets[index]
        if key not in old:
            return default
        bucket = old.copy()
        value = bucket.pop(key)
        self._replace_bucket(index, bucket)
        self._size -= 1
        return value

    def merge(self, source, join):
        if not source or self.shares_root(source):
            return
        if not self._size:
            self._buckets, self._size = source._buckets, source._size
            return

        # Reuse identical and one-sided buckets. Copy a differing bucket only
        # if the join changes one of its entries.
        buckets = list(self._buckets)
        size = self._size
        changed = False
        for index, incoming in enumerate(source._buckets):
            old = buckets[index]
            if old is incoming or not incoming:
                continue
            if not old:
                buckets[index] = incoming
                size += len(incoming)
                changed = True
                continue
            merged = old
            for key, value in incoming.items():
                previous = old.get(key, _MISSING)
                if previous is value:
                    continue
                combined = value if previous is _MISSING else join(previous, value)
                if combined is previous:
                    continue
                if merged is old:
                    merged = old.copy()
                merged[key] = combined
            if merged is not old:
                buckets[index] = merged
                size += len(merged) - len(old)
                changed = True
        if changed:
            self._buckets, self._size = tuple(buckets), size
