import asyncio
import logging
import time
from typing import Optional
from neo4j import AsyncGraphDatabase, AsyncDriver
from app.core.config import settings

logger = logging.getLogger(__name__)


def _sanitize_error(err: Exception) -> str:
    msg = f"{type(err).__name__}: {err}"
    if settings.NEO4J_PASSWORD:
        msg = msg.replace(settings.NEO4J_PASSWORD, "***")
    return msg


class Neo4jClient:
    def __init__(self):
        self.driver: Optional[AsyncDriver] = None
        self.is_connected: bool = False
        self.last_error: Optional[str] = None
        self._schema_initialized: bool = False
        self._last_attempt_ts: float = 0.0
        self._connect_lock: Optional[asyncio.Lock] = None

    def _get_lock(self) -> asyncio.Lock:
        if self._connect_lock is None:
            self._connect_lock = asyncio.Lock()
        return self._connect_lock

    async def connect(self):
        if not settings.NEO4J_URI:
            self.is_connected = False
            self.last_error = "NEO4J_URI is not configured"
            logger.info("No NEO4J_URI provided. Skipping Neo4j connection.")
            return False

        if not settings.NEO4J_PASSWORD:
            self.is_connected = False
            self.last_error = "NEO4J_PASSWORD is empty or not configured"
            logger.warning("NEO4J_PASSWORD is not configured. Operating in graceful fallback mode.")
            return False

        if self.driver:
            await self.close()

        driver = None
        try:
            driver = AsyncGraphDatabase.driver(
                settings.NEO4J_URI,
                auth=(settings.NEO4J_USERNAME, settings.NEO4J_PASSWORD)
            )
            # Verify connectivity
            await driver.verify_connectivity()
        except Exception as e:
            if driver:
                try:
                    await driver.close()
                except Exception:
                    pass
            self.driver = None
            self.is_connected = False
            self.last_error = _sanitize_error(e)
            logger.warning(f"Neo4j connection unavailable ({self.last_error}). The background worker will retry.")
            return False

        self.driver = driver
        self.is_connected = True
        self.last_error = None
        logger.info("Successfully connected to Neo4j database.")
        if not self._schema_initialized:
            try:
                await self.init_schema()
                self._schema_initialized = True
            except Exception as e:
                # A schema/cleanup failure should not label a healthy database connection offline.
                logger.warning("Neo4j connected, but schema initialization failed: %s", e)
        return True

    async def ensure_connected(self, force: bool = False) -> bool:
        if self.driver and self.is_connected:
            return True
        async with self._get_lock():
            if self.driver and self.is_connected:
                return True
            now = time.monotonic()
            if not force and (now - self._last_attempt_ts) < 10.0:
                return False
            self._last_attempt_ts = now
            return await self.connect()

    async def check_connectivity(self):
        """Verify the current driver and clear it when the database goes offline."""
        if not self.driver or not self.is_connected:
            return False

        try:
            await self.driver.verify_connectivity()
            return True
        except Exception as e:
            self.last_error = _sanitize_error(e)
            logger.warning("Neo4j connectivity check failed (%s). Will reconnect.", self.last_error)
            await self.close()
            return False

    async def close(self):
        driver, self.driver = self.driver, None
        self.is_connected = False
        if driver:
            try:
                await driver.close()
            except Exception as e:
                logger.debug("Error while closing Neo4j driver: %s", e)
            logger.info("Neo4j driver closed.")

    async def init_schema(self):
        """Creates uniqueness constraints and performance indexes."""
        if not self.driver or not self.is_connected:
            return

        constraints = [
            "CREATE CONSTRAINT user_id_unique IF NOT EXISTS FOR (u:User) REQUIRE u.id IS UNIQUE",
            "CREATE CONSTRAINT project_id_unique IF NOT EXISTS FOR (p:Project) REQUIRE p.id IS UNIQUE",
            "CREATE CONSTRAINT skill_name_unique IF NOT EXISTS FOR (s:Skill) REQUIRE s.name IS UNIQUE",
            "CREATE CONSTRAINT company_name_unique IF NOT EXISTS FOR (c:Company) REQUIRE c.name IS UNIQUE",
            "CREATE CONSTRAINT university_name_unique IF NOT EXISTS FOR (u:University) REQUIRE u.name IS UNIQUE",
            "CREATE CONSTRAINT job_id_unique IF NOT EXISTS FOR (j:Job) REQUIRE j.id IS UNIQUE",
            "CREATE CONSTRAINT opportunity_id_unique IF NOT EXISTS FOR (o:Opportunity) REQUIRE o.id IS UNIQUE",
            "CREATE CONSTRAINT person_id_unique IF NOT EXISTS FOR (p:Person) REQUIRE p.id IS UNIQUE",
            "CREATE INDEX job_active_index IF NOT EXISTS FOR (j:Job) ON (j.is_active)",
            "CREATE INDEX opp_active_index IF NOT EXISTS FOR (o:Opportunity) ON (o.is_active)",
            "CREATE INDEX skill_category_index IF NOT EXISTS FOR (s:Skill) ON (s.category)"
        ]

        database_name = settings.NEO4J_DATABASE or None
        async with self.driver.session(database=database_name) as session:
            for query in constraints:
                try:
                    await session.run(query)
                except Exception as e:
                    logger.debug(f"Schema query info: {e}")
        try:
            await self.cleanup_legacy_demo_data()
        except Exception as e:
            logger.warning("Legacy demo data cleanup failed: %s", e)
        logger.info("Neo4j schema constraints and indexes verified.")

    async def cleanup_legacy_demo_data(self):
        """Remove records created by the former hardcoded education/alumni demo seed."""
        if not self.driver or not self.is_connected:
            return

        database_name = settings.NEO4J_DATABASE or None
        async with self.driver.session(database=database_name) as session:
            # The former seed assigned every keyword-flagged alumnus to this
            # institution without source evidence; remove those generated links.
            await session.run(
                """
                MATCH (:Person)-[r:ATTENDED]->(:University {name: $name})
                DELETE r
                """,
                {"name": "Anand Engineering College"},
            )
            await session.run(
                "MATCH (g:EducationGroup {name: $name}) DETACH DELETE g",
                {"name": "Sharda Group of Institutions (SGI)"},
            )
            await session.run(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                {"ids": ["sharda_alum_goog", "hcst_alum_goog", "dev-user-0000-0000-0000-000000000001"]},
            )
            await session.run(
                """
                UNWIND $seeded_universities AS seeded
                MATCH (u:University {name: seeded.name})
                WHERE u.aliases = seeded.aliases
                REMOVE u.aliases
                WITH u WHERE NOT (u)--()
                DETACH DELETE u
                """,
                {
                    "seeded_universities": [
                        {"name": "Anand Engineering College", "aliases": ["AEC", "AEC Agra", "Anand Engg College"]},
                        {"name": "Sharda University Agra", "aliases": ["SUA", "Sharda Agra", "Sharda University"]},
                        {"name": "Hindustan College of Science and Technology", "aliases": ["HCST", "HCST Mathura", "Hindustan College"]},
                        {"name": "Sharda University", "aliases": ["Sharda Greater Noida", "SU Greater Noida"]},
                    ]
                },
            )

    async def execute_query(self, query: str, parameters: dict = None):
        if not self.driver or not self.is_connected:
            connected = await self.ensure_connected()
            if not connected or not self.driver:
                logger.debug(f"Neo4j offline. Query skipped: {query[:40]}...")
                return []
        database_name = settings.NEO4J_DATABASE or None
        try:
            async with self.driver.session(database=database_name) as session:
                result = await session.run(query, parameters or {})
                records = [record.data() async for record in result]
                return records
        except Exception as e:
            err_name = type(e).__name__
            if err_name in ("ServiceUnavailable", "SessionExpired", "TransientError"):
                logger.warning(f"Neo4j transient session error ({_sanitize_error(e)}); attempting reconnect.")
                self.is_connected = False
                if await self.ensure_connected(force=True) and self.driver:
                    async with self.driver.session(database=database_name) as session:
                        result = await session.run(query, parameters or {})
                        return [record.data() async for record in result]
            raise

neo4j_client = Neo4jClient()
