-- The marked hiking network (swissTLM3D Wanderwege) as a routing graph.
-- Loaded by `hike-network`; routed with pgRouting.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgrouting;

DROP TABLE IF EXISTS trail_edges;
DROP TABLE IF EXISTS trail_nodes;

-- One row per path segment between two junctions.
-- rank: 0 hiking trail (yellow), 1 mountain trail (red-white), 2 alpine trail (blue-white).
-- cost_s / reverse_cost_s: walking time in seconds from source to target and back
-- (Tobler's hiking function on the segment's own 3D points, so uphill != downhill).
CREATE TABLE trail_edges (
    id              BIGINT PRIMARY KEY,
    source          BIGINT NOT NULL,
    target          BIGINT NOT NULL,
    rank            SMALLINT NOT NULL,
    surface         TEXT,              -- swissTLM3D object type, e.g. "1m Weg", "4m Strasse"
    length_m        REAL NOT NULL,
    ascent_m        REAL NOT NULL,     -- source -> target
    descent_m       REAL NOT NULL,
    max_alt_m       REAL NOT NULL,
    cost_s          REAL NOT NULL,
    reverse_cost_s  REAL NOT NULL,
    geom            geometry(LineStringZ, 2056) NOT NULL
);

-- Junctions and dead ends. min_rank: the easiest trail type that touches the node,
-- so a route that excludes mountain trails can still snap to a valid start.
CREATE TABLE trail_nodes (
    id        BIGINT PRIMARY KEY,
    min_rank  SMALLINT NOT NULL,
    geom      geometry(Point, 2056) NOT NULL
);
