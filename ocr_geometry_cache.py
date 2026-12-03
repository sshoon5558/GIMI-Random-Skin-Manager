"""Request-local exact evidence memoization, never a cached HUD approval."""
import copy
import numpy as np

class GeometryCache:
    def __init__(self):
        self.entries = {}
        self.reset_stats()
    def reset_stats(self):
        self.stats = {'scale_hits':0,'scale_misses':0,'alignment_hits':0,'alignment_misses':0}
    def clear(self):
        self.entries.clear()
        self.reset_stats()
    def lookup(self, kind, key, pixels):
        entry=self.entries.get((kind,key))
        hit=entry is not None and np.array_equal(entry[0],pixels)
        self.stats[kind+('_hits' if hit else '_misses')]+=1
        return (True,copy.deepcopy(entry[1])) if hit else (False,None)
    def store(self, kind, key, pixels, result):
        # One latest sample per search key; hard memory bound for custom layouts.
        if len(self.entries)>=64 and (kind,key) not in self.entries:
            self.entries.pop(next(iter(self.entries)))
        self.entries[kind,key]=(pixels.copy(),copy.deepcopy(result))
