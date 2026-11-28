"""连通查询引擎测试：与逐对暴力计算比对，覆盖分页、筛选与规模约束。"""
import random
import time
import unittest

from app.connectivity import PAGE_SIZE, query_connectivity
from app.solver import Policy, can_connect


def policy(name, selector, ingress=False, egress=False, in_peers=None, out_peers=None):
    return Policy(
        name=name,
        pod_selector=selector,
        ingress=ingress,
        egress=egress,
        ingress_peers=in_peers or [],
        egress_peers=out_peers or [],
    )


def brute_force_blocked(pods, policies, source_filter=(), destination_filter=()):
    def matches(labels, reqs):
        return all(labels.get(k) == v for k, v in reqs)

    sources = sorted(n for n, labels in pods.items() if matches(labels, source_filter))
    destinations = sorted(
        n for n, labels in pods.items() if matches(labels, destination_filter)
    )
    rows = []
    for source in sources:
        for destination in destinations:
            if not can_connect(pods, policies, source, destination):
                rows.append((source, destination))
    return rows


def random_scenario(seed, pod_count=30, policy_count=6):
    rng = random.Random(seed)
    app_values = ["web", "api", "db", "ops"]
    tier_values = ["frontend", "backend", "ops"]
    pods = {}
    for i in range(pod_count):
        name = f"pod-{i:03d}"
        labels = {"app": rng.choice(app_values)}
        if rng.random() < 0.8:
            labels["tier"] = rng.choice(tier_values)
        if rng.random() < 0.2:
            labels["extra"] = rng.choice(["x", "y"])
        pods[name] = labels

    def reqs():
        pairs = []
        if rng.random() < 0.9:
            pairs.append(("app", rng.choice(app_values)))
        if rng.random() < 0.6:
            pairs.append(("tier", rng.choice(tier_values)))
        return pairs

    def peer_list(always):
        if not always and rng.random() < 0.2:
            return []  # 选中即拒绝
        count = rng.randint(0, 3)
        peers = []
        if rng.random() < 0.15:
            peers.append([])  # 全选对端
        for _ in range(count):
            peers.append(reqs())
        return peers

    policies = [
        policy(
            f"p{i}",
            reqs() if rng.random() < 0.85 else [],
            ingress=rng.random() < 0.7,
            egress=rng.random() < 0.5,
            in_peers=peer_list(True),
            out_peers=peer_list(True),
        )
        for i in range(policy_count)
    ]
    # 保证每条策略至少启用一个方向
    for p in policies:
        if not p.ingress and not p.egress:
            p.ingress = True
    return pods, policies


class BruteForceComparisonTest(unittest.TestCase):
    def test_random_scenarios_match_brute_force(self):
        for seed in range(25):
            pods, policies = random_scenario(seed)
            expected = brute_force_blocked(pods, policies)
            result = query_connectivity(
                pods, policies, page=1, page_size=len(pods) * len(pods) or 1
            )
            self.assertEqual(result.rows, expected, f"seed={seed}")
            self.assertEqual(result.total, len(expected), f"seed={seed}")

    def test_self_links_are_included(self):
        pods = {"a": {"app": "web"}, "b": {"app": "db"}}
        policies = [policy("lock-a", [("app", "web")], ingress=True, in_peers=[])]
        result = query_connectivity(pods, policies, page=1, page_size=100)
        self.assertIn(("a", "a"), result.rows)
        self.assertEqual(result.rows, brute_force_blocked(pods, policies))

    def test_label_filters_match_brute_force(self):
        for seed in range(10):
            pods, policies = random_scenario(seed)
            for source_filter, destination_filter in (
                ([("app", "web")], []),
                ([], [("tier", "backend")]),
                ([("app", "api")], [("app", "db")]),
                ([("extra", "x")], [("tier", "ops")]),
            ):
                expected = brute_force_blocked(
                    pods, policies, source_filter, destination_filter
                )
                result = query_connectivity(
                    pods,
                    policies,
                    source_filter=source_filter,
                    destination_filter=destination_filter,
                    page=1,
                    page_size=10_000,
                )
                self.assertEqual(result.rows, expected)
                self.assertEqual(result.total, len(expected))


class PaginationTest(unittest.TestCase):
    def test_every_page_is_a_slice_of_sorted_full_result(self):
        pods, policies = random_scenario(3, pod_count=40)
        expected = brute_force_blocked(pods, policies)
        self.assertGreater(len(expected), 30)
        page_size = 7
        total_pages = (len(expected) + page_size - 1) // page_size
        collected = []
        for page in range(1, total_pages + 1):
            result = query_connectivity(
                pods, policies, page=page, page_size=page_size
            )
            self.assertEqual(result.total, len(expected))
            self.assertEqual(result.total_pages, total_pages)
            self.assertEqual(result.page, page)
            collected.extend(result.rows)
        self.assertEqual(collected, expected)

    def test_page_out_of_range_clamps_to_last_page(self):
        pods, policies = random_scenario(5, pod_count=30)
        expected = brute_force_blocked(pods, policies)
        page_size = 5
        last_page = (len(expected) + page_size - 1) // page_size
        result = query_connectivity(pods, policies, page=99999, page_size=page_size)
        self.assertTrue(result.clamped)
        self.assertEqual(result.page, last_page)
        self.assertEqual(result.rows, expected[(last_page - 1) * page_size :])

    def test_zero_total_has_one_empty_page(self):
        pods = {"a": {"app": "web"}}
        result = query_connectivity(pods, [], page=3, page_size=25)
        self.assertEqual(result.total, 0)
        self.assertEqual(result.page, 1)
        self.assertEqual(result.total_pages, 1)
        self.assertEqual(result.rows, [])

    def test_filters_share_one_input_for_total_and_page(self):
        pods, policies = random_scenario(7, pod_count=40)
        source_filter = [("app", "web")]
        destination_filter = [("app", "db")]
        expected = brute_force_blocked(pods, policies, source_filter, destination_filter)
        result = query_connectivity(
            pods,
            policies,
            source_filter=source_filter,
            destination_filter=destination_filter,
            page=2,
            page_size=6,
        )
        self.assertEqual(result.total, len(expected))
        self.assertEqual(result.rows, expected[6:12])


class ScaleTest(unittest.TestCase):
    def test_thousands_of_pods_completed_quickly(self):
        # 3000 Pod = 900 万有序对；逐对检查会明显超时。
        pods = {}
        apps = ["web", "api", "db", "ops", "cache"]
        tiers = ["frontend", "backend", "ops"]
        for i in range(3000):
            pods[f"pod-{i:04d}"] = {
                "app": apps[i % len(apps)],
                "tier": tiers[(i // 5) % len(tiers)],
                "id": str(i),
            }
        policies = [
            policy("web-in", [("app", "web")], ingress=True,
                   in_peers=[[("app", "api")], [("app", "web")]]),
            policy("api-in", [("app", "api")], ingress=True,
                   in_peers=[[("app", "web")]]),
            policy("db-in", [("app", "db")], ingress=True,
                   in_peers=[[("app", "api")]]),
            policy("db-ops-in", [("app", "db"), ("tier", "ops")], ingress=True,
                   in_peers=[[]]),
            policy("web-out", [("app", "web")], egress=True,
                   out_peers=[[("app", "api")], [("app", "db")]]),
            policy("api-out", [("app", "api")], egress=True,
                   out_peers=[[("app", "db")]]),
            policy("ops-out", [("app", "ops")], egress=True, out_peers=[]),
            policy("cache-out", [("app", "cache")], egress=True,
                   out_peers=[[("tier", "frontend")]]),
            policy("cache-in", [("app", "cache")], ingress=True,
                   in_peers=[[("app", "web")], [("app", "ops")]]),
            policy("backend-in", [("tier", "backend")], ingress=True,
                   in_peers=[[("app", "web")], [("app", "api")], [("app", "db")]]),
        ]
        started = time.perf_counter()
        first = query_connectivity(pods, policies, page=1, page_size=25)
        last = query_connectivity(pods, policies, page=10**9, page_size=25)
        elapsed = time.perf_counter() - started
        self.assertEqual(first.total, last.total)
        self.assertGreater(first.total, 0)
        self.assertEqual(len(first.rows), 25)
        self.assertEqual(last.page, last.total_pages)
        # 两次查询（含一次末页跳转）应远低于逐对暴力计算所需的量级
        self.assertLess(elapsed, 5.0, f"查询耗时 {elapsed:.2f}s")

    def test_total_matches_brute_force_on_medium_input(self):
        pods, policies = random_scenario(11, pod_count=120, policy_count=8)
        expected = brute_force_blocked(pods, policies)
        result = query_connectivity(pods, policies, page=1, page_size=25)
        self.assertEqual(result.total, len(expected))


if __name__ == "__main__":
    unittest.main()
