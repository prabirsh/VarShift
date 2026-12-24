# Architecture

VarShift is a small Python package with no runtime dependencies. Each module has one job and can be read on its own.

## Modules

| Module | Job |
| - | - |
| `inputs.py` | Decide what kind of description a piece of text is |
| `tidy.py` | Fix slips that have only one sensible reading, such as `braf val600glu`, and say what changed |
| `suggest.py` | When a description fails, offer what it probably meant, from the installed data |
| `hgvs.py` | Parse c., g. and p. change descriptions |
| `builds.py` | Contig names, lengths and accessions for hg19 and hg38; work out a VCF's build |
| `genome.py` | Read reference bases through a memory map. On a quick-start slice, a read it doesn't cover stops with `OutsideSlice` |
| `variant.py` | Check REF, trim and left-align |
| `transcripts.py` | Transcript model and the arithmetic between genome and c. or n. positions |
| `resolver.py` | Turn c., p. and rs input into normalised variants, keeping every candidate |
| `liftover.py` | Map a variant between builds and repeat the REF check |
| `consequence.py` | Effect, exon, and HGVS c. and p. names for one transcript |
| `store.py` | Read-only access to the local databases |
| `bigwig.py` | Read single values from a bigWig file, for phyloP |
| `annotate.py` | Run the steps for one variant and assemble the result |
| `priority.py` | Sort results for review, with reasons |
| `answer.py` | Sort one description's candidates into one answer (single, clear or choice), and lay out the card, the choice table and the summary line |
| `advanced.py` | What each advanced database is, how to get it, and which columns it adds |
| `links.py`, `data/links.json` | Build labelled reference links from templates |
| `vcf.py`, `batch.py` | Stream a VCF or a list, on several processes for a large file |
| `output.py`, `xlsx.py`, `report.py`, `data/report_template.html` | Write the screen card, Excel, the HTML report, TSV and JSON |
| `flags.py` | Each warning in plain words, with what to do |
| `commandline.py`, `cli.py` | Read the command line, and run each command |
| `term.py` | What kind of terminal this is: colour, width, and whether a person is there to answer. Nothing waits for an answer otherwise |
| `session.py` | The guided start: queries, choices, and saving the answers seen |
| `examples.py` | Every accepted way to write a variant, each with an example that a test annotates |
| `config.py` | Saved settings, and where the data folder is |
| `schedule.py` | `config autoupdate=`: registers, removes and describes the scheduled update. Starts only `schtasks.exe` or `crontab` |
| `updates.py` | The quick notice when a newer database exists, and what background updates did. **The only module that starts a process of its own, for the check and the background updater**, each with fixed arguments and no input about variants |
| `explain.py` | Print each step, file and query for one variant |
| `pipeline/fetch.py` | Downloads, in pieces over several connections where a server allows it, and the one-try check of whether a server answers. **The only module that opens a network connection** |
| `pipeline/builders.py`, `pipeline/advanced_builders.py` | Turn source files into databases |
| `pipeline/slice.py` | Cut the quick-start genome: windows around every exon and ClinVar position |
| `pipeline/pack.py` | Read the list of a ready-built data pack, and fetch, check and unpack its files |
| `pipeline/delta.py` | Apply a weekly delta: the changes from one ClinVar release to the next. Nothing downloads one yet |
| `quickstart.py` | What is still to come after a setup from a pack, how far it has got, and the words for it |
| `pipeline/updatecheck.py` | The background half of the update notice |
| `pipeline/background.py` | The background updater: `varshift update background`, at low priority, recording what it did |
| `pipeline/runlog.py` | The log each `setup`, `update`, `add` and background update keeps in `reports/`, with the traceback of anything that failed |
| `pipeline/changes.py` | What an update changed, compared with the database in use |
| `pipeline/fingerprint.py` | The content fingerprint of a database: a SHA-256 over its tables and rows, the same for two builds of the same release |
| `pipeline/benchmark.py` | Measure speed and memory on this computer |
| `pipeline/manager.py` | First setup, updates, rollback, checksums |
| `pipeline/selftest.py`, `data/known_variants.json` | Known variants, checked after setup and before each update |
| `pipeline/validate.py` | Measure accuracy against ClinVar's names |
| `pipeline/demo.py` | Build and run the demo with the same builders as a real setup |

## Data folder

```text
varshift-data/
  manifest.json          what is installed: which file is in use, versions, sizes, SHA-256 of each file, each database's content fingerprint, sources, licences
  genome/hg19.fa, .fai   uncompressed, for fast random access
  genome/hg38.fa, .fai
  genome/hg19.slice.fa   only after a quick start, until the whole genome replaces it
  db/                    each name also carries its version, as in clinvar.hg19.2026-11-08.sqlite
    transcripts.hg19.sqlite, transcripts.hg38.sqlite
    clinvar.hg19.sqlite, clinvar.hg38.sqlite
    liftover.hg19_hg38.sqlite, liftover.hg38_hg19.sqlite   installed once, so no version in the name
    genes.sqlite         HGNC, ClinGen, gnomAD constraint, HPO
    proteins.sqlite      UniProt, Pfam regions
    civic.sqlite
    dbsnp.hg19.sqlite, revel.hg38.sqlite, ...   only the advanced databases you added
  scores/                phyloP, if you added it, as the original bigWig files
  update_status.json     what the last update check found
  update_events.json     what background updates did, for the notice and varshift status
  downloads/             files under way; pack-progress.json says how far the whole genome has got after a quick start
  reports/               a report and a log of each setup and update, and what each update changed; the last 20 logs are kept
```

One file per source and build means a weekly update replaces only what changed. A new version is written under a new name and switched in by saving the manifest, so a process already running keeps the file it opened, and an update never disturbs it.

## Design decisions

**Why own the HGVS code instead of wrapping VEP?** VEP needs a Perl stack and a large cache per build, which was a poor fit for a laptop with 4 GB of RAM. The accuracy risk of writing this ourselves is real, so `validate` measures it against ClinVar on every change.

**Why SQLite?** It comes with Python and needs no server. On a WSL Linux disk, a lookup measured 27 microseconds. Files open read-only, so nothing can change the data during a lookup. [How lookups work](how-lookups-work.md) goes through it step by step.

**Why only standard-library code?** A tool that handles patient data benefits from having no packages to install beyond Python, and no dependency chain to trust. It also makes `git clone` and one install script all that's needed, on Linux and Windows alike.

**Why keep every candidate?** Picking one DNA change for a protein name would hide real ambiguity, so candidates are ranked and all shown.

**Why word options instead of dashed ones?** `build=hg19 out=results.xlsx` reads the same on every system and needs no explaining, and the same style works in Bash, PowerShell and Command Prompt. Anyone who types dashes out of habit is still understood.

**Why spawn for worker processes?** A forked child would inherit open SQLite connections, which SQLite warns against. Spawned workers open their own, on every system.

**Why an interactive HTML file rather than a local server?** It needs nothing running, and can be emailed or filed with a case. [The options that were weighed](design-choices.md#how-results-should-be-shown).

**Why no merged verdict?** BRAF V600E shows why: ClinVar's aggregate says "Conflicting classifications of pathogenicity", while cancer sources call it oncogenic. A single merged answer would hide that disagreement.

**Why does the 3' rule cross exon-intron junctions?** To match how ClinVar names variants. The consequence check looks at both ends of a repeat, so a deletion that could sit on a splice site reports that, on either strand.

**Why fingerprint a database's rows and not its file?** Two builds of the same release hold the same rows but rarely the same bytes: SQLite lays out pages, free space and statistics as it goes. A SHA-256 of the file says whether a download arrived whole. The content fingerprint says whether two databases hold the same data, which is what a weekly update applied as a list of changes must prove before it is used. Genomes and chain files are installed once and never patched, so they have only the file's SHA-256.

**Why does a traceback go only into the log?** The message on screen says what went wrong and what to do next. A traceback there tells most people nothing and alarms some. The log keeps it for whoever looks into the problem, with the home folder written as `~` so it can be sent with a report.

**Why does setup carry on past a failed database?** A home connection meets a server that is down for an hour more often than one that stays down. Stopping at the first failure threw away the rest of a 45-minute setup. Carrying on, keeping the failed database's downloads and building only what is missing next time costs nothing on a run that works. Second addresses are used only for a server that doesn't answer, never for a missing file or a failed checksum, which a copy can't put right.

**Why install a slice of the genome first?** The genome is most of the download, and most lookups need a small part of it. The slice holds every exon and ClinVar position, so answers there are the whole genome's. Anywhere else VarShift stops with a message instead of reading bases it doesn't have. When the whole genome is ready, one save of the manifest switches to it. A process that opened the slice looks at the manifest again when it meets a position outside, and carries on with the whole genome.

**Why trust a ready-built file?** Not because of where it comes from. A pack's list gives each file's size and SHA-256, packed and unpacked, and a file that differs isn't installed. The list itself is trusted because it comes over HTTPS from this project's own releases, so whoever can publish there can change both. For data straight from each source, use `from=sources`.

**Why does a weekly delta name no tables of its own?** A delta is a small SQLite file from the internet that changes a database people rely on. So VarShift uses only its rows. The tables and columns are listed in `pipeline/delta.py`, a file with any other is refused before anything is written, and every statement is put together from that list. The changes go into a copy, never the database in use, and the copy must end with the content fingerprint of the new release. If it doesn't, it is deleted. `tools/build_delta.py`, which makes deltas, tries each one the same way before writing it.

**Why Ensembl chain files?** UCSC's are licensed for non-commercial use by independent researchers and nonprofits only. Ensembl's gave 100% agreement with ClinVar's hg38 positions on the test set.

**Why make large VCFs faster where they were made faster?** Profiling a whole hg19 setup showed that the first ideas, skipping positions far from any transcript and asking ClinVar once per batch, would each have saved 3% or less, so they weren't built. The time went on translating reference proteins, looking up the same transcripts again for neighbouring records, reading the same gene rows again, checking for a genome file on every record, and making each report cell safe for spreadsheets. Those were made quicker instead, and `tests/test_speed.py` checks byte for byte that the answers are the same as before.

## Memory

- VCFs and source files are read a line at a time.
- Reference bases come through a memory map, so only the pages read are loaded.
- The SQLite page cache is capped at 16 MB per database when reading.
- The sequence cache holds 128 transcripts.
- Up to 4,096 transcript models are kept, and the rows of up to 4,096 genes.
- Where records come close together, several in a row within 128 kb, the transcripts of up to 256 bins of the genome are kept, so a neighbour doesn't look them up again. A VCF with records far apart reads no whole bins.
- Each of these is emptied when it fills up and when the data is closed. None can go stale, since the data files are only read while annotating.

## Limits by design

- Only primary-assembly contigs get transcripts. Alt loci and patches are not annotated.
- Only curated RefSeq (`NM_`, `NR_`) and GENCODE transcripts. Model transcripts (`XM_`, `XR_`) are left out.
- Transcript sequence is taken from the genome. Where RefSeq notes that a transcript differs from the genome, the result is flagged.
