"""Contract tests for the rolling deploy eligibility gate.

Defends: under the three-value `[switch].maintenance` design, auto mode is ALWAYS
rolling-eligible. `drain` and `migrate` both run the migrate and the swap under an
active maintenance window (both replicas serve the maintenance 503 off the shared
common_site_config, so old code never executes a real request against the migrated
schema); `never` is the operator's own additive assertion, which is exactly what
makes the overlap safe with no window at all. The old recreate-forcing row --
a migrate with the window disabled while asserting nothing -- cannot be expressed
by any of the three values any more, so there is nothing left for auto mode to
refuse. Only the --rolling/--no-rolling override can still force a choice.
"""

import pytest

from frappe_manager.site_manager.modules.deploy_orchestrator import rolling_eligible


@pytest.mark.parametrize("maintenance", ["drain", "migrate", "never"])
def test_auto_mode_is_always_rolling_eligible(maintenance):
    assert rolling_eligible(maintenance) is True


@pytest.mark.parametrize("maintenance", ["drain", "migrate", "never"])
def test_override_forces(maintenance):
    # --rolling / --no-rolling win regardless of the maintenance value.
    assert rolling_eligible(maintenance, override=True) is True
    assert rolling_eligible(maintenance, override=False) is False


def test_an_unknown_maintenance_value_is_refused_rather_than_silently_trusted():
    with pytest.raises(AssertionError):
        rolling_eligible("sometimes")
