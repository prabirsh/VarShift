# Keeping the databases current

## How you find out

You don't need to remember. Before each annotation VarShift reads one small saved file, and if a newer version exists it prints a notice and then carries on:

```text
Update available: ClinVar, HGNC. These results use your installed versions.
  To update: varshift update    To hide this: varshift config updates=off
```

The same notice appears at the top of the HTML report and on the Summary sheet in Excel, so a reader can see which versions the results used.

It doesn't slow anything down:

| Step | What happens | Waits for the network? |
| - | - | - |
| Read the notice | Reads `update_status.json` from the data folder | No |
| Annotate | As usual, using what is installed | No |
| Check for news, at most once a day | A separate background process asks each source, using header requests (plus the folder listing for GENCODE and MANE), and saves the answer for next time | No: annotation doesn't wait for it |
| Update, when the check found something | Once the run has finished, the background updater downloads, builds, tests and switches in the new data, at most once an hour | No: it starts after the run and returns at once |

The check sends only an ordinary request for each public file. Nothing about your variants or files goes with it, and a test reads the source to check this. You choose how much happens on its own:

```bash
varshift config updates=on       # the default: check daily, and update in the background
varshift config updates=check    # check daily and tell you; update only when you run varshift update
varshift config updates=off      # neither
```

If no check has been possible and your data is over 30 days old, the notice says that instead.

## The background updater

With `updates=on`, once `varshift annotate` or the guided start has finished and the last check found a new release, VarShift starts `varshift update background` as a separate process, with no window, and returns at once. It does what `varshift update` does, unattended, at low priority: below normal and in background mode on Windows, `nice 19` elsewhere, so the computer stays as quick as before for everything else.

- Automatic updates are switched in. A run already going, such as a guided start left open, finishes on the data it opened, and says once `New data was installed in the background; it will be used from your next session.`
- Updates that need your approval, such as transcripts, are built and checked ahead and kept ready, so approving one takes seconds.
- After a setup from [ready-built data](run-guide.md#2-set-up-the-databases), it first fetches the whole genome, which that setup left for later. It does so with `updates=check` and `updates=off` too, since that is the rest of a setup and not an update. ClinVar and the other databases built with the whole genome wait for it; the rest are updated meanwhile if it can't be had.
- Before downloading, it checks there is room for the downloads and the new builds, with a tenth to spare. If there isn't, it says so once and tries again after a later run.
- A setup or update already running in the folder wins: the updater stops at once and looks again next time.
- A database whose update failed waits a day before it is tried again.
- A release you went back from with `varshift rollback` is left alone. `varshift update` still applies it when you run it.
- From WSL, a data folder on a Windows drive isn't updated, as with `varshift update`: the notice says once to update from PowerShell.
- If it is stopped part way, by a restart or a closed laptop, the current data is untouched, and the next run uses the finished download again.
- Each run keeps a log in the data folder's `reports/`, named `background-` and the time, since nothing is on a screen. `varshift doctor` shows the last run, the last failure and the log of each.

What an update in the background did is told the same way. An update or a failure is told once:

```text
Updated in the background on 9 November: ClinVar hg19 2026-11-08, 87 variants reclassified. See: varshift changes
The background update of CIViC failed: connection refused. It will try again tomorrow.
```

A build that is ready and waits for your approval is told on every run until you use it:

```text
Ready to switch: transcripts (hg19), MANE Select changes for 14 genes. To use it: varshift update approve=transcripts
```

`varshift status` lists everything background updates did in the last 30 days, including what was already told, and doesn't use up the one-time notices.

## What happens during an update

```mermaid
flowchart TD
    START["varshift update"] ==> CHECK["Ask each source: has this file changed? Headers, and two folder listings"]
    CHECK ==>|"No"| DONE["Nothing changes"]
    CHECK ==>|"Yes"| POLICY{"Update policy for this database"}
    POLICY ==>|"Automatic: ClinVar, HGNC, UniProt, CIViC, ClinGen, HPO"| DOWNLOAD
    POLICY ==>|"Your approval: transcripts, MANE, large advanced databases"| WAIT["Reported; waits for approve="]
    POLICY ==>|"Once: genomes, chain files"| SKIP["Reported; not rebuilt"]
    WAIT ==>|"approve="| DOWNLOAD["Download and check integrity"]
    DOWNLOAD ==> BUILD["Build beside the current database"]
    BUILD ==> SHRINK{"Did it shrink by more than 10%?"}
    SHRINK ==>|"Yes"| KEEP["Keep the current data; report why"]
    SHRINK ==>|"No"| TEST{"Known variants pass on the new file?"}
    TEST ==>|"No"| KEEP
    TEST ==>|"Yes"| COMPARE["Compare with the current data; save what changed"]
    COMPARE ==> SWITCH["Switch to the new file; keep the old one beside it"]
```

Any failure leaves what is installed untouched. Each run writes a report and a log to `reports/` in the data folder. `varshift update check` changes nothing, so it keeps no log.

Each new build's content fingerprint, a SHA-256 over its tables and rows, is kept in `manifest.json`. Two builds of the same release have the same one, so it can show that a database changed in place holds exactly what a fresh build would. A database installed before fingerprints were kept gets one at the end of the next update, once, which adds about a minute for hg19, most of it for ClinVar.

"Has this file changed?" is answered from the file's ETag and date. A server that sends neither, or dates the file with the moment you asked, as ClinGen does for its gene-validity file, can't say. Such a file counts as changed once a week, so it is read again weekly rather than on every check.

## Commands

```bash
varshift update check                  # what is new, with sizes and build times; changes nothing
varshift update                        # apply the automatic ones; in a terminal it asks first
varshift update yes                    # the same, without the question
varshift update approve=transcripts    # also apply transcript updates
varshift update approve=dbsnp          # one advanced database
varshift changes                       # what the latest updates changed
varshift rollback                      # go back to the previous data
```

`varshift update check` gives each update's download size, from the server's headers, and how long its last build took, as in `clinvar.hg19  new version  412 MB, about 10 min to build`. The size counts every file the rebuild downloads, not only the one that changed. In a terminal, `varshift update` says what it will update and asks first, as in `Download 412 MB and build for about 35 min? [Y/n]`; Enter means yes. Scripts, pipes and `yes` never ask. The time leaves out the download, which depends on your connection.

A new version of a database is written beside the current one, under a name with its version, such as `clinvar.hg19.2026-11-08.sqlite`, and the switch is a single save of `manifest.json`. A run that already has the old file open finishes on it, on Windows too, and the next run uses the new one. The two previous versions of each database are kept, so `varshift rollback` only points back to the previous file, and running it again goes back one more update; nothing is moved or copied. Files nothing points to any more are deleted after each update and rollback, and one still open is left for the next time. The reference genomes and the hg19 to hg38 mapping are installed once and keep their fixed names. Each result records the data versions it used, so you can tell which data produced an older result.

## What changed

Before it switches to a new build, or keeps one ready for your approval, an update compares it with the database in use and saves a summary in `reports/` in the data folder. `varshift changes` shows the latest ones, newest first:

```text
clinvar.hg19, 2026-10-25 to 2026-11-08 (in use); compared on 2026-12-05
  Variants: 0 added, 2 removed, 16 reclassified
    12 VUS to Pathogenic or Likely pathogenic
    4 Benign or Likely benign to Conflicting
  Most reclassified: NRAS (16)
  Every reclassified variant: /home/me/varshift-data/reports/changes-2026-12-05-clinvar.hg19.tsv
  Records: clinvar 15,200 (-2), clinvar_names 2,106 (no change)
```

A ClinVar classification is grouped as Pathogenic or Likely pathogenic, VUS, Benign or Likely benign, Conflicting, or Other, as in the HTML report, and a variant counts as reclassified when it moves between groups. Pathogenic to Likely pathogenic doesn't count. The list has each reclassified variant's gene, position, old and new classification and review status, and its ClinVar link. For transcripts, the summary counts those added, removed and given a new version, and names the genes whose MANE Select transcript changes, which is what to look at before you approve one. Every other database gets its records gained and lost, table by table. In brackets, each summary says whether its build is in use, ready to switch to, or not in use any more, as after a rollback.

## Which updates apply on their own

| Policy | Databases | Why |
| - | - | - |
| Automatic | ClinVar, HGNC, UniProt, CIViC, ClinGen, HPO, Cancer Hotspots, DECIPHER, ClinGen classifications | Small and frequent, and don't change how variants are named |
| Your approval | RefSeq, GENCODE, MANE, dbSNP, gnomAD, 1000 Genomes, REVEL, AlphaMissense, phyloP | Transcript releases can change c. and p. names you have already reported, and the others are very large downloads |
| Once | Reference genomes, chain files | Not expected to change |
| Your own file | COSMIC, Census, fusions, OMIM, SpliceAI, PrimateAI | They need your account, so VarShift can't fetch them. To update one, download the new release and run `varshift add` again |

An update that waits for your approval is built and checked ahead of time by the background updater, beside the current data, which stays in use until you approve. `varshift update check` then lists it as `prepared`, and `varshift update approve=transcripts` switches to it in seconds, with nothing to download. If a newer release has come out since, approving builds that one ahead instead, and you approve again once it is ready.

When you approve a transcript update, run `varshift validate` afterwards.

## Making it automatic

The background updater runs only after you use VarShift. To update on a schedule as well, even in weeks you don't run it:

```bash
varshift config autoupdate=weekly    # every Monday at 12:00
varshift config autoupdate=daily     # every day at 12:00
varshift config autoupdate=off       # remove it
```

This registers one job that runs `varshift update background` for your data folder, with the same low priority, lock and checks as after a run. Nothing is registered until you run it, because it changes your computer's schedule. It says what it registered, `varshift config` shows the choice, and `varshift status` shows the schedule and when an update last ran. It needs no administrator rights.

| System | Where the job goes | A missed start |
| - | - | - |
| Windows | Task Scheduler, as `VarShift data update`, running `pythonw.exe` so no window opens | Runs as soon as possible after it, so a laptop that was off catches up. On battery it waits until you plug in |
| WSL | Task Scheduler too, as `VarShift data update (WSL Ubuntu)`, which starts this distribution's Python through `wsl.exe`. A console window shows while it runs | The same |
| Linux and other systems | One line in your crontab, marked `# VarShift data update` | Cron doesn't make it up. The updater after each run covers that |

The job names the data folder, because a scheduled job doesn't see the `VARSHIFT_DATA` of your shell. Run the command again after you move the data. From WSL, a data folder on a Windows drive, such as `/mnt/i/varshift-data`, is refused: run `varshift config autoupdate=weekly` from PowerShell instead, which uses the same folder.

Until now this was done with two scripts in `scripts/`, which still work for this release and will then be removed. If you registered the weekly task with `register-weekly-update.ps1`, remove it once you have run `varshift config autoupdate=weekly`, so updates don't run twice. From `scripts\windows`, in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\register-weekly-update.ps1 -Unregister
```

On Linux, delete the `weekly-update.sh` line with `crontab -e`.

## Sources changing their layout

Sources move files and rename columns without notice. Three things catch this:

- `tools/check_sources.py` asks every source whether its file is still there. A scheduled GitHub workflow runs it weekly.
- Builders check for the columns they need, and fail with a clear message rather than building an empty table.
- A broken source fails only its own database. Everything else carries on, and the current data stays in place.
