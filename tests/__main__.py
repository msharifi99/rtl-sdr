"""Run all tests: .venv\\Scripts\\python -m tests"""
import sys
import traceback

from . import test_all

fails = 0
for name in sorted(n for n in dir(test_all) if n.startswith("test_")):
    try:
        print(f"{name} ...", end="", flush=True)
        getattr(test_all, name)()
        print(" ok")
    except Exception:
        fails += 1
        print(" FAIL")
        traceback.print_exc()
print(f"\n{'FAILED: %d' % fails if fails else 'all passed'}")
sys.exit(1 if fails else 0)
