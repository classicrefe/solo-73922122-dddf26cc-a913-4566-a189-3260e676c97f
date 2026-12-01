"""二分图配对工具：正面考号（左）与背面扫描编号（右）。

边 (f, b) 存在当且仅当考号 f 是背页 b 的候选考号之一。
"完整配法" = 覆盖左右两侧所有顶点的完美匹配。
"""

from __future__ import annotations


def max_matching(n_left: int, n_right: int, adj: list[list[int]]):
    """Kuhn 增广路算法求最大匹配（规模 <=120，足够快且确定性）。

    adj[f] 为左点 f 邻接的右点下标列表（按确定顺序遍历，结果可复现）。
    返回 (match_l, match_r, size)：match_l[f]=r 或 -1，match_r[r]=f 或 -1。
    """
    match_l = [-1] * n_left
    match_r = [-1] * n_right

    def augment(f: int, seen: list[bool]) -> bool:
        for r in adj[f]:
            if seen[r]:
                continue
            seen[r] = True
            if match_r[r] == -1 or augment(match_r[r], seen):
                match_l[f] = r
                match_r[r] = f
                return True
        return False

    size = 0
    for f in range(n_left):
        if augment(f, [False] * n_right):
            size += 1
    return match_l, match_r, size


def allowed_right_vertices(
    n_left: int, n_right: int, adj: list[list[int]],
    match_l: list[int], match_r: list[int],
) -> list[set[int]]:
    """在存在完美匹配的前提下，求每个左点在"某个完美匹配"中可能配到的所有右点。

    经典结论：把匹配边定向为 右->左，非匹配边定向为 左->右，
    一条边属于某个完美匹配，当且仅当它是匹配边，或两端点处于同一强连通分量。
    """
    # 有向图：左点 0..n_left-1，右点 n_left..n_left+n_right-1
    graph: list[list[int]] = [[] for _ in range(n_left + n_right)]
    for f in range(n_left):
        for r in adj[f]:
            if match_l[f] == r:
                graph[n_left + r].append(f)   # 匹配边：b -> f
            else:
                graph[f].append(n_left + r)   # 非匹配边：f -> b
    comp = _tarjan_scc(graph)
    allowed: list[set[int]] = [set() for _ in range(n_left)]
    for f in range(n_left):
        for r in adj[f]:
            if match_l[f] == r or comp[f] == comp[n_left + r]:
                allowed[f].add(r)
    return allowed


def _tarjan_scc(graph: list[list[int]]) -> list[int]:
    """迭代版 Tarjan 强连通分量，返回每个顶点所属分量编号。"""
    n = len(graph)
    index = [0] * n
    low = [0] * n
    on_stack = [False] * n
    comp = [-1] * n
    stack: list[int] = []
    counter = 0
    ncomp = 0

    for start in range(n):
        if index[start] != 0:
            continue
        work: list[list] = [[start, 0]]
        while work:
            v, pi = work[-1]
            if pi == 0:
                counter += 1
                index[v] = low[v] = counter
                stack.append(v)
                on_stack[v] = True
            descended = False
            neighbours = graph[v]
            i = pi
            while i < len(neighbours):
                w = neighbours[i]
                if index[w] == 0:
                    work[-1][1] = i + 1
                    work.append([w, 0])
                    descended = True
                    break
                if on_stack[w] and index[w] < low[v]:
                    low[v] = index[w]
                i += 1
            if descended:
                continue
            if low[v] == index[v]:
                while True:
                    w = stack.pop()
                    on_stack[w] = False
                    comp[w] = ncomp
                    if w == v:
                        break
                ncomp += 1
            work.pop()
            if work:
                u = work[-1][0]
                if low[v] < low[u]:
                    low[u] = low[v]
    return comp
