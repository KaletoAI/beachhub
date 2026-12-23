"""Türöffner, der ohne laufenden Impuls eingeschaltet blieb (Absturz, Stromausfall)."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from beachhub_hall.clock import SimulierteUhr
from beachhub_hall.config import TuerKonfig
from sqlalchemy.orm import Session, sessionmaker

from tests.dienst_hilfen import baue_dienst
from tests.ha_simulator import HaSimulator
from tests.hilfen import Aufbau

SCHALTER = "switch.tueroeffner"


def _aufbau(
    sitzungen: sessionmaker[Session], uhr: SimulierteUhr, ha: HaSimulator, entity: str = SCHALTER
) -> Aufbau:
    return Aufbau(sitzungen, uhr, ha, TuerKonfig(entity, impuls_sekunden=5))


async def test_verwaister_impuls_wird_beendet(
    sitzungen: sessionmaker[Session], uhr: SimulierteUhr, ha: HaSimulator
) -> None:
    ha.entitaet(SCHALTER, "on")
    a = _aufbau(sitzungen, uhr, ha)
    a.tuer.beende_verwaisten_impuls("on")
    await a.tuer.warte()
    assert ha.zustaende[SCHALTER]["state"] == "off"
    await a.client.schliesse()


@pytest.mark.parametrize(
    "entity,zustand",
    [(SCHALTER, "off"), (SCHALTER, "unavailable"), (SCHALTER, None), ("lock.eingang", "on")],
)
async def test_sonst_kein_dienstaufruf(
    sitzungen: sessionmaker[Session],
    uhr: SimulierteUhr,
    ha: HaSimulator,
    entity: str,
    zustand: str | None,
) -> None:
    a = _aufbau(sitzungen, uhr, ha, entity)
    a.tuer.beende_verwaisten_impuls(zustand)
    await a.tuer.warte()
    assert ha.aufrufe == []
    await a.client.schliesse()


async def test_laufender_impuls_wird_nicht_verkuerzt(
    sitzungen: sessionmaker[Session], uhr: SimulierteUhr, ha: HaSimulator
) -> None:
    ha.entitaet(SCHALTER, "off")
    a = _aufbau(sitzungen, uhr, ha)
    freigabe = asyncio.Event()

    async def warten(_sekunden: float) -> None:
        await freigabe.wait()

    a.tuer._schlafen = warten
    await a.tuer.oeffne()
    a.tuer.beende_verwaisten_impuls("on")
    await asyncio.sleep(0.02)
    assert [x[:2] for x in ha.aufrufe] == [("switch", "turn_on")]
    freigabe.set()
    await a.tuer.warte()
    assert ha.zustaende[SCHALTER]["state"] == "off"
    await a.client.schliesse()


async def test_dienst_raeumt_beim_verbinden_auf(
    sitzungen: sessionmaker[Session], uhr: SimulierteUhr, ha: HaSimulator, tmp_path: Path
) -> None:
    """Verdrahtung im Dienst: verbunden() reicht den gelesenen Zustand an die Tür weiter."""
    ha.entitaet(SCHALTER, "on")
    d, _ = await baue_dienst(sitzungen, uhr, ha, tmp_path)
    konfig = TuerKonfig(SCHALTER)
    d.zuhoerer._z = replace(d.zuhoerer._z, tuer=konfig)
    d.tuer._k = konfig
    await d.zuhoerer.verbunden()
    await d.tuer.warte()
    assert ha.zustaende[SCHALTER]["state"] == "off"
    await d.schliesse()
