"""A writer-built fiscal card never uses the ordinary document route."""

import json
import re
from http import HTTPStatus
from pathlib import Path

import pytest
from django.urls import reverse
from pytest_django.fixtures import SettingsWrapper

from apps.cycles.effects.build import FISCAL_EFFECTS
from tests.integrations.capture_fixtures import key
from tests.integrations.ciencia_fixtures import (
    ciencia_world,
    manifestation_kind,
    register_ciencia,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_writer_built_fiscal_card_keeps_documents_in_the_fiscal_branch(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_ciencia(monkeypatch)
    world = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    proposal = world.proposal()
    (frozen_document,) = json.loads(bytes(proposal.manifest_bytes))["documents"]
    exact_key = key(1)
    assert frozen_document["chave"] == exact_key
    assert "link_id" not in frozen_document

    browser = world.capture.setup.firm(world.graph.staff)
    url = reverse("approval-card", args=[proposal.pk])
    for binding_enabled in (True, False):
        if not binding_enabled:
            monkeypatch.delitem(FISCAL_EFFECTS, manifestation_kind())
        response = browser.get(url)
        assert response.status_code == HTTPStatus.OK, binding_enabled
        html = response.content.decode()
        rows = re.findall(r"data-frozen-fiscal-document>(.*?)</li>", html, re.DOTALL)
        assert len(rows) == 1, binding_enabled
        assert f">{exact_key}<" in rows[0], binding_enabled
        assert "data-frozen-document>" not in html, binding_enabled
        review_link = re.search(r'href="/documentos/[^"/]+/revisar/"', html)
        assert review_link is None, binding_enabled
