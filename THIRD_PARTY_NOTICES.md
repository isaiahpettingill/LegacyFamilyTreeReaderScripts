# Third-Party Notices

## SQL.js

The static browser includes `sql-asm.js` from SQL.js 1.13.0 so a descriptive
SQLite database can be opened directly under `file://` without fetching a WASM
binary or contacting a server.

- Project: https://github.com/sql-js/sql.js
- Distribution file: `src/legacy_family_tree_reader/static/vendor/sql-asm.js`
- SHA-256: `c83beac167ae9c1af075449555b1db68b24b5280d0fc65c1f7ac4d1cd103459d`
- License: MIT, reproduced at
  `src/legacy_family_tree_reader/static/vendor/sql.js.LICENSE`

## MDB Tools

The importer invokes `mdb-tables` and `mdb-export` as external executables.
The container installs them through the Debian `mdbtools` package. The
optional native build helper downloads and builds upstream MDB Tools
separately. The source ZIP and wheel do not include these executables.

- Utilities: GPL-2.0-or-later, as stated in the upstream source headers.
- Libraries: LGPL, as described in the upstream licensing notes.
- Project and licensing notes: https://github.com/mdbtools/mdbtools#license
