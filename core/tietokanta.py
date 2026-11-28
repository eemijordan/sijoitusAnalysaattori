"""SQLite-skeema ja CRUD-funktiot - agenttien yhteinen rajapinta."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from core.asetukset import INITIAL_CAPITAL
from core.loki import mask_secrets

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "sijoitusanalysaattori.db"
# Kirjoita-kerran-arkisto, jota ei koskaan siivota. Agentti 1 kayttaa samaa
# polkua raakavastauksille, jotta molemmat kirjoittavat samaan <run_id>-kansioon.
ARKISTO_DIR = DATA_DIR / "arkisto"

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolio (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_capital REAL NOT NULL,
    cash REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trend_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    run_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT,
    score REAL,
    reason_is_valid INTEGER,
    reason_note TEXT,
    reference_price REAL,
    rank INTEGER,
    advanced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS technical_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    run_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    risk_reward_score REAL NOT NULL,
    price REAL,
    indicators_json TEXT,
    rationale TEXT,
    stop_loss REAL,
    stop_source TEXT,
    target_price REAL,
    rr_ratio REAL,
    ema_fast REAL,
    ema_slow REAL,
    ema_cross_date TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    run_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('osta', 'pida', 'myy', 'hylatty')),
    rationale TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('aktiivinen', 'suljettu')),
    buy_price REAL NOT NULL,
    quantity REAL NOT NULL,
    stake_usd REAL NOT NULL,
    stop_loss REAL,
    target_price REAL,
    buy_date TEXT NOT NULL,
    buy_run_id TEXT NOT NULL,
    sell_price REAL,
    sell_date TEXT,
    sell_run_id TEXT,
    pnl_usd REAL,
    pnl_pct REAL,
    last_checked TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_open_symbol
ON positions(symbol) WHERE status = 'aktiivinen';

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('kesken', 'valmis', 'keskeytyi')),
    error TEXT,
    settings_json TEXT NOT NULL,
    model_version TEXT NOT NULL,
    git_commit TEXT
);

CREATE TABLE IF NOT EXISTS market_reference (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    price REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    cash REAL NOT NULL,
    positions_value REAL NOT NULL,
    total_value REAL NOT NULL,
    benchmark_symbol TEXT,
    benchmark_price REAL,
    holdings_return_pct REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skipped_symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    stage TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def open_connection(db_path=DEFAULT_DB_PATH):
    """Avaa SQLite-yhteyden ja luo väliin jäävät hakemistot tarvittaessa."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def _connect(db_path):
    """Avaa yhteyden yhtenä transaktiona ja sulkee sen aina.

    Onnistuessa muutokset commitoidaan, poikkeuksessa ne perutaan.
    """
    connection = open_connection(db_path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _query_all(db_path, sql: str, params=()) -> list[dict]:
    with _connect(db_path) as connection:
        return [dict(row) for row in connection.execute(sql, params)]


def _query_one(db_path, sql: str, params=()) -> dict | None:
    with _connect(db_path) as connection:
        row = connection.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _insert(connection, table: str, values: dict) -> int:
    """Lisää rivin ja palauttaa sen id:n. Taulu ja sarakkeet tulevat koodista."""
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    return cursor.lastrowid


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_cash(connection) -> float:
    row = connection.execute("SELECT cash FROM portfolio WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("portfolio-taulu on tyhjä - aja init_database() ensin")
    return row["cash"]


def _write_cash(connection, balance: float, now: str) -> None:
    connection.execute(
        "UPDATE portfolio SET cash = ?, updated_at = ? WHERE id = 1", (balance, now)
    )


def _schema_columns() -> dict[str, list[sqlite3.Row]]:
    """Palauttaa skeeman taulut ja sarakkeet suoraan SQLiteltä luettuna.

    SCHEMA ajetaan muistinvaraiseen kantaan ja tulos luetaan PRAGMA:lla,
    jotta jäsentäminen ei ole kiinni merkkijonon muotoilusta kuten regexillä.
    """
    temp = sqlite3.connect(":memory:")
    temp.row_factory = sqlite3.Row
    try:
        temp.executescript(SCHEMA)
        tables = [
            row["name"]
            for row in temp.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {
            table: list(temp.execute(f"PRAGMA table_info({table})")) for table in tables
        }
    finally:
        temp.close()


def _migrate_missing_columns(connection) -> list[str]:
    """Lisää kantaan sarakkeet jotka ovat skeemassa mutta puuttuvat taulusta.

    Palauttaa lisättyjen sarakkeiden nimet muodossa "taulu.sarake". Ei
    koskaan poista mitään. CREATE TABLE IF NOT EXISTS ei lisää saraketta
    olemassa olevaan tauluun, joten ilman tätä tuotantokanta erkanisi
    skeemasta hiljaa - testit luovat aina tyhjän kannan eivätkä näkisi eroa.

    NOT NULL ilman oletusarvoa tai PRIMARY KEY -sarake nostaa RuntimeErrorin,
    koska SQLite ei osaa lisätä sellaista. PRAGMA ei näe CHECK- eikä
    UNIQUE-ehtoja: sellainen sarake lisättäisiin ilman ehtoa, joten ne
    vaativat käsin kirjoitetun migraation.
    """
    added: list[str] = []
    for table, schema_columns in _schema_columns().items():
        existing = {
            row["name"]: row
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        for column in schema_columns:
            name = column["name"]
            if name in existing:
                continue

            if column["pk"] or (column["notnull"] and column["dflt_value"] is None):
                kind = "PRIMARY KEY" if column["pk"] else "NOT NULL ilman oletusarvoa"
                raise RuntimeError(
                    f"sarake {table}.{name} on {kind} eika sita voi lisata "
                    f"ALTER TABLE:lla olemassa olevaan tauluun - lisaa "
                    f"DEFAULT tai kirjoita migraatio kasin"
                )

            ddl = f"ALTER TABLE {table} ADD COLUMN {name} {column['type'] or 'TEXT'}"
            if column["dflt_value"] is not None:
                ddl += f" DEFAULT {column['dflt_value']}"
            if column["notnull"]:
                ddl += " NOT NULL"
            connection.execute(ddl)
            added.append(f"{table}.{name}")

    return added


def init_database(db_path=DEFAULT_DB_PATH) -> list[str]:
    """Luo skeeman jos puuttuu, migratoi puuttuvat sarakkeet ja alustaa portfolio-rivin.

    Turvallinen ajaa useaan kertaan. Palauttaa lisättyjen sarakkeiden listan;
    tämä moduuli ei lokita, joten kutsuja lokittaa sen.
    """
    with _connect(db_path) as connection:
        connection.executescript(SCHEMA)
        added_columns = _migrate_missing_columns(connection)

        row_count = connection.execute("SELECT COUNT(*) FROM portfolio").fetchone()[0]
        if row_count == 0:
            _insert(
                connection,
                "portfolio",
                {
                    "id": 1,
                    "initial_capital": INITIAL_CAPITAL,
                    "cash": INITIAL_CAPITAL,
                    "currency": "USD",
                    "updated_at": _now(),
                },
            )
    return added_columns


def new_run_id() -> str:
    """Muodostaa aikaleimapohjaisen ajo-id:n."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def get_cash(db_path=DEFAULT_DB_PATH) -> float:
    """Palauttaa portfolion käteissaldon."""
    with _connect(db_path) as connection:
        return _read_cash(connection)


def adjust_cash(delta: float, db_path=DEFAULT_DB_PATH) -> float:
    """Muuttaa käteissaldoa delta:lla ja palauttaa uuden saldon.

    Nostaa ValueErrorin jos saldo menisi negatiiviseksi.
    """
    with _connect(db_path) as connection:
        cash = _read_cash(connection)
        new_balance = cash + delta
        if new_balance < 0:
            raise ValueError(
                f"cash menisi negatiiviseksi: {cash} + {delta} = {new_balance}"
            )
        _write_cash(connection, new_balance, _now())
    return new_balance


def get_open_positions(db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa kaikki tilassa 'aktiivinen' olevat positiot."""
    return _query_all(db_path, "SELECT * FROM positions WHERE status = 'aktiivinen'")


def has_open_position(symbol: str, db_path=DEFAULT_DB_PATH) -> bool:
    """Kertoo onko symbolilla jo aktiivinen positio."""
    row = _query_one(
        db_path,
        "SELECT 1 FROM positions WHERE symbol = ? AND status = 'aktiivinen' LIMIT 1",
        (symbol,),
    )
    return row is not None


def get_cooldown_symbols(
    cooldown_days: int, today: date, db_path=DEFAULT_DB_PATH
) -> dict[str, dict[str, str]]:
    """Palauttaa symbolit joiden uudelleenoston jaahy on yha voimassa.

    Avaimena symboli, arvona ``{"until": jaahyn paattymispaiva, "sold_on":
    myyntipaiva}`` ISO-muodossa. Myyntipaivaa ei johdeta paattymispaivasta,
    jottei se rikkoudu hiljaa jos jaahyn laskentaa muutetaan. Vain symbolin
    viimeisin sell_date ratkaisee.
    """
    rows = _query_all(
        db_path,
        """
        SELECT symbol, MAX(sell_date) AS viimeisin_myynti
        FROM positions
        WHERE sell_date IS NOT NULL
        GROUP BY symbol
        """,
    )

    cooldowns: dict[str, dict[str, str]] = {}
    for row in rows:
        sell_date = date.fromisoformat(row["viimeisin_myynti"][:10])
        cooldown_until = sell_date + timedelta(days=cooldown_days)
        if cooldown_until > today:
            cooldowns[row["symbol"]] = {
                "until": cooldown_until.isoformat(),
                "sold_on": sell_date.isoformat(),
            }
    return cooldowns


def insert_candidate(
    run_id: str,
    run_type: str,
    symbol: str,
    source: str,
    reason: str | None = None,
    score: float | None = None,
    reference_price: float | None = None,
    rank: int | None = None,
    advanced: int = 0,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Lisää rivin trend_candidates-tauluun ja palauttaa sen id:n.

    Sarakkeet reason_is_valid ja reason_note jäävät tyhjiksi: niitä ei täytetä.
    """
    with _connect(db_path) as connection:
        return _insert(
            connection,
            "trend_candidates",
            {
                "run_id": run_id,
                "run_type": run_type,
                "symbol": symbol,
                "source": source,
                "reason": reason,
                "score": score,
                "reference_price": reference_price,
                "rank": rank,
                "advanced": int(advanced),
                "created_at": _now(),
            },
        )


def get_candidates(
    run_id: str, advanced_only: bool = True, db_path=DEFAULT_DB_PATH
) -> list[dict]:
    """Palauttaa ajon ehdokkaat, oletuksena vain jatkoon menneet (advanced=1)."""
    query = "SELECT * FROM trend_candidates WHERE run_id = ?"
    if advanced_only:
        query += " AND advanced = 1"
    return _query_all(db_path, query + " ORDER BY id", (run_id,))


# stop_source-sarakkeella ei ole CHECK-ehtoa, koska _migrate_missing_columns()
# lisaisi sarakkeen tuotantokantaan ilman ehtoa - arvot validoidaan siis tassa.
_VALID_STOP_SOURCES = {"viikkopohja", "paivapohja", "katto"}


def insert_score(
    run_id: str,
    run_type: str,
    symbol: str,
    risk_reward_score: float,
    price: float | None = None,
    indicators_json: str | None = None,
    rationale: str | None = None,
    stop_loss: float | None = None,
    stop_source: str | None = None,
    target_price: float | None = None,
    rr_ratio: float | None = None,
    ema_fast: float | None = None,
    ema_slow: float | None = None,
    ema_cross_date: str | None = None,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Lisää rivin technical_scores-tauluun ja palauttaa sen id:n.

    Nostaa ValueErrorin jos stop_source ei ole None eika mikaan
    _VALID_STOP_SOURCES-joukon arvoista.
    """
    if stop_source is not None and stop_source not in _VALID_STOP_SOURCES:
        raise ValueError(f"tuntematon stop_source: {stop_source!r}")

    with _connect(db_path) as connection:
        return _insert(
            connection,
            "technical_scores",
            {
                "run_id": run_id,
                "run_type": run_type,
                "symbol": symbol,
                "risk_reward_score": risk_reward_score,
                "price": price,
                "indicators_json": indicators_json,
                "rationale": rationale,
                "stop_loss": stop_loss,
                "stop_source": stop_source,
                "target_price": target_price,
                "rr_ratio": rr_ratio,
                "ema_fast": ema_fast,
                "ema_slow": ema_slow,
                "ema_cross_date": ema_cross_date,
                "created_at": _now(),
            },
        )


def get_latest_score_for_symbol(symbol: str, db_path=DEFAULT_DB_PATH) -> dict | None:
    """Palauttaa symbolin viimeisimman technical_scores-rivin (mika tahansa ajo).

    Agentti 4:n varahinta, kun symbolilla ei ole tuoretta pisteytysta.
    """
    return _query_one(
        db_path,
        "SELECT * FROM technical_scores WHERE symbol = ? ORDER BY id DESC LIMIT 1",
        (symbol,),
    )


def get_scores(run_id: str, db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa ajon kaikki tekniset pisteytykset."""
    return _query_all(
        db_path,
        "SELECT * FROM technical_scores WHERE run_id = ? ORDER BY id",
        (run_id,),
    )


def insert_decision(
    run_id: str,
    run_type: str,
    symbol: str,
    decision: str,
    rationale: str | None = None,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Lisää rivin decisions-tauluun ja palauttaa sen id:n."""
    with _connect(db_path) as connection:
        return _insert(
            connection,
            "decisions",
            {
                "run_id": run_id,
                "run_type": run_type,
                "symbol": symbol,
                "decision": decision,
                "rationale": rationale,
                "created_at": _now(),
            },
        )


def open_position(
    symbol: str,
    buy_price: float,
    stake_usd: float,
    buy_run_id: str,
    stop_loss: float | None = None,
    target_price: float | None = None,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Avaa uuden position ja vähentää sen hinnan käteisestä samassa transaktiossa.

    Nostaa ValueErrorin jos buy_price ei ole positiivinen tai käteinen menisi
    negatiiviseksi.
    """
    if buy_price <= 0:
        raise ValueError(f"buy_price on oltava positiivinen, saatiin {buy_price}")

    now = _now()
    with _connect(db_path) as connection:
        position_id = _insert(
            connection,
            "positions",
            {
                "symbol": symbol,
                "status": "aktiivinen",
                "buy_price": buy_price,
                "quantity": stake_usd / buy_price,
                "stake_usd": stake_usd,
                "stop_loss": stop_loss,
                "target_price": target_price,
                "buy_date": now,
                "buy_run_id": buy_run_id,
            },
        )

        cash = _read_cash(connection)
        new_balance = cash - stake_usd
        if new_balance < 0:
            raise ValueError(
                f"cash menisi negatiiviseksi: {cash} - {stake_usd} = {new_balance}"
            )
        _write_cash(connection, new_balance, now)
    return position_id


def close_position(
    symbol: str, sell_price: float, sell_run_id: str, db_path=DEFAULT_DB_PATH
) -> dict:
    """Sulkee symbolin aktiivisen position ja kasvattaa käteistä myyntitulolla.

    Yksi transaktio. Käteinen kasvaa myyntitulolla (quantity * sell_price),
    ei panoksella - voitto ja tappio syntyvät tästä erotuksesta. Nostaa
    ValueErrorin jos sell_price ei ole positiivinen tai aktiivista positiota
    ei ole. Palauttaa suljetun position rivin sanakirjana.
    """
    if sell_price <= 0:
        raise ValueError(f"sell_price on oltava positiivinen, saatiin {sell_price}")

    now = _now()
    with _connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM positions WHERE symbol = ? AND status = 'aktiivinen'",
            (symbol,),
        ).fetchone()
        if row is None:
            raise ValueError(f"{symbol}: ei aktiivista positiota suljettavaksi")

        proceeds = row["quantity"] * sell_price
        pnl_usd = proceeds - row["stake_usd"]
        pnl_pct = pnl_usd / row["stake_usd"] * 100

        connection.execute(
            """
            UPDATE positions
            SET status = 'suljettu', sell_price = ?, sell_date = ?,
                sell_run_id = ?, pnl_usd = ?, pnl_pct = ?, last_checked = ?
            WHERE id = ?
            """,
            (sell_price, now, sell_run_id, pnl_usd, pnl_pct, now, row["id"]),
        )
        _write_cash(connection, _read_cash(connection) + proceeds, now)

    return {
        **dict(row),
        "status": "suljettu",
        "sell_price": sell_price,
        "sell_date": now,
        "sell_run_id": sell_run_id,
        "pnl_usd": pnl_usd,
        "pnl_pct": pnl_pct,
        "last_checked": now,
    }


def update_last_checked(symbol: str, db_path=DEFAULT_DB_PATH) -> None:
    """Päivittää aktiivisen position last_checked-aikaleiman nykyhetkeen."""
    with _connect(db_path) as connection:
        connection.execute(
            "UPDATE positions SET last_checked = ? "
            "WHERE symbol = ? AND status = 'aktiivinen'",
            (_now(), symbol),
        )


def _write_run_metadata(run_id: str, db_path=DEFAULT_DB_PATH) -> None:
    """Kirjoittaa runs-rivin nykysisällön arkistoon (<run_id>/_ajo.json).

    Ilman tätä arkistokansio jäisi orvoksi jos kanta poistetaan. Rivi
    luetaan takaisin kannasta, jotta sisältö on aina sama kuin runs-taulussa.
    """
    row = get_run(run_id, db_path=db_path)
    archive_dir = ARKISTO_DIR / run_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    file_path = archive_dir / "_ajo.json"
    with open(file_path, "w", encoding="utf-8") as file_handle:
        json.dump(row, file_handle, indent=2)


def start_run(
    run_id: str,
    run_type: str,
    settings_json: str,
    model_version: str,
    git_commit: str | None = None,
    db_path=DEFAULT_DB_PATH,
) -> None:
    """Lisää runs-tauluun rivin tilassa 'kesken' ajon alkaessa.

    Kirjoittaa myös arkistoon metatiedoston (ks. _write_run_metadata).
    """
    with _connect(db_path) as connection:
        _insert(
            connection,
            "runs",
            {
                "run_id": run_id,
                "run_type": run_type,
                "started_at": _now(),
                "status": "kesken",
                "settings_json": settings_json,
                "model_version": model_version,
                "git_commit": git_commit,
            },
        )

    _write_run_metadata(run_id, db_path=db_path)


def finish_run(
    run_id: str,
    status: str,
    error: str | None = None,
    db_path=DEFAULT_DB_PATH,
) -> None:
    """Päivittää runs-rivin lopputilaan ('valmis' tai 'keskeytyi').

    Päivittää myös arkiston metatiedoston (ks. _write_run_metadata).
    Virheteksti peitetään (mask_secrets) ennen tallennusta: se päätyy
    _ajo.json:in kautta arkistoon, joka committataan julkiseen repoon.
    """
    with _connect(db_path) as connection:
        connection.execute(
            "UPDATE runs SET finished_at = ?, status = ?, error = ? WHERE run_id = ?",
            (_now(), status, mask_secrets(error), run_id),
        )

    _write_run_metadata(run_id, db_path=db_path)


def mark_stale_runs_interrupted(db_path=DEFAULT_DB_PATH) -> int:
    """Merkitsee päättymättä jääneet ajot keskeytyneiksi. Palauttaa määrän.

    Ajo jää tilaan 'kesken' jos prosessi katkeaa. Merkitsee kaikki
    'kesken'-ajot, joten kutsujan on pidettävä ajolukkoa ja ajettava tämä
    ennen start_run():ia.
    """
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE runs
            SET status = 'keskeytyi', finished_at = ?,
                error = 'ajo ei paattynyt (prosessi katkesi)'
            WHERE status = 'kesken'
            """,
            (_now(),),
        )
        return cursor.rowcount


def get_recent_runs(limit: int = 20, db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa viimeisimmat ajot uusin ensin.

    run_id on aikaleimapohjainen, joten merkkijonojarjestys riittaa.
    """
    return _query_all(
        db_path, "SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (limit,)
    )


def get_completed_run_types(day: str, db_path=DEFAULT_DB_PATH) -> set[str]:
    """Palauttaa ajotyypit joilla on 'valmis'-ajo annettuna päivänä.

    day on muotoa YYYY-MM-DD paikallista aikaa, kuten start_run() kirjaa
    started_at:n.
    """
    rows = _query_all(
        db_path,
        """
        SELECT DISTINCT run_type FROM runs
        WHERE status = 'valmis' AND substr(started_at, 1, 10) = ?
        """,
        (day,),
    )
    return {row["run_type"] for row in rows}


def get_last_completed_run(run_type: str, db_path=DEFAULT_DB_PATH) -> dict | None:
    """Palauttaa annetun ajotyypin viimeisimmän 'valmis'-ajon, tai None."""
    return _query_one(
        db_path,
        """
        SELECT * FROM runs WHERE status = 'valmis' AND run_type = ?
        ORDER BY started_at DESC LIMIT 1
        """,
        (run_type,),
    )


def get_latest_scores(
    days: int = 30, limit: int = 10, db_path=DEFAULT_DB_PATH
) -> list[dict]:
    """Palauttaa symbolien viimeisimmät pisteytykset, parhaat ensin.

    Yksi rivi per symboli: sen uusin rivi viimeisen `days` vuorokauden ajalta,
    tasapisteissä uudempi ensin. Uusin eikä paras, koska vanha huippu näyttäisi
    ostokelpoiselta vaikka pisteet olisivat jo romahtaneet.
    """
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = _query_all(
        db_path,
        """
        SELECT * FROM technical_scores
        WHERE created_at >= ?
        ORDER BY created_at DESC, id DESC
        """,
        (cutoff,),
    )

    latest_by_symbol: dict[str, dict] = {}
    for row in rows:
        latest_by_symbol.setdefault(row["symbol"], row)

    ranked = sorted(
        latest_by_symbol.values(),
        key=lambda row: (row["risk_reward_score"], row["created_at"], row["id"]),
        reverse=True,
    )
    return ranked[:limit]


def get_transactions(db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa kaikki osto- ja myyntitapahtumat, uusin ensin.

    Avaimet: time, symbol, kind ("osto"/"myynti"), price, quantity,
    amount_usd (panos tai myyntitulo), pnl_usd, pnl_pct (ostossa None) ja
    rationale. Perustelu haetaan alikyselyllä eikä JOINilla, jotta puuttuva
    päätösrivi ei pudota tapahtumaa. Saman sekunnin tapahtumat järjestetään
    lajin ja symbolin mukaan, jotta järjestys on toistettava.
    """
    return _query_all(
        db_path,
        """
        SELECT p.buy_date AS time, p.symbol, 'osto' AS kind,
               p.buy_price AS price, p.quantity, p.stake_usd AS amount_usd,
               NULL AS pnl_usd, NULL AS pnl_pct,
               (SELECT d.rationale FROM decisions d
                WHERE d.run_id = p.buy_run_id AND d.symbol = p.symbol
                  AND d.decision = 'osta'
                ORDER BY d.id DESC LIMIT 1) AS rationale
        FROM positions p
        UNION ALL
        SELECT p.sell_date, p.symbol, 'myynti', p.sell_price, p.quantity,
               p.quantity * p.sell_price, p.pnl_usd, p.pnl_pct,
               (SELECT d.rationale FROM decisions d
                WHERE d.run_id = p.sell_run_id AND d.symbol = p.symbol
                  AND d.decision = 'myy'
                ORDER BY d.id DESC LIMIT 1)
        FROM positions p
        WHERE p.status = 'suljettu'
        ORDER BY time DESC, kind ASC, symbol ASC
        """,
    )


def run_exists(run_id: str, db_path=DEFAULT_DB_PATH) -> bool:
    """Kertoo, onko runs-taulussa jo rivi tällä run_id:llä."""
    return (
        _query_one(db_path, "SELECT 1 FROM runs WHERE run_id = ?", (run_id,))
        is not None
    )


def get_run(run_id: str, db_path=DEFAULT_DB_PATH) -> dict | None:
    """Palauttaa yhden runs-rivin, tai None jos run_id:tä ei löydy."""
    return _query_one(db_path, "SELECT * FROM runs WHERE run_id = ?", (run_id,))


def get_decisions(run_id: str, db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa ajon kaikki päätökset."""
    return _query_all(
        db_path, "SELECT * FROM decisions WHERE run_id = ? ORDER BY id", (run_id,)
    )


def insert_market_reference(
    run_id: str, symbol: str, price: float, db_path=DEFAULT_DB_PATH
) -> int:
    """Lisää rivin market_reference-tauluun ja palauttaa sen id:n."""
    with _connect(db_path) as connection:
        return _insert(
            connection,
            "market_reference",
            {"run_id": run_id, "symbol": symbol, "price": price, "created_at": _now()},
        )


def get_market_reference(
    run_id: str, symbol: str, db_path=DEFAULT_DB_PATH
) -> dict | None:
    """Palauttaa yhden ajon vertailukurssirivin, tai None jos sitä ei ole."""
    return _query_one(
        db_path,
        "SELECT * FROM market_reference WHERE run_id = ? AND symbol = ?",
        (run_id, symbol),
    )


def insert_snapshot(
    run_id: str,
    snapshot_date: str,
    cash: float,
    positions_value: float,
    total_value: float,
    benchmark_symbol: str | None = None,
    benchmark_price: float | None = None,
    holdings_return_pct: float | None = None,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Lisää rivin portfolio_snapshots-tauluun ja palauttaa sen id:n.

    benchmark_price on None jos vertailuhaku epaonnistui - salkun arvo
    tallennetaan silti. holdings_return_pct on None kun positioita ei ole,
    koska 0 nayttaisi valheellisesti tasaiselta tuotolta.
    """
    with _connect(db_path) as connection:
        return _insert(
            connection,
            "portfolio_snapshots",
            {
                "run_id": run_id,
                "snapshot_date": snapshot_date,
                "cash": cash,
                "positions_value": positions_value,
                "total_value": total_value,
                "benchmark_symbol": benchmark_symbol,
                "benchmark_price": benchmark_price,
                "holdings_return_pct": holdings_return_pct,
                "created_at": _now(),
            },
        )


def get_snapshots(db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa kaikki tilannekuvat aikajarjestyksessa (id:n mukaan)."""
    return _query_all(db_path, "SELECT * FROM portfolio_snapshots ORDER BY id")


def insert_skip(
    run_id: str,
    symbol: str,
    stage: str,
    reason: str,
    db_path=DEFAULT_DB_PATH,
) -> int:
    """Lisää rivin skipped_symbols-tauluun ja palauttaa sen id:n.

    Kirjaa miksi symboli putosi kasittelysta ennen pisteytysta - loki on
    katoavaa, kanta ei. reason peitetään (mask_secrets): verkkovirheen teksti
    voi sisältää API-avaimen URL:ssa.
    """
    with _connect(db_path) as connection:
        return _insert(
            connection,
            "skipped_symbols",
            {
                "run_id": run_id,
                "symbol": symbol,
                "stage": stage,
                "reason": mask_secrets(reason),
                "created_at": _now(),
            },
        )


def get_skips(run_id: str, db_path=DEFAULT_DB_PATH) -> list[dict]:
    """Palauttaa ajon kaikki ohitetut symbolit."""
    return _query_all(
        db_path, "SELECT * FROM skipped_symbols WHERE run_id = ? ORDER BY id", (run_id,)
    )
