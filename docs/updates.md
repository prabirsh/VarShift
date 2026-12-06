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

The check sends only an ordinary request for each public file. Nothing about your variants or files goes with it, and a test reads the source to check this. To turn it off:

```bash
varshift config updates=off
```

If no check has been possible and your data is over 30 days old, the notice says that instead.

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

Any failure leaves what is installed untouched. Each run writes a report to `reports/` in the data folder.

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

An update that waits for your approval can be built and checked ahead of time, beside the current data, which stays in use until you approve. `varshift update check` then lists it as `prepared`, and `varshift update approve=transcripts` switches to it in seconds, with nothing to download. If a newer release has come out since, approving builds that one ahead instead, and you approve again once it is ready.

When you approve a transcript update, run `varshift validate` afterwards.

## Making it automatic

### Windows, native install or WSL

Cron inside WSL only runs while WSL is awake, so use Windows Task Scheduler. If the laptop was off at the scheduled time, Windows runs the task at the next chance. In **PowerShell**, from the `scripts\windows` folder of the repository:

For a native Windows install:

```powershell
powershell -ExecutionPolicy Bypass -File .\register-weekly-update.ps1 -DataDir C:\Users\YOU\varshift-data
```

For a WSL install:

```powershell
powershell -ExecutionPolicy Bypass -File .\register-weekly-update.ps1 -DataDir /home/YOU/varshift-data -WslCommand /home/YOU/.local/bin/varshift
```

If WSL reads its data from a Windows drive, such as `/mnt/i/varshift-data`, register the native task with that folder's Windows path instead. From WSL, `varshift update` refuses a Windows drive, because building there is slow and can run out of memory.

This runs every Sunday at 09:00. Change it with `-Day Monday -Time 20:00`, and use `-Distribution Ubuntu` if you have more than one WSL distribution. It needs no administrator rights.

```powershell
Start-ScheduledTask -TaskName 'VarShift weekly data update'
powershell -ExecutionPolicy Bypass -File .\register-weekly-update.ps1 -Unregister
```

The first line tries it now, and the second removes it.

### Linux

```bash
crontab -e
```

Add this line, with your own paths:

```text
0 9 * * 0  /path/to/VarShift/scripts/weekly-update.sh /home/me/varshift-data /home/me/.local/bin/varshift
```

The script exits with a non-zero status when something failed, so your scheduler can show it. It writes a dated log to `reports/` in the data folder.

## Sources changing their layout

Sources move files and rename columns without notice. Three things catch this:

- `tools/check_sources.py` asks every source whether its file is still there. A scheduled GitHub workflow runs it weekly.
- Builders check for the columns they need, and fail with a clear message rather than building an empty table.
- A broken source fails only its own database. Everything else carries on, and the current data stays in place.
