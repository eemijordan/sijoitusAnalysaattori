"""Agentti 3: päättää kunkin pisteytyksen perusteella osto, pito vai myynti."""

from datetime import date

from core import loki, tietokanta
from core.asetukset import (
    EMA_FAST_PERIOD,
    EMA_SLOW_PERIOD,
    INITIAL_CAPITAL,
    MAX_BUYS_PER_RUN,
    MAX_POSITIONS,
    MAX_PRICE_DRIFT,
    PORTFOLIO_STOP_LEVEL,
    POSITION_SIZE,
    REPURCHASE_COOLDOWN_DAYS,
    RR_THRESHOLD,
)

_loki = loki.get_logger(__name__)

# Ehdon 8 perustelu. _run_normal() tunnistaa ostorajan osuman tasta.
_BUY_LIMIT_REASON = f"MAX_BUYS_PER_RUN {MAX_BUYS_PER_RUN} taynna tassa ajossa"


def _check_cooldown_bypass(score: dict, cooldown: dict) -> tuple[bool, str]:
    """Päättää, ohittaako nousutrendin paluu jäähyn.

    Palauttaa (ohitetaanko, perustelu). Jäähy ohitetaan, kun nopea EMA on nyt
    hitaan yläpuolella ja viimeisin risteys on myyntipäivänä tai sen jälkeen:
    trendi on myynnin jälkeen päättynyt ja alkanut uudelleen, joten kyse ei
    ole samasta vedosta. Myyntipäivä kelpaa, koska ajot tehdään ennen New
    Yorkin avautumista. Puuttuva EMA-data ei ohita jäähyä.
    """
    until = cooldown["until"]
    sold_on = cooldown["sold_on"]
    ema_fast = score.get("ema_fast")
    ema_slow = score.get("ema_slow")
    ema_cross_date = score.get("ema_cross_date")

    if ema_fast is None or ema_slow is None:
        return False, f"jaahylla {until} asti; EMA-dataa ei ole"
    if ema_fast < ema_slow:
        return (
            False,
            f"jaahylla {until} asti; EMA{EMA_FAST_PERIOD} yha "
            f"EMA{EMA_SLOW_PERIOD}:n alapuolella",
        )
    if ema_cross_date is None:
        # Nopea EMA on ollut hitaan ylapuolella koko havaitun historian ajan,
        # joten trendi ei ole paattynyt ja alkanut uudelleen myynnin jalkeen.
        return (
            False,
            f"jaahylla {until} asti; EMA-risteysta ei havaittu historiassa, "
            f"ei nayttoa trendin paluusta myynnin ({sold_on}) jalkeen",
        )
    if ema_cross_date < sold_on:
        return (
            False,
            f"jaahylla {until} asti; viimeisin risteys {ema_cross_date} "
            f"ennen myyntia ({sold_on})",
        )
    return (
        True,
        f"jaahy ohitettu: EMA{EMA_FAST_PERIOD} nousi EMA{EMA_SLOW_PERIOD}:n "
        f"yli {ema_cross_date}, myynnin ({sold_on}) jalkeen",
    )


def decide_buy(score: dict, candidate: dict | None, state: dict) -> tuple[str, str]:
    """Soveltaa 8 ostoehtoa järjestyksessä ja palauttaa (päätös, perustelu).

    Päätös on 'osta' tai 'hylatty'. Ensimmäinen läpäisemätön ehto ratkaisee.
    Kerrokset: kelpoisuus, laatu ja kapasiteetti. Laatu tarkistetaan ennen
    kapasiteettia, jotta täydessä salkussa perustelu erottaa huonon ehdokkaan
    hyvästä, jolle ei ollut tilaa. MAX_BUYS_PER_RUN on viimeisenä: kun se
    laukeaa, ehdokas olisi muuten ostettu.
    """
    symbol = score.get("symbol")
    price = score.get("price")

    # --- Kelpoisuus: saako tätä symbolia edes harkita? ---

    # 1. hinta puuttuu tai on virheellinen - ilman sita osakemaaraa ei voi
    # laskea eika ehtoa 5 tarkistaa.
    if price is None or price <= 0:
        return (
            "hylatty",
            f"hinta puuttuu tai on virheellinen ({price!r}), "
            f"ehtoa 5 ei voida tarkistaa",
        )

    # 2. duplikaatti.
    if symbol in state["active_symbols"]:
        return "hylatty", f"{symbol} on jo aktiivinen positio (duplikaatti)"

    # 3. jaahy (ks. _check_cooldown_bypass). Ohitus poistaa vain taman
    # esteen; muut ehdot patevat normaalisti.
    cooldown_text = None
    cooldown = state["cooldowns"].get(symbol)
    if cooldown is not None:
        bypassed, cooldown_text = _check_cooldown_bypass(score, cooldown)
        if not bypassed:
            return "hylatty", cooldown_text

    # --- Laatu: onko tämä hyvä ehdokas? ---

    # 4. RR-kynnys.
    rr = score.get("risk_reward_score")
    if rr is None or rr < RR_THRESHOLD:
        return "hylatty", f"risk_reward_pisteet {rr} < RR_THRESHOLD {RR_THRESHOLD}"

    # 5. hinta ei saa olla karannut liian kauas viiteostohinnasta. Jos
    # viiteostohintaa ei ole, ehto ohitetaan (ei hylata) ja se nakyy
    # perustelussa.
    reference_price = candidate.get("reference_price") if candidate else None
    price_condition_text = "viiteostohinta puuttuu, ehto 5 ohitettu"
    if reference_price is not None:
        deviation = (price - reference_price) / reference_price
        deviation_pct = deviation * 100
        limit_pct = MAX_PRICE_DRIFT * 100
        if deviation > 0:
            price_condition_text = (
                f"hinta {price:.2f} on {deviation_pct:.1f} % yli viiteostohinnan "
                f"{reference_price:.2f} (raja {limit_pct:.1f} %)"
            )
        else:
            price_condition_text = (
                f"hinta {price:.2f} on {abs(deviation_pct):.1f} % alle "
                f"viiteostohinnan {reference_price:.2f} (raja {limit_pct:.1f} %)"
            )
        if abs(deviation) > MAX_PRICE_DRIFT:
            return "hylatty", price_condition_text

    # --- Kapasiteetti: mahtuuko tämä salkkuun juuri nyt? ---

    # 6. kapasiteetti.
    if state["active_count"] >= MAX_POSITIONS:
        return (
            "hylatty",
            f"aktiivisia positioita {state['active_count']} "
            f">= MAX_POSITIONS {MAX_POSITIONS}",
        )

    # 7. kateinen.
    if state["cash"] < POSITION_SIZE:
        return (
            "hylatty",
            f"kateinen {state['cash']:.2f} < POSITION_SIZE {POSITION_SIZE}",
        )

    # 8. ostoraja per ajo. Vain onnistunut osto kuluttaa kiintiota.
    if state["buys_this_run"] >= MAX_BUYS_PER_RUN:
        return "hylatty", _BUY_LIMIT_REASON

    rationale = (
        f"risk_reward_pisteet {rr} >= RR_THRESHOLD {RR_THRESHOLD}; "
        f"{price_condition_text}; "
        f"tilaa {state['active_count']}/{MAX_POSITIONS} positiota, "
        f"kateista {state['cash']:.2f} USD"
    )
    # Takaisinostot pitaa pystya erottamaan tavallisista ostoista jalkikateen.
    if cooldown_text is not None:
        rationale += f"; {cooldown_text}"
    return "osta", rationale


def decide_hold_or_sell(position: dict, score: dict | None) -> tuple[str, str]:
    """Soveltaa pito/myynti-ehdot järjestyksessä ja palauttaa (päätös, perustelu).

    Päätös on 'pida' tai 'myy'. Ensimmäinen täyttyvä ehto ratkaisee:

    1. ei tuoretta pisteytystä tai hintaa -> pidä.
    2. stop-loss osui -> myy.
    3. trendi päättyi (EMA_FAST_PERIODin EMA laski EMA_SLOW_PERIODin EMA:n
       alle ostopäivänä tai sen jälkeen) -> myy.
    4. muuten -> pidä.

    Ei tavoitehintaa eikä pisterajaa: kiinteä tavoite katkaisisi nousun
    kesken, ja ostohetken laatupisteet putoavat juuri vahvassa nousussa
    (venynyt asema, korkea RSI). Huono ostohetki ei ole hyvä myyntihetki.
    """
    price = score.get("price") if score else None

    # 1. ei koskaan myyda puuttuvan datan perusteella: verkkovirhe voi
    # pudottaa symbolin ajosta ilman etta itse positiossa on vikaa.
    if score is None:
        return (
            "pida",
            "pisteytysta ei ole talta ajolta, ei myyda puuttuvan datan perusteella",
        )
    if price is None or price <= 0:
        return (
            "pida",
            f"hinta puuttuu tai on virheellinen ({price!r}), "
            f"ei myyda puuttuvan datan perusteella",
        )

    # 2. stop-loss.
    stop_loss = position.get("stop_loss")
    if stop_loss is not None and price <= stop_loss:
        return "myy", f"stop-loss osui: hinta {price:.2f} <= stop {stop_loss:.2f}"

    # 3. trendi paattyi: nopea EMA on hitaan alla, ja risteys tapahtui
    # ostopaivana tai sen jalkeen. Muuten positio, joka ostettiin EMA:n
    # ollessa jo alla, myytaisiin heti seuraavassa tarkistuksessa. Saanto
    # katsoo tilaa eika tapahtumaa, koska joka paiva ei ole ajoa.
    # buy_date on aikaleima, joten vertaillaan vain paivamaaraosuutta.
    ema_fast = score.get("ema_fast")
    ema_slow = score.get("ema_slow")

    if ema_fast is None or ema_slow is None:
        return (
            "pida",
            f"EMA-dataa ei ole (historiaa alle {EMA_SLOW_PERIOD} paivaa), "
            f"vain stop suojaa",
        )

    ema_cross_date = score.get("ema_cross_date")
    buy_date = position.get("buy_date")
    buy_date_only = buy_date[:10] if buy_date else None

    if (
        ema_fast < ema_slow
        and ema_cross_date is not None
        and buy_date_only is not None
        and ema_cross_date >= buy_date_only
    ):
        return (
            "myy",
            f"trendi paattyi: EMA{EMA_FAST_PERIOD} {ema_fast:.2f} alitti "
            f"EMA{EMA_SLOW_PERIOD}:n {ema_slow:.2f} paivana {ema_cross_date}",
        )

    if ema_fast >= ema_slow:
        return (
            "pida",
            f"trendi jatkuu: EMA{EMA_FAST_PERIOD} {ema_fast:.2f} >= "
            f"EMA{EMA_SLOW_PERIOD} {ema_slow:.2f}",
        )

    return (
        "pida",
        f"EMA{EMA_FAST_PERIOD} alle EMA{EMA_SLOW_PERIOD}:n jo ostohetkella "
        f"({buy_date_only}), odotetaan nousua",
    )


def run(run_id: str, run_type: str, db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Ajaa osto- tai tarkistuslogiikan run_type:n mukaan."""
    if run_type == "tarkistus":
        return _run_review(run_id, run_type, db_path)
    return _run_normal(run_id, run_type, db_path)


def _run_review(run_id: str, run_type: str, db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Päättää jokaiselle avoimelle positiolle pito tai myynti.

    Jokaisesta positiosta syntyy tasan yksi päätösrivi, ja se kirjataan ennen
    kuin positions- tai portfolio-taulua kosketaan.

    Rajoitus: stop tarkistetaan vain päätöskurssia vastaan, ei päivän alinta.
    Stopin läpi kesken viikon käynyt ja toipunut osake jää pitoon, joten
    tappioita aliarvioidaan järjestelmällisesti.
    """
    positions = tietokanta.get_open_positions(db_path=db_path)
    if not positions:
        summary = "0 aktiivista positiota, 0 paatosta"
        _loki.info(f"Ajo {run_id} ({run_type}): {summary}")
        return summary

    scores_by_symbol = {
        score["symbol"]: score
        for score in tietokanta.get_scores(run_id, db_path=db_path)
    }

    sold = 0
    held = 0
    total_pnl = 0.0

    for position in positions:
        symbol = position["symbol"]
        score = scores_by_symbol.get(symbol)
        decision, rationale = decide_hold_or_sell(position, score)

        tietokanta.insert_decision(
            run_id=run_id,
            run_type=run_type,
            symbol=symbol,
            decision=decision,
            rationale=rationale,
            db_path=db_path,
        )

        if decision == "myy":
            closed = tietokanta.close_position(
                symbol=symbol,
                sell_price=score["price"],
                sell_run_id=run_id,
                db_path=db_path,
            )
            total_pnl += closed["pnl_usd"]
            sold += 1
        else:
            tietokanta.update_last_checked(symbol, db_path=db_path)
            held += 1

    summary = f"{len(positions)} positiota tarkistettu, {sold} myytya, {held} pidettya"
    _loki.info(f"Ajo {run_id} ({run_type}): {summary}")
    if sold:
        _loki.info(
            f"Ajo {run_id}: myytyjen yhteenlaskettu voitto/tappio {total_pnl:.2f} USD"
        )
    return summary


def _run_normal(run_id: str, run_type: str, db_path=tietokanta.DEFAULT_DB_PATH) -> str:
    """Pisteyttää ajon kandidaatit, tarkistaa salkun stop-tason ja tekee ostot.

    Käsittelee pisteytykset RR-järjestyksessä parhaasta huonoimpaan. Jokaisesta
    pisteytyksestä syntyy tasan yksi päätösrivi riippumatta lopputuloksesta.
    """
    scores = tietokanta.get_scores(run_id, db_path=db_path)
    if not scores:
        summary = "0 pisteytysta, 0 paatosta"
        _loki.info(f"Ajo {run_id} ({run_type}): {summary}")
        return summary

    candidate_rows = tietokanta.get_candidates(
        run_id, advanced_only=False, db_path=db_path
    )
    candidates: dict = {}
    for row in candidate_rows:
        if row["symbol"] not in candidates:
            candidates[row["symbol"]] = row

    open_positions = tietokanta.get_open_positions(db_path=db_path)
    cash = tietokanta.get_cash(db_path=db_path)

    # Salkkutason pysaytin huomioi vain toteutuneet tappiot (kateinen +
    # panokset), koska nykyhintoja ei ole saatavilla ilman API-kutsuja.
    realized_portfolio_value = cash + sum(p["stake_usd"] for p in open_positions)
    if realized_portfolio_value < PORTFOLIO_STOP_LEVEL * INITIAL_CAPITAL:
        rationale = (
            f"salkkutason pysaytin: toteutunut arvo "
            f"{realized_portfolio_value:.2f} USD < "
            f"PORTFOLIO_STOP_LEVEL {PORTFOLIO_STOP_LEVEL} * INITIAL_CAPITAL "
            f"{INITIAL_CAPITAL} = "
            f"{PORTFOLIO_STOP_LEVEL * INITIAL_CAPITAL:.2f} USD - ei osteta"
        )
        _loki.warning(f"Ajo {run_id}: {rationale}")

        for score in scores:
            tietokanta.insert_decision(
                run_id=run_id,
                run_type=run_type,
                symbol=score["symbol"],
                decision="hylatty",
                rationale=rationale,
                db_path=db_path,
            )

        summary = f"{len(scores)} paatosta, 0 ostoa (salkun stop-taso)"
        _loki.info(f"Ajo {run_id} ({run_type}): {summary}")
        return summary

    def _sort_key(score: dict):
        symbol = score["symbol"]
        candidate = candidates.get(symbol)
        if candidate is None or candidate.get("score") is None:
            candidate_score = -1
        else:
            candidate_score = candidate["score"]
        return (-score["risk_reward_score"], -candidate_score, symbol)

    sorted_scores = sorted(scores, key=_sort_key)

    cooldowns = tietokanta.get_cooldown_symbols(
        REPURCHASE_COOLDOWN_DAYS, date.today(), db_path=db_path
    )

    state = {
        "active_count": len(open_positions),
        "cash": cash,
        "active_symbols": {p["symbol"] for p in open_positions},
        "buys_this_run": 0,
        "cooldowns": cooldowns,
    }

    purchases = 0
    rejected = 0
    missing_reference_price = 0
    buy_limit_hit = False

    for score in sorted_scores:
        symbol = score["symbol"]
        candidate = candidates.get(symbol)
        if candidate is None or candidate.get("reference_price") is None:
            missing_reference_price += 1

        decision, rationale = decide_buy(score, candidate, state)

        tietokanta.insert_decision(
            run_id=run_id,
            run_type=run_type,
            symbol=symbol,
            decision=decision,
            rationale=rationale,
            db_path=db_path,
        )

        if decision == "osta":
            tietokanta.open_position(
                symbol=symbol,
                buy_price=score["price"],
                stake_usd=POSITION_SIZE,
                buy_run_id=run_id,
                stop_loss=score["stop_loss"],
                target_price=score["target_price"],
                db_path=db_path,
            )
            state["active_count"] += 1
            state["cash"] -= POSITION_SIZE
            state["active_symbols"].add(symbol)
            state["buys_this_run"] += 1
            purchases += 1
        else:
            if rationale == _BUY_LIMIT_REASON:
                buy_limit_hit = True
            rejected += 1

    summary = (
        f"{len(sorted_scores)} paatosta, {purchases} ostoa, "
        f"{rejected} hylattya, {missing_reference_price} ilman viiteostohintaa"
    )
    if buy_limit_hit:
        summary += f", MAX_BUYS_PER_RUN {MAX_BUYS_PER_RUN} esti lisaostoja"
    _loki.info(f"Ajo {run_id} ({run_type}): {summary}")
    return summary
