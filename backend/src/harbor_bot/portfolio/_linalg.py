"""Small deterministic linear-algebra helpers with no optional runtime dependency."""

from math import sqrt


def solve_linear(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Solve a dense square system using deterministic partial pivoting."""
    size = len(vector)
    if len(matrix) != size or any(len(row) != size for row in matrix):
        msg = "linear system must be square"
        raise ValueError(msg)
    augmented = [list(row) + [vector[index]] for index, row in enumerate(matrix)]
    scale = max((abs(value) for row in matrix for value in row), default=0.0)
    tolerance = max(1e-14, scale * 1e-12)
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) <= tolerance:
            msg = "linear system is singular"
            raise ValueError(msg)
        if pivot != column:
            augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        pivot_value = augmented[column][column]
        for entry in range(column, size + 1):
            augmented[column][entry] /= pivot_value
        for row in range(size):
            if row == column:
                continue
            factor = augmented[row][column]
            if factor == 0:
                continue
            for entry in range(column, size + 1):
                augmented[row][entry] -= factor * augmented[column][entry]
    return [augmented[row][-1] for row in range(size)]


def constrained_laplacian_solve(laplacian: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve Lx=rhs under the deterministic zero-sum gauge."""
    size = len(rhs)
    if abs(sum(rhs)) > 1e-9:
        msg = "Laplacian right-hand side must sum to zero"
        raise ValueError(msg)
    system = [row[:] + [1.0] for row in laplacian]
    system.append([1.0] * size + [0.0])
    solution = solve_linear(system, rhs[:] + [0.0])
    return solution[:-1]


def quadratic_risk(weights: list[float], matrix: tuple[tuple[float, ...], ...]) -> float:
    variance = sum(
        weights[row] * matrix[row][column] * weights[column]
        for row in range(len(weights))
        for column in range(len(weights))
    )
    return sqrt(max(variance, 0.0))
