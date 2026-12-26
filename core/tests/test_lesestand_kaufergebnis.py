"""Das Portal erfährt, wie ein Gutscheinkauf ausging – nie den Code eines offenen Kaufs."""

from datetime import timedelta

import pytest
from beachhub_core import clock
from beachhub_core.models import Gutschein
from beachhub_core.services import lesestand
from sqlalchemy import select
from test_gutschein_kauf import _callback, _wunsch


@pytest.mark.parametrize("betrag,ergebnis", [("30.00", "abgeschlossen"), ("10.00", "abgebrochen")])
def test_ergebnis_mit_kennung_aus_der_antwort(db, gwelt, betrag, ergebnis):
    from beachhub_core.services import konfiguration

    konfiguration.setze(db, "gutschein_preis_nichtmitglied", 30)
    kunde = gwelt.nichtmitglied
    antwort, _ = _wunsch(db, kunde)
    g = db.scalar(select(Gutschein))
    assert antwort.gutschein_kauf_id == g.id and g.code not in antwort.model_dump_json()
    assert lesestand.baue_konto(db, kunde).gutschein_kaeufe_beendet == []
    _callback(db, g, betrag)
    db.commit()
    [k] = lesestand.baue_konto(db, kunde).gutschein_kaeufe_beendet
    assert (k.id, k.status) == (str(g.id), ergebnis)
    g.ausgestellt_am = clock.now(db) - timedelta(days=8)
    db.commit()
    assert lesestand.baue_konto(db, kunde).gutschein_kaeufe_beendet == []
