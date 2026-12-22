# Benchmarks and system requirements

Run `varshift benchmark` to measure your own computer. Unless a section says otherwise, the VarShift figures below come from one laptop: Intel i3-7020U (2 cores, 4 threads, 2.3 GHz), 3.9 GB of memory, SSD. WSL had 1.8 GB of that memory. The test VCFs hold public ClinVar records from the 12 demo genes, on the demo data.

**These are gene-dense records on small databases.** Full databases and the first run after a reboot will be slower, and records outside genes should be faster. [A whole hg19 setup](#a-whole-hg19-setup) measures both, on a newer laptop.

## Speed

| One variant | WSL, Linux disk | Windows, native |
| - | -: | -: |
| Typical, median of 299 | 1.9 ms | 1.9 ms |
| Slowest of 299 | 12.0 ms | 7.3 ms |

| 3,000 records, one process | WSL, Linux disk | Windows, native |
| - | -: | -: |
| To TSV | 11.4 s | 11.9 s |
| To Excel | 20.3 s | 15.5 s |
| To HTML report | 12.2 s | 10.4 s |
| To JSON Lines | 11.5 s | 10.6 s |

### A larger VCF: 30,000 records

The last row is what you get by default, since a VCF over 1 MB uses up to 4 processes and writes all three reports.

| Output and processes | WSL, Linux disk | Windows, native | Peak memory |
| - | -: | -: | -: |
| TSV, 1 process | 155.9 s | 112.8 s | About 50 MB on Windows |
| TSV, 2 processes | 137.2 s | Not measured | |
| TSV, 4 processes | 83.0 s | 59.8 s | 88 MB on Windows, main process |
| All three reports, 1 process | 276.3 s | Not measured | 472 MB |
| **All three reports, 4 processes** | **169.8 s** | **126.9 s** | 532 MB on WSL, 484 MB on Windows, main process |

This laptop has 2 physical cores, so 4 processes gave about 1.9 times the speed for TSV. Each worker also uses about 75 MB. On a small file, starting the processes uses up the gain, so VarShift uses one process under 1 MB.

The reports for those 30,000 records came to 35.8 MB for `report.html`, 12 to 13 MB for `results.xlsx` and 51.9 MB for `results.tsv`.

## A whole hg19 setup

Measured on 21 December 2026 on a newer laptop: Intel Core 5 210H (4 performance cores with 2 threads each, and 4 efficiency cores), 16 GB of memory, Windows 11, Python 3.12, with a complete hg19 setup. Runs were kept to the performance cores, since the others run the same work 1.5 to 2.5 times slower. The clock speed drifts from run to run, so the old code and the new were run in turn and compared in pairs.

**The first run after a restart mostly waits for the disk.** 3,000 ClinVar records took 29 s the first time and 3.4 s just after. The figures below are from later runs.

### Before and after the speed-ups of 21 December

`varshift benchmark records=30000` annotates 30,000 public ClinVar records spread over the genome. These are its second round on each version; the first round of the old code was the cold run, at 97.3 s for TSV.

| Output | Before | After | Faster by |
| - | -: | -: | -: |
| TSV, 1 process | 41.3 s | 29.3 s | 1.41 times |
| Excel, 1 process | 90.2 s | 82.1 s | 1.10 times |
| HTML report, 1 process | 59.0 s | 54.7 s | 1.08 times |
| JSON Lines, 1 process | 39.1 s | 31.3 s | 1.25 times |
| TSV, 4 processes | 12.2 s | 9.8 s | 1.24 times |
| All three reports, 4 processes | 85.8 s | 82.9 s | 1.03 times |
| One variant, median of 300 | 0.9 ms | 0.6 ms | 1.5 times |

Three more VCFs, written to TSV. Each was timed three times on each version, and the last column is the median of the three pairs.

| VCF | Processes | Before | After | Faster by |
| - | -: | -: | -: | -: |
| 30,000 records, one about every kilobase | 1 | 20.1 s | 10.3 s | 1.96 times |
| The same | 4 | 4.8 s | 2.8 s | 1.76 times |
| 3,000 ClinVar records | 1 | 5.4 s | 4.0 s | 1.18 times |
| The same | 4 | 2.6 s | 2.3 s | 1.11 times |
| 3,000 random positions | 1 | 3.6 s | 2.8 s | 1.30 times |
| The same | 4 | 1.8 s | 1.7 s | 1.13 times |

Every output of the new code was the same, byte for byte, as the old code's.

**With all three reports, writing them sets the pace.** The main process writes Excel and the HTML report while the workers annotate. 30,000 ClinVar records took 83 s that way against 10 s to TSV alone, and the record-every-kilobase VCF 39 s against 2.8 s. For a large VCF where only the table is needed, `out=results.tsv` is much faster.

**Memory.** The record-every-kilobase VCF with all three reports and 4 processes used 408 MB at most across all five. The transcripts kept for neighbouring records came to under 7 MB. `varshift benchmark` reports 1,215 MB for its own process, before and after alike; that process also picks its test records from ClinVar's 1.6 GB database and runs every output in turn.

### On WSL

The same laptop's WSL (Python 3.14) read the same folder on the Windows drive through `/mnt/p`, which is slow for first reads ([why](#data-on-a-windows-drive-used-from-wsl)). Two pairs of each, after a warm-up run, medians:

| VCF | Processes | Before | After | Faster by |
| - | -: | -: | -: | -: |
| 10,000 records, one about every kilobase | 1 | 11.2 s | 4.2 s | 2.7 times |
| The same | 4 | 2.4 s | 1.4 s | 1.7 times |
| 3,000 ClinVar records | 1 | 15.5 s | 15.0 s | 1.03 times |
| The same | 4 | 4.4 s | 3.9 s | 1.14 times |

The ClinVar runs spent about 5.5 s of each 15 s working; the rest went on reading through `/mnt/p`, which no change to the code can save. `varshift benchmark records=30000` ran once on each version: with 4 processes, TSV took 18.9 s before and 15.5 s after, and all three reports 54.9 s and 49.2 s; one variant took 1.5 ms and 1.1 ms. The outputs were the same, before and after, and the same as on Windows.

### A whole genome, estimated

A 30x genome VCF holds about 5 million records, mostly outside genes, so the record-every-kilobase VCF is the closer model. ClinVar's records all sit in or near genes and give the slow end. With 4 processes on this laptop:

| Output | Before | After |
| - | -: | -: |
| TSV | 13 to 34 min | 8 to 27 min |
| All three reports | About 36 min | About 29 min |

The TSV range runs from the record-every-kilobase rate to the ClinVar rate. For all three reports, Excel stops at 1,048,576 rows and the HTML report keeps 20,000, so later rows cost little more than TSV: about a million rows at the slower pace and the rest at the TSV pace, at the record-every-kilobase rates. These are estimates from 30,000 records, not a measured genome.

**What this says about a compiled core.** The roadmap's trigger was a whole genome taking more than an hour on a 4-core laptop. On this laptop the estimates stay under an hour, and did before these changes too. On the older laptop above they don't: it managed about 500 records a second on the demo data, 3 to 4 hours for a genome, and a whole setup costs more. So the answer depends on the computer. The planned Rust engine is to be measured on a real genome, Genome in a Bottle's HG002, before it is released.

## Compared with published figures

These come from other people's papers, on other data and hardware. **They are not head-to-head results.** Tools were not re-run for this page.

### Agreement with ClinVar's names

| Tool | c. names | p. names | Source |
| - | -: | -: | - |
| ANNOVAR | 75.3% | 98.1% | 164,549 two-star ClinVar variants, [Human Genomics 2025](https://pmc.ncbi.nlm.nih.gov/articles/PMC12181866/) |
| SnpEff | 98.8% | 98.6% | Same |
| VEP | 97.7% | 99.1% | Same |
| VarShift, SNVs | 99.94% | 99.81% | 20,027 names across hg19, [validation](validation.md) |
| VarShift, indels | 98.80% | 96.79% | Same |

VarShift's sample is much smaller than the study's, covers hg19 only and has no review-star filter, so these figures aren't directly comparable. Run `varshift validate` to measure your own.

### Time for a 30x genome on one core

| Tool | Time | Source |
| - | -: | - |
| Nirvana | 7 min | [Nirvana paper, ACM BCB 2017](https://doi.org/10.1145/3107411.3108204) |
| SnpEff | 15 min | Same |
| ANNOVAR | 67 min | Same |
| VEP | 18 h | Same |

VarShift is a Python program and isn't built to win this. At the TSV rates above with 4 processes, about 5 million records would take around 3 to 4 hours on the older laptop, if every record were as slow as these gene-dense ones. On the newer laptop with a whole hg19 setup, the estimate is 8 to 30 minutes ([a whole genome, estimated](#a-whole-genome-estimated)). Its strengths are single variants and exome-sized files on an ordinary laptop.

## Setup time

A complete hg19 setup ran on 2 November 2026, on the laptop above, natively on Windows with the data on a second drive, at about 2.3 MB/s. It took 44 minutes, including a restart that repeated about 3 of them, and ended with all 5 hg19 known variants passing. hg38 hasn't been timed, so its figures are estimates.

| Step | Time | Size kept | Notes |
| - | -: | -: | - |
| hg19 reference | 11 min | 3.0 GB | About 7 of them downloading |
| Genes, CIViC | 2 min | 15 MB | |
| UniProt, Pfam | 2 min | 20 MB | The old 4.7 GB Pfam read was on course for 12 to 14 hours |
| Transcripts | 6 min | 94 MB | 82,539 RefSeq and 196,483 GENCODE transcripts |
| ClinVar | 20 min | 1.6 GB | 5 downloading and 15 building, for 4.6 million records |
| **Total for one build** | **41 min** | **4.7 GB** | |

The build steps peaked at 316 MB of memory, measured in WSL.

### Data on a Windows drive, used from WSL

It works, and setting up from PowerShell and then reading the same folder from WSL is the practical way to do it. Building from WSL is the slow part. Measured on the same data on `I:`:

| Task | PowerShell | WSL through `/mnt/i` |
| - | -: | -: |
| First read of a place in the reference | 0.45 ms | 7 ms, or 54 ms with WSL's memory nearly full |
| The same place again | | 0.007 ms |
| Building one test index of 600,000 rows | 2.4 s | 65 to 96 s |
| One `varshift annotate` command, start to finish | | About 2 s, mostly loading the code through the same link |
| Copying the 3.2 GB reference into WSL | | 13 min |

## System requirements

| Need | Minimum | Notes |
| - | - | - |
| System | Ubuntu or similar Linux, WSL, or Windows 10 and later | PowerShell and Command Prompt both work |
| Python | 3.10 or newer | Nothing else to install |
| Memory | 2 GB free for a large VCF | Measured at under 150 MB per process for one report on 3,000 records, and about 500 MB plus 75 MB per worker for all three reports on 30,000, on the demo data. On a whole hg19 setup, all three reports on 30,000 records took 277 MB for the main process and about 56 MB for each of 4 workers. The HTML report keeps up to 20,000 rows in memory, so this should level off beyond that size. For a very large VCF on a tight machine, add `out=results.tsv`. Setup peaked at 316 MB |
| CPU | Any | More cores help on a large VCF, up to 4 by default |

Disk and download depend on what you choose. Download sizes were read from each server. Disk sizes were measured for hg19 and are estimates for hg38.

| You choose | Download | Kept on disk | Free during setup |
| - | - | -: | -: |
| hg19 | 1.7 GB | About 5 GB | About 15 GB |
| hg38 | 1.9 GB | About 5 GB | About 15 GB |
| Both | 3.0 GB | About 10 GB | About 25 GB |

Advanced databases add to this, from under 5 MB (Cancer Hotspots) to 59 GB read for gnomAD. See [data sources](data-sources.md#advanced-databases).
