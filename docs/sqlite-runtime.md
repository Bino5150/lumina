# SQLite Runtime Maintenance

Python's `sqlite3` module uses a native SQLite library supplied by its Python
installation. Installing Lumina's pip requirements does not upgrade that
library. Check with the same interpreter that will launch Lumina:

```bash
python scripts/check_sqlite_runtime.py --json
```

This opens only an in-memory database. It does not import Lumina configuration,
touch your saved state, install packages, call a provider or restart anything.
The default check rejects the known SQLite 3.51.0/3.51.1 concurrent WAL
connection-open/close regression. A passing default result means that specific
version regression was not detected; it is not full application acceptance or
a general compatibility guarantee for every other SQLite build.

The upstream correction first shipped in
[SQLite 3.51.2](https://sqlite.org/releaselog/3_51_2.html). The
[upstream report](https://sqlite.org/forum/info/7497f8f6052ed70a763672edffb414ec6c6834037cf2d7d4e5b486284fcc6b7a)
includes native opening and closing stacks for the mutex-order deadlock.
Increasing a SQL busy timeout does not repair that internal mutex inversion.

## Validated Linux Conda runtime

[The versioned manifest](../runtime/sqlite-conda-linux-64.json) identifies the
Anaconda main Linux x86-64 archives, SHA-256 checksums and native library that
were validated together:

| Package | Version | Build |
|---|---|---|
| sqlite | 3.54.1 | h795bf6d_0 |
| libzlib | 1.3.2 | h47b2149_0 |
| zlib | 1.3.2 | h47b2149_0 |
| ncurses | 6.6 | hfaaeb4e_0 |

The three companion packages satisfy this SQLite build's dependencies. They
are not permission to update other dependencies. These identities apply to
this Linux Conda build; do not install these archives on macOS, Windows or a
different architecture. The manifest is a tested package selection, not an
automatic updater or an instruction to change a running environment.

For this managed selection, also run:

```bash
python scripts/check_sqlite_runtime.py --managed --json
```

Managed mode checks the interpreter's prefix, all four Conda records, SQLite
source ID, and the actual loaded native library path and hash. The source ID
must match the validated 3.54.1 build, not merely a separately installed
`sqlite3` command-line executable. It fails when those identities are missing
or differ. Future managed-build changes require a new manifest and verification.

The corrected library passed synthetic concurrent same-file, separate-file,
and mixed read/write WAL workloads, including a separate heartbeat database;
unclean-shutdown WAL recovery; and isolated rollback/re-upgrade and Qt ABI
checks. An intermittent baseline non-reproduction is not proof the old defect
is absent. These checks do not replace application verification.

## Controlled maintenance

1. Record the exact Python prefix, package inventory/history, loaded library,
   source version, active PIDs and data-folder selection. Review a targeted
   dependency-solver dry-run. Reject unrelated additions, removals or upgrades;
   do not use a broad environment update.
2. Freeze inputs and retain both forward and rollback package archives with
   their verified hashes. Rehearse the exact transaction in an isolated
   environment using copied files. Recheck the live prefix for drift before
   applying an approved transaction.
3. Shut down only the identified application process using the approved
   recovery procedure. Confirm exit. Preserve databases and matching WAL, SHM
   and journals together, plus private preferences/identity/authority state.
   Do not delete WAL files or copy a database alone as its rollback snapshot.
4. Verify raw-copy hashes, recover disposable faithful copies with corrected
   SQLite, and run full integrity and foreign-key checks there. Preserve raw
   evidence unchanged. A failure blocks startup; do not repair or restore state
   silently.
5. Apply only the reviewed package identities through Conda. Keep native exits
   and package changes, including failed attempts. Never replace a loaded shared
   object manually. Verify all untouched package records and Python
   distributions remain unchanged, then run the managed runtime preflight.
6. Start the explicitly selected source/data roots under the approved initial
   containment. Verify GUI responsiveness, context-meter refresh, saved-chat
   readability, suspension heartbeat and actual library identity. Retain
   unknown expenditure outcomes and consequential-effect receipts. Do not
   replay an already delivered action to test recovery.

A Conda prefix can be shared by the relay, watchdogs and other applications.
An update changes that prefix for future loads while existing processes may
retain old mapped libraries. Inventory those consumers; an application restart
does not authorize restarting unrelated services or prove they are repaired.

If Conda refuses an operation in its own base environment because a required
dependency lacks a Conda record, inspect its existing pip/Conda metadata first.
Do not disable protection checks, counterfeit records or reinstall extra
packages just to force the planned update through. Conda 26.1.1's optional
PyPI interoperability loader can delete stale records while scanning; enabling
it can exceed a narrowly approved package transaction. A healthy separate
maintenance Conda environment can manage the target with `--prefix`, keeping
native checks enabled and preserving the same approved archive selection.
Rehearse that installer route, verify the target's actual existing dependencies
and compare all untouched records/files afterward. Its tooling packages belong
in the isolated maintenance prefix, not the application prefix.

Initial network isolation intentionally prevents model access. If Wire is also
pointed at an empty private state directory, it cannot connect to the real
relay. Connection failures in this phase are not live provider acceptance.
Messages or retries entered while offline may create conservative unknown
accounting receipts; preserve them. Re-enabling connected operation is a
separate operational boundary and may permit saved autonomy settings to spend
under the owner's Pulse policy.

Rollback restores only the captured package builds, with the application
stopped. Restoring a known affected SQLite release does not make it safe for
continued concurrent operation. Restoring data requires its own recovery
decision, including revision/invalidation safeguards; do not automatically
replace databases or resurrect old authorization.
