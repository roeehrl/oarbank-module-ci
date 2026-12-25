"""The per-job simulator goes on a runtime that has its device type."""
import json
import os
import subprocess

import pytest

from oarbank_ci.executors import SIMULATOR_SETUP

TYPES = [{"name": n, "identifier": "dt." + n.replace(" ", "-")} for n in ("iPad Pro", "iPhone Duo", "iPhone 5")]


def _rt(ident, version, *names, **extra):
    return {"identifier": ident, "version": version, "platform": "iOS", "isAvailable": True,
            "supportedDeviceTypes": [t for t in TYPES if t["name"] in names], **extra}


# What Xcode 27.2 installs: two runtimes of one version, the second for a single device.
XCODE_27_2 = [_rt("iOS-27-0", "27.0", "iPad Pro"), _rt("iOS-27-2", "27.2", "iPad Pro"),
              _rt("iOS-27-2-iPhone19-4", "27.2", "iPhone Duo")]


def _setup(tmp_path, device, runtimes, create=0):
    (tmp_path / "runtimes").write_text(json.dumps({"runtimes": runtimes}))
    (tmp_path / "devicetypes").write_text(json.dumps({"devicetypes": TYPES}))
    x = tmp_path / "xcrun"
    x.write_text(f"""#!/bin/bash
[ "$2 $3" = "list devices" ] && {{ echo '{{"devices":{{}}}}'; exit; }}
[ "$2" = list ] && {{ cat "{tmp_path}/$3"; exit; }}
[ "$2" = create ] && {{ echo "$4 $5" >> "{tmp_path}/created"; echo UDID; exit {create}; }}
exit 0
""")
    x.chmod(0o755)
    p = subprocess.run(["bash", "-c", SIMULATOR_SETUP + '\necho "id=$OARBANK_CI_SIMULATOR_ID"'], text=True, capture_output=True,
                       env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OARBANK_CI_JOB_ID": "1",
                            "OARBANK_CI_SIMULATOR_TYPE": device})
    made = tmp_path / "created"
    return p.returncode, p.stdout, made.read_text().split() if made.exists() else []


@pytest.fixture(autouse=True)
def _python():
    if not os.path.exists("/usr/bin/python3"):
        pytest.skip("needs /usr/bin/python3")


def test_the_runtime_supports_the_device(tmp_path):
    rc, out, made = _setup(tmp_path, "iPad Pro", XCODE_27_2)
    assert rc == 0 and "id=UDID" in out and made == ["dt.iPad-Pro", "iOS-27-2"]


def test_a_single_device_runtime_serves_its_device(tmp_path):
    assert _setup(tmp_path, "iPhone Duo", XCODE_27_2)[2] == ["dt.iPhone-Duo", "iOS-27-2-iPhone19-4"]


def test_an_older_xcode_lists_no_device_types(tmp_path):
    old = [{k: v for k, v in r.items() if k != "supportedDeviceTypes"} for r in XCODE_27_2[:2]]
    assert _setup(tmp_path, "iPad Pro", old)[2] == ["dt.iPad-Pro", "iOS-27-2"]


def test_failures_say_why(tmp_path):
    rc, out, made = _setup(tmp_path, "iPhone 5", XCODE_27_2)
    assert rc == 2 and "supports 'iPhone 5'" in out and not made
    rc, out, _ = _setup(tmp_path, "iPad Pro", [])
    assert rc == 75 and "no iOS simulator runtime on this node" in out
    rc, out, _ = _setup(tmp_path, "iPad Pro", XCODE_27_2, create=1)
    assert rc == 2 and "could not create the simulator" in out
