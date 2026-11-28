"""Halpa ennakkotarkistus: onko edellisen paivan kurssidata jo lopullinen.

Oma moduulinsa, jotta orkestroija ja nakyma voivat kayttaa tata
importtaamatta yhtaan agenttia.
"""

from datetime import datetime, time

# Avautumisesta keskiyohon asti (myos porssin sulkeuduttua) uusin palkki on
# kuluvan paivan kesken oleva palkki, koska paiva ei vaihdu New Yorkissa
# ennen keskiyota.
MARKET_OPEN_ET = time(9, 30)


def is_data_ready(now_et: datetime) -> tuple[bool, str]:
    """Kertoo kellonajan perusteella onko edellisen päivän palkki jo lopullinen.

    Sama sääntö kuin Agentti 2:n is_bar_ready(), mutta ilman API-kutsua, jotta
    turha työ estyy ennen kuin mitään on tehty. Ei korvaa is_bar_ready():ta:
    tämä ei tunne pyhäpäiviä, is_bar_ready() katsoo oikeaa palkkia.
    """
    if now_et.weekday() >= 5:  # 5 = lauantai, 6 = sunnuntai
        return True, ""
    if now_et.time() < MARKET_OPEN_ET:
        return True, ""

    reason = (
        f"kuluva porssipaiva {now_et.date().isoformat()} on kesken "
        f"(New Yorkissa klo {now_et.strftime('%H:%M')}, porssi avautuu "
        f"{MARKET_OPEN_ET.strftime('%H:%M')}) - edellisen paivan paatoskurssi "
        f"ei ole viela viimeisin palkki"
    )
    return False, reason
