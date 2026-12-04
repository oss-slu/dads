# Refreshing the offline data file (`dads.sqlite`)

The desktop app (DynaBase) runs on computers with no Python, Docker, or
internet. It reads all of its data from one file, `dads.sqlite`, which is
bundled into the installer. This guide explains how to rebuild that file from
the PostgreSQL database, prove it is correct, and hand it to whoever builds
the next installer.

It is written for the tech lead, the next team's backend owner, and the
person who packages the desktop app.

Related guides: [`local-database.md`](local-database.md) for running
Postgres in Docker, and [`scripts/README.md`](../scripts/README.md) for each
script's options.

## When to refresh

| What happened | What to do |
|---------------|------------|
| A new database dump arrives (for example from Dr. Hutz) | Restore it into local Postgres, rebuild, and bump `data_version` |
| `build_sqlite.py` changes how tables are stored | Bump `SCHEMA_VERSION` in `build_sqlite.py`, rebuild, and explain why in the PR |
| Backend code changes that should not change any API answer | Rebuild and run the golden checks to prove nothing changed |
| A change is meant to alter API answers | Re-capture golden files (see "When golden fails") |

Do not hand off a file just because it built. A file is ready only after all
three checks below pass.

## Versions stored inside the file

`build_sqlite.py` writes a `metadata` table into every file:

| Key | Meaning | Who changes it |
|-----|---------|----------------|
| `schema_version` | The layout of the file (tables, columns, model JSON shape). The SQLite connector refuses a file with an unexpected value. | A developer, by editing `SCHEMA_VERSION` in `build_sqlite.py` |
| `data_version` | Which batch of research data this is, in `YYYY.M.N` form, for example `2026.12.1` | Whoever runs the build, with `--data-version` |
| `built_at` | When the file was built (UTC) | Automatic |
| `source_dump_sha256` | Fingerprint of `schema/dads_prod_backup.sql` used for the build | Automatic |

Rule of thumb: new data, same layout means bump `data_version` only. New
layout means bump `schema_version`, and usually `data_version` as well.

## Before you start

1. Docker Desktop is running and the database is restored:

   ```bash
   docker compose up -d --wait
   docker compose exec db psql -U dads -d dads -c "select count(*) from functions_dim_1_nf;"
   ```

   With the current dump this prints `17535`.

2. `Backend/database.ini` exists (copy `Backend/database.ini.example`).

3. Python dependencies are installed from the root `requirements.txt`.

## Quick path: one command

From the repository root:

```bash
python scripts/refresh_snapshot.py --data-version 2026.12.1
```

The script stops at the first failure. In order, it:

1. **Builds** `data/exports/dads.sqlite` from Postgres (`build_sqlite.py`).
2. **Verifies** the file against Postgres (`verify_sqlite_export.py`): row
   counts for all five tables, the four metadata keys, and five sample
   systems compared field by field.
3. **Starts a temporary backend that reads the new file** (port 5055, using
   `DADS_SQLITE_PATH`), runs the 33 golden API checks against it
   (`check_golden.py`), then shuts the backend down.

When everything passes it prints a summary like this, which is exactly what
the installer owner needs:

```text
refresh_snapshot: all steps passed.
  file:               .../data/exports/dads.sqlite
  size:               8.4 MB
  schema_version:     2
  data_version:       2026.12.1
  built_at:           2026-12-04T22:15:54+00:00
  source_dump_sha256: c22cc276...
  golden:             passed against a backend reading this file
```

A full run takes about 15 seconds.

### Options

| Option | Use |
|--------|-----|
| `--out PATH` | Write somewhere other than `data/exports/dads.sqlite` |
| `--data-version V` | Set `data_version` (default comes from `build_sqlite.py`) |
| `--port N` | Port for the temporary backend if 5055 is taken |
| `--base-url URL` | Run golden checks against a backend you already started, instead of starting one |
| `--skip-case NAME` | Leave out one golden case with a known, approved difference (repeatable). Skipped cases are listed in the summary. |
| `--skip-golden` | Build and verify only. Not enough for a handoff. |
| `--dry-run` | Print the steps without running them |

## Manual path

Use this when a step fails and you need to run it on its own.

```bash
# 1. Build
python scripts/build_sqlite.py --data-version 2026.12.1

# 2. Verify against Postgres
python scripts/verify_sqlite_export.py --sqlite data/exports/dads.sqlite

# 3. Start a backend that reads the file (from Backend/)
cd Backend
DADS_SQLITE_PATH=../data/exports/dads.sqlite python server.py

# 4. In another terminal, from the repository root
python scripts/check_golden.py --base-url http://127.0.0.1:5000
```

On Windows PowerShell, set the variable with
`$env:DADS_SQLITE_PATH = "..\data\exports\dads.sqlite"` before step 3.
On macOS, use `127.0.0.1` rather than `localhost`, because AirPlay also
listens on port 5000.

## What each check catches

The two checks look at different things, so both are needed.

- **Verify** compares the file with Postgres directly. It catches a broken
  export: missing rows, missing metadata, or a model field that was copied
  wrongly. It only samples five systems, so it cannot see every row.
- **Golden** asks the running app real questions (searches, system pages,
  graphs, families, statistics) and compares the answers with saved ones in
  `tests/golden/expected/`. It catches problems in how the app reads the
  file, even when the file itself is fine. It only covers the 33 saved cases.

Passing both is strong evidence, not a proof that every one of the 17,535
systems is perfect.

## When golden fails

Read the failing case names first. Then decide which situation you are in:

1. **New data was loaded on purpose.** Answers are expected to change. Start
   the backend on Postgres, run `python scripts/capture_golden.py`, and list
   every changed case and the reason in the PR. Get the tech lead's approval.
2. **Code changed and answers should not have.** This is a real bug. Do not
   re-capture to make it pass.
3. **The saved answer was wrong to begin with.** See the known difference
   below.

### Known difference: `search-is-lattes` (December 2026)

The saved golden answer for the Lattès filter is a **500 server error**,
because the Postgres backend still crashes on that filter (tracked in the
search-filter issue #367). The SQLite backend answers it normally, so this
one case fails on a correct file. Until #367 is fixed and the golden file is
re-captured, run:

```bash
python scripts/refresh_snapshot.py --data-version 2026.12.1 --skip-case search-is-lattes
```

and mention the skipped case in the handoff note. Remove the skip once the
golden file is updated.

## Handing the file off

Send the installer owner:

1. The file `data/exports/dads.sqlite`. It is gitignored; never commit it.
   Share it through the team's agreed channel.
2. The summary block printed by `refresh_snapshot.py`, including any
   skipped cases.

The installer build copies the file into the app's resources and points
`DADS_SQLITE_PATH` at it (see the desktop installer issue, #363). Do not
bundle a file that failed verify or golden without the tech lead's sign-off.

## Note for Dr. Hutz's group

The offline app is a **snapshot**. It can search and browse everything that
was in the database on the date in `data_version`: systems, their models,
graphs, families, and citations. It cannot connect to a live database or
pick up new data by itself. New data means a new `dads.sqlite` and a new
installer, produced with the steps above.

## Open follow-ups

- Re-capture the `search-is-lattes` golden file once #367 is fixed, then drop
  the skip.
- Golden covers 33 cases. Adding cases for the other filters fixed in #367
  (Chebyshev, Newton, dimension, families) would widen what a refresh proves.
- Running `refresh_snapshot.py` in CI would need a Postgres service in the
  workflow. It currently runs locally only.
