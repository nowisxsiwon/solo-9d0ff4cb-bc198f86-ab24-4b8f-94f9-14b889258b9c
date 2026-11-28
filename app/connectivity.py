"""大规模 NetworkPolicy 连通查询。

目标：在数千个 Pod 上统计并按页展示“被策略阻断的有序链路”，不逐一遍历
全部 Pod 对，也不保存 N×N 矩阵。

关键观察：所有判断只依赖等值标签，而策略的 Pod 选择器、对端选择器只涉及
有限个 ``key=value`` 原子。两个 Pod 只要“命中的原子集合”相同，它们在所有
策略下的角色就完全相同。因此按原子集合分组（等价类），组间连通结果是常量：

    allowed(s, d) = egress_ok(s, d) and ingress_ok(d, s)

- 发端出站：未命中任何出站策略 => 全放行；否则接收端需命中所选策略出站
  对端的并集。
- 收端入站：未命中任何入站策略 => 全放行；否则发端需命中所选策略入站
  对端的并集。

组数远小于 Pod 数（由策略里的原子数决定，且最多等于 Pod 数），再配合
整数位图与分组权重，可在 O(组数 × 对端选择器数) 级别完成统计。

分页只物化当前页的行：先用每组阻断数算出每个发端的阻断数前缀和，再用
二分定位起始发端；被跳过的页不会展开成行。
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from heapq import merge
from itertools import islice
from typing import Dict, List, Sequence, Tuple

from .solver import Labels, Policy, Requirement

PAGE_SIZE = 25
_BLOCK_BITS = 8


@dataclass(frozen=True)
class ConnectivityResult:
    total: int
    page: int
    total_pages: int
    page_size: int
    rows: List[Tuple[str, str]]
    source_count: int
    destination_count: int
    clamped: bool


@dataclass
class _Group:
    """一个 Pod 等价类（按策略相关标签原子集合划分）。"""

    index: int
    peer_mask: int  # 命中的全局对端选择器位图
    egress_selected: bool
    egress_peers: int  # 所选策略出站对端选择器位图
    ingress_selected: bool
    ingress_peers: int  # 所选策略入站对端选择器位图


class _WeightedMaskSum:
    """对位图命中的分组按权重求和。

    8 位一块预计算子集和，避免在稠密位图上逐位迭代。
    """

    def __init__(self, weights: Sequence[int]):
        self.weights = list(weights)
        self.blocks: List[List[int]] = []
        for start in range(0, len(self.weights), _BLOCK_BITS):
            block = self.weights[start : start + _BLOCK_BITS]
            table = [0] * (1 << len(block))
            for mask in range(1, 1 << len(block)):
                low = mask & -mask
                bit = low.bit_length() - 1
                table[mask] = table[mask ^ low] + block[bit]
            self.blocks.append(table)

    def total(self, mask: int) -> int:
        # 稀疏位图逐位相加，稠密位图走分块查表
        if mask.bit_count() <= len(self.blocks):
            result = 0
            while mask:
                low = mask & -mask
                result += self.weights[low.bit_length() - 1]
                mask ^= low
            return result
        result = 0
        for table in self.blocks:
            result += table[mask & ((1 << _BLOCK_BITS) - 1)]
            mask >>= _BLOCK_BITS
        return result


def _selector_mask(requirements: Sequence[Requirement], atom_bits: Dict[Requirement, int]) -> int:
    mask = 0
    for requirement in requirements:
        mask |= atom_bits[requirement]
    return mask


def _matches(labels: Labels, requirements: Sequence[Requirement]) -> bool:
    return all(labels.get(key) == value for key, value in requirements)


class _ConnectivityModel:
    def __init__(self, pods: Dict[str, Labels], policies: Sequence[Policy]):
        # 1. 收集策略中出现的全部标签原子
        atoms = set()
        for policy in policies:
            atoms.update(policy.pod_selector)
            atoms.update(req for peer in policy.ingress_peers for req in peer)
            atoms.update(req for peer in policy.egress_peers for req in peer)
        self.atom_bits: Dict[Requirement, int] = {
            atom: 1 << i for i, atom in enumerate(sorted(atoms))
        }

        # 2. 全局对端选择器去重（对端选择器是无序的等值要求集合）
        peers = set()
        for policy in policies:
            for peer in policy.ingress_peers:
                peers.add(tuple(sorted(peer)))
            for peer in policy.egress_peers:
                peers.add(tuple(sorted(peer)))
        self.peer_list: List[Tuple[Requirement, ...]] = sorted(peers)
        self.peer_bits: Dict[Tuple[Requirement, ...], int] = {
            peer: 1 << i for i, peer in enumerate(self.peer_list)
        }
        self.peer_masks = [
            _selector_mask(peer, self.atom_bits) for peer in self.peer_list
        ]

        # 3. 预编译策略选择器与对端并集位图
        self.policy_rules = []
        for policy in policies:
            selector_mask = _selector_mask(policy.pod_selector, self.atom_bits)
            ingress_peers = 0
            for peer in policy.ingress_peers:
                ingress_peers |= self.peer_bits[tuple(sorted(peer))]
            egress_peers = 0
            for peer in policy.egress_peers:
                egress_peers |= self.peer_bits[tuple(sorted(peer))]
            self.policy_rules.append(
                (
                    selector_mask,
                    policy.ingress,
                    ingress_peers,
                    policy.egress,
                    egress_peers,
                )
            )

        # 4. 按原子集合划分 Pod 等价类
        self.groups: List[_Group] = []
        self.group_of_mask: Dict[int, int] = {}
        self.pod_group: Dict[str, int] = {}
        self.peer_mask_cache: Dict[int, int] = {}
        for name, labels in pods.items():
            atom_mask = 0
            for key, value in labels.items():
                atom_mask |= self.atom_bits.get((key, value), 0)
            group_index = self.group_of_mask.get(atom_mask)
            if group_index is None:
                group_index = len(self.groups)
                self.group_of_mask[atom_mask] = group_index
                self.groups.append(self._make_group(group_index, atom_mask))
            self.pod_group[name] = group_index

        self.all_groups_mask = (1 << len(self.groups)) - 1

    def _peer_mask(self, atom_mask: int) -> int:
        cached = self.peer_mask_cache.get(atom_mask)
        if cached is not None:
            return cached
        mask = 0
        for i, selector_mask in enumerate(self.peer_masks):
            if atom_mask & selector_mask == selector_mask:
                mask |= 1 << i
        self.peer_mask_cache[atom_mask] = mask
        return mask

    def _make_group(self, index: int, atom_mask: int) -> _Group:
        egress_selected = False
        egress_peers = 0
        ingress_selected = False
        ingress_peers = 0
        for selector_mask, ingress, in_peers, egress, out_peers in self.policy_rules:
            if atom_mask & selector_mask != selector_mask:
                continue
            if egress:
                egress_selected = True
                egress_peers |= out_peers
            if ingress:
                ingress_selected = True
                ingress_peers |= in_peers
        return _Group(
            index=index,
            peer_mask=self._peer_mask(atom_mask),
            egress_selected=egress_selected,
            egress_peers=egress_peers,
            ingress_selected=ingress_selected,
            ingress_peers=ingress_peers,
        )


def query_connectivity(
    pods: Dict[str, Labels],
    policies: Sequence[Policy],
    source_filter: Sequence[Requirement] = (),
    destination_filter: Sequence[Requirement] = (),
    page: int = 1,
    page_size: int = PAGE_SIZE,
) -> ConnectivityResult:
    """查询被阻断的有序 Pod 链路（含 Pod 到自身），并返回指定页。

    结果按 (发端名, 收端名) 升序排序；页码越界时回退到末页。
    """
    if page_size < 1:
        raise ValueError("page_size 必须为正整数")

    model = _ConnectivityModel(pods, policies)

    sources = sorted(
        (name, model.pod_group[name])
        for name, labels in pods.items()
        if _matches(labels, source_filter)
    )
    destinations = sorted(
        (name, model.pod_group[name])
        for name, labels in pods.items()
        if _matches(labels, destination_filter)
    )

    destination_count = len(destinations)
    weights = [0] * len(model.groups)
    dest_names_by_group: List[List[str]] = [[] for _ in model.groups]
    destination_groups_mask = 0
    for name, group_index in destinations:
        weights[group_index] += 1
        dest_names_by_group[group_index].append(name)
        destination_groups_mask |= 1 << group_index
    weighted_sum = _WeightedMaskSum(weights)
    # 权重为 0 的组不是收端，不参与遍历
    destination_groups = [
        index for index in range(len(model.groups)) if weights[index]
    ]

    # 5. 以位图表达“发端组 -> 允许的收端组”，按需计算并缓存
    dest_by_peer = [0] * len(model.peer_list)
    ingress_free = 0
    dest_ingress_by_peer = [0] * len(model.peer_list)
    for group in model.groups:
        bits = group.peer_mask
        while bits:
            low = bits & -bits
            dest_by_peer[low.bit_length() - 1] |= 1 << group.index
            bits ^= low
        if not group.ingress_selected:
            ingress_free |= 1 << group.index
        bits = group.ingress_peers
        while bits:
            low = bits & -bits
            dest_ingress_by_peer[low.bit_length() - 1] |= 1 << group.index
            bits ^= low

    allowed_mask_cache: Dict[int, int] = {}
    blocked_count_cache: Dict[int, int] = {}

    def allowed_mask(group_index: int) -> int:
        cached = allowed_mask_cache.get(group_index)
        if cached is not None:
            return cached
        group = model.groups[group_index]
        if group.egress_selected:
            egress_allowed = 0
            bits = group.egress_peers
            while bits:
                low = bits & -bits
                egress_allowed |= dest_by_peer[low.bit_length() - 1]
                bits ^= low
        else:
            egress_allowed = model.all_groups_mask
        ingress_allowed = ingress_free
        bits = group.peer_mask
        while bits:
            low = bits & -bits
            ingress_allowed |= dest_ingress_by_peer[low.bit_length() - 1]
            bits ^= low
        mask = egress_allowed & ingress_allowed
        allowed_mask_cache[group_index] = mask
        return mask

    def blocked_count(group_index: int) -> int:
        cached = blocked_count_cache.get(group_index)
        if cached is None:
            allowed = allowed_mask(group_index)
            blocked = destination_groups_mask & ~allowed
            # 只对稀疏的一侧求和：阻断多时数放行，放行多时数阻断
            if blocked.bit_count() <= allowed.bit_count():
                cached = weighted_sum.total(blocked)
            else:
                cached = destination_count - weighted_sum.total(allowed)
            blocked_count_cache[group_index] = cached
        return cached

    prefix = [0]
    for _, group_index in sources:
        prefix.append(prefix[-1] + blocked_count(group_index))
    total = prefix[-1]

    total_pages = max(1, (total + page_size - 1) // page_size)
    original_page = page
    if page < 1:
        page = 1
    elif page > total_pages:
        page = total_pages
    clamped = page != original_page

    rows: List[Tuple[str, str]] = []
    if total:
        start = (page - 1) * page_size
        source_index = bisect_right(prefix, start) - 1
        skip = start - prefix[source_index] if source_index < len(sources) else 0

        # 只为本页涉及的发端展开阻断收端，且用有序归并只取出需要的条目；
        # 其余收端组（可能有数千个）只参与上面的计数，不生成行。
        for index in range(source_index, len(sources)):
            if len(rows) >= page_size:
                break
            source_name, group_index = sources[index]
            if skip >= blocked_count(group_index):
                skip -= blocked_count(group_index)  # 整个发端落在本页起点之前
                continue
            allowed = allowed_mask(group_index)
            blocked_lists = [
                dest_names_by_group[group]
                for group in destination_groups
                if not (allowed >> group) & 1
            ]
            if not blocked_lists:
                continue  # 该发端没有阻断链路
            want = page_size - len(rows)
            for destination_name in islice(merge(*blocked_lists), skip, skip + want):
                rows.append((source_name, destination_name))
            skip = 0

    return ConnectivityResult(
        total=total,
        page=page,
        total_pages=total_pages,
        page_size=page_size,
        rows=rows,
        source_count=len(sources),
        destination_count=destination_count,
        clamped=clamped,
    )
