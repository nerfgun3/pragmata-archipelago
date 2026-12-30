"""The runner session class, composed from the mixins of this package."""

from __future__ import annotations

from live_runner.location_checks import LocationChecksMixin
from live_runner.delivery import DeliveryMixin
from live_runner.echo import EchoMixin
from live_runner.observe import ObserveMixin
from live_runner.observe_units import ObserveUnitsMixin
from live_runner.racks import RacksMixin
from live_runner.receipts import ReceiptsMixin
from live_runner.save_guard import SaveGuardMixin
from live_runner.session_core import SessionCoreMixin
from live_runner.stamp_shop import StampShopMixin
from live_runner.suppress import SuppressMixin
from live_runner.tutorial import TutorialMixin
from live_runner.boot_session import BootSessionMixin


class RunnerSession(SessionCoreMixin, TutorialMixin, SaveGuardMixin, BootSessionMixin, EchoMixin, StampShopMixin,
                   SuppressMixin, RacksMixin, ObserveUnitsMixin, ObserveMixin, LocationChecksMixin,
                   ReceiptsMixin, DeliveryMixin):
    """One live run: observer snapshots in, location checks out, received items delivered natively."""
