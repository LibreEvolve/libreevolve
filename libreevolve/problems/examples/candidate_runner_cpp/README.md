# candidate_runner_cpp

This offline example evolves a small C++17 program split across `solution.cpp` and `solution.hpp`. A local `g++` or `c++` compiler builds the candidate and the existing `candidate_runner` stage executes it. The pinned `toolchain.lock` records the build contract; compiler identity is observed per host and is not pinned. Host subprocesses are not a security sandbox.
