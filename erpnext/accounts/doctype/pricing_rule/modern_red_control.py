#!/usr/bin/env python3
# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt
"""Red control for the modern resolution pipeline.

Reverting `utils.py` to its pristine version-16 body must make every scenario that
exercises the modern pipeline fail, and leave every scenario that only pins legacy
behaviour green. Without that split, the self test would not tell a working pipeline
from a silently ignored one.

The pristine body is materialised from git (`origin/version-16` by default) so the
control never depends on a file left outside the checkout:

	python3 erpnext/accounts/doctype/pricing_rule/modern_red_control.py [checkout-root]

The `test_legacy_*` scenarios pin behaviour the pristine body already has, so they must
stay green. Three scenarios carrying a `test_modern_` name also stay green, each named
here with its reason instead of being hidden in a count:

- `test_modern_item_code_beats_item_group`: the pristine v16 resolver already walks
  `Item Code` before `Item Group`, so that ordering is not a modern-only property;
- `test_modern_candidates_are_deduplicated_by_name`: the duplicate injection replaces
  `_get_pricing_rules`, but the legacy body stops after its first `apply_on` level and
  single-rule selection keeps one row, so no duplicate ever reaches it;
- `test_no_enabled_rule_returns_none_like_legacy`: the scenario asserts both modes on
  purpose, its legacy half has to pass on the legacy body.

Everything else must fail. The expected sets are derived from the scenarios the self
test itself collects, never from a hardcoded number of tests.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REL_DIR = os.path.join("erpnext", "accounts", "doctype", "pricing_rule")
SELFTEST = "modern_resolution_selftest.py"
UTILS = "utils.py"

EXPECTED_GREEN = {
	"test_modern_item_code_beats_item_group": "pristine v16 already walks Item Code before Item Group",
	"test_modern_candidates_are_deduplicated_by_name": "legacy stops after one apply_on level, no duplicate reaches it",
	"test_no_enabled_rule_returns_none_like_legacy": "asserts both modes; its legacy half must pass",
}

RESULT = re.compile(r"^(ok|FAIL)\s+(test_[A-Za-z0-9_]+)", re.MULTILINE)


def pristine_utils(root, base_ref):
	"""`git show <base_ref>:<path>` -> pristine version-16 body, or None."""
	try:
		out = subprocess.run(
			["git", "-C", root, "show", f"{base_ref}:{REL_DIR.replace(os.sep, '/')}/{UTILS}"],
			capture_output=True,
			text=True,
			check=True,
		)
	except (subprocess.CalledProcessError, FileNotFoundError):
		return None
	return out.stdout


def main():
	parser_root = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "..", "..", "..")
	root = os.path.abspath(parser_root)
	base_ref = os.environ.get("PRICING_BASE_REF", "origin/version-16")

	pristine = pristine_utils(root, base_ref)
	if pristine is None:
		print(f"cannot read {base_ref}:{REL_DIR}/{UTILS} from {root}")
		return 1

	tree = tempfile.mkdtemp(prefix="pricing-modern-red-")
	try:
		target = os.path.join(tree, REL_DIR)
		shutil.copytree(
			os.path.join(root, REL_DIR),
			target,
			ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
		)
		with open(os.path.join(target, UTILS), "w") as handle:
			handle.write(pristine)

		run = subprocess.run(
			[sys.executable, os.path.join(target, SELFTEST), "--baseline", os.path.join(target, UTILS), "--fuzz", "200"],
			capture_output=True,
			text=True,
			cwd=tree,
		)
		output = run.stdout + run.stderr
		results = {name: status for status, name in RESULT.findall(output)}
		if not results:
			print("self test produced no result line, cannot judge the control")
			print(output[-2000:])
			return 1

		ok = True
		print(f"checkout : {root}")
		print(f"reverted : {base_ref}:{REL_DIR}/{UTILS}")
		print(f"workdir  : {tree}")
		print("")

		for name in sorted(results):
			status = results[name]
			reason = EXPECTED_GREEN.get(name)
			if reason is None and name.startswith("test_legacy_"):
				reason = "pins legacy behaviour the pristine body already has"
			if reason:
				if status != "ok":
					print(f"FAIL {name}: expected green ({reason}) but the run failed")
					ok = False
				else:
					print(f"ok   {name}: stays green on the legacy body ({reason})")
			elif status != "FAIL":
				print(f"FAIL {name}: pipeline scenario still passes without the pipeline")
				ok = False
			else:
				print(f"ok   {name}: red without the patch")

		# the scenario set must still contain the two documented exceptions, otherwise
		# the exceptions are stale and the control would be silently lenient
		missing = [name for name in EXPECTED_GREEN if name not in results]
		for name in missing:
			print(f"FAIL {name}: documented exception no longer collected by the self test")
			ok = False

		print("")
		print("MODERN RED CONTROL OK" if ok else "MODERN RED CONTROL FAILED")
		return 0 if ok else 1
	finally:
		shutil.rmtree(tree, ignore_errors=True)


if __name__ == "__main__":
	sys.exit(main())
