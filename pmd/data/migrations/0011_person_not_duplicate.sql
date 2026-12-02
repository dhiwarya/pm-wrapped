CREATE TABLE person_not_duplicate (
    a INTEGER NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    b INTEGER NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    PRIMARY KEY (a, b),
    CHECK (a < b)
);
