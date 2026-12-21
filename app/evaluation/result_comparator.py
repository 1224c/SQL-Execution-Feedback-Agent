from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from math import isclose, isnan

from app.schemas import ExecutionResult


@dataclass(frozen=True)
class Comparison:
    correct: bool | None
    reason: str


class ResultComparator:
    def __init__(self, relative_tolerance: float = 1e-9, absolute_tolerance: float = 1e-12):
        self.relative_tolerance = relative_tolerance
        self.absolute_tolerance = absolute_tolerance

    def compare(self, actual: ExecutionResult, expected: ExecutionResult, *, ordered: bool) -> Comparison:
        if not expected.success:
            return Comparison(None, "reference_failed")
        if expected.truncated:
            return Comparison(None, "reference_truncated")
        if not actual.success:
            return Comparison(False, "execution_failed")
        if len(actual.columns) != len(expected.columns):
            return Comparison(False, "different_column_count")
        if actual.truncated:
            # 截断证明至少还有一行。若两边上限相同，可判定实际结果行数更多。
            if len(actual.rows) >= len(expected.rows):
                return Comparison(False, "more_rows_than_complete_reference")
            return Comparison(None, "actual_truncated")
        if len(actual.rows) != len(expected.rows):
            return Comparison(False, "different_row_count")
        if ordered:
            equal = all(self._row_equal(a, b) for a, b in zip(actual.rows, expected.rows, strict=True))
        else:
            equal = self._multiset_equal(actual.rows, expected.rows, len(expected.columns))
        return Comparison(equal, "matched" if equal else "different_rows")

    def _row_equal(self, actual: tuple, expected: tuple) -> bool:
        for left, right in zip(actual, expected, strict=True):
            if left == right:
                continue
            if isinstance(left, float) or isinstance(right, float):
                if isinstance(left, float) and isinstance(right, float) and isnan(left) and isnan(right):
                    continue
                try:
                    # 字符串、二进制及布尔值采用原生值相等，避免隐式转换。
                    if not isinstance(left, (str, bytes, bool)) and not isinstance(right, (str, bytes, bool)):
                        if isclose(left, right, rel_tol=self.relative_tolerance, abs_tol=self.absolute_tolerance):
                            continue
                except (TypeError, ValueError, OverflowError):
                    pass
            return False
        return True

    def _multiset_equal(self, actual: list[tuple], expected: list[tuple], width: int) -> bool:
        fuzzy_columns = {
            index for rows in (actual, expected) for row in rows
            for index, value in enumerate(row) if isinstance(value, float)
        }
        if not fuzzy_columns:
            return Counter(actual) == Counter(expected)

        exact_columns = [index for index in range(width) if index not in fuzzy_columns]
        actual_groups, expected_groups = defaultdict(list), defaultdict(list)
        for rows, groups in ((actual, actual_groups), (expected, expected_groups)):
            for row in rows:
                groups[tuple(row[index] for index in exact_columns)].append(row)
        return actual_groups.keys() == expected_groups.keys() and all(
            self._match_group(rows, expected_groups[key]) for key, rows in actual_groups.items()
        )

    def _match_group(self, actual: list[tuple], expected: list[tuple]) -> bool:
        if len(actual) != len(expected):
            return False
        if Counter(actual) == Counter(expected):
            return True
        neighbors = [[j for j, right in enumerate(expected) if self._row_equal(left, right)] for left in actual]
        left_matches: dict[int, int] = {}
        right_matches: dict[int, int] = {}
        # 浮点容差可能产生多个候选。用增广路径寻找一一匹配，避免贪心误判。
        for index in range(len(actual)):
            pending = deque([index])
            visited_left = {index}
            parent: dict[int, int] = {}
            while pending:
                left = pending.popleft()
                for right in neighbors[left]:
                    if right in parent:
                        continue
                    parent[right] = left
                    if right not in right_matches:
                        while True:
                            matched_left = parent[right]
                            previous = left_matches.get(matched_left)
                            left_matches[matched_left] = right
                            right_matches[right] = matched_left
                            if previous is None:
                                break
                            right = previous
                        pending.clear()
                        break
                    next_left = right_matches[right]
                    if next_left not in visited_left:
                        visited_left.add(next_left)
                        pending.append(next_left)
            if index not in left_matches:
                return False
        return True
