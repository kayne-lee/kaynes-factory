"""Hidden-test coding benchmark for Kayne's Factory.

Each task: `prompt` (shown to the model), `ref` (reference solution, never shown),
`tests` (hidden asserts run against the model's solution.py), and optionally `files`
(existing code the task changes, shown to every condition).
"""

PRELUDE = '''
def raises(exc, f, *a):
    try:
        f(*a)
    except exc:
        return True
    except Exception:
        return False
    return False
'''

SUDOKU = '''[["5","3",".",".","7",".",".",".","."],["6",".",".","1","9","5",".",".","."],[".","9","8",".",".",".",".","6","."],["8",".",".",".","6",".",".",".","3"],["4",".",".","8",".","3",".",".","1"],["7",".",".",".","2",".",".",".","6"],[".","6",".",".",".",".","2","8","."],[".",".",".","4","1","9",".",".","5"],[".",".",".",".","8",".",".","7","9"]]'''

TASKS = [
    dict(
        id="int_to_roman",
        prompt="Implement `int_to_roman(n: int) -> str` converting 1..3999 to a Roman numeral using subtractive notation (IV, IX, XL, XC, CD, CM). Raise ValueError for n outside 1..3999.\nExample: int_to_roman(58) == 'LVIII'",
        ref='''
def int_to_roman(n):
    if not 1 <= n <= 3999:
        raise ValueError(n)
    out = ""
    for v, s in [(1000,"M"),(900,"CM"),(500,"D"),(400,"CD"),(100,"C"),(90,"XC"),(50,"L"),(40,"XL"),(10,"X"),(9,"IX"),(5,"V"),(4,"IV"),(1,"I")]:
        while n >= v:
            out += s; n -= v
    return out
''',
        tests='''
assert int_to_roman(1) == "I"
assert int_to_roman(4) == "IV"
assert int_to_roman(9) == "IX"
assert int_to_roman(1994) == "MCMXCIV"
assert int_to_roman(3999) == "MMMCMXCIX"
assert raises(ValueError, int_to_roman, 0)
assert raises(ValueError, int_to_roman, 4000)
''',
    ),
    dict(
        id="parse_duration",
        prompt="Implement `parse_duration(s: str) -> int` returning total seconds for strings like '1h30m15s'. Units are d, h, m, s; each unit appears at most once, in that order (d before h before m before s), each preceded by a non-negative integer, no spaces. Raise ValueError for the empty string or any other malformed input.\nExample: parse_duration('1h30m15s') == 5415",
        ref='''
import re
def parse_duration(s):
    m = re.fullmatch(r"(?:(\\d+)d)?(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?", s)
    if not s or not m:
        raise ValueError(s)
    d, h, mi, se = (int(x) if x else 0 for x in m.groups())
    return d*86400 + h*3600 + mi*60 + se
''',
        tests='''
assert parse_duration("1h30m15s") == 5415
assert parse_duration("2d") == 172800
assert parse_duration("0s") == 0
assert parse_duration("90m") == 5400
assert parse_duration("1d1s") == 86401
for bad in ["", "1x", "30m1h", "1h1h", "h", "1 h", "1.5h"]:
    assert raises(ValueError, parse_duration, bad), bad
''',
    ),
    dict(
        id="merge_intervals",
        prompt="Implement `merge_intervals(intervals: list[list[int]]) -> list[list[int]]`. Intervals are [start, end] with start <= end, in any order. Merge overlapping intervals; intervals that touch (end == next start) also merge. Return them sorted by start.\nExample: merge_intervals([[1,3],[2,6],[8,10]]) == [[1,6],[8,10]]",
        ref='''
def merge_intervals(intervals):
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out
''',
        tests='''
assert merge_intervals([]) == []
assert merge_intervals([[1,3],[2,6],[8,10],[15,18]]) == [[1,6],[8,10],[15,18]]
assert merge_intervals([[1,4],[4,5]]) == [[1,5]]
assert merge_intervals([[5,6],[1,2]]) == [[1,2],[5,6]]
assert merge_intervals([[1,10],[2,3]]) == [[1,10]]
assert merge_intervals([[1,1]]) == [[1,1]]
''',
    ),
    dict(
        id="wildcard_match",
        prompt="Implement `wildcard_match(s: str, p: str) -> bool`. '?' matches exactly one character, '*' matches any sequence (including empty). The pattern must match the whole string.\nExample: wildcard_match('adceb', '*a*b') is True",
        ref='''
def wildcard_match(s, p):
    dp = [[False]*(len(p)+1) for _ in range(len(s)+1)]
    dp[0][0] = True
    for j in range(1, len(p)+1):
        dp[0][j] = dp[0][j-1] and p[j-1] == "*"
    for i in range(1, len(s)+1):
        for j in range(1, len(p)+1):
            if p[j-1] == "*":
                dp[i][j] = dp[i][j-1] or dp[i-1][j]
            else:
                dp[i][j] = dp[i-1][j-1] and p[j-1] in ("?", s[i-1])
    return dp[-1][-1]
''',
        tests='''
assert wildcard_match("aa", "a") is False
assert wildcard_match("aa", "*") is True
assert wildcard_match("cb", "?a") is False
assert wildcard_match("adceb", "*a*b") is True
assert wildcard_match("acdcb", "a*c?b") is False
assert wildcard_match("", "*") is True
assert wildcard_match("", "") is True
assert wildcard_match("", "?") is False
assert wildcard_match("ab", "*?*?*") is True
assert wildcard_match("a", "*?*?*") is False
''',
    ),
    dict(
        id="lru_cache",
        prompt="Implement class `LRUCache(capacity: int)` with `get(key) -> int` (returns the value, or -1 if absent) and `put(key, value) -> None`. Both get and put mark the key as most recently used. When inserting a new key at capacity, evict the least recently used key first. Putting an existing key updates its value.\nExample: c = LRUCache(1); c.put(1, 1); c.put(2, 2); c.get(1) == -1",
        ref='''
from collections import OrderedDict
class LRUCache:
    def __init__(self, capacity):
        self.cap = capacity; self.d = OrderedDict()
    def get(self, key):
        if key not in self.d:
            return -1
        self.d.move_to_end(key); return self.d[key]
    def put(self, key, value):
        if key in self.d:
            self.d.move_to_end(key)
        elif len(self.d) >= self.cap:
            self.d.popitem(last=False)
        self.d[key] = value
''',
        tests='''
c = LRUCache(2)
c.put(1, 1); c.put(2, 2)
assert c.get(1) == 1
c.put(3, 3)
assert c.get(2) == -1
c.put(4, 4)
assert c.get(1) == -1
assert c.get(3) == 3 and c.get(4) == 4
c = LRUCache(2)
c.put(1, 1); c.put(2, 2); c.put(1, 10); c.put(3, 3)
assert c.get(1) == 10 and c.get(2) == -1
''',
    ),
    dict(
        id="calc",
        prompt="Implement `calc(expr: str) -> int` evaluating an arithmetic expression with non-negative integer literals, + - * /, parentheses, whitespace, and unary minus (which may be applied to any number, parenthesised group, or another unary minus). Standard precedence, left-associative. '/' is integer division truncating toward zero. Do not use eval().\nExample: calc('(1+2)*3') == 9",
        ref='''
import re
def calc(expr):
    toks = re.findall(r"\\d+|[-+*/()]", expr); pos = [0]
    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None
    def eat():
        pos[0] += 1; return toks[pos[0]-1]
    def e():
        v = t()
        while peek() in ("+", "-"):
            v = v + t() if eat() == "+" else v - t()
        return v
    def t():
        v = f()
        while peek() in ("*", "/"):
            op = eat(); r = f()
            if op == "*":
                v *= r
            else:
                q = abs(v) // abs(r); v = q if (v >= 0) == (r >= 0) else -q
        return v
    def f():
        x = eat()
        if x == "-":
            return -f()
        if x == "(":
            v = e(); eat(); return v
        return int(x)
    return e()
''',
        tests='''
assert calc("1 + 2 * 3") == 7
assert calc("(1+2)*3") == 9
assert calc("7/2") == 3
assert calc("-7/2") == -3
assert calc("7/-2") == -3
assert calc("2*-3") == -6
assert calc("-(2+3)*2") == -10
assert calc("10-3-2") == 5
assert calc("100/10/5") == 2
assert calc(" 42 ") == 42
assert calc("2-(-3)") == 5
assert calc("--3") == 3
''',
    ),
    dict(
        id="word_wrap",
        prompt="Implement `word_wrap(text: str, width: int) -> list[str]`. Split text on whitespace and greedily pack words into lines joined by single spaces, each line at most `width` chars. A word longer than `width` starts on a new line and is cut into `width`-sized pieces; its final piece may be followed by more words on the same line if they fit. Empty or whitespace-only text returns [].\nExample: word_wrap('the quick brown fox', 10) == ['the quick', 'brown fox']",
        ref='''
def word_wrap(text, width):
    lines, cur = [], ""
    for w in text.split():
        if len(w) > width:
            if cur:
                lines.append(cur)
            while len(w) > width:
                lines.append(w[:width]); w = w[width:]
            cur = w
        elif not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines
''',
        tests='''
assert word_wrap("the quick brown fox", 10) == ["the quick", "brown fox"]
assert word_wrap("", 5) == []
assert word_wrap("  a   b ", 3) == ["a b"]
assert word_wrap("abcdefghij", 4) == ["abcd", "efgh", "ij"]
assert word_wrap("hi abcdefghij yo", 4) == ["hi", "abcd", "efgh", "ij", "yo"]
assert word_wrap("abcdef x", 4) == ["abcd", "ef x"]
assert word_wrap("a bb ccc", 4) == ["a bb", "ccc"]
''',
    ),
    dict(
        id="compare_versions",
        prompt="Implement `compare_versions(a: str, b: str) -> int` for dot-separated version strings of non-negative integers. Compare part by part numerically (leading zeros ignored); missing parts count as 0. Return -1 if a < b, 1 if a > b, else 0.\nExample: compare_versions('1.2', '1.10') == -1",
        ref='''
def compare_versions(a, b):
    x = [int(p) for p in a.split(".")]; y = [int(p) for p in b.split(".")]
    n = max(len(x), len(y)); x += [0]*(n-len(x)); y += [0]*(n-len(y))
    return (x > y) - (x < y)
''',
        tests='''
assert compare_versions("1.0.1", "1") == 1
assert compare_versions("1.0", "1.0.0") == 0
assert compare_versions("1.2", "1.10") == -1
assert compare_versions("01", "1") == 0
assert compare_versions("2.0", "1.99.99") == 1
assert compare_versions("0.0.9", "0.1") == -1
''',
    ),
    dict(
        id="top_k_frequent",
        prompt="Implement `top_k_frequent(words: list[str], k: int) -> list[str]` returning the k most frequent distinct words, ordered by frequency descending, ties broken alphabetically. If k exceeds the number of distinct words, return all of them.\nExample: top_k_frequent(['b','a','b','c','a'], 2) == ['a', 'b']",
        ref='''
from collections import Counter
def top_k_frequent(words, k):
    c = Counter(words)
    return sorted(c, key=lambda w: (-c[w], w))[:k]
''',
        tests='''
assert top_k_frequent(["b","a","b","c","a"], 2) == ["a", "b"]
assert top_k_frequent(["i","love","leetcode","i","love","coding"], 2) == ["i", "love"]
assert top_k_frequent(["x"], 5) == ["x"]
assert top_k_frequent([], 3) == []
assert top_k_frequent(["c","b","a"], 3) == ["a", "b", "c"]
''',
    ),
    dict(
        id="spiral_order",
        prompt="Implement `spiral_order(matrix: list[list[int]]) -> list[int]` returning elements in clockwise spiral order starting at the top-left. The matrix may be non-square or empty ([] or [[]]).\nExample: spiral_order([[1,2,3],[4,5,6],[7,8,9]]) == [1,2,3,6,9,8,7,4,5]",
        ref='''
def spiral_order(matrix):
    m = [row[:] for row in matrix if row]; out = []
    while m:
        out += m.pop(0)
        m = [list(r) for r in zip(*m)][::-1]
    return out
''',
        tests='''
assert spiral_order([[1,2,3],[4,5,6],[7,8,9]]) == [1,2,3,6,9,8,7,4,5]
assert spiral_order([[1,2,3,4],[5,6,7,8],[9,10,11,12]]) == [1,2,3,4,8,12,11,10,9,5,6,7]
assert spiral_order([]) == []
assert spiral_order([[]]) == []
assert spiral_order([[1,2,3]]) == [1,2,3]
assert spiral_order([[1],[2],[3]]) == [1,2,3]
''',
    ),
    dict(
        id="decode_string",
        prompt="Implement `decode_string(s: str) -> str` expanding patterns k[encoded] where k is a positive integer (possibly multi-digit) and patterns may nest. Letters outside brackets are kept as-is.\nExample: decode_string('3[a2[c]]') == 'accaccacc'",
        ref='''
def decode_string(s):
    stack, cur, num = [], "", 0
    for ch in s:
        if ch.isdigit():
            num = num*10 + int(ch)
        elif ch == "[":
            stack.append((cur, num)); cur, num = "", 0
        elif ch == "]":
            prev, k = stack.pop(); cur = prev + cur*k
        else:
            cur += ch
    return cur
''',
        tests='''
assert decode_string("3[a]2[bc]") == "aaabcbc"
assert decode_string("3[a2[c]]") == "accaccacc"
assert decode_string("2[abc]3[cd]ef") == "abcabccdcdcdef"
assert decode_string("10[a]") == "a"*10
assert decode_string("abc") == "abc"
assert decode_string("") == ""
assert decode_string("x2[y1[z]]") == "xyzyz"
''',
    ),
    dict(
        id="normalize_path",
        prompt="Implement `normalize_path(path: str) -> str` for absolute Unix paths: collapse repeated slashes, drop '.', resolve '..' (which stays at '/' when already at root), and remove any trailing slash except for the root itself. Names like '...' are ordinary directory names.\nExample: normalize_path('/a/./b/../../c/') == '/c'",
        ref='''
def normalize_path(path):
    st = []
    for p in path.split("/"):
        if p == "..":
            if st:
                st.pop()
        elif p and p != ".":
            st.append(p)
    return "/" + "/".join(st)
''',
        tests='''
assert normalize_path("/home/") == "/home"
assert normalize_path("/../") == "/"
assert normalize_path("/home//foo/") == "/home/foo"
assert normalize_path("/a/./b/../../c/") == "/c"
assert normalize_path("/.../a/../b") == "/.../b"
assert normalize_path("/") == "/"
''',
    ),
    dict(
        id="compress",
        prompt="Implement `compress(s: str) -> str` run-length encoding: each run of a repeated character becomes the character followed by the run length, but runs of length 1 are just the character. Raise ValueError if s contains any digit.\nExample: compress('aaabccdddd') == 'a3bc2d4'",
        ref='''
from itertools import groupby
def compress(s):
    if any(c.isdigit() for c in s):
        raise ValueError(s)
    out = ""
    for ch, g in groupby(s):
        n = len(list(g)); out += ch + (str(n) if n > 1 else "")
    return out
''',
        tests='''
assert compress("aaabccdddd") == "a3bc2d4"
assert compress("") == ""
assert compress("a") == "a"
assert compress("a"*12) == "a12"
assert compress("abab") == "abab"
assert raises(ValueError, compress, "a1")
''',
    ),
    dict(
        id="is_valid_sudoku",
        prompt="Implement `is_valid_sudoku(board: list[list[str]]) -> bool` for a 9x9 board of '1'-'9' or '.'. Return True if no digit repeats within any row, any column, or any of the nine 3x3 boxes. The board need not be solvable or complete.\nExample: an empty board (all '.') is valid.",
        ref='''
def is_valid_sudoku(board):
    seen = set()
    for r in range(9):
        for c in range(9):
            v = board[r][c]
            if v == ".":
                continue
            keys = [("r", r, v), ("c", c, v), ("b", r//3, c//3, v)]
            if any(k in seen for k in keys):
                return False
            seen.update(keys)
    return True
''',
        tests='''
import copy
B = ''' + SUDOKU + '''
assert is_valid_sudoku(B) is True
b = copy.deepcopy(B); b[1][1] = "8"
assert is_valid_sudoku(b) is False
b = copy.deepcopy(B); b[8][0] = "5"
assert is_valid_sudoku(b) is False
b = copy.deepcopy(B); b[0][8] = "7"
assert is_valid_sudoku(b) is False
assert is_valid_sudoku([["."]*9 for _ in range(9)]) is True
''',
    ),
    dict(
        id="next_permutation",
        prompt="Implement `next_permutation(nums: list[int]) -> list[int]` returning (as a new list) the next lexicographically greater permutation of nums. If nums is already the greatest permutation, return it sorted ascending. nums may contain duplicates or be empty.\nExample: next_permutation([1,2,3]) == [1,3,2]",
        ref='''
def next_permutation(nums):
    a = list(nums); i = len(a) - 2
    while i >= 0 and a[i] >= a[i+1]:
        i -= 1
    if i >= 0:
        j = len(a) - 1
        while a[j] <= a[i]:
            j -= 1
        a[i], a[j] = a[j], a[i]
    a[i+1:] = reversed(a[i+1:])
    return a
''',
        tests='''
assert next_permutation([1,2,3]) == [1,3,2]
assert next_permutation([3,2,1]) == [1,2,3]
assert next_permutation([1,1,5]) == [1,5,1]
assert next_permutation([1,5,1]) == [5,1,1]
assert next_permutation([1,3,2]) == [2,1,3]
assert next_permutation([2,2,1,1]) == [1,1,2,2]
assert next_permutation([1]) == [1]
assert next_permutation([]) == []
x = [1,2]; next_permutation(x); assert x == [1,2]
''',
    ),
    dict(
        id="parse_csv_line",
        prompt="Implement `parse_csv_line(line: str) -> list[str]` without the csv module. Fields are separated by commas. A field may be wrapped in double quotes, inside which commas are literal and two double quotes (\"\") mean one literal quote. Unquoted fields are returned exactly as written (no stripping). An empty line returns [''].\nExample: parse_csv_line('a,\"b,c\",d') == ['a', 'b,c', 'd']",
        ref='''
def parse_csv_line(line):
    out, cur, i, q = [], "", 0, False
    while i < len(line):
        ch = line[i]
        if q:
            if ch == '"' and line[i+1:i+2] == '"':
                cur += '"'; i += 1
            elif ch == '"':
                q = False
            else:
                cur += ch
        elif ch == '"':
            q = True
        elif ch == ",":
            out.append(cur); cur = ""
        else:
            cur += ch
        i += 1
    return out + [cur]
''',
        tests='''
assert parse_csv_line("a,b,c") == ["a", "b", "c"]
assert parse_csv_line('a,"b,c",d') == ["a", "b,c", "d"]
assert parse_csv_line('"he said ""hi"""') == ['he said "hi"']
assert parse_csv_line("a,,b") == ["a", "", "b"]
assert parse_csv_line("") == [""]
assert parse_csv_line("a,") == ["a", ""]
assert parse_csv_line('" x ",y') == [" x ", "y"]
assert parse_csv_line(" a ,b") == [" a ", "b"]
assert parse_csv_line('"",x') == ["", "x"]
''',
    ),
    dict(
        id="shortest_path",
        prompt="Implement `shortest_path(grid: list[str]) -> int`. The grid has 'S' (start), 'E' (end), '#' (wall) and '.' (open). Moving up/down/left/right costs 1 step. Return the minimum number of steps from S to E, or -1 if unreachable.\nExample: shortest_path(['S.E']) == 2",
        ref='''
from collections import deque
def shortest_path(grid):
    cells = {(r, c): ch for r, row in enumerate(grid) for c, ch in enumerate(row)}
    start = next(k for k, v in cells.items() if v == "S")
    q, seen = deque([(start, 0)]), {start}
    while q:
        (r, c), d = q.popleft()
        if cells[(r, c)] == "E":
            return d
        for n in ((r+1, c), (r-1, c), (r, c+1), (r, c-1)):
            if cells.get(n, "#") != "#" and n not in seen:
                seen.add(n); q.append((n, d+1))
    return -1
''',
        tests='''
assert shortest_path(["S.E"]) == 2
assert shortest_path(["S#E"]) == -1
assert shortest_path(["S.#", "#..", "#.E"]) == 4
assert shortest_path(["S...", "###.", "E..."]) == 8
assert shortest_path(["SE"]) == 1
assert shortest_path(["S", ".", "E"]) == 2
''',
    ),
    dict(
        id="humanize_bytes",
        prompt="Implement `humanize_bytes(n: int) -> str` for n >= 0. Below 1024 return f'{n} B'. Otherwise divide by 1024 repeatedly, using units KB, MB, GB, TB (TB is the largest), and format with one decimal place, dropping a trailing '.0'. If the value rounded to one decimal would be 1024 or more, move to the next unit instead (unless already at TB).\nExamples: humanize_bytes(1536) == '1.5 KB', humanize_bytes(1048575) == '1 MB'",
        ref='''
def humanize_bytes(n):
    if n < 1024:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB"]; x = float(n); i = -1
    while True:
        x /= 1024; i += 1
        if round(x, 1) < 1024 or i == len(units) - 1:
            break
    s = f"{x:.1f}"
    if s.endswith(".0"):
        s = s[:-2]
    return f"{s} {units[i]}"
''',
        tests='''
assert humanize_bytes(0) == "0 B"
assert humanize_bytes(1023) == "1023 B"
assert humanize_bytes(1024) == "1 KB"
assert humanize_bytes(1536) == "1.5 KB"
assert humanize_bytes(1126) == "1.1 KB"
assert humanize_bytes(1048575) == "1 MB"
assert humanize_bytes(1048576) == "1 MB"
assert humanize_bytes(5 * 1024**3) == "5 GB"
assert humanize_bytes(1024**5) == "1024 TB"
''',
    ),
    dict(
        id="topo_sort",
        prompt="Implement `topo_sort(deps: dict[str, list[str]]) -> list[str]`. deps maps a node to the nodes it depends on (which must come before it). Nodes that only appear inside dependency lists are included too. Return an ordering where dependencies come first; whenever several nodes are available, pick the alphabetically smallest. Raise ValueError if there is a cycle (including a self-dependency).\nExample: topo_sort({'b': ['a'], 'c': ['a']}) == ['a', 'b', 'c']",
        ref='''
import heapq
def topo_sort(deps):
    nodes = set(deps) | {d for ds in deps.values() for d in ds}
    indeg = {n: 0 for n in nodes}; users = {n: [] for n in nodes}
    for n, ds in deps.items():
        for d in set(ds):
            indeg[n] += 1; users[d].append(n)
    h = [n for n in nodes if indeg[n] == 0]; heapq.heapify(h); out = []
    while h:
        n = heapq.heappop(h); out.append(n)
        for u in users[n]:
            indeg[u] -= 1
            if indeg[u] == 0:
                heapq.heappush(h, u)
    if len(out) != len(nodes):
        raise ValueError("cycle")
    return out
''',
        tests='''
assert topo_sort({"b": ["a"], "c": ["a"]}) == ["a", "b", "c"]
assert topo_sort({"a": ["c"], "b": []}) == ["b", "c", "a"]
assert topo_sort({}) == []
assert topo_sort({"z": ["y"], "y": ["x"]}) == ["x", "y", "z"]
assert topo_sort({"d": ["b", "c"], "b": ["a"], "c": ["a"]}) == ["a", "b", "c", "d"]
assert raises(ValueError, topo_sort, {"a": ["b"], "b": ["a"]})
assert raises(ValueError, topo_sort, {"a": ["a"]})
''',
    ),
    dict(
        id="count_islands",
        prompt="Implement `count_islands(grid: list[str]) -> int` where each string is a row of '1' (land) and '0' (water). An island is a group of land cells connected up/down/left/right (diagonals do not connect). Return the number of islands; an empty grid has 0.\nExample: count_islands(['110', '010', '001']) == 2",
        ref='''
def count_islands(grid):
    land = {(r, c) for r, row in enumerate(grid) for c, ch in enumerate(row) if ch == "1"}
    n = 0
    while land:
        n += 1; stack = [land.pop()]
        while stack:
            r, c = stack.pop()
            for p in ((r+1, c), (r-1, c), (r, c+1), (r, c-1)):
                if p in land:
                    land.remove(p); stack.append(p)
    return n
''',
        tests='''
assert count_islands(["110", "010", "001"]) == 2
assert count_islands([]) == 0
assert count_islands(["000"]) == 0
assert count_islands(["101", "010", "101"]) == 5
assert count_islands(["11110", "11010", "11000", "00000"]) == 1
assert count_islands(["1"]) == 1
''',
    ),
    # Tasks that change existing code. `files` are given to every condition; only solution.py is graded.
    dict(
        id="fix_ledger",
        prompt="`solution.py` and `money.py` already exist. `balances` in solution.py has bugs. Fix it without changing money.py. It should return each account's balance in whole cents: 'in' adds, 'out' subtracts, amounts are parsed with money.to_cents, a transaction id that was already seen is ignored, and accounts whose balance is 0 are left out.\nExample: balances([{'id': 1, 'account': 'a', 'type': 'in', 'amount': '1.10'}]) == {'a': 110}",
        files={
            "money.py": '''from decimal import Decimal


def to_cents(text):
    """Parse '1,234.56' into 123456."""
    return int(Decimal(text.replace(",", "")) * 100)
''',
            "solution.py": '''import money


def balances(transactions, seen=set()):
    totals = {}
    for t in transactions:
        if t["id"] in seen:
            break
        seen.add(t["id"])
        cents = int(float(t["amount"]) * 100)
        totals[t["account"]] = totals.get(t["account"], 0) + cents
    return totals
''',
        },
        ref='''
import money
def balances(transactions):
    totals, seen = {}, set()
    for t in transactions:
        if t["id"] in seen:
            continue
        seen.add(t["id"])
        cents = money.to_cents(t["amount"])
        totals[t["account"]] = totals.get(t["account"], 0) + (cents if t["type"] == "in" else -cents)
    return {a: c for a, c in totals.items() if c}
''',
        tests='''
def tx(i, a, k, m):
    return {"id": i, "account": a, "type": k, "amount": m}
assert balances([tx(1, "a", "in", "1.10")]) == {"a": 110}
assert balances([tx(1, "a", "in", "1.10")]) == {"a": 110}
assert balances([tx(1, "a", "in", "1,234.56"), tx(2, "a", "out", "0.29")]) == {"a": 123427}
assert balances([tx(1, "a", "in", "5"), tx(1, "a", "in", "5"), tx(2, "b", "in", "2")]) == {"a": 500, "b": 200}
assert balances([tx(1, "a", "in", "5"), tx(2, "a", "out", "5")]) == {}
assert balances([tx(1, "a", "out", "3")]) == {"a": -300}
assert balances([]) == {}
''',
    ),
    dict(
        id="extend_events",
        prompt="`solution.py` already contains a small event emitter. Extend `Emitter` without breaking its current behaviour: add `once(name, fn)`, which runs fn on the next matching emit only; make `on` and `once` return a function that unsubscribes that handler (calling it twice is harmless); and support the name '*', whose handlers run for every event after the event's own handlers and receive the event name as the first argument. Handlers run in the order they were added. Handlers added or removed during an emit don't change which handlers that emit runs. `emit` still returns the list of handler results.\nExample: Emitter().emit('x') == []",
        files={
            "solution.py": '''class Emitter:
    def __init__(self):
        self.handlers = {}

    def on(self, name, fn):
        self.handlers.setdefault(name, []).append(fn)

    def emit(self, name, *args):
        return [fn(*args) for fn in self.handlers.get(name, [])]
''',
        },
        ref='''
class Emitter:
    def __init__(self):
        self.handlers = {}
    def _add(self, name, fn, once):
        entry = (fn, once, object())
        self.handlers.setdefault(name, []).append(entry)
        def off():
            self.handlers[name] = [e for e in self.handlers[name] if e is not entry]
        return off
    def on(self, name, fn):
        return self._add(name, fn, False)
    def once(self, name, fn):
        return self._add(name, fn, True)
    def emit(self, name, *args):
        jobs = [(e, args, name) for e in self.handlers.get(name, [])]
        if name != "*":
            jobs += [(e, (name, *args), "*") for e in self.handlers.get("*", [])]
        for e, _, key in jobs:
            if e[1]:
                self.handlers[key] = [x for x in self.handlers[key] if x is not e]
        return [e[0](*a) for e, a, _ in jobs]
''',
        tests='''
e = Emitter()
assert e.emit("x") == []
off = e.on("x", lambda v: v + 1)
e.once("x", lambda v: v * 10)
assert e.emit("x", 2) == [3, 20]
assert e.emit("x", 2) == [3]
off(); off()
assert e.emit("x", 2) == []
e = Emitter()
e.on("*", lambda name, v: (name, v))
e.on("x", lambda v: v)
assert e.emit("x", 1) == [1, ("x", 1)]
assert e.emit("y", 2) == [("y", 2)]
e = Emitter()
f = lambda: "same"
a = e.on("x", f); e.on("x", f); a()
assert e.emit("x") == ["same"]
e = Emitter(); log = []
def first():
    off2(); e.on("x", lambda: log.append("late")); log.append("first")
e.on("x", first)
off2 = e.on("x", lambda: log.append("second"))
e.emit("x")
assert log == ["first", "second"]
''',
    ),
    dict(
        id="paginate_client",
        prompt="`solution.py` and `api.py` already exist. Implement `fetch_all(client, retries=2)` in solution.py using the client described in api.py. Follow next_cursor until it is None and return all items in order, keeping only the first item for each 'id'. When a page raises api.TemporaryError, retry that same page up to `retries` more times, then let the error through. If a cursor repeats, raise ValueError instead of looping forever.\nExample: fetch_all(api.Client([[{'id': 1}], [{'id': 2}]])) == [{'id': 1}, {'id': 2}]",
        files={
            "api.py": '''class TemporaryError(Exception):
    pass


class Client:
    """In-memory client. get_page(None) returns the first page."""

    def __init__(self, pages):
        self.pages = pages

    def get_page(self, cursor):
        """Return {'items': [...], 'next_cursor': str or None}."""
        i = int(cursor or 0)
        last = i + 1 >= len(self.pages)
        return {"items": self.pages[i], "next_cursor": None if last else str(i + 1)}
''',
            "solution.py": '''import api


def fetch_all(client, retries=2):
    raise NotImplementedError
''',
        },
        ref='''
import api
def fetch_all(client, retries=2):
    out, ids, cursors, cursor = [], set(), set(), None
    while True:
        for attempt in range(retries + 1):
            try:
                page = client.get_page(cursor)
                break
            except api.TemporaryError:
                if attempt == retries:
                    raise
        for item in page["items"]:
            if item["id"] not in ids:
                ids.add(item["id"]); out.append(item)
        cursor = page["next_cursor"]
        if cursor is None:
            return out
        if cursor in cursors:
            raise ValueError("repeated cursor")
        cursors.add(cursor)
''',
        tests='''
import api
P = [[{"id": 1, "v": "a"}], [], [{"id": 1, "v": "b"}, {"id": 2}]]
assert fetch_all(api.Client(P)) == [{"id": 1, "v": "a"}, {"id": 2}]
class Flaky(api.Client):
    def __init__(self, pages, fails):
        super().__init__(pages); self.fails = fails; self.calls = []
    def get_page(self, cursor):
        self.calls.append(cursor)
        if self.fails.get(cursor, 0) > 0:
            self.fails[cursor] -= 1
            raise api.TemporaryError()
        return super().get_page(cursor)
c = Flaky(P, {None: 2, "1": 2})
assert fetch_all(c) == [{"id": 1, "v": "a"}, {"id": 2}]
assert c.calls == [None] * 3 + ["1"] * 3 + ["2"]
c = Flaky(P, {"1": 9})
assert raises(api.TemporaryError, fetch_all, c)
assert c.calls == [None] + ["1"] * 3
assert raises(api.TemporaryError, fetch_all, Flaky(P, {None: 1}), 0)
class Loop:
    def get_page(self, cursor):
        return {"items": [], "next_cursor": "again"}
assert raises(ValueError, fetch_all, Loop())
''',
    ),
    # Harder tasks that change existing code across multiple files.
    dict(
        id="fix_pricing",
        prompt="`solution.py` and `catalog.py` already exist. Fix `total(items, member=False)` in solution.py without changing catalog.py. `items` is a list of `(name, qty)` pairs where qty must be a positive int (bool is not accepted as an int). Use `catalog.PRICES` (whole cents per unit); raise ValueError for an unknown item, a qty that is not an int (including bool), or qty <= 0. The subtotal is the sum of price * qty. If the total quantity is at least 10, apply the bulk discount as `(subtotal * 90 + 50) // 100`. If `member` is true, apply the member discount to that amount as `(amount * 95 + 50) // 100`. Use integer arithmetic only and return whole cents.\nExample: total([('apple', 2)]) == 240",
        files={
            "catalog.py": '''PRICES = {"apple": 120, "banana": 50, "cherry": 300, "date": 111}
''',
            "solution.py": '''import catalog

_DISCOUNT = 0.9


def total(items):
    subtotal = 0
    for name, qty in items:
        subtotal += catalog.PRICES[name] * qty
    return int(subtotal * _DISCOUNT) if len(items) >= 10 else subtotal
''',
        },
        ref='''
import catalog


def total(items, member=False):
    subtotal = 0
    quantity = 0
    for name, qty in items:
        if name not in catalog.PRICES:
            raise ValueError(f"unknown item: {name}")
        if type(qty) is not int or qty <= 0:
            raise ValueError(f"bad quantity: {qty}")
        subtotal += catalog.PRICES[name] * qty
        quantity += qty
    if quantity >= 10:
        subtotal = (subtotal * 90 + 50) // 100
    if member:
        subtotal = (subtotal * 95 + 50) // 100
    return subtotal
''',
        tests='''
assert total([]) == 0
assert total([("apple", 2)]) == 240
assert total([("banana", 1), ("cherry", 1)]) == 350
assert total([("apple", 10)]) == 1080
assert total([("date", 11)]) == 1099
assert total([("date", 11)], member=True) == 1044
assert total([("banana", 1)], member=True) == 48
assert total([("date", 4)], member=True) == 422
assert total([("apple", 9), ("banana", 1)]) == (1080 + 50) * 90 // 100
assert raises(ValueError, total, [("mystery", 1)])
assert raises(ValueError, total, [("apple", 0)])
assert raises(ValueError, total, [("apple", -2)])
assert raises(ValueError, total, [("apple", True)])
''',
    ),
    dict(
        id="fix_ttl_cache",
        prompt="`solution.py` and `clock.py` already exist. Fix `TTLCache` in solution.py without changing clock.py. `TTLCache(capacity, ttl, clock)` stores at most `capacity` entries. `get(key)` returns the stored value and marks the key most recently used; return None if the key is missing or expired (`clock.now() - stored_at >= ttl`), removing expired entries when seen. `put(key, value)` stores or updates the key at `clock.now()`, marks it most recently used, and resets its expiry. Before inserting a new key at capacity, remove expired entries; if still full, evict the least recently used key. Updating an existing key never evicts another key. Capacity and ttl are positive.\nExample: from clock import Clock; clock = Clock(); cache = TTLCache(2, 10, clock); cache.put('a', 1); cache.get('a') == 1",
        files={
            "clock.py": '''class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def now(self):
        return self.t

    def advance(self, dt):
        self.t += dt
''',
            "solution.py": '''class TTLCache:
    def __init__(self, capacity, ttl, clock):
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self.items = {}

    def put(self, key, value):
        if len(self.items) >= self.capacity:
            self.items.pop(next(iter(self.items)))
        self.items[key] = (value, self.clock.now())

    def get(self, key):
        entry = self.items.get(key)
        return entry[0] if entry else None
''',
        },
        ref='''
from collections import OrderedDict


class TTLCache:
    def __init__(self, capacity, ttl, clock):
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self.items = OrderedDict()

    def _expired(self, entry):
        return self.clock.now() - entry[1] >= self.ttl

    def _purge(self):
        for key in [k for k, entry in self.items.items() if self._expired(entry)]:
            del self.items[key]

    def get(self, key):
        entry = self.items.get(key)
        if entry is None:
            return None
        if self._expired(entry):
            del self.items[key]
            return None
        self.items.move_to_end(key)
        return entry[0]

    def put(self, key, value):
        if key in self.items and not self._expired(self.items[key]):
            self.items[key] = (value, self.clock.now())
            self.items.move_to_end(key)
            return
        self._purge()
        if len(self.items) >= self.capacity:
            self.items.popitem(last=False)
        self.items[key] = (value, self.clock.now())
''',
        tests='''
from clock import Clock
clock = Clock()
c = TTLCache(2, 10, clock)
assert c.get("a") is None
c.put("a", 1); c.put("b", 2)
assert c.get("a") == 1
c.put("c", 3)
assert c.get("b") is None
assert c.get("a") == 1 and c.get("c") == 3
clock.advance(9)
assert c.get("a") == 1
clock.advance(1)
assert c.get("a") is None
c.put("a", 4)
assert c.get("a") == 4
c.put("a", 5)
assert c.get("a") == 5
clock = Clock()
c = TTLCache(2, 10, clock)
c.put("a", 1); c.put("b", 2)
clock.advance(5)
c.put("b", 20)
clock.advance(5)
assert c.get("a") is None
c.put("c", 3)
assert c.get("b") == 20 and c.get("c") == 3
clock = Clock()
c = TTLCache(1, 5, clock)
c.put("x", 1)
clock.advance(5)
c.put("y", 2)
assert c.get("x") is None and c.get("y") == 2
''',
    ),
    dict(
        id="fix_router",
        prompt="`solution.py` and `matcher.py` already exist. Fix `Router` in solution.py without changing matcher.py. Routes are added with `add(method, pattern, handler)`; methods are compared case-insensitively. Split patterns and paths with `matcher.segments`, which drops empty segments. A pattern segment starting with ':' is a named parameter matching exactly one path segment; pass captured values as strings in a dict to the handler. Other pattern segments must match exactly. Raise ValueError from `add` for a ':' segment with an empty name or a duplicate parameter name. The first registered matching route wins. `dispatch(method, path)` calls `handler(params)` and returns its result, or raises KeyError when no route matches.\nExample: router = Router(); router.add('get', '/users/:id', lambda p: p); router.dispatch('GET', '/users/42/') == {'id': '42'}",
        files={
            "matcher.py": '''def segments(path):
    """Split '/a/b/' into ['a', 'b']; '/' becomes []."""
    return [part for part in path.split("/") if part]
''',
            "solution.py": '''from matcher import segments


class Router:
    def __init__(self):
        self.routes = []

    def add(self, method, pattern, handler):
        self.routes.append((method, pattern, handler))

    def dispatch(self, method, path):
        for m, p, h in self.routes:
            if m == method and p == path:
                return h({})
        raise KeyError(f"{method} {path}")
''',
        },
        ref='''
from matcher import segments


class Router:
    def __init__(self):
        self.routes = []

    def add(self, method, pattern, handler):
        parts = segments(pattern)
        names = set()
        for part in parts:
            if part.startswith(":"):
                name = part[1:]
                if not name:
                    raise ValueError("empty parameter name")
                if name in names:
                    raise ValueError(f"duplicate parameter: {name}")
                names.add(name)
        self.routes.append((method.upper(), parts, handler))

    def dispatch(self, method, path):
        method = method.upper()
        parts = segments(path)
        for m, pattern, handler in self.routes:
            if m != method or len(pattern) != len(parts):
                continue
            params = {}
            for want, got in zip(pattern, parts):
                if want.startswith(":"):
                    params[want[1:]] = got
                elif want != got:
                    break
            else:
                return handler(params)
        raise KeyError(f"{method} {path}")
''',
        tests='''
r = Router()
r.add("get", "/", lambda p: ("root", p))
r.add("GET", "/users/:id", lambda p: p)
r.add("post", "/users/:id/posts/:post", lambda p: p)
r.add("get", "/users/me", lambda p: "me")
assert r.dispatch("GET", "/") == ("root", {})
assert r.dispatch("get", "/users/42") == {"id": "42"}
assert r.dispatch("GET", "users/42/") == {"id": "42"}
assert r.dispatch("POST", "/users/7/posts/9/") == {"id": "7", "post": "9"}
assert r.dispatch("GET", "/users/me") == {"id": "me"}
assert raises(KeyError, r.dispatch, "DELETE", "/users/1")
assert raises(KeyError, r.dispatch, "GET", "/users/1/posts/2")
r2 = Router()
r2.add("get", "/items/:id", lambda p: ("first", p))
r2.add("get", "/items/new", lambda p: ("second", p))
assert r2.dispatch("GET", "/items/new") == ("first", {"id": "new"})
r2.add("get", "/items/new", lambda p: ("third", p))
assert r2.dispatch("GET", "/items/new") == ("first", {"id": "new"})
r3 = Router()
assert raises(ValueError, r3.add, "get", "/a/:/b", lambda p: p)
assert raises(ValueError, r3.add, "get", "/a/:id/:id", lambda p: p)
r3.add("get", "/a/:id", lambda p: p)
assert raises(KeyError, r3.dispatch, "GET", "/a")
''',
    ),
    dict(
        id="fix_config_migration",
        prompt="`solution.py` and `defaults.py` already exist. Implement `migrate(old)` in solution.py without changing defaults.py. `old` must be a dict or ValueError is raised. Return a new settings dict shaped like `defaults.DEFAULTS` (`name`, `limits`, `features`), starting from a deep copy of those defaults. Apply these keys over the defaults when present in `old`: `name`; `limits` (must be a dict with optional `workers` and `timeout` keys); and `features` (must be a dict of feature flags, merged over the default flags). Then apply legacy keys, which take precedence over the v2 keys above: `user_name` -> `name`, `max_workers` -> `limits['workers']`, and `timeout_seconds` -> `limits['timeout']`. `limits` and `features` use the same dict whether populated by v2 or legacy callers; unknown keys at every level are ignored. If `limits` or `features` is present but not a dict, raise ValueError. Validate the result: `name` is a non-empty string, `workers` and `timeout` are ints >= 1 (bools are invalid), and every feature value is a bool; raise ValueError otherwise. Never mutate `old` or `defaults.DEFAULTS`.\nExample: r = migrate({'user_name': 'Ada'}); r['name'] == 'Ada'",
        files={
            "defaults.py": '''DEFAULTS = {
    "name": "anonymous",
    "limits": {"workers": 2, "timeout": 60},
    "features": {"cache": True, "retry": False},
}
''',
            "solution.py": '''from defaults import DEFAULTS


def migrate(old):
    return dict(DEFAULTS)
''',
        },
        ref='''
import copy
from defaults import DEFAULTS


def migrate(old):
    if not isinstance(old, dict):
        raise ValueError("old must be a dict")
    result = copy.deepcopy(DEFAULTS)
    if "name" in old:
        result["name"] = old["name"]
    if "limits" in old:
        if not isinstance(old["limits"], dict):
            raise ValueError("limits must be a dict")
        for key in ("workers", "timeout"):
            if key in old["limits"]:
                result["limits"][key] = old["limits"][key]
    if "features" in old:
        if not isinstance(old["features"], dict):
            raise ValueError("features must be a dict")
        for key in result["features"]:
            if key in old["features"]:
                result["features"][key] = old["features"][key]
    if "user_name" in old:
        result["name"] = old["user_name"]
    if "max_workers" in old:
        result["limits"]["workers"] = old["max_workers"]
    if "timeout_seconds" in old:
        result["limits"]["timeout"] = old["timeout_seconds"]
    if not isinstance(result["name"], str) or not result["name"]:
        raise ValueError("bad name")
    for key in ("workers", "timeout"):
        value = result["limits"][key]
        if type(value) is not int or value < 1:
            raise ValueError(f"bad {key}")
    for value in result["features"].values():
        if type(value) is not bool:
            raise ValueError("bad feature")
    return result
''',
        tests='''
import defaults
D = defaults.DEFAULTS
assert migrate({}) == D
assert migrate({}) == {"name": "anonymous", "limits": {"workers": 2, "timeout": 60},
                       "features": {"cache": True, "retry": False}}
assert migrate({"user_name": "Ada", "max_workers": 4, "timeout_seconds": 30,
                "features": {"retry": True}}) == {
    "name": "Ada", "limits": {"workers": 4, "timeout": 30},
    "features": {"cache": True, "retry": True}}
assert migrate({"name": "V2", "limits": {"workers": 5, "timeout": 90},
                "features": {"cache": False}, "user_name": "Legacy", "max_workers": 7}) == {
    "name": "Legacy", "limits": {"workers": 7, "timeout": 90},
    "features": {"cache": False, "retry": False}}
assert migrate({"bogus": 1, "limits": {"bogus": 9, "workers": 3}, "features": {"bogus": True}}) == {
    "name": "anonymous", "limits": {"workers": 3, "timeout": 60},
    "features": {"cache": True, "retry": False}}
old = {"limits": {"workers": 3}, "features": {"retry": True}}
r = migrate(old)
r["limits"]["workers"] = 99
r["features"]["cache"] = False
assert old == {"limits": {"workers": 3}, "features": {"retry": True}}
assert D["limits"]["workers"] == 2 and D["features"]["cache"] is True
for bad in [None, [], "x"]:
    assert raises(ValueError, migrate, bad)
for bad in [{"name": ""}, {"name": 3}, {"max_workers": 0}, {"max_workers": True},
            {"max_workers": "3"}, {"timeout_seconds": -1}, {"timeout_seconds": 1.5},
            {"limits": 5}, {"features": []}, {"features": {"cache": 1}},
            {"limits": {"workers": 0}}]:
    assert raises(ValueError, migrate, bad), bad
''',
    ),
    dict(
        id="fix_dijkstra",
        prompt="`solution.py` and `graph.py` already exist. Fix `shortest_path(edges, start, end)` in solution.py without changing graph.py. `edges` is a list of `(a, b, weight)` directed edges between string nodes with non-negative numeric weights. Build the graph with `graph.adjacency`. Return `(total_cost, path)` where path is the list of nodes from start to end, or None if end is unreachable. Raise ValueError if any weight is negative. When two paths share the minimum cost, return the lexicographically smallest node sequence. `start == end` returns `(0, [start])`. Duplicate edges are allowed.\nExample: shortest_path([('a', 'b', 3), ('a', 'c', 1), ('c', 'b', 1)], 'a', 'b') == (2, ['a', 'c', 'b'])",
        files={
            "graph.py": '''def adjacency(edges):
    """Return {node: [(neighbor, weight), ...]} preserving input order."""
    out = {}
    for a, b, w in edges:
        out.setdefault(a, []).append((b, w))
        out.setdefault(b, [])
    return out
''',
            "solution.py": '''from collections import deque
from graph import adjacency


def shortest_path(edges, start, end):
    adj = adjacency(edges)
    q = deque([(start, [start])])
    seen = {start}
    while q:
        node, path = q.popleft()
        if node == end:
            return len(path) - 1, path
        for nxt, weight in adj.get(node, []):
            if nxt not in seen:
                seen.add(nxt)
                q.append((nxt, path + [nxt]))
    return None
''',
        },
        ref='''
import heapq
from graph import adjacency


def shortest_path(edges, start, end):
    for _, _, weight in edges:
        if weight < 0:
            raise ValueError("negative weight")
    adj = adjacency(edges)
    if start == end:
        return 0, [start]
    best = {start: (0, [start])}
    heap = [(0, [start])]
    while heap:
        cost, path = heapq.heappop(heap)
        node = path[-1]
        if best.get(node) != (cost, path):
            continue
        if node == end:
            return cost, path
        for nxt, weight in adj.get(node, []):
            candidate = (cost + weight, path + [nxt])
            if nxt not in best or candidate < best[nxt]:
                best[nxt] = candidate
                heapq.heappush(heap, candidate)
    return None
''',
        tests='''
assert shortest_path([], "a", "a") == (0, ["a"])
assert shortest_path([], "a", "b") is None
assert shortest_path([("a", "b", 5)], "a", "b") == (5, ["a", "b"])
assert shortest_path([("a", "b", 3), ("a", "c", 1), ("c", "b", 1)], "a", "b") == (2, ["a", "c", "b"])
assert shortest_path([("a", "b", 2), ("a", "b", 2), ("a", "c", 1)], "a", "b") == (2, ["a", "b"])
assert shortest_path([("a", "b", 2), ("a", "c", 1), ("c", "b", 1)], "b", "a") is None
assert shortest_path([("a", "b", 4), ("a", "c", 1), ("c", "d", 1), ("d", "b", 1)], "a", "b") == (3, ["a", "c", "d", "b"])
assert shortest_path([("a", "b", 1), ("a", "c", 1), ("b", "d", 1), ("c", "d", 1)], "a", "d") == (2, ["a", "b", "d"])
assert shortest_path([("a", "b", 0), ("b", "c", 0)], "a", "c") == (0, ["a", "b", "c"])
assert shortest_path([("a", "b", 5), ("a", "b", 2)], "a", "b") == (2, ["a", "b"])
assert shortest_path([("a", "b", 1.5), ("b", "c", 2.5)], "a", "c") == (4.0, ["a", "b", "c"])
assert raises(ValueError, shortest_path, [("a", "b", -1)], "a", "b")
''',
    ),
]
