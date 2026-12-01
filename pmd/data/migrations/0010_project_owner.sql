ALTER TABLE project ADD COLUMN owner_person_id INTEGER REFERENCES person(id) ON DELETE SET NULL;
ALTER TABLE project_person ADD COLUMN role TEXT NOT NULL DEFAULT '';

UPDATE project SET owner_person_id = (
  SELECT p.id FROM setting s JOIN person p ON p.id = s.value WHERE s.key = 'owner_person_id'
);
