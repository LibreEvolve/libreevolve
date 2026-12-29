# Offline Ramsey constructions

`verify(matrix, red_size, blue_size)` checks an undirected two-coloring: a
square, symmetric list or tuple of lists or tuples of exact integers, with 0
on the diagonal and 1 for red edges, 0 for blue edges. Matrices contain 1 to
64 vertices; each forbidden clique size is an integer from 2 to 64. Sizes may
exceed the number of vertices. Booleans and floating point entries are refused.

The verifier searches both color graphs exactly with bounded vertex bit masks.
It returns `Result`: valid witnesses score their vertex count (`vertex_count`);
invalid matrices, parameters, or witnesses score -1. A forbidden clique gives
its color and zero-based vertex tuple. Search is exponential in the worst case;
64 is an input limit, not a runtime guarantee for difficult instances.

The editable deterministic `initial_programs/seed.py` returns a five-cycle,
a circulant witness for (3,3). The `circulant` module provides reusable
circulant construction from a vertex count and red modular distances, plus a
bounded deterministic iterator over distinct symmetric distance choices.
Distances must be exact integers in the valid modular range and must include
their inverses; for even sizes the midpoint distance is included only once.
The iterator's `max_choices` defaults to 256 and is hard-capped at 256; setting
it to zero yields no choices. It is also bounded by the number of possible
distance sets. Generated colorings are candidates: pass each to `verify` to
check it. They are not guaranteed witnesses and do not prove optimality.
A valid n-vertex witness establishes R(red_size, blue_size) >= n+1. A failed
witness only identifies a defect in that construction; it proves no upper
bound. This offline benchmark is not a reproduction of a paper or a live run.
