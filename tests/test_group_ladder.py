#!/usr/bin/env python3
"""Gate every membership sync on these.

The four assertions here are the failures that would be invisible in
production: a collapsed parse emptying groups, a runaway removal, a retired
device lingering, and a second run doing anything at all.
"""
from __future__ import annotations

import os
import unittest

import _paths  # noqa: F401
from fake_graph import FakeGraph  # noqa: E402
from shared import guards  # noqa: E402
from shared.hierarchy import group_ladder, manifest_path, manifest_path_to_group  # noqa: E402
import consumers.intune as intune  # noqa: E402


ROWS = [
    {"serial": "SAMPLE001", "usage": "Issued", "catalog": "Office",
     "area": "Systems", "location": "114", "status": "Active"},
    {"serial": "SAMPLE002", "usage": "Issued", "catalog": "Office",
     "area": "Systems", "location": "114", "status": "Active"},
    {"serial": "SAMPLE006", "usage": "Pooled", "catalog": "Teaching",
     "area": "Science", "location": "220", "status": "Active"},
    {"serial": "SAMPLE013", "usage": "Pooled", "catalog": "Teaching",
     "area": "Science", "location": "221", "status": "Retired"},
]
OBJECTS = {r["serial"]: f"obj-{r['serial']}" for r in ROWS}


def run(rows, fake, **kw):
    """Drive the consumer against the fake, bypassing the real GraphClient."""
    real = intune.GraphClient
    intune.GraphClient = lambda **_: fake
    try:
        import csv, io
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        return intune.converge(buf.getvalue(), **kw)
    finally:
        intune.GraphClient = real


class LadderShape(unittest.TestCase):
    def test_five_rungs_broadest_to_narrowest(self):
        ladder = group_ladder(ROWS[0])
        self.assertEqual(ladder, [
            "Endpoints-All",
            "Endpoints-Issued",
            "Endpoints-Issued-Office",
            "Endpoints-Issued-Office-Systems",
            "Endpoints-Issued-Office-Systems-114",
        ])

    def test_manifest_path_and_group_are_the_same_address(self):
        path = manifest_path(ROWS[0])
        self.assertEqual(path, "Issued/Office/Systems.yaml")
        self.assertEqual(manifest_path_to_group("manifests/" + path),
                         "Endpoints-Issued-Office-Systems")

    def test_stray_punctuation_does_not_fork_a_group(self):
        a = group_ladder({"usage": "Pooled", "catalog": "Teaching", "area": "Science Lab"})
        b = group_ladder({"usage": "Pooled", "catalog": "Teaching", "area": "ScienceLab"})
        self.assertEqual(a, b)

    def test_hostname_level_manifest_has_no_group_below_the_room(self):
        deep = "manifests/Issued/Office/Systems/114/ALEXRIVERA.yaml"
        self.assertEqual(manifest_path_to_group(deep), "Endpoints-Issued-Office-Systems-114")

    def test_manifest_outside_usage_roots_maps_nowhere(self):
        self.assertIsNone(manifest_path_to_group("manifests/CoreApps.yaml"))


class Convergence(unittest.TestCase):
    def setUp(self):
        os.environ["MIN_DESIRED_MEMBERSHIPS"] = "3"

    def test_active_devices_land_in_every_rung(self):
        fake = FakeGraph(devices=OBJECTS)
        self.assertEqual(run(ROWS, fake), 0)
        self.assertEqual(fake.members_of("Endpoints-Issued-Office-Systems-114"),
                         {"obj-SAMPLE001", "obj-SAMPLE002"})
        self.assertEqual(len(fake.members_of("Endpoints-All")), 3)

    def test_retired_device_is_never_added(self):
        fake = FakeGraph(devices=OBJECTS)
        run(ROWS, fake)
        every = {oid for members in fake.members.values() for oid in members}
        self.assertNotIn("obj-SAMPLE013", every)

    def test_second_run_changes_nothing(self):
        fake = FakeGraph(devices=OBJECTS)
        run(ROWS, fake)
        before_add, before_remove = len(fake.added), len(fake.removed)
        run(ROWS, fake)
        self.assertEqual((len(fake.added), len(fake.removed)),
                         (before_add, before_remove))

    def test_collapsed_parse_removes_nothing(self):
        fake = FakeGraph(devices=OBJECTS)
        run(ROWS, fake)
        populated = dict(fake.members)
        os.environ["MIN_DESIRED_MEMBERSHIPS"] = "500"
        with self.assertRaises(guards.GuardTripped):
            run(ROWS, fake)
        self.assertEqual(fake.members, populated)

    def test_runaway_removal_is_capped_and_reported(self):
        fake = FakeGraph(devices=OBJECTS)
        run(ROWS, fake)
        strangers = {f"obj-stranger-{i}" for i in range(40)}
        fake.preload("Endpoints-All", fake.members_of("Endpoints-All") | strangers)
        os.environ["MAX_REMOVAL_PCT"] = "10"
        self.assertEqual(run(ROWS, fake), 1)
        self.assertTrue(strangers <= fake.members_of("Endpoints-All"))

    def test_small_removal_is_churn(self):
        os.environ["MAX_REMOVAL_PCT"] = "10"
        self.assertTrue(guards.removal_cap(1, 2, what="small"))
        self.assertTrue(guards.removal_cap(5, 6, what="small"))

    def test_small_leaf_group_emptying_does_not_abort_the_run(self):
        """The last occupant leaving a room group is churn. The group empties and
        the rest of the run carries on."""
        os.environ["MAX_REMOVAL_PCT"] = "10"
        self.assertTrue(guards.removal_cap(1, 1, what="tiny"))
        self.assertTrue(guards.removal_cap(3, 3, what="tiny"))

        room = "Endpoints-Pooled-Teaching-Science-220"
        fake = FakeGraph(devices={k: v for k, v in OBJECTS.items() if k != "SAMPLE006"})
        fake.preload(room, {"obj-last-occupant"})
        self.assertEqual(run(ROWS, fake), 0)
        self.assertEqual(fake.members_of(room), set())
        self.assertIn(OBJECTS["SAMPLE001"], fake.members_of("Endpoints-All"))

    def test_emptying_a_group_above_the_small_limit_is_capped(self):
        os.environ["MAX_REMOVAL_PCT"] = "10"
        self.assertFalse(guards.removal_cap(6, 6, what="large"))

    def test_small_removal_limit_is_clamped(self):
        os.environ["MAX_REMOVAL_PCT"] = "10"
        os.environ["MAX_SMALL_REMOVAL"] = "100000"
        try:
            self.assertEqual(guards.small_removal_limit(), guards.SMALL_REMOVAL_CEILING)
            self.assertFalse(guards.removal_cap(50, 60, what="clamped"))
            os.environ["MAX_SMALL_REMOVAL"] = "-3"
            self.assertEqual(guards.small_removal_limit(), 0)
        finally:
            del os.environ["MAX_SMALL_REMOVAL"]

    def test_small_removals_spread_across_a_run_are_capped_together(self):
        """One device out of each of many groups passes group by group, but the
        run's total goes through the same cap and nothing is removed."""
        os.environ["MAX_REMOVAL_PCT"] = "10"
        self.assertTrue(guards.run_removal_cap(5, 6))
        self.assertFalse(guards.run_removal_cap(20, 40))
        self.assertTrue(guards.run_removal_cap(20, 40, allow_large_shrink=True))

        fake = FakeGraph(devices=OBJECTS)
        run(ROWS, fake)
        strays = {}
        for group_name in sorted(fake.groups)[:8]:
            stray = f"obj-stray-{group_name}"
            fake.preload(group_name, fake.members_of(group_name) | {stray})
            strays[group_name] = stray
        removed_before = len(fake.removed)
        self.assertEqual(run(ROWS, fake), 1)
        self.assertEqual(len(fake.removed), removed_before)
        for group_name, stray in strays.items():
            self.assertIn(stray, fake.members_of(group_name))

    def test_plans_offline_without_a_token(self):
        """Someone who has just forked the kit must be able to see the plan
        before handing it any credentials."""
        fake = FakeGraph(devices=OBJECTS, token="")
        self.assertEqual(run(ROWS, fake), 0)
        self.assertEqual(fake.created, [])
        self.assertEqual(fake.added, [])

    def test_what_if_writes_nothing(self):
        fake = FakeGraph(devices=OBJECTS, what_if=True)
        run(ROWS, fake, what_if=True)
        self.assertEqual(fake.added, [])
        self.assertEqual(fake.removed, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
