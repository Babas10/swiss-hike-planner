-- Inputs for the generated hike catalogue (`hike-catalog`): named places and stops.

DROP TABLE IF EXISTS place_names;
DROP TABLE IF EXISTS stops;

-- swissNAMES3D points and label points of areas (lakes, glaciers), local names only.
CREATE TABLE place_names (
    id     BIGINT PRIMARY KEY,
    kind   TEXT NOT NULL,      -- swissNAMES3D object type, e.g. "Hauptgipfel", "See"
    usage  TEXT,               -- building use, e.g. "Gasthof abgelegen", "Schutzhuette"
    name   TEXT NOT NULL,
    z      REAL,
    geom   geometry(Point, 2056) NOT NULL
);

-- Public transport stops (federal stop list), snapped to the nearest trail junction.
CREATE TABLE stops (
    id      TEXT PRIMARY KEY,  -- the stop number, as used by the timetable API
    name    TEXT NOT NULL,
    canton  TEXT,
    mode    TEXT,              -- "Zug", "Bus", "Kabinenbahn", ...
    node    BIGINT,
    snap_m  REAL,
    geom    geometry(Point, 2056) NOT NULL
);
