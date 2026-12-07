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
