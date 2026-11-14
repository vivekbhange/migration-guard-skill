-- Medium risk: SET NOT NULL scans the whole table under an exclusive lock.
SET lock_timeout = '3s';

ALTER TABLE customers ALTER COLUMN display_name SET NOT NULL;
