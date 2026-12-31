import json
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import DB_URL

logger = logging.getLogger(__name__)

connect_args = {"check_same_thread": False} if DB_URL.startswith("sqlite") else {}
engine = create_engine(DB_URL, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_default_armory(connection) -> int:
    result = connection.execute(
        text(
            "SELECT id FROM armories WHERE owner_id IS NULL ORDER BY id LIMIT 1"
        )
    ).scalar_one_or_none()
    if result is not None:
        return result

    now = datetime.utcnow()
    connection.execute(
        text(
            """
            INSERT INTO armories (name, owner_id, parent_id, created_at, updated_at)
            VALUES (:name, NULL, NULL, :created_at, :updated_at)
            """
        ),
        {
            "name": "Domyślna zbrojownia",
            "created_at": now,
            "updated_at": now,
        },
    )
    return connection.execute(
        text(
            "SELECT id FROM armories WHERE owner_id IS NULL ORDER BY id LIMIT 1"
        )
    ).scalar_one()


def _rebuild_weapons_table(connection, default_armory_id: int) -> None:
    from . import models

    logger.info("Migrating weapons table to support armories and inheritance")
    connection.execute(text("PRAGMA foreign_keys=OFF"))
    try:
        connection.execute(text("DROP TABLE IF EXISTS weapons_old"))
        connection.execute(text("ALTER TABLE weapons RENAME TO weapons_old"))
        models.Weapon.__table__.create(connection)
        connection.execute(
            text(
                """
                INSERT INTO weapons (
                    id, name, range, attacks, ap, tags, notes, cached_cost,
                    owner_id, parent_id, armory_id, army_id, created_at, updated_at
                )
                SELECT
                    id, name, range, attacks, ap, tags, notes, cached_cost,
                    owner_id, parent_id, :armory_id, army_id, created_at, updated_at
                FROM weapons_old
                """
            ),
            {"armory_id": default_armory_id},
        )
        connection.execute(text("DROP TABLE weapons_old"))
    finally:
        connection.execute(text("PRAGMA foreign_keys=ON"))


def _rebuild_armies_table(
    connection,
    default_armory_id: int,
    *,
    has_passive_rules: bool = False,
) -> None:
    from . import models

    logger.info("Migrating armies table to link armories")
    connection.execute(text("PRAGMA foreign_keys=OFF"))
    try:
        connection.execute(text("DROP TABLE IF EXISTS armies_old"))
        connection.execute(text("ALTER TABLE armies RENAME TO armies_old"))
        models.Army.__table__.create(connection)
        passive_rule_column = "passive_rules" if has_passive_rules else "NULL"
        connection.execute(
            text(
                f"""
                INSERT INTO armies (
                    id, name, parent_id, owner_id, ruleset_id, armory_id, passive_rules, created_at, updated_at
                )
                SELECT
                    id,
                    name,
                    parent_id,
                    owner_id,
                    ruleset_id,
                    :armory_id,
                    {passive_rule_column},
                    created_at,
                    updated_at
                FROM armies_old
                """
            ),
            {"armory_id": default_armory_id},
        )
        connection.execute(text("DROP TABLE armies_old"))
    finally:
        connection.execute(text("PRAGMA foreign_keys=ON"))


def _rebuild_unit_weapons_table(connection) -> None:
    from . import models

    logger.info(
        "Migrating unit_weapons table to include default counts, positions, and primary flags"
    )
    connection.execute(text("PRAGMA foreign_keys=OFF"))
    try:
        connection.execute(text("DROP TABLE IF EXISTS unit_weapons_old"))
        connection.execute(text("ALTER TABLE unit_weapons RENAME TO unit_weapons_old"))
        models.UnitWeapon.__table__.create(connection)
        connection.execute(
            text(
                """
                INSERT INTO unit_weapons (
                    id, unit_id, weapon_id, is_default, default_count, is_primary, position, created_at, updated_at
                )
                SELECT
                    id,
                    unit_id,
                    weapon_id,
                    is_default,
                    default_count,
                    0,
                    position,
                    created_at,
                    updated_at
                FROM unit_weapons_old
                """
            )
        )
        connection.execute(text("DROP TABLE unit_weapons_old"))
    finally:
        connection.execute(text("PRAGMA foreign_keys=ON"))


def _initialize_unit_positions(connection) -> None:
    logger.info("Initializing unit positions")
    rows = connection.execute(
        text("SELECT id, army_id FROM units ORDER BY army_id, id")
    ).all()
    offsets: dict[int, int] = {}
    for row in rows:
        mapping = row._mapping
        army_id = mapping["army_id"]
        position = offsets.get(army_id, 0)
        connection.execute(
            text("UPDATE units SET position = :position WHERE id = :id"),
            {"position": position, "id": mapping["id"]},
        )
        offsets[army_id] = position + 1


def _initialize_roster_unit_positions(connection) -> None:
    logger.info("Initializing roster unit positions")
    rows = connection.execute(
        text("SELECT id, roster_id FROM roster_units ORDER BY roster_id, id")
    ).all()
    offsets: dict[int, int] = {}
    for row in rows:
        mapping = row._mapping
        roster_id = mapping["roster_id"]
        position = offsets.get(roster_id, 0)
        connection.execute(
            text("UPDATE roster_units SET position = :position WHERE id = :id"),
            {"position": position, "id": mapping["id"]},
        )
        offsets[roster_id] = position + 1


def _initialize_unit_ability_positions(connection) -> None:
    logger.info("Initializing unit ability positions")
    rows = connection.execute(
        text("SELECT id, unit_id FROM unit_abilities ORDER BY unit_id, id")
    ).all()
    offsets: dict[int, int] = {}
    for row in rows:
        mapping = row._mapping
        unit_id = mapping["unit_id"]
        position = offsets.get(unit_id, 0)
        connection.execute(
            text("UPDATE unit_abilities SET position = :position WHERE id = :id"),
            {"position": position, "id": mapping["id"]},
        )
        offsets[unit_id] = position + 1


def _initialize_unit_base_sizes(connection) -> None:
    """Backfill base_size from toughness: T<=2 mala, 3-5 srednia, T>=6 duza.

    Bohaterowie (unit ma link do zdolnosci o slugu "bohater") licza sie jak dla
    polowy wytrzymalosci (floor), a nastepnie te same progi -- zgodnie z
    decyzja D4 (zob. HANDOFF_rozmiar-podstawki.md). Hero detection replikuje
    unit_is_hero (app/services/rules.py): link do zdolnosci "bohater" na
    jednostce, bez sprawdzania flagi default (jak w runtime).
    """
    from .services import ability_registry

    logger.info("Backfilling base_size column on units table from toughness")
    ability_rows = connection.execute(
        text("SELECT id, config_json, name FROM abilities")
    ).mappings().all()
    hero_ability_ids = {
        row["id"]
        for row in ability_rows
        if ability_registry.ability_slug(
            SimpleNamespace(config_json=row["config_json"], name=row["name"])
        )
        == "bohater"
    }
    hero_unit_ids: set[int] = set()
    if hero_ability_ids:
        link_rows = connection.execute(
            text("SELECT unit_id, ability_id FROM unit_abilities")
        ).all()
        hero_unit_ids = {row[0] for row in link_rows if row[1] in hero_ability_ids}
    rows = connection.execute(text("SELECT id, toughness FROM units")).all()
    for row in rows:
        mapping = row._mapping
        unit_id = mapping["id"]
        toughness = mapping["toughness"] or 1
        effective = toughness // 2 if unit_id in hero_unit_ids else toughness
        if effective <= 2:
            base_size = "mala"
        elif effective <= 5:
            base_size = "srednia"
        else:
            base_size = "duza"
        connection.execute(
            text("UPDATE units SET base_size = :base_size WHERE id = :id"),
            {"base_size": base_size, "id": unit_id},
        )


def _normalize_roster_unit_loadouts(connection) -> None:
    logger.info("Normalizing roster unit loadouts before removing selected_weapon_id")
    rows = connection.execute(
        text(
            """
            SELECT id, extra_weapons_json, selected_weapon_id
            FROM roster_units
            WHERE selected_weapon_id IS NOT NULL
            """
        )
    ).mappings()
    for row in rows:
        weapon_id = row["selected_weapon_id"]
        if weapon_id is None:
            continue
        payload_text = row["extra_weapons_json"]
        if payload_text:
            try:
                payload = json.loads(payload_text)
            except json.JSONDecodeError:
                payload = {}
        else:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        weapons = payload.get("weapons")
        if not isinstance(weapons, dict):
            weapons = {}
        key = str(weapon_id)
        if key not in weapons:
            weapons[key] = 1
        payload["weapons"] = weapons
        payload.setdefault("active", {})
        payload.setdefault("aura", {})
        payload.setdefault("passive", {})
        payload.setdefault("active_labels", {})
        payload.setdefault("aura_labels", {})
        connection.execute(
            text(
                "UPDATE roster_units SET extra_weapons_json = :payload WHERE id = :id"
            ),
            {"payload": json.dumps(payload, ensure_ascii=False), "id": row["id"]},
        )


def _rebuild_roster_units_table(connection) -> None:
    from . import models

    logger.info("Rebuilding roster_units table without selected_weapon_id column")
    connection.execute(text("PRAGMA foreign_keys=OFF"))
    try:
        connection.execute(text("DROP TABLE IF EXISTS roster_units_old"))
        connection.execute(text("ALTER TABLE roster_units RENAME TO roster_units_old"))
        models.RosterUnit.__table__.create(connection)
        connection.execute(
            text(
                """
                INSERT INTO roster_units (
                    id, roster_id, unit_id, count, extra_weapons_json,
                    cached_cost, custom_name, position, created_at, updated_at
                )
                SELECT
                    id, roster_id, unit_id, count, extra_weapons_json,
                    cached_cost, custom_name, position, created_at, updated_at
                FROM roster_units_old
                """
            )
        )
        connection.execute(text("DROP TABLE roster_units_old"))
    finally:
        connection.execute(text("PRAGMA foreign_keys=ON"))


def _migrate_schema() -> None:
    from sqlalchemy import inspect

    if not DB_URL.startswith("sqlite"):
        return

    with engine.begin() as connection:
        inspector = inspect(connection)
        table_names = set(inspector.get_table_names())
        if "users" in table_names:
            user_columns = {column["name"] for column in inspector.get_columns("users")}
            if "preferred_language" not in user_columns:
                connection.execute(text("ALTER TABLE users ADD COLUMN preferred_language VARCHAR(2)"))
        if "rosters" in table_names:
            roster_columns = {column["name"] for column in inspector.get_columns("rosters")}
            if "strategic_cards_json" not in roster_columns:
                connection.execute(text("ALTER TABLE rosters ADD COLUMN strategic_cards_json TEXT"))
        if "armories" not in table_names:
            return

        default_armory_id = _ensure_default_armory(connection)

        if "weapons" in table_names:
            columns = inspector.get_columns("weapons")
            column_names = {column["name"] for column in columns}
            requires_armory_column = "armory_id" not in column_names
            inheritance_columns = {"name", "range", "attacks", "ap"}
            requires_nullable_update = any(
                column["name"] in inheritance_columns and not column["nullable"]
                for column in columns
            )
            if requires_armory_column or requires_nullable_update:
                _rebuild_weapons_table(connection, default_armory_id)

        if "armies" in table_names:
            columns = inspector.get_columns("armies")
            column_names = {column["name"] for column in columns}
            has_passive_rules = "passive_rules" in column_names
            if "armory_id" not in column_names:
                _rebuild_armies_table(
                    connection,
                    default_armory_id,
                    has_passive_rules=has_passive_rules,
                )
                columns = inspector.get_columns("armies")
                column_names = {column["name"] for column in columns}
            if "passive_rules" not in column_names:
                logger.info("Adding passive_rules column to armies table")
                connection.execute(
                    text("ALTER TABLE armies ADD COLUMN passive_rules TEXT")
                )

        if "unit_weapons" in table_names:
            columns = inspector.get_columns("unit_weapons")
            column_names = {column["name"] for column in columns}
            required_columns = {"default_count", "position", "is_primary"}
            if not required_columns.issubset(column_names):
                _rebuild_unit_weapons_table(connection)

        if "units" in table_names:
            columns = inspector.get_columns("units")
            column_names = {column["name"] for column in columns}
            if "position" not in column_names:
                logger.info("Adding position column to units table")
                connection.execute(
                    text(
                        "ALTER TABLE units ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
                    )
                )
                _initialize_unit_positions(connection)
            if "typical_models" not in column_names:
                logger.info("Adding typical_models column to units table")
                connection.execute(
                    text(
                        "ALTER TABLE units ADD COLUMN typical_models INTEGER NOT NULL DEFAULT 1"
                    )
                )
            if "group_id" not in column_names:
                logger.info("Adding group_id column to units table")
                connection.execute(
                    text(
                        "ALTER TABLE units ADD COLUMN group_id INTEGER "
                        "REFERENCES unit_groups(id)"
                    )
                )
            if "passive_custom_names_json" not in column_names:
                logger.info("Adding passive_custom_names_json column to units table")
                connection.execute(
                    text("ALTER TABLE units ADD COLUMN passive_custom_names_json TEXT")
                )
            if "base_size" not in column_names:
                logger.info("Adding base_size column to units table")
                connection.execute(
                    text(
                        "ALTER TABLE units ADD COLUMN base_size VARCHAR(10) "
                        "NOT NULL DEFAULT 'srednia'"
                    )
                )
                _initialize_unit_base_sizes(connection)

        if "roster_units" in table_names:
            columns = inspector.get_columns("roster_units")
            column_names = {column["name"] for column in columns}
            if "selected_weapon_id" in column_names:
                _normalize_roster_unit_loadouts(connection)
                _rebuild_roster_units_table(connection)
                columns = inspector.get_columns("roster_units")
                column_names = {column["name"] for column in columns}
            if "custom_name" not in column_names:
                logger.info("Adding custom_name column to roster_units table")
                connection.execute(
                    text("ALTER TABLE roster_units ADD COLUMN custom_name VARCHAR(120)")
                )
            if "position" not in column_names:
                logger.info("Adding position column to roster_units table")
                connection.execute(
                    text(
                        "ALTER TABLE roster_units ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
                    )
                )
                _initialize_roster_unit_positions(connection)
            if "parent_roster_unit_id" not in column_names:
                logger.info("Adding parent_roster_unit_id column to roster_units table")
                connection.execute(
                    text(
                        "ALTER TABLE roster_units ADD COLUMN parent_roster_unit_id INTEGER "
                        "REFERENCES roster_units(id) ON DELETE SET NULL"
                    )
                )
            if "manual_models_json" not in column_names:
                connection.execute(text("ALTER TABLE roster_units ADD COLUMN manual_models_json TEXT"))
            if "composed_models_json" not in column_names:
                logger.info("Adding composed_models_json column to roster_units table")
                connection.execute(
                    text("ALTER TABLE roster_units ADD COLUMN composed_models_json TEXT")
                )
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_roster_units_parent_id "
                    "ON roster_units(parent_roster_unit_id) "
                    "WHERE parent_roster_unit_id IS NOT NULL"
                )
            )

        if "roster_unit_pairs" in table_names:
            logger.info("Dropping obsolete roster_unit_pairs table")
            connection.execute(text("DROP TABLE roster_unit_pairs"))

        if "unit_abilities" in table_names:
            columns = inspector.get_columns("unit_abilities")
            column_names = {column["name"] for column in columns}
            if "position" not in column_names:
                logger.info("Adding position column to unit_abilities table")
                connection.execute(
                    text(
                        "ALTER TABLE unit_abilities ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
                    )
                )
                _initialize_unit_ability_positions(connection)

        if "collection_model_slots" in table_names:
            columns = inspector.get_columns("collection_model_slots")
            column_names = {column["name"] for column in columns}
            if "option_ability_keys_json" not in column_names:
                logger.info("Adding option_ability_keys_json column to collection_model_slots table")
                connection.execute(
                    text("ALTER TABLE collection_model_slots ADD COLUMN option_ability_keys_json TEXT")
                )
            if "selected_ability_key" not in column_names:
                logger.info("Adding selected_ability_key column to collection_model_slots table")
                connection.execute(
                    text("ALTER TABLE collection_model_slots ADD COLUMN selected_ability_key VARCHAR(120)")
                )

        if "army_spells" in table_names:
            columns = inspector.get_columns("army_spells")
            column_names = {column["name"] for column in columns}
            if "cast_difficulty" not in column_names:
                logger.info("Adding cast_difficulty column to army_spells table")
                connection.execute(
                    text(
                        "ALTER TABLE army_spells ADD COLUMN cast_difficulty INTEGER NOT NULL DEFAULT 4"
                    )
                )



def _ensure_admin(session) -> None:
    import os

    from sqlalchemy import select

    from . import config, models
    from .security import hash_password, verify_password
    from .services.public_access import ADMIN_PASSWORD_MIN, PASSWORD_MAX, valid_password

    if config.PUBLIC_ORIGIN:
        admins = list(session.scalars(select(models.User).where(models.User.is_admin.is_(True))))
        needs_password = not admins
        for admin in admins:
            if verify_password("admin", admin.password_hash):
                if admin.username != "admin":
                    raise RuntimeError("Change the default password on all administrator accounts before publishing")
                needs_password = True
        if not needs_password:
            return
        password = os.getenv("INITIAL_ADMIN_PASSWORD", "")
        if not valid_password(password, minimum=ADMIN_PASSWORD_MIN):
            raise RuntimeError(
                f"Set INITIAL_ADMIN_PASSWORD to a new administrator password of {ADMIN_PASSWORD_MIN}–{PASSWORD_MAX} characters"
            )
        admin = session.scalar(select(models.User).where(models.User.username == "admin"))
        if admin is not None and not admin.is_admin:
            raise RuntimeError("The username 'admin' is already in use by a non-administrator")
        if admin is None:
            admin = models.User(username="admin", is_admin=True)
            session.add(admin)
        admin.password_hash = hash_password(password)
        return

    admin = session.scalar(select(models.User).where(models.User.username == "admin"))
    if admin is None:
        session.add(models.User(username="admin", password_hash=hash_password("admin"), is_admin=True))
        logger.warning("Default admin user created with username 'admin' and password 'admin'. Please change it.")


def init_db() -> None:
    from sqlalchemy import select, update

    from . import config, models
    from .services import ability_registry, costs

    config.validate_public_config()
    db_path = Path(DB_URL.split("///")[-1]) if DB_URL.startswith("sqlite") else None
    first_start = db_path is not None and not db_path.exists()

    if first_start:
        if config.PUBLIC_ORIGIN and not config.LOCAL_PUBLIC_PREVIEW:
            raise RuntimeError("Prepare a separate SQLite database before starting the public instance")
        import shutil
        _seed = Path(__file__).resolve().parents[1] / "seeds" / "szop.db.seed"
        if _seed.exists():
            db_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(_seed, db_path)
            logger.info("Zainicjalizowano bazę z seeda: %s", _seed)

    Base.metadata.create_all(bind=engine)
    _migrate_schema()

    with SessionLocal() as session:
        _ensure_admin(session)

        ruleset = session.execute(select(models.RuleSet).where(models.RuleSet.name == "Default")).scalar_one_or_none()
        if ruleset is None:
            ruleset = models.RuleSet(name="Default")
            session.add(ruleset)

        session.flush()

        default_armory = (
            session.execute(
                select(models.Armory)
                .where(models.Armory.owner_id.is_(None))
                .order_by(models.Armory.id)
            )
            .scalars()
            .first()
        )
        if default_armory is None:
            default_armory = models.Armory(name="Domyślna zbrojownia", owner_id=None)
            session.add(default_armory)
            session.flush()


        ability_registry.sync_definitions(session)
        
        if not session.execute(select(models.Weapon)).first():
            weapon_specs = [
                {"name": "Lekka broń ręczna", "range": "", "attacks": 1, "ap": -1, "tags": ""},
                {"name": "Broń ręczna", "range": "", "attacks": 1, "ap": 0, "tags": ""},
                {"name": "Miecz łańcuchowy", "range": "", "attacks": 2, "ap": 0, "tags": ""},
                {"name": "Ciężki miecz łańcuchowy", "range": "", "attacks": 3, "ap": 0, "tags": "Impet"},
                {"name": "Miecz energetyczny", "range": "", "attacks": 2, "ap": 2, "tags": ""},
                {"name": "Rękawica energetyczna", "range": "", "attacks": 1, "ap": 2, "tags": "Deadly 3"},
                {
                    "name": "Rękawica z piłą",
                    "range": "",
                    "attacks": 1,
                    "ap": 3,
                    "tags": "Deadly 3, Seria",
                },
                {"name": "Ciężka pałka", "range": "", "attacks": 3, "ap": 1, "tags": ""},
                {"name": "Młot energetyczny", "range": "", "attacks": 1, "ap": 1, "tags": "Rozprysk 3"},
                {"name": "Włócznia", "range": "", "attacks": 1, "ap": 0, "tags": "Impet"},
                {"name": "Pistolet laserowy", "range": "12", "attacks": 1, "ap": 0, "tags": "Szturmowy"},
                {"name": "Karabin laserowy", "range": "24", "attacks": 1, "ap": 0, "tags": ""},
                {"name": "Karabin laserowy dużej mocy", "range": "24", "attacks": 1, "ap": 1, "tags": ""},
                {"name": "Karabin salwowy", "range": "18", "attacks": 3, "ap": 1, "tags": ""},
                {"name": "Działo laserowe", "range": "30", "attacks": 1, "ap": 2, "tags": "Deadly 3"},
                {"name": "Laser wielolufowy", "range": "24", "attacks": 3, "ap": 1, "tags": ""},
                {"name": "Karabin termiczny", "range": "12", "attacks": 1, "ap": 3, "tags": "Deadly 3"},
                {
                    "name": "Pistolet rakietowy",
                    "range": "12",
                    "attacks": 2,
                    "ap": 1,
                    "tags": "Szturmowy, Brutalny, Seria",
                },
                {
                    "name": "Lekki karabin rakietowy",
                    "range": "18",
                    "attacks": 2,
                    "ap": 1,
                    "tags": "Brutalny, Seria",
                },
                {
                    "name": "Karabin rakietowy",
                    "range": "24",
                    "attacks": 2,
                    "ap": 1,
                    "tags": "Brutalny, Seria",
                },
                {
                    "name": "Ciężki karabin rakietowy",
                    "range": "30",
                    "attacks": 4,
                    "ap": 1,
                    "tags": "Brutalny, Seria",
                },
                {
                    "name": "Szturmowy karabin rakietowy",
                    "range": "18",
                    "attacks": 3,
                    "ap": 1,
                    "tags": "Szturmowy, Brutalny, Seria",
                },
                {
                    "name": "Pistolet plazmowy",
                    "range": "12",
                    "attacks": 1,
                    "ap": 3,
                    "tags": "Szturmowy, Overcharge",
                },
                {
                    "name": "Lekki karabin plazmowy",
                    "range": "18",
                    "attacks": 1,
                    "ap": 3,
                    "tags": "Overcharge",
                },
                {
                    "name": "Karabin plazmowy",
                    "range": "24",
                    "attacks": 1,
                    "ap": 3,
                    "tags": "Overcharge",
                },
                {
                    "name": "Działo plazmowe",
                    "range": "30",
                    "attacks": 1,
                    "ap": 3,
                    "tags": "Overcharge, Rozprysk 3",
                },
                {"name": "Lekki granatnik", "range": "18", "attacks": 1, "ap": -1, "tags": "Rozprysk 3"},
                {"name": "Granatnik", "range": "24", "attacks": 1, "ap": -1, "tags": "Rozprysk 3"},
                {
                    "name": "Moździerz",
                    "range": "30",
                    "attacks": 1,
                    "ap": 0,
                    "tags": "Rozprysk 3, Indirect",
                },
                {
                    "name": "Ręczny miotacz ognia",
                    "range": "",
                    "attacks": 1,
                    "ap": -1,
                    "tags": "Rozprysk 3, Reliable, No cover, Brutal",
                },
                {
                    "name": "Lekki miotacz ognia",
                    "range": "12",
                    "attacks": 1,
                    "ap": -1,
                    "tags": "Rozprysk 3, Reliable, No cover, Brutal",
                },
                {
                    "name": "Miotacz ognia",
                    "range": "12",
                    "attacks": 1,
                    "ap": 0,
                    "tags": "Rozprysk 3, Reliable, No cover, Brutal",
                },
                {
                    "name": "Ciężki miotacz ognia",
                    "range": "12",
                    "attacks": 1,
                    "ap": 1,
                    "tags": "Rozprysk 3, Reliable, No cover, Brutal",
                },
                {"name": "Strzelba", "range": "12", "attacks": 2, "ap": -1, "tags": "Szturmowa"},
                {"name": "Snajperka", "range": "30", "attacks": 1, "ap": 1, "tags": "Precyzyjna, Niezawodna"},
                {"name": "Taranowanie", "range": "", "attacks": 1, "ap": -1, "tags": "Impet"},
            ]

            weapons: list[models.Weapon] = []
            for spec in weapon_specs:
                weapon = models.Weapon(
                    name=spec["name"],
                    range=spec["range"],
                    attacks=spec["attacks"],
                    ap=spec["ap"],
                    tags=spec.get("tags") or None,
                    owner_id=default_armory.owner_id,
                    armory=default_armory,
                )
                weapon.cached_cost = costs.weapon_cost(weapon, use_cached=False)
                weapons.append(weapon)

            session.add_all(weapons)

        session.execute(
            update(models.Weapon)
            .where(models.Weapon.armory_id.is_(None))
            .values(armory_id=default_armory.id)
        )
        session.execute(
            update(models.Army)
            .where(models.Army.armory_id.is_(None))
            .values(armory_id=default_armory.id)
        )

        session.flush()

        if not session.execute(select(models.Army)).first():
            army = models.Army(
                name="Regular Soldiers",
                ruleset=ruleset,
                owner_id=None,
                armory=default_armory,
            )
            session.add(army)
            session.flush()

            # A pre-existing armory can still use the legacy rifle name.
            rifle = session.execute(
                select(models.Weapon)
                .where(models.Weapon.name.in_(("Karabin laserowy", "Lasgun")))
                .order_by(models.Weapon.id).limit(1)
            ).scalar_one()
            sword = session.execute(select(models.Weapon).where(models.Weapon.name == "Miecz energetyczny")).scalar_one()

            unit1 = models.Unit(
                name="Piechur SZOP",
                quality=4,
                defense=4,
                toughness=3,
                default_weapon=rifle,
                army=army,
                owner_id=None,
                typical_models=1,
            )
            unit2 = models.Unit(
                name="Szermierz SZOP",
                quality=3,
                defense=3,
                toughness=3,
                default_weapon=sword,
                army=army,
                owner_id=None,
                typical_models=1,
            )
            unit1.weapon_links = [models.UnitWeapon(weapon=rifle, position=0)]
            unit2.weapon_links = [models.UnitWeapon(weapon=sword, position=0)]
            session.add_all([unit1, unit2])

        from .services.costs.migration import refresh_v2_prices

        refresh_v2_prices(session)
        session.commit()

    if first_start:
        logger.info("Database initialized with sample data at %s", DB_URL)
