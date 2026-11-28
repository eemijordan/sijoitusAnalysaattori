"""Ajaa neljä agenttia peräkkäin ja keskeyttää ajon jos jokin epäonnistuu."""

import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agents import paatoksentekija, raportoija, tekninen_analyytikko, trendinmetsastaja
from core import asetukset, loki, porssiaika, tietokanta
from core.ajolukko import LOCK_FILENAME, RunLockedError, run_lock
from core.loki import mask_secrets

_loki = loki.get_logger(__name__)

_AGENTIT = [
    ("Agentti 1 - Trendinmetsastaja", trendinmetsastaja),
    ("Agentti 2 - Tekninen analyytikko", tekninen_analyytikko),
    ("Agentti 3 - Paatoksentekija", paatoksentekija),
    ("Agentti 4 - Raportoija", raportoija),
]


class DataNotReadyError(RuntimeError):
    """Nostetaan kun markkinadata ei viela ole valmista - ei ohjelmointivirhe.

    Oma tyyppinsa, jotta kieltaytyminen erottuu kaatumisesta paluukoodissa.
    """


def _data_ready_now() -> tuple[bool, str]:
    """Kutsuu porssiaika.is_data_ready():a nykyhetkellä (testit korvaavat tämän)."""
    return porssiaika.is_data_ready(datetime.now(ZoneInfo("America/New_York")))


def _get_git_commit() -> str | None:
    """Hakee nykyisen git-commitin ajon toistettavuutta varten.

    Palauttaa None jos komento epäonnistuu - commitin puuttuminen ei saa
    kaataa ajoa.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tietokanta.BASE_DIR,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except Exception:
        return None
    return result.stdout.strip()


def _run_agents(run_type: str, db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Ottaa ajolukon ja ajaa agentit; nostaa RunLockedError jos varattu.

    Lukko otetaan ennen mark_stale_runs_interrupted():a: kun lukko on saatu,
    jokainen 'kesken'-ajo on oikeasti kuollut, joten siivous ei voi merkitä
    käynnissä olevaa ajoa keskeytyneeksi.
    """
    with run_lock(Path(db_path).parent / LOCK_FILENAME):
        return _run_agents_locked(run_type, db_path=db_path)


def _run_agents_locked(run_type: str, db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Alustaa tietokannan ja ajaa kaikki neljä agenttia järjestyksessä.

    Nostaa RuntimeErrorin jos jokin agentti epäonnistuu; loput jäävät
    ajamatta. Ajo kirjataan runs-tauluun 'kesken' alussa ja lopuksi 'valmis'
    tai 'keskeytyi', ja poikkeus nousee kirjaamisen jälkeen läpi.

    Nostaa DataNotReadyError:in eika kirjaa mitaan runs-tauluun, jos
    markkinadata ei viela ole valmista - kieltaytyminen ei ole ajo.
    """
    added_columns = tietokanta.init_database(db_path)
    if added_columns:
        _loki.info(f"Kanta paivitetty: lisatty sarakkeet {', '.join(added_columns)}")

    # Ennen start_run():ia - toisin pain tama merkitsisi juuri alkaneen ajon
    # keskeytyneeksi.
    stale_count = tietokanta.mark_stale_runs_interrupted(db_path)
    if stale_count > 0:
        _loki.warning(
            f"{stale_count} paattymatta jaanytta ajoa merkitty keskeytyneeksi"
        )

    # Ennen run_id:ta ja start_run():ia: muuten Agentti 1 ehtisi tehda
    # API-kutsut ja arkistokirjoitukset ennen kuin Agentti 2:n is_bar_ready()
    # hylkaa tuloksen.
    ready, syy = _data_ready_now()
    if not ready:
        _loki.warning(f"Ajoa ei kaynnisteta: {syy}")
        raise DataNotReadyError(syy)

    # run_id on sekunnin tarkkuinen aikaleima, ja ajastettu ajo ajaa kaksi
    # ajoa perakkain - sama sekunti kaataisi start_run():n UNIQUE-ehtoon.
    # Lukko on hallussa, joten tarkistus ja lisays eivat voi kilpailla.
    run_id = tietokanta.new_run_id()
    while tietokanta.run_exists(run_id, db_path=db_path):
        time.sleep(0.2)
        run_id = tietokanta.new_run_id()

    tietokanta.start_run(
        run_id=run_id,
        run_type=run_type,
        settings_json=json.dumps(asetukset.snapshot_settings()),
        model_version=asetukset.MODEL_VERSION,
        git_commit=_get_git_commit(),
        db_path=db_path,
    )
    _loki.info(f"Ajo {run_id} ({run_type}) alkaa")

    try:
        for name, module in _AGENTIT:
            try:
                summary = module.run(run_id, run_type, db_path=db_path)
                _loki.info(f"{name}: {summary}")
            except Exception as error:
                _loki.error(f"{name} epaonnistui ajossa {run_id}: {error}")
                raise RuntimeError(
                    f"Ajo {run_id} keskeytyi: {name} epaonnistui - {error}"
                ) from error
    except Exception as run_error:
        tietokanta.finish_run(
            run_id, "keskeytyi", error=str(run_error), db_path=db_path
        )
        raise

    tietokanta.finish_run(run_id, "valmis", db_path=db_path)
    _loki.info(f"Ajo {run_id} ({run_type}) valmis")
    return run_id


def run_normal(db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Ajaa normaaliajon: etsii uusia ehdokkaita ja pisteyttää/ostaa niitä."""
    return _run_agents("normaali", db_path=db_path)


def run_review(db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Ajaa tarkistusajon: pisteyttää avoimet positiot ja päättää pito/myynti."""
    return _run_agents("tarkistus", db_path=db_path)


def run_with_exit_code(run_type: str) -> tuple[int, str | None]:
    """Ajaa ajon ja palauttaa (paluukoodi, run_id tai None).

    0 valmis, 1 kaatui, 2 data ei valmis, 3 toinen ajo käynnissä. 2 ja 3
    ovat kieltäytymisiä, eivät kaatumisia, ja näkymä näyttää ne neutraalisti.
    Syy tulostetaan API-avaimet peitettyinä.
    """
    run = run_review if run_type == "tarkistus" else run_normal
    # Aliluokat (DataNotReadyError, RunLockedError) ennen yleista
    # RuntimeError-haaraa.
    try:
        return 0, run()
    except DataNotReadyError as error:
        print(f"DATA EI VALMIS: {mask_secrets(str(error))}")
        return 2, None
    except RunLockedError as error:
        print(f"TOINEN AJO KAYNNISSA: {mask_secrets(str(error))}")
        return 3, None
    except RuntimeError as error:
        print(f"VIRHE: {mask_secrets(str(error))}")
        return 1, None


def main(argv: list[str]) -> int:
    """Ajaa argumentin mukaisen ajon ja palauttaa sen paluukoodin."""
    exit_code, _ = run_with_exit_code(argv[0] if argv else "normaali")
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
