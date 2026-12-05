Revoking a catalog function by a fixed argument list fails on another PostgreSQL version: loop over `pg_proc` by name instead.

`pg_logical_emit_message` has 3-argument forms in PostgreSQL 16 and none in 17 (only the 4-argument ones), so
`REVOKE EXECUTE ON FUNCTION pg_catalog.pg_logical_emit_message(boolean, text, text)` stopped the stack's database
from starting on 17 while a scratch test on 16 passed. The init script now runs a `DO` block over `pg_proc`
(`proname = 'pg_logical_emit_message'`, schema `pg_catalog`) and revokes every form that exists. A test on a local
PostgreSQL proves the statements on that version only; the stack job of CI proves the script on the real image.
