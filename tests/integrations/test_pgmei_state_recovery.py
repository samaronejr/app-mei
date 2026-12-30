"""AXRM-017 repair 2: retain review 2's ownership and extra-emission oracles."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from apps.integrations import call_protocol
from apps.integrations.serpro import pgmei
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations.pgmei_support import (
    GuideWorld,
    das_reply,
    guide_world,
)
from tests.integrations.test_pgmei_recovery import (
    expire_lease,
    guide_calls,
    next_day,
    obtain,
    ownership,
    refresh,
    sweep,
)

if TYPE_CHECKING:
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import Claim

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["guide_world"]


def report(marker: str, *facts: object) -> None:
    sys.stdout.write(f"{marker} {' '.join(str(value) for value in facts)}\n")
    sys.stdout.flush()


@pytest.mark.parametrize("interruption", ["death", "pause"])
def test_interrupted_definitive_401_retry_ends_owned(
    guide_world: GuideWorld,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    interruption: str,
) -> None:
    world = guide_world
    real_retry_claim = call_protocol.claim

    def interrupted_claim(tenant_id: UUID, call_id: UUID) -> Claim | None:
        if interruption == "pause":
            settings.SERPRO_PAUSED = True
            return real_retry_claim(tenant_id, call_id)
        message = "death after first 401, before retry claim"
        raise SystemExit(message)

    with FakeSerpro((Reply(status=401), das_reply())) as peer:
        with monkeypatch.context() as patcher:
            patcher.setattr(call_protocol, "claim", interrupted_claim)
            error = pgmei.GuideRefused if interruption == "pause" else SystemExit
            with pytest.raises(error):
                obtain(world, peer.origin)
        settings.SERPRO_PAUSED = False
        [first] = guide_calls(world)
        expire_lease(world, first)
        sweep(world, days=8)
        first = refresh(world, first)
        owned_after_sweep = ownership(world, first)
        next_day(monkeypatch)
        again = obtain(world, peer.origin)
        report(
            "RV2_INTERRUPTED_401",
            interruption,
            "earlier_state",
            first.state,
            "attempts",
            first.attempts,
            "owned_after_sweep",
            owned_after_sweep,
            "new_click",
            again.code,
            "new_call",
            again.call_id != first.pk,
            "sends",
            len(peer.requests),
        )
    assert owned_after_sweep, (
        "sent 401 retry is skipped forever after its worker or admission fails"
    )
