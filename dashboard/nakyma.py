"""Streamlit-nakyma (versio 3.1): kaksi sivua, joita vaihdetaan nuolinapeilla.

Sivu 1 (Salkku) on paasivu: hallinta eli ajonapit, salkun tuotto SPY:hyn
verrattuna ja omistukset. Sivu 2 (Agentit): valitun ajon Agentit 1-3, parhaat
pisteet ja kuukauden tapahtumat kapeina paneeleina; koko taulukot ovat sivun
alalaidan avattavassa osiossa.

Nakyma on pelkka lukija - se kayttaa vain core/tietokanta.py:n get_*-funktioita.
Ainoa kirjoittaja on aliprosessina ajettava core.orkestroija (ks. _aja_orkestroija).
"""

import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

# Streamlit lisaa sys.pathiin vain skriptin oman kansion, joten repon juuri
# pitaa lisata kasin ennen core-importteja.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import porssiaika, tietokanta  # noqa: E402
from core.asetukset import (  # noqa: E402
    BENCHMARK_SYMBOL,
    MAX_POSITIONS,
    MODEL_VERSION,
    POSITION_SIZE,
    REPURCHASE_COOLDOWN_DAYS,
    RR_THRESHOLD,
)

# Nakyman versio. Mallin versio (MODEL_VERSION) on eri asia: se vaihtuu vain,
# kun osto- tai myyntisaannot muuttuvat.
NAKYMAN_VERSIO = "3.1"

st.set_page_config(page_title="Sijoitusanalysaattori", layout="wide")
# Streamlitin oletus jattaa sivun ylaosaan 6rem tyhjaa. 4rem riittaa, jotta
# sisalto ei mene oikean ylakulman tyokalupalkin alle.
st.html("<style>[data-testid='stMainBlockContainer'] {padding-top: 4rem;}</style>")

# Pisteytys on 0,1 tarkkuudella - ilman muotoilua 7,3 voisi nakya vaarin.
_RR_PISTEET_SARAKE = {"RR-pisteet": st.column_config.NumberColumn(format="%.1f")}

# Tapahtumaloki muotoilee luvut tekstiksi (ks. _tapahtumataulukko),
# joten oikea tasaus annetaan erikseen - tekstisarake tasautuisi vasemmalle.
_TAPAHTUMIEN_LUKUSARAKKEET = {
    sarake: st.column_config.TextColumn(alignment="right")
    for sarake in ("Hinta (USD)", "Määrä", "Summa (USD)", "Tulos (USD)", "Tulos (%)")
}

# Omistusten hinnat kahdella desimaalilla; stop on laskettu luku, jossa
# desimaaleja olisi muuten nelja.
_OMISTUSTEN_LUKUSARAKKEET = {
    **{
        sarake: st.column_config.NumberColumn(format="%.2f")
        for sarake in ("Ostohinta", "Panos (USD)", "Stop", "52 vk huippu")
    },
    "Määrä": st.column_config.NumberColumn(format="%.4f"),
}

# Kapeaan Parhaat pisteet -paneeliin lyhyempi otsikko, jotta Tila mahtuu.
_TIIVIS_PISTESARAKE = {
    "RR-pisteet": st.column_config.NumberColumn("Pisteet", format="%.1f")
}

# Tuottokaavion aikavalit (paivia taaksepain); None = koko historia.
_AIKAVALIT = {"1 kk": 30, "3 kk": 91, "Kaikki": None}

# Sivut nuolinapeilla vaihdettavassa jarjestyksessa; ensimmainen on paasivu.
SIVUT = ("Salkku", "Agentit")

# Rinnakkaisten paneelien yhteinen korkeus (px), jotta paneelit ovat tasan.
# Pidempi sisalto vierittyy paneelin sisalla.
PANEELIN_KORKEUS = 580

# Kapeissa paneeleissa naytettavat sarakkeet. Koko taulukot ovat avattavissa
# osioissa.
_TIIVIIT_SARAKKEET = {
    "omistukset": ["Symboli", "Ostohinta", "Stop", "Ostettu"],
    "ehdokkaat": ["Symboli", "Pisteet", "Jatkoon"],
    "tarkistettavat": ["Symboli", "Lähde"],
    "pisteytykset": ["Symboli", "RR-pisteet", "Hinta"],
    "ohitetut": ["Symboli", "Vaihe"],
    "paatokset": ["Symboli", "Päätös"],
    "parhaat": ["Symboli", "RR-pisteet", "Tila"],
    "tapahtumat": ["Aika", "Symboli", "Tapahtuma", "Tulos (%)"],
}


def _turvallinen_haku(funktio, *args, **kwargs):
    """Ajaa lukufunktion ja nappaa tietokantalukon siistiksi viestiksi.

    Kesken olevan ajon aikana SQLite voi palauttaa "database is locked";
    sivu ei saa silloin kaatua.
    """
    try:
        return funktio(*args, **kwargs), None
    except sqlite3.OperationalError as virhe:
        return None, f"Tietokanta on varattu, ajo kesken ({virhe})."


def _tyhjat_viivoiksi(df: pd.DataFrame) -> pd.DataFrame:
    """Korvaa tyhjät arvot ajatusviivalla näyttöä varten.

    Palauttaa kopion. Käsittelee vain sarakkeet joissa on tyhjiä arvoja,
    jotta koskematon sarake pysyy numeerisena ja lajittuu oikein. Nolla,
    tyhjä merkkijono ja False ovat oikeita arvoja eivätkä muutu viivaksi.
    """
    df = df.copy()
    for sarake in df.columns:
        if df[sarake].isna().any():
            df[sarake] = df[sarake].apply(lambda arvo: "-" if pd.isna(arvo) else arvo)
    return df


def _suomi_pvm(pvm: str) -> str:
    """Muuntaa ISO-päivämäärän (2026-09-07) suomalaiseen muotoon (7.9.2026).

    Ei strftime("%-d"): se ei toimi Windowsissa.
    """
    vuosi, kuukausi, paiva = pvm.split("-")
    return f"{int(paiva)}.{int(kuukausi)}.{vuosi}"


def _muotoile_tuotto(arvo: float | None, yksikko: str = "%") -> str:
    """Muotoilee tuoton etumerkillä ja kahdella desimaalilla, tyhjän viivaksi."""
    if pd.isna(arvo):
        return "-"
    return f"{arvo:+.2f} {yksikko}"


def _tarkistus_vanhentunut(viimeisin_alku: str | None, tanaan: date) -> str | None:
    """Palauttaa varoitustekstin, jos onnistuneesta tarkistuksesta on yli 3 päivää.

    Automaattinen ajo voi epäonnistua kenenkään huomaamatta, jolloin stoppeja
    ei tarkisteta. Raja on 3 päivää, koska normaali väli on
    lauantaista tiistaihin.
    """
    if viimeisin_alku is None:
        return (
            "Onnistunutta tarkistusajoa ei ole vielä. Myyntisääntöjä (stop ja EMA) "
            "ei ole tarkistettu."
        )
    paivia = (tanaan - date.fromisoformat(viimeisin_alku[:10])).days
    if paivia <= 3:
        return None
    return (
        f"Edellisestä onnistuneesta tarkistuksesta on {paivia} päivää. "
        "Myyntisääntöjä (stop ja EMA) ei ole tarkistettu sen jälkeen."
    )


def _suomi_aika(aikaleima: str) -> str:
    """Muuntaa ISO-aikaleiman muotoon 3.11.2026 klo 15.39.

    Pelkkä päivämäärä (ilman T-osaa) muotoillaan ilman kellonaikaa.
    """
    if "T" not in aikaleima:
        return _suomi_pvm(aikaleima[:10])
    paiva, kello = aikaleima.split("T", 1)
    tunnit, minuutit = kello.split(":")[:2]
    return f"{_suomi_pvm(paiva)} klo {int(tunnit)}.{minuutit}"


def _kuukauden_nimi(kuukausi: str) -> str:
    """Muuntaa kuukausiavaimen (2026-11) muotoon Marraskuu 2026."""
    nimet = (
        "Tammikuu",
        "Helmikuu",
        "Maaliskuu",
        "Huhtikuu",
        "Toukokuu",
        "Kesäkuu",
        "Heinäkuu",
        "Elokuu",
        "Syyskuu",
        "Lokakuu",
        "Marraskuu",
        "Joulukuu",
    )
    vuosi, kk = kuukausi.split("-")
    return f"{nimet[int(kk) - 1]} {vuosi}"


def _kuukaudet(tapahtumat: list[dict], tanaan: date) -> list[str]:
    """Palauttaa kuukaudet ensimmäisestä tapahtumasta tähän kuuhun, uusin ensin.

    Kuluva kuukausi on aina mukana, vaikka siinä ei olisi tapahtumia: valinta
    alkaa siitä, ja tyhjä kuukausi näkyy tyhjänä eikä katoa listasta.
    """
    vuosi, kk = tanaan.year, tanaan.month
    alku = min(
        (tapahtuma["time"][:7] for tapahtuma in tapahtumat),
        default=f"{vuosi:04d}-{kk:02d}",
    )
    kuukaudet = []
    while True:
        avain = f"{vuosi:04d}-{kk:02d}"
        kuukaudet.append(avain)
        if avain <= alku:
            return kuukaudet
        kk -= 1
        if kk == 0:
            vuosi, kk = vuosi - 1, 12


def _tapahtumataulukko(tapahtumat: list[dict], kuukausi: str) -> pd.DataFrame:
    """Rajaa tapahtumat kuukauteen ja muotoilee ne näytettäväksi.

    Luvut muotoillaan tekstiksi kiinteillä desimaaleilla, koska ostorivin
    tulos on viiva, eikä viiva ja luku samassa sarakkeessa salli
    numeromuotoilua. Järjestys säilyy sellaisenaan (uusin ensin).
    """
    sarakkeet = [
        "Aika",
        "Symboli",
        "Tapahtuma",
        "Hinta (USD)",
        "Määrä",
        "Summa (USD)",
        "Tulos (USD)",
        "Tulos (%)",
        "Perustelu",
    ]
    rivit = []
    for tapahtuma in tapahtumat:
        if not tapahtuma["time"].startswith(kuukausi):
            continue
        tulos_usd = tapahtuma["pnl_usd"]
        rivit.append(
            {
                "Aika": _suomi_aika(tapahtuma["time"]),
                "Symboli": tapahtuma["symbol"],
                "Tapahtuma": "Myynti" if tapahtuma["kind"] == "myynti" else "Osto",
                "Hinta (USD)": f"{tapahtuma['price']:.2f}",
                "Määrä": f"{tapahtuma['quantity']:.4f}",
                "Summa (USD)": f"{tapahtuma['amount_usd']:.2f}",
                "Tulos (USD)": "-" if tulos_usd is None else f"{tulos_usd:+.2f}",
                "Tulos (%)": _muotoile_tuotto(tapahtuma["pnl_pct"]),
                "Perustelu": tapahtuma["rationale"] or "-",
            }
        )
    return pd.DataFrame(rivit, columns=sarakkeet)


def _kuukauden_yhteenveto(tapahtumat: list[dict], kuukausi: str) -> str:
    """Kokoaa kuukauden ostot, myynnit ja toteutuneen tuloksen riville."""
    kuun = [t for t in tapahtumat if t["time"].startswith(kuukausi)]
    ostoja = sum(1 for t in kuun if t["kind"] == "osto")
    myynnit = [t for t in kuun if t["kind"] == "myynti"]
    tulos = sum(t["pnl_usd"] or 0.0 for t in myynnit)
    return (
        f"{ostoja} {'osto' if ostoja == 1 else 'ostoa'} · "
        f"{len(myynnit)} {'myynti' if len(myynnit) == 1 else 'myyntiä'} · "
        f"toteutunut tulos {tulos:+.2f} USD"
    )


def _kielto_ohitettu(pisteytys: dict, kielto: dict) -> bool:
    """Kertoo, ohittaako nousutrendin paluu takaisinostokiellon.

    Sama sääntö kuin Agentti 3:n _check_cooldown_bypass():ssa:
    EMA20 on nyt EMA100:n yläpuolella ja viimeisin risteys on myyntipäivänä
    tai sen jälkeen. Näkymä ei tuo agents-pakettia, koska tuonti alustaisi
    lokituksen (loki.get_logger moduulitasolla) dashboard-prosessiin. Testi
    test_kielto_ohitettu_vastaa_agentti3_saantoa pitää säännöt samoina.
    """
    nopea = pisteytys.get("ema_fast")
    hidas = pisteytys.get("ema_slow")
    risteys = pisteytys.get("ema_cross_date")
    if nopea is None or hidas is None or risteys is None:
        return False
    return nopea >= hidas and risteys >= kielto["sold_on"]


def _pisteiden_tila(
    symboli: str,
    pisteet: float,
    kielto: dict | None,
    kielto_ohitettu: bool,
    *,
    omistetut: set[str],
    ostoraja: float,
    salkku_taynna: bool,
    kateinen_riittaa: bool,
) -> str:
    """Kertoo lyhyesti, voiko osakkeen ostaa nyt ja jos ei, miksi.

    Tarkistukset ovat samassa järjestyksessä kuin Agentti 3:lla: omistus ja
    kielto, sitten ostoraja, sitten salkun tila. Lopullinen päätös tehdään
    vasta normaaliajossa, jossa tarkistetaan lisäksi mm. viitehintaraja ja
    kahden oston raja ajoa kohden.
    """
    if symboli in omistetut:
        return "Omistuksessa"
    if kielto is not None and not kielto_ohitettu:
        return f"Kielto {_suomi_pvm(kielto['until'])} asti"
    if pisteet < ostoraja:
        return "Alle ostorajan"
    if salkku_taynna:
        return "Salkku täynnä"
    if not kateinen_riittaa:
        return "Käteinen ei riitä"
    if kielto is not None:
        return "Ostokelpoinen, kielto ohitettu"
    return "Ostokelpoinen"


def _seuraava_sivu(nykyinen: int, suunta: int, sivuja: int) -> int:
    """Palauttaa sivun, jolle nuolinappi vie: viimeisestä jatketaan ensimmäiseen."""
    return (nykyinen + suunta) % sivuja


def _lyhyt_paiva(aika: str) -> str:
    """Lyhentää muotoillun ajan "3.11.2026 klo 15.39" muotoon "3.11."."""
    paiva, kuukausi, _ = aika.split(" klo ")[0].split(".")
    return f"{paiva}.{kuukausi}."


def _omistustaulukko(positiot: list[dict]) -> pd.DataFrame:
    """Muotoilee avoimet positiot näytettäväksi. Ostopäivä ilman kellonaikaa."""
    df = pd.DataFrame(positiot)[
        [
            "symbol",
            "buy_price",
            "quantity",
            "stake_usd",
            "stop_loss",
            "target_price",
            "buy_date",
        ]
    ].copy()
    df["buy_date"] = df["buy_date"].map(lambda aika: _suomi_pvm(aika[:10]))
    return df.rename(
        columns={
            "symbol": "Symboli",
            "buy_price": "Ostohinta",
            "quantity": "Määrä",
            "stake_usd": "Panos (USD)",
            "stop_loss": "Stop",
            "target_price": "52 vk huippu",
            "buy_date": "Ostettu",
        }
    )


def _ehdokastaulukko(ehdokkaat: list[dict], tarkistusajo: bool) -> pd.DataFrame:
    """Muotoilee Agentti 1:n ehdokkaat näytettäväksi.

    Tarkistusajossa pisteet ja sijoitus ovat aina tyhjiä ja kaikki menevät
    jatkoon, joten sarakkeet valitaan ajotyypin mukaan eikä sen mukaan,
    sattuvatko ne olemaan tyhjiä.
    """
    df = pd.DataFrame(ehdokkaat)
    if tarkistusajo:
        return df[["symbol", "source", "reason"]].rename(
            columns={"symbol": "Symboli", "source": "Lähde", "reason": "Peruste"}
        )
    df = df[["symbol", "source", "score", "rank", "advanced"]].copy()
    df["advanced"] = df["advanced"].apply(lambda a: "Kyllä" if a else "Ei")
    return df.rename(
        columns={
            "symbol": "Symboli",
            "source": "Lähde",
            "score": "Pisteet",
            "rank": "Sijoitus",
            "advanced": "Jatkoon",
        }
    )


def _pisteytystaulukko(pisteytykset: list[dict]) -> pd.DataFrame:
    """Muotoilee Agentti 2:n pisteytykset näytettäväksi."""
    df = pd.DataFrame(pisteytykset)[
        [
            "symbol",
            "risk_reward_score",
            "price",
            "stop_loss",
            "stop_source",
            "target_price",
            "rr_ratio",
        ]
    ]
    return df.rename(
        columns={
            "symbol": "Symboli",
            "risk_reward_score": "RR-pisteet",
            "price": "Hinta",
            "stop_loss": "Stop",
            "stop_source": "Stop-peruste",
            "target_price": "52 vk huippu",
            "rr_ratio": "RR-suhde",
        }
    )


def _ohitustaulukko(ohitukset: list[dict]) -> pd.DataFrame:
    """Muotoilee ajon ohitetut symbolit näytettäväksi."""
    return pd.DataFrame(ohitukset)[["symbol", "stage", "reason"]].rename(
        columns={"symbol": "Symboli", "stage": "Vaihe", "reason": "Syy"}
    )


def _paatostaulukko(paatokset: list[dict]) -> pd.DataFrame:
    """Muotoilee Agentti 3:n päätökset näytettäväksi."""
    return pd.DataFrame(paatokset)[["symbol", "decision", "rationale"]].rename(
        columns={"symbol": "Symboli", "decision": "Päätös", "rationale": "Perustelu"}
    )


def _parhaat_pisteet_taulukko(
    parhaat: list[dict],
    kiellot: dict | None,
    kateinen: float | None,
    *,
    omistetut: set[str],
    ostoraja: float,
    max_positioita: int,
    positiokoko: float,
) -> pd.DataFrame:
    """Muotoilee viimeisimmät pisteet ja kertoo kunkin osakkeen ostotilan.

    Jos kieltoja tai käteistä ei saatu luettua (None), Tila jää tyhjäksi:
    arvaus olisi pahempi kuin tyhjä sarake.
    """
    df = pd.DataFrame(parhaat)[["symbol", "risk_reward_score", "created_at"]].copy()
    if kiellot is None or kateinen is None:
        df["tila"] = None
    else:
        df["tila"] = [
            _pisteiden_tila(
                rivi["symbol"],
                rivi["risk_reward_score"],
                kiellot.get(rivi["symbol"]),
                rivi["symbol"] in kiellot
                and _kielto_ohitettu(rivi, kiellot[rivi["symbol"]]),
                omistetut=omistetut,
                ostoraja=ostoraja,
                salkku_taynna=len(omistetut) >= max_positioita,
                kateinen_riittaa=kateinen >= positiokoko,
            )
            for rivi in parhaat
        ]
    df["created_at"] = df["created_at"].apply(_suomi_aika)
    return df.rename(
        columns={
            "symbol": "Symboli",
            "risk_reward_score": "RR-pisteet",
            "created_at": "Pisteytetty",
            "tila": "Tila",
        }
    )


def _tuottosarja(tilannekuvat: list[dict]) -> pd.DataFrame:
    """Muuntaa tilannekuvat tuottosarjaksi: yksi rivi per päivä.

    Lähtöpiste on ensimmäinen tilannekuva jolla on vertailukurssi - sama
    sääntö kuin Agentti 4:llä, jotta viimeinen rivi on sama luku kuin
    tarkistusajon lokirivi. Samalta päivältä käytetään viimeisintä
    tilannekuvaa. Tuotot prosentteina, pyöristämättä.
    """
    sarakkeet = ["pvm", "salkku_pct", "vertailu_pct", "ero_pct"]
    lahto_indeksi = next(
        (
            indeksi
            for indeksi, kuva in enumerate(tilannekuvat)
            if kuva["benchmark_price"] is not None
        ),
        None,
    )
    if lahto_indeksi is None:
        return pd.DataFrame(columns=sarakkeet)
    lahto = tilannekuvat[lahto_indeksi]

    paivan_viimeisin: dict[str, dict] = {}
    for kuva in tilannekuvat[lahto_indeksi:]:
        paivan_viimeisin[kuva["snapshot_date"]] = kuva

    rivit = []
    for pvm, kuva in paivan_viimeisin.items():
        salkku = (kuva["total_value"] / lahto["total_value"] - 1) * 100
        vertailu = None
        ero = None
        if kuva["benchmark_price"] is not None:
            vertailu = (kuva["benchmark_price"] / lahto["benchmark_price"] - 1) * 100
            ero = salkku - vertailu
        rivit.append(
            {"pvm": pvm, "salkku_pct": salkku, "vertailu_pct": vertailu, "ero_pct": ero}
        )
    return pd.DataFrame(rivit, columns=sarakkeet)


def _erotusalue(sarja: pd.DataFrame) -> pd.DataFrame:
    """Salkun ja vertailuindeksin välinen alue varjostusta varten.

    Alue saa sen sarjan värin, joka on edellä. Kun johtaja vaihtuu kahden
    mittauspäivän välissä, leikkauspiste interpoloidaan ja alue katkaistaan
    siihen (sarake osa), jotta väri vaihtuu oikeassa kohdassa. Ajat ovat
    UTC-merkkijonoja kuten viivojen päivämäärät.
    """
    sarakkeet = ["aika", "ylempi", "alempi", "salkku_edella", "osa"]
    data = sarja.dropna(subset=["vertailu_pct"])
    rivit: list[dict] = []
    osa = 0
    johtaja = None  # True = salkku edellä; None kunnes ensimmäinen ero ei ole nolla
    edellinen = None
    for pvm, salkku, vertailu in zip(
        data["pvm"], data["salkku_pct"], data["vertailu_pct"]
    ):
        aika = pd.Timestamp(pvm)
        ero = salkku - vertailu
        uusi = None if ero == 0 else ero > 0
        if uusi is not None and johtaja is not None and uusi != johtaja:
            e_aika, e_vertailu, e_ero = edellinen
            if e_ero == 0:
                leikkaus_aika, leikkaus = e_aika, e_vertailu
            else:
                osuus = e_ero / (e_ero - ero)
                leikkaus_aika = e_aika + (aika - e_aika) * osuus
                leikkaus = e_vertailu + (vertailu - e_vertailu) * osuus
                rivit.append(
                    {
                        "aika": leikkaus_aika,
                        "ylempi": leikkaus,
                        "alempi": leikkaus,
                        "salkku_edella": johtaja,
                        "osa": osa,
                    }
                )
            osa += 1
            rivit.append(
                {
                    "aika": leikkaus_aika,
                    "ylempi": leikkaus,
                    "alempi": leikkaus,
                    "salkku_edella": uusi,
                    "osa": osa,
                }
            )
        if uusi is not None and johtaja is None:
            # Alun nollaerot (lähtöpiste) kuuluvat ensimmäiseen johtajaan.
            for rivi in rivit:
                rivi["salkku_edella"] = uusi
        if uusi is not None:
            johtaja = uusi
        rivit.append(
            {
                "aika": aika,
                "ylempi": max(salkku, vertailu),
                "alempi": min(salkku, vertailu),
                "salkku_edella": True if johtaja is None else johtaja,
                "osa": osa,
            }
        )
        edellinen = (aika, vertailu, ero)

    alue = pd.DataFrame(rivit, columns=sarakkeet)
    alue["aika"] = pd.to_datetime(alue["aika"]).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return alue


def _loppupisteet(sarja: pd.DataFrame, vertailu_nimi: str) -> pd.DataFrame:
    """Viimeisimmät arvot viivojen päähän: nimi ja tuotto.

    Jos arvot ovat lähempänä kuin 8 % pystyakselin vaihteluvälistä, tekstit
    siirretään erilleen, jotta ne eivät mene päällekkäin.
    """
    sarakkeet = ["pvm", "y", "teksti", "sarja"]
    rivit = []
    for sarake, nimi in (("salkku_pct", "Salkku"), ("vertailu_pct", vertailu_nimi)):
        arvot = sarja.dropna(subset=[sarake])
        if not arvot.empty:
            viimeinen = arvot.iloc[-1]
            rivit.append(
                {
                    "pvm": viimeinen["pvm"],
                    "y": viimeinen[sarake],
                    "teksti": f"{nimi} {_muotoile_tuotto(viimeinen[sarake])}",
                    "sarja": nimi,
                }
            )
    loput = pd.DataFrame(rivit, columns=sarakkeet)
    if len(loput) == 2:
        kaikki = pd.concat([sarja["salkku_pct"], sarja["vertailu_pct"]]).dropna()
        vali = max(kaikki.max(), 0) - min(kaikki.min(), 0)
        rako = 0.08 * vali
        ylempi, alempi = loput["y"].idxmax(), loput["y"].idxmin()
        if ylempi != alempi and loput.at[ylempi, "y"] - loput.at[alempi, "y"] < rako:
            keski = (loput.at[ylempi, "y"] + loput.at[alempi, "y"]) / 2
            loput.at[ylempi, "y"] = keski + rako / 2
            loput.at[alempi, "y"] = keski - rako / 2
    return loput


def _jakson_kuvat(
    tilannekuvat: list[dict], paivia: int | None, tanaan: date
) -> list[dict]:
    """Rajaa tilannekuvat viimeisten päivien jaksolle; None palauttaa kaikki.

    _tuottosarja() laskee tuoton jakson ensimmäisestä vertailukurssillisesta
    tilannekuvasta, joten rajattu jakso alkaa nollasta.
    """
    if paivia is None:
        return tilannekuvat
    alku = date.fromordinal(tanaan.toordinal() - paivia).isoformat()
    return [kuva for kuva in tilannekuvat if kuva["snapshot_date"] >= alku]


def _kauppamerkit(tapahtumat: list[dict], sarja: pd.DataFrame) -> pd.DataFrame:
    """Osto- ja myyntimerkit salkun viivalle, yksi merkki päivää ja lajia kohden.

    Merkki osuu viimeisimpään mittauspäivään kaupan päivänä tai sitä ennen,
    koska tilannekuva ei synny joka päivä. Jakson alkua vanhemmat kaupat
    jätetään pois. Myynnin kuvauksessa on mukana toteutunut tulos.
    """
    sarakkeet = ["pvm", "paiva", "y", "laji", "kuvaus"]
    if sarja.empty or not tapahtumat:
        return pd.DataFrame(columns=sarakkeet)
    paivat = list(sarja["pvm"])
    salkun_tuotto = dict(zip(sarja["pvm"], sarja["salkku_pct"]))
    ryhmat: dict[tuple[str, str], list[str]] = {}
    for tapahtuma in tapahtumat:
        aiemmat = [pvm for pvm in paivat if pvm <= tapahtuma["time"][:10]]
        if not aiemmat:
            continue
        laji = "Myynti" if tapahtuma["kind"] == "myynti" else "Osto"
        kuvaus = tapahtuma["symbol"]
        if laji == "Myynti":
            kuvaus += f" {_muotoile_tuotto(tapahtuma['pnl_pct'])}"
        ryhmat.setdefault((aiemmat[-1], laji), []).append(kuvaus)
    rivit = [
        {
            "pvm": pvm,
            "paiva": _suomi_pvm(pvm),
            "y": salkun_tuotto[pvm],
            "laji": laji,
            "kuvaus": ", ".join(sorted(kuvaukset)),
        }
        for (pvm, laji), kuvaukset in sorted(ryhmat.items())
    ]
    return pd.DataFrame(rivit, columns=sarakkeet)


def _tuottokaavio(
    sarja: pd.DataFrame,
    vertailu_nimi: str,
    tapahtumat: list[dict] | None = None,
    y_otsikko: str = "Tuotto aloituksesta (%)",
) -> alt.LayerChart:
    """Piirtää salkun ja vertailuindeksin tuoton viivoina samalle akselille.

    Viivojen väli varjostetaan edellä olevan sarjan värillä, ja viimeisimmät
    arvot näkyvät viivojen päässä selitteen sijaan. Mittauspisteet ja
    tooltip näkyvät, kun hiiri on kaavion päällä. Kaupat näkyvät salkun
    viivalla kolmioina (osto ylös, myynti alas).

    Värit on tarkistettu värisokeus- ja kontrastitarkistimella sekä vaaleaa
    (#ffffff) että tummaa (#0e1117) Streamlit-taustaa vasten, joten samat
    heksat toimivat molemmissa teemoissa. Vain yksi y-akseli.
    """
    salkku_vari = "#2a78d6"
    vertailu_vari = "#d95926"
    osto_vari = "#2f9e5f"
    myynti_vari = "#c8475a"
    apuviivan_vari = "#898781"
    varit = alt.Scale(
        domain=["Salkku", vertailu_nimi], range=[salkku_vari, vertailu_vari]
    )

    pitka = sarja.melt(
        id_vars=["pvm"],
        value_vars=["salkku_pct", "vertailu_pct"],
        var_name="sarja",
        value_name="tuotto",
    ).dropna(subset=["tuotto"])
    pitka["sarja"] = pitka["sarja"].map(
        {"salkku_pct": "Salkku", "vertailu_pct": vertailu_nimi}
    )
    levea = sarja.assign(
        paiva=sarja["pvm"].map(_suomi_pvm),
        salkku=sarja["salkku_pct"].map(_muotoile_tuotto),
        vertailu=sarja["vertailu_pct"].map(_muotoile_tuotto),
        ero=sarja["ero_pct"].map(lambda arvo: _muotoile_tuotto(arvo, "%-yks")),
    )

    x = alt.X(
        "pvm:T",
        title=None,
        scale=alt.Scale(type="utc"),
        axis=alt.Axis(format="%-d.%-m.", labelAngle=0, grid=False, tickCount=8),
    )
    # Kiinteat varit eika varikoodaus: kerrokset jakavat varimittakaavan, ja
    # toinen koodaus sotkisi viivojen varit.
    erotus = _erotusalue(sarja)
    alueet = [
        alt.Chart(erotus[erotus["salkku_edella"] == edella])
        .mark_area(color=vari, opacity=0.15)
        .encode(
            x=alt.X("aika:T", scale=alt.Scale(type="utc")),
            y="ylempi:Q",
            y2="alempi:Q",
            detail="osa:N",
        )
        for edella, vari in ((True, salkku_vari), (False, vertailu_vari))
    ]
    merkit = _kauppamerkit(tapahtumat or [], sarja)
    kaupat = [
        alt.Chart(merkit[merkit["laji"] == laji])
        .mark_point(shape=muoto, filled=True, size=120, color=vari, opacity=1)
        .encode(
            x=x,
            y="y:Q",
            tooltip=[
                alt.Tooltip("paiva:N", title="Päivä"),
                alt.Tooltip("laji:N", title="Kauppa"),
                alt.Tooltip("kuvaus:N", title="Osakkeet"),
            ],
        )
        for laji, muoto, vari in (
            ("Osto", "triangle-up", osto_vari),
            ("Myynti", "triangle-down", myynti_vari),
        )
    ]
    pohja = alt.Chart(pitka).encode(
        x=x,
        y=alt.Y("tuotto:Q", title=y_otsikko, axis=alt.Axis(format=".1~f")),
        color=alt.Color("sarja:N", title=None, scale=varit, legend=None),
    )
    viivat = pohja.mark_line(strokeWidth=2, strokeCap="round", strokeJoin="round")
    nollaviiva = (
        alt.Chart()
        .mark_rule(color=apuviivan_vari, strokeWidth=1)
        .encode(y=alt.datum(0))
    )

    valinta = alt.selection_point(
        nearest=True, on="pointerover", fields=["pvm"], empty=False
    )
    pisteet = pohja.mark_point(filled=True, size=60).encode(
        opacity=alt.when(valinta).then(alt.value(1)).otherwise(alt.value(0))
    )
    loppuarvot = (
        alt.Chart(_loppupisteet(sarja, vertailu_nimi))
        .mark_text(align="left", dx=8, fontSize=12, fontWeight="bold")
        .encode(
            x=x,
            y="y:Q",
            text="teksti:N",
            color=alt.Color("sarja:N", scale=varit, legend=None),
        )
    )
    hiusviiva = (
        alt.Chart(levea)
        .mark_rule(color=apuviivan_vari, strokeWidth=1)
        .encode(
            x=x,
            opacity=alt.when(valinta).then(alt.value(1)).otherwise(alt.value(0)),
            tooltip=[
                alt.Tooltip("paiva:N", title="Päivä"),
                alt.Tooltip("salkku:N", title="Salkku"),
                alt.Tooltip("vertailu:N", title=vertailu_nimi),
                alt.Tooltip("ero:N", title="Ero"),
            ],
        )
        .add_params(valinta)
    )
    # Kauppamerkit viimeisina, jotta niiden tooltip voittaa hiusviivan.
    return alt.layer(
        *alueet, nollaviiva, viivat, pisteet, loppuarvot, hiusviiva, *kaupat
    ).properties(height=300, padding={"left": 5, "top": 10, "right": 10, "bottom": 5})


def _ajoikkuna_huomautus(nyt_et: datetime) -> str | None:
    """Palauttaa huomautustekstin jos data ei ole viela valmis, muuten None.

    Sama porssiaika.is_data_ready() kuin orkestroijalla. Ajo kieltaytyy myos
    porssin sulkeuduttua, koska paiva ei vaihdu New Yorkissa ennen keskiyota,
    joten teksti kertoo milloin ajo onnistuu eika onko porssi auki.
    """
    valmis, _ = porssiaika.is_data_ready(nyt_et)
    if valmis:
        return None
    return "Päivän data ei ole vielä valmis. Ajo onnistuu klo 07:00–16:30 Suomen aikaa."


def _aja_orkestroija(ajotyyppi: str, loki_paikka) -> int:
    """Kaynnistaa core.orkestroijan aliprosessina ja nayttaa lokin livena.

    Aliprosessina, jotta agentin kaatuminen ei kaada nakymaa. -u pakottaa
    puskuroimattoman tulostuksen, ja stderr=STDOUT tarvitaan koska logging
    kirjoittaa stderriin - muuten live-loki olisi tyhja. Palauttaa
    paluukoodin; Popenin oma poikkeus nousee kutsujalle.

    Kirjoittaa loki_paikka:an vain lokirivit. Kutsuja nayttaa lopputuloksen
    erikseen, jottei loki ylikirjoitu.
    """
    venv_python = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    process = subprocess.Popen(
        [str(venv_python), "-u", "-m", "core.orkestroija", ajotyyppi],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        cwd=str(REPO_ROOT),
    )

    rivit: list[str] = []
    for rivi in process.stdout:
        rivit.append(rivi.rstrip())
        loki_paikka.code("\n".join(rivit))

    return process.wait()


def _nayta_taulukko(
    df: pd.DataFrame | None,
    virhe: str | None,
    tyhja_teksti: str,
    sarakkeet: list[str] | None = None,
    column_config: dict | None = None,
) -> None:
    """Näyttää taulukon, lukuvirheen tai tyhjän tilan tekstin.

    sarakkeet rajaa näytettävät sarakkeet kapeaan paneeliin; None näyttää
    kaikki.
    """
    if virhe:
        st.info(virhe)
    elif df is None or df.empty:
        st.caption(tyhja_teksti)
    else:
        if sarakkeet is not None:
            df = df[sarakkeet]
        st.dataframe(
            _tyhjat_viivoiksi(df),
            hide_index=True,
            width="stretch",
            column_config=column_config,
        )


def _vaihda_sivua(suunta: int) -> None:
    st.session_state["sivu"] = _seuraava_sivu(
        st.session_state["sivu"], suunta, len(SIVUT)
    )


def _sivunvaihto(ajo_kaynnissa: bool) -> None:
    """Nuolinapit ja nykyisen sivun nimi. Napit ovat pois käytöstä ajon aikana."""
    sivu = st.session_state["sivu"]
    with st.container(
        border=True,
        horizontal=True,
        horizontal_alignment="center",
        vertical_alignment="center",
    ):
        st.button(
            "◀",
            key="sivu_edellinen",
            on_click=_vaihda_sivua,
            args=(-1,),
            disabled=ajo_kaynnissa,
        )
        st.markdown(f"**{SIVUT[sivu]}** · {sivu + 1}/{len(SIVUT)}")
        st.button(
            "▶",
            key="sivu_seuraava",
            on_click=_vaihda_sivua,
            args=(1,),
            disabled=ajo_kaynnissa,
        )


avoimet_positiot, virhe_positiot = _turvallinen_haku(tietokanta.get_open_positions)
omistetut_symbolit = (
    {p["symbol"] for p in avoimet_positiot} if avoimet_positiot else set()
)

if "sivu" not in st.session_state:
    st.session_state["sivu"] = 0
# Napit pysyvat kaytettavissa, paitsi kun ajo on parhaillaan kaynnissa.
ajo_kaynnissa = st.session_state.get("ajo_kaynnissa", False)

# Ylareunaan tasattuna nuolinapit pysyvat samassa kohdassa molemmilla sivuilla.
otsikko, yla_keski, yla_oikea = st.columns([1.25, 2.4, 1], vertical_alignment="top")
with otsikko:
    st.subheader("Sijoitusanalysaattori", anchor=False)
    st.caption(f"Versio {NAKYMAN_VERSIO} · malli {MODEL_VERSION}")
with yla_oikea:
    _sivunvaihto(ajo_kaynnissa)

# Vanhentumisvaroitus otsikkorivin alla molemmilla sivuilla. Tietokantalukon
# aikana (ajo kesken) varoitus jatetaan nayttamatta - ajo on silloin juuri
# kaynnissa.
viimeisin_tarkistus, virhe_tarkistus = _turvallinen_haku(
    tietokanta.get_last_completed_run, "tarkistus"
)
if not virhe_tarkistus:
    _varoitus = _tarkistus_vanhentunut(
        viimeisin_tarkistus["started_at"] if viimeisin_tarkistus else None,
        date.today(),
    )
    if _varoitus is not None:
        st.warning(_varoitus)


if st.session_state["sivu"] == 0:
    # --- Sivu 1: hallinta, salkun tuotto ja omistukset ---
    with yla_keski, st.container(border=True):
        napit = st.columns(2)
        klik_tarkistus = napit[0].button(
            "Tarkista omistukset",
            disabled=ajo_kaynnissa,
            width="stretch",
            help=(
                "Ajaa tarkistusajon: kay avoimet positiot lapi ja paattaa pito/myynti."
            ),
        )
        klik_normaali = napit[1].button(
            "Tee täysi skannaus markkinoille",
            disabled=ajo_kaynnissa,
            width="stretch",
            help="Ajaa normaaliajon: etsii uusia ehdokkaita ja pisteyttaa/ostaa niita.",
        )
        _huomautus = _ajoikkuna_huomautus(datetime.now(ZoneInfo("America/New_York")))
        if _huomautus is not None:
            st.caption(_huomautus)
    # Ajon live-loki ja lopputulos nakyvat hallinnan alla koko leveydella.
    loki_paikka = st.empty()
    tila_paikka = st.empty()

    tuotto_paneeli, omistus_paneeli = st.columns([2.8, 1.2])

    with tuotto_paneeli, st.container(border=True, height=PANEELIN_KORKEUS):
        st.subheader("Salkun tuotto")
        tuoton_kuvat, virhe_tuotto = _turvallinen_haku(tietokanta.get_snapshots)
        kateinen, virhe_kateinen = _turvallinen_haku(tietokanta.get_cash)
        if virhe_tuotto:
            st.info(virhe_tuotto)
        else:
            sarja = _tuottosarja(tuoton_kuvat or [])
            if sarja.empty:
                st.caption(
                    "Ei vielä tilannekuvia. Tilannekuva syntyy, kun ajat "
                    "Tarkista omistukset."
                )
            else:
                viimeisin = sarja.iloc[-1]
                luvut = st.columns(4)
                luvut[0].metric(
                    "Salkku",
                    _muotoile_tuotto(viimeisin["salkku_pct"]),
                    help="Koko salkun (käteinen + osakkeet) tuotto lähtöpisteestä.",
                )
                luvut[1].metric(
                    BENCHMARK_SYMBOL,
                    _muotoile_tuotto(viimeisin["vertailu_pct"]),
                    help="Vertailuindeksin tuotto samalta ajalta.",
                )
                luvut[2].metric(
                    f"Ero {BENCHMARK_SYMBOL}:hyn",
                    _muotoile_tuotto(viimeisin["ero_pct"], "%-yks"),
                    help="Salkun tuotto miinus vertailuindeksin tuotto.",
                )
                luvut[3].metric(
                    "Käteinen",
                    "-" if virhe_kateinen else f"{kateinen:,.2f} USD".replace(",", " "),
                )
                salkun_arvo = f"{tuoton_kuvat[-1]['total_value']:,.2f}".replace(
                    ",", " "
                )
                st.caption(
                    f"Lähtöpiste {_suomi_pvm(sarja.iloc[0]['pvm'])} · viimeisin "
                    f"tilannekuva {_suomi_pvm(viimeisin['pvm'])}, salkku "
                    f"{salkun_arvo} USD · {len(sarja)} mittauspäivää. Tilannekuva "
                    "syntyy vain Tarkista omistukset -ajossa."
                )
                if len(sarja) >= 2:
                    # Valinnan voi painaa pois paalta, jolloin naytetaan kaikki.
                    aikavali = (
                        st.segmented_control(
                            "Aikaväli",
                            list(_AIKAVALIT),
                            default="Kaikki",
                            key="aikavali",
                            label_visibility="collapsed",
                        )
                        or "Kaikki"
                    )
                    jakso = _tuottosarja(
                        _jakson_kuvat(tuoton_kuvat, _AIKAVALIT[aikavali], date.today())
                    )
                    tapahtumat, _ = _turvallinen_haku(tietokanta.get_transactions)
                    if len(jakso) >= 2:
                        st.altair_chart(
                            _tuottokaavio(
                                jakso,
                                BENCHMARK_SYMBOL,
                                tapahtumat or [],
                                "Tuotto aloituksesta (%)"
                                if aikavali == "Kaikki"
                                else "Tuotto jakson alusta (%)",
                            ),
                            width="stretch",
                        )
                    else:
                        st.caption("Valitulla jaksolla on alle kaksi mittauspäivää.")
                else:
                    st.caption(
                        "Graafi piirtyy, kun tilannekuvia on vähintään kahdelta "
                        "päivältä."
                    )

    omistukset_df = _omistustaulukko(avoimet_positiot) if avoimet_positiot else None
    with omistus_paneeli, st.container(border=True, height=PANEELIN_KORKEUS):
        st.subheader("Omistukset")
        _nayta_taulukko(
            omistukset_df,
            virhe_positiot,
            "Ei avoimia positioita.",
            _TIIVIIT_SARAKKEET["omistukset"],
            _OMISTUSTEN_LUKUSARAKKEET,
        )
    if omistukset_df is not None:
        with st.expander("Omistukset – kaikki tiedot"):
            _nayta_taulukko(
                omistukset_df, None, "", column_config=_OMISTUSTEN_LUKUSARAKKEET
            )

    if klik_tarkistus or klik_normaali:
        ajotyyppi = "tarkistus" if klik_tarkistus else "normaali"
        st.session_state["ajo_kaynnissa"] = True
        paluukoodi = None
        try:
            paluukoodi = _aja_orkestroija(ajotyyppi, loki_paikka)
        except Exception as virhe:
            # Esim. Popen heittaa jos venv puuttuu - virhe nakyy, sivu ei kaadu.
            loki_paikka.exception(virhe)
        finally:
            # Muuten poikkeus jattaisi napit pysyvasti pois kaytosta.
            st.session_state["ajo_kaynnissa"] = False

        # Paluukoodit 2 ja 3 ovat kieltaytymisia, eivat kaatumisia, joten ne
        # naytetaan neutraalisti. tila_paikka on loki_paikan alla, jottei loki
        # katoa kun tila kirjoitetaan.
        if paluukoodi == 2:
            tila_paikka.info(
                "Markkinadata ei ollut vielä valmis - mitään ei kirjattu. "
                "Yritä uudestaan aamulla."
            )
        elif paluukoodi == 3:
            tila_paikka.info(
                "Toinen ajo on jo käynnissä (esim. ajastettu ajo) - mitään ei "
                "kirjattu. Odota, että se valmistuu, ja yritä sitten uudelleen."
            )
        elif paluukoodi is not None and paluukoodi != 0:
            tila_paikka.error(
                f"Ajo epäonnistui (paluukoodi {paluukoodi}). Katso loki ylla."
            )

        # Rerun vain onnistuneen ajon jalkeen: se pyyhkisi juuri piirretyn
        # lokin ja tilailmoituksen, jotka epaonnistumisen/kieltaytymisen
        # jalkeen pitaa jaada nakyviin.
        if paluukoodi == 0:
            st.rerun()

else:
    # --- Sivu 2: valitun ajon agentit, parhaat pisteet ja tapahtumat ---
    ajot, virhe_ajot = _turvallinen_haku(tietokanta.get_recent_runs, limit=20)
    valittu_ajo = None
    with yla_keski:
        if virhe_ajot:
            st.info(virhe_ajot)
        elif not ajot:
            st.caption("Ei ajoja vielä.")
        else:
            valittu_ajo = st.selectbox(
                "Valitse ajo",
                options=ajot,
                format_func=lambda ajo: (
                    f"{ajo['run_id']} | {ajo['run_type']} | {ajo['started_at']} | "
                    f"{ajo['status']}"
                ),
            )

    tarkistusajo = valittu_ajo is not None and valittu_ajo["run_type"] == "tarkistus"
    ehdokkaat = pisteytykset = ohitukset = paatokset = None
    virhe_ehdokkaat = virhe_pisteytykset = virhe_ohitukset = virhe_paatokset = None
    if valittu_ajo is not None:
        run_id = valittu_ajo["run_id"]
        ehdokkaat, virhe_ehdokkaat = _turvallinen_haku(
            tietokanta.get_candidates, run_id, advanced_only=False
        )
        pisteytykset, virhe_pisteytykset = _turvallinen_haku(
            tietokanta.get_scores, run_id
        )
        ohitukset, virhe_ohitukset = _turvallinen_haku(tietokanta.get_skips, run_id)
        paatokset, virhe_paatokset = _turvallinen_haku(tietokanta.get_decisions, run_id)

    ehdokas_df = _ehdokastaulukko(ehdokkaat, tarkistusajo) if ehdokkaat else None
    pisteytys_df = _pisteytystaulukko(pisteytykset) if pisteytykset else None
    ohitus_df = _ohitustaulukko(ohitukset) if ohitukset else None
    paatos_df = _paatostaulukko(paatokset) if paatokset else None
    a1_otsikko = (
        "Agentti 1 – tarkistettavat positiot"
        if tarkistusajo
        else "Agentti 1 – ehdokkaat"
    )
    a1_tyhja = (
        "Ei tarkistettavia positioita tällä ajolla."
        if tarkistusajo
        else "Ei ehdokkaita tällä ajolla."
    )
    a1_tiivis = _TIIVIIT_SARAKKEET["tarkistettavat" if tarkistusajo else "ehdokkaat"]

    parhaat, virhe_parhaat = _turvallinen_haku(
        tietokanta.get_latest_scores, days=30, limit=10
    )
    parhaat_df = None
    parhaat_teksti = ""
    if parhaat:
        kiellot, virhe_kiellot = _turvallinen_haku(
            tietokanta.get_cooldown_symbols, REPURCHASE_COOLDOWN_DAYS, date.today()
        )
        kateinen_nyt, virhe_kateinen_nyt = _turvallinen_haku(tietokanta.get_cash)
        parhaat_df = _parhaat_pisteet_taulukko(
            parhaat,
            None if virhe_kiellot else kiellot,
            None if virhe_kateinen_nyt else kateinen_nyt,
            omistetut=omistetut_symbolit,
            ostoraja=RR_THRESHOLD,
            max_positioita=MAX_POSITIONS,
            positiokoko=POSITION_SIZE,
        )
        positiokoko = f"{POSITION_SIZE:,}".replace(",", " ")
        kateisteksti = (
            ""
            if kateinen_nyt is None
            else " (nyt " + f"{kateinen_nyt:,.2f}".replace(",", " ") + " USD)"
        )
        parhaat_teksti = (
            "Jokaisen osakkeen viimeisin pisteytys 30 päivän ajalta. Ostoraja on "
            f"{RR_THRESHOLD:g} pistettä, ja osto vaatii {positiokoko} USD "
            f"käteistä{kateisteksti}. Lopullinen päätös tehdään normaaliajossa."
        )

    tapahtumat, virhe_tapahtumat = _turvallinen_haku(tietokanta.get_transactions)
    tapahtumat = tapahtumat or []

    # Pisimmat rivit (Tila ja tapahtumat) saavat hieman leveamman paneelin.
    sarakkeet = st.columns([0.95, 1.0, 0.75, 1.3, 1.3])

    with sarakkeet[0], st.container(border=True, height=PANEELIN_KORKEUS):
        st.markdown(f"**{a1_otsikko}**")
        _nayta_taulukko(ehdokas_df, virhe_ehdokkaat, a1_tyhja, a1_tiivis)

    with sarakkeet[1], st.container(border=True, height=PANEELIN_KORKEUS):
        st.markdown("**Agentti 2 – pisteytykset**")
        _nayta_taulukko(
            pisteytys_df,
            virhe_pisteytykset,
            "Ei pisteytyksiä tällä ajolla.",
            _TIIVIIT_SARAKKEET["pisteytykset"],
            _RR_PISTEET_SARAKE,
        )
        # Osio nakyy vain, kun ajo ohitti symboleja: tyhja otsikko olisi kohinaa.
        if virhe_ohitukset:
            st.info(virhe_ohitukset)
        elif ohitus_df is not None:
            st.markdown("**Ohitetut**")
            _nayta_taulukko(ohitus_df, None, "", _TIIVIIT_SARAKKEET["ohitetut"])

    with sarakkeet[2], st.container(border=True, height=PANEELIN_KORKEUS):
        st.markdown("**Agentti 3 – päätökset**")
        _nayta_taulukko(
            paatos_df,
            virhe_paatokset,
            "Ei päätöksiä tällä ajolla.",
            _TIIVIIT_SARAKKEET["paatokset"],
        )

    with sarakkeet[3], st.container(border=True, height=PANEELIN_KORKEUS):
        st.markdown("**Parhaat pisteet nyt**")
        _nayta_taulukko(
            parhaat_df,
            virhe_parhaat,
            "Ei pisteytyksiä viimeisen 30 päivän ajalta.",
            _TIIVIIT_SARAKKEET["parhaat"],
            _TIIVIS_PISTESARAKE,
        )
        if parhaat_df is not None:
            st.caption(parhaat_teksti)

    with sarakkeet[4], st.container(border=True, height=PANEELIN_KORKEUS):
        st.markdown("**Tapahtumat**")
        if virhe_tapahtumat:
            st.info(virhe_tapahtumat)
            tapahtumataulukko = None
        else:
            valittu_kuukausi = st.selectbox(
                "Kuukausi",
                options=_kuukaudet(tapahtumat, date.today()),
                format_func=_kuukauden_nimi,
                key="tapahtumat_kuukausi",
            )
            tapahtumataulukko = _tapahtumataulukko(tapahtumat, valittu_kuukausi)
            if not tapahtumataulukko.empty:
                st.caption(_kuukauden_yhteenveto(tapahtumat, valittu_kuukausi))
            # Kapeaan paneeliin paiva ja kuukausi, koko aika on koko taulukossa.
            tiivis_tapahtumat = tapahtumataulukko.assign(
                Aika=tapahtumataulukko["Aika"].map(_lyhyt_paiva)
            )
            _nayta_taulukko(
                tiivis_tapahtumat,
                None,
                "Ei osto- tai myyntitapahtumia tässä kuussa.",
                _TIIVIIT_SARAKKEET["tapahtumat"],
                _TAPAHTUMIEN_LUKUSARAKKEET,
            )

    with st.expander("Näytä kaikki tiedot"):
        a1_valilehti, a2_valilehti, a3_valilehti, pp_valilehti, tap_valilehti = st.tabs(
            ["Agentti 1", "Agentti 2", "Agentti 3", "Parhaat pisteet", "Tapahtumat"]
        )
        with a1_valilehti:
            _nayta_taulukko(ehdokas_df, virhe_ehdokkaat, a1_tyhja)
        with a2_valilehti:
            _nayta_taulukko(
                pisteytys_df,
                virhe_pisteytykset,
                "Ei pisteytyksiä tällä ajolla.",
                column_config=_RR_PISTEET_SARAKE,
            )
            if ohitus_df is not None:
                st.markdown("**Ohitetut**")
                _nayta_taulukko(ohitus_df, None, "")
        with a3_valilehti:
            _nayta_taulukko(paatos_df, virhe_paatokset, "Ei päätöksiä tällä ajolla.")
        with pp_valilehti:
            _nayta_taulukko(
                parhaat_df,
                virhe_parhaat,
                "Ei pisteytyksiä viimeisen 30 päivän ajalta.",
                column_config=_RR_PISTEET_SARAKE,
            )
            if parhaat_df is not None:
                st.caption(parhaat_teksti)
        with tap_valilehti:
            _nayta_taulukko(
                tapahtumataulukko,
                virhe_tapahtumat,
                "Ei osto- tai myyntitapahtumia tässä kuussa.",
                column_config=_TAPAHTUMIEN_LUKUSARAKKEET,
            )
