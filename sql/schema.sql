CREATE EXTENSION IF NOT EXISTS vector;

-- One row per official hiking-route stage (geo.admin.ch "Wanderland" layer).
CREATE TABLE IF NOT EXISTS routes (
    id              TEXT PRIMARY KEY,          -- stage id, e.g. "1.04"
    route_number    INTEGER NOT NULL,
    title           TEXT NOT NULL,
    canton          TEXT,
    distance_km     REAL NOT NULL,
    ascent_m        INTEGER NOT NULL,
    descent_m       INTEGER NOT NULL,
    min_alt_m       INTEGER NOT NULL,
    max_alt_m       INTEGER NOT NULL,
    hiking_time_min INTEGER NOT NULL,
    start_lat       DOUBLE PRECISION NOT NULL,
    start_lon       DOUBLE PRECISION NOT NULL,
    end_lat         DOUBLE PRECISION NOT NULL,
    end_lon         DOUBLE PRECISION NOT NULL,
    places          JSONB NOT NULL DEFAULT '[]',  -- named places along the track (OSM)
    card            TEXT NOT NULL,                -- the text that is embedded and shown to the agent
    embedding       vector(1024),                 -- voyage-4, 1024 dims
    source_url      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS routes_embedding_idx
    ON routes USING hnsw (embedding vector_cosine_ops);

-- Hikes generated from the trail network (`hike-catalog`) live in the same table, so
-- one search covers both. They carry their own elevation profile: [km, alt, lat, lon].
ALTER TABLE routes ADD COLUMN IF NOT EXISTS generated BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE routes ADD COLUMN IF NOT EXISTS profile JSONB;

-- Trail types along the route, from overlaying it on the trail network (`hike-catalog
-- --trails`): metres by type {"0": yellow, "1": red-white, "2": blue-white}, and the
-- hardest type with a real stretch of it, for the "max_trail" search filter.
ALTER TABLE routes ADD COLUMN IF NOT EXISTS trails JSONB;
ALTER TABLE routes ADD COLUMN IF NOT EXISTS max_trail_rank SMALLINT;

-- Ski tours (`hike-ski`): swisstopo's ski touring routes with the SAC, and what the
-- terrain says about them. `sections` are the stretches on or below slopes of 30° and
-- more ({from_km, to_km, steepest, on_track, aspect, min_alt_m, max_alt_m}, steepest is
-- a class: 1 30-35°, 2 35-40°, 3 40-45°, 4 45-50°, 5 over 50°); `profile` is
-- [km, alt, lat, lon, class] every 20 m up the track.
CREATE TABLE IF NOT EXISTS ski_tours (
    id                  TEXT PRIMARY KEY,     -- "ski-" + the SAC route id
    title               TEXT NOT NULL,
    summit              TEXT NOT NULL,
    grade               TEXT NOT NULL,        -- SAC ski scale: L, WS, ZS, S, SS, AS, EX with - / +
    grade_rank          REAL,                 -- L = 0, WS = 1, ... (+/- 0.3)
    canton              TEXT,
    region              TEXT,                 -- SLF avalanche bulletin region
    distance_km         REAL NOT NULL,
    ascent_m            INTEGER NOT NULL,
    ascent_min          INTEGER NOT NULL,
    start_alt_m         INTEGER NOT NULL,
    max_alt_m           INTEGER NOT NULL,
    start_lat           DOUBLE PRECISION NOT NULL,
    start_lon           DOUBLE PRECISION NOT NULL,
    top_lat             DOUBLE PRECISION NOT NULL,
    top_lon             DOUBLE PRECISION NOT NULL,
    steep_m             INTEGER NOT NULL,     -- metres of the way up on 30° and more
    max_class           SMALLINT NOT NULL,    -- steepest class on or above the track
    max_class_on_track  SMALLINT NOT NULL,
    sections            JSONB NOT NULL,
    wildlife            JSONB NOT NULL,       -- wildlife rest areas crossed
    profile             JSONB NOT NULL,
    card                TEXT NOT NULL,
    source_url          TEXT NOT NULL,
    embedding           vector(1024)
);

-- The way down: the same way, another drawn line to another place, or elsewhere (not drawn).
ALTER TABLE ski_tours
    ADD COLUMN IF NOT EXISTS end_lat    DOUBLE PRECISION,  -- NULL: back down to the start
    ADD COLUMN IF NOT EXISTS end_lon    DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS end_alt_m  INTEGER,
    ADD COLUMN IF NOT EXISTS descent_m  INTEGER,
    ADD COLUMN IF NOT EXISTS descent    JSONB;             -- {kind, name, from_km}

CREATE INDEX IF NOT EXISTS ski_tours_embedding_idx
    ON ski_tours USING hnsw (embedding vector_cosine_ops);
