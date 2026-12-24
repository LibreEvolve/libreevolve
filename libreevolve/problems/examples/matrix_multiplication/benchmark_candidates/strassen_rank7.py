"""Strassen's rank-7 decomposition (V. Strassen, "Gaussian elimination is not
optimal", Numerische Mathematik 13, 354-356, 1969), as a known-good control.

Entries are row-major (x11, x12, x21, x22); each term is [u, v, w] with
m = (u . vec(A)) * (v . vec(B)) added to vec(C) with weights w.
"""


def solve(n: int = 2) -> list[list[list[int]]]:
    return [
        # m1 = (a11 + a22)(b11 + b22); c11 += m1, c22 += m1
        [[1, 0, 0, 1], [1, 0, 0, 1], [1, 0, 0, 1]],
        # m2 = (a21 + a22) b11; c21 += m2, c22 -= m2
        [[0, 0, 1, 1], [1, 0, 0, 0], [0, 0, 1, -1]],
        # m3 = a11 (b12 - b22); c12 += m3, c22 += m3
        [[1, 0, 0, 0], [0, 1, 0, -1], [0, 1, 0, 1]],
        # m4 = a22 (b21 - b11); c11 += m4, c21 += m4
        [[0, 0, 0, 1], [-1, 0, 1, 0], [1, 0, 1, 0]],
        # m5 = (a11 + a12) b22; c11 -= m5, c12 += m5
        [[1, 1, 0, 0], [0, 0, 0, 1], [-1, 1, 0, 0]],
        # m6 = (a21 - a11)(b11 + b12); c22 += m6
        [[-1, 0, 1, 0], [1, 1, 0, 0], [0, 0, 0, 1]],
        # m7 = (a12 - a22)(b21 + b22); c11 += m7
        [[0, 1, 0, -1], [0, 0, 1, 1], [1, 0, 0, 0]],
    ]
