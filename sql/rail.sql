-- The Swiss rail network (BAV Schienennetz) as a routing graph, to draw train legs
-- along the real tracks. Loaded by `hike-rail`; routed with pgRouting.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgrouting;

DROP TABLE IF EXISTS rail_edges;
DROP TABLE IF EXISTS rail_nodes;

-- Stations and junctions. uic: the stop number the timetable API uses (8503000 = Zürich HB).
CREATE TABLE rail_nodes (
    id    BIGINT PRIMARY KEY,
    uic   INTEGER,
    name  TEXT,
    geom  geometry(Point, 2056) NOT NULL
);

-- Track sections between two nodes; geom runs from source to target.
CREATE TABLE rail_edges (
    id        BIGINT PRIMARY KEY,
    source    BIGINT NOT NULL,
    target    BIGINT NOT NULL,
    length_m  REAL NOT NULL,
    geom      geometry(LineString, 2056) NOT NULL
);
