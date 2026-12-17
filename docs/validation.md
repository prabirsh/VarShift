# Validation

This page says what was tested, how, what came out, and what hasn't been proven.

**VarShift has not been validated for clinical use.** A laboratory using it for patient care must do its own validation.

## Whole-genome sample

On 2 November 2026, `varshift validate sample=20000` ran on a complete hg19 setup. It takes evenly spaced names from all of ClinVar, 20,027 in this run, so it is a much harder test than the 12 genes below. hg38 hasn't been measured this way, and no cross-build check was possible with one build installed.

The first run found that transcripts with a gap against hg19 were numbered wrongly. That was fixed the same day, and the same names were measured again. The full report, with examples from every remaining mismatch group, is in [validation-results/clinvar-hg19-whole-genome.md](validation-results/clinvar-hg19-whole-genome.md).

| Test | What it checks | Before the fix | Passed | Rate |
| - | - | -: | -: | -: |
| `forward_c_snv` | Genome position gives ClinVar's c. name | 99.51% | 18,527 of 18,539 | 99.94% |
| `forward_c_indel` | The same, for indels | 98.09% | 1,396 of 1,413 | 98.80% |
| `forward_p_snv` | Genome position gives ClinVar's p. name | 99.38% | 14,982 of 15,010 | 99.81% |
| `forward_p_indel` | The same, for indels | 95.98% | 964 of 996 | 96.79% |
| `reverse_c_snv` | c. name gives ClinVar's position | 99.51% | 18,527 of 18,539 | 99.94% |
| `reverse_c_indel` | The same, for indels | 98.87% | 1,407 of 1,413 | 99.58% |
| `reverse_p_snv` | ClinVar's position is among the candidates for its p. name | 99.83% | 15,022 of 15,048 | 99.83% |
| `reverse_p_indel` | The same, for indels | 99.50% | 991 of 996 | 99.50% |
| `consequence_snv` | Effect agrees with ClinVar's molecular consequence | 99.81% | 18,529 of 18,564 | 99.81% |
| `consequence_indel` | The same, for indels | 99.21% | 1,387 of 1,398 | 99.21% |

### Transcripts with a gap against the genome

1,231 of the RefSeq transcripts on hg19, 306 of them MANE Select, don't align to the genome base for base: the transcript has bases the genome lacks, or the reverse. RefSeq's exon rows hide this, sometimes by skipping two genome bases where the transcript has one extra, which looks like a tiny intron.

VarShift used to count along those exon rows, so everything after a gap was off by its length. In ALMS1 `NM_001378454.1`, `chr2-73675519-A-G` was named `c.1862A>G` and `p.Tyr621Cys`, where ClinVar has `c.1865A>G` and `p.Tyr622Cys`. Worse, a c. name given as input could land a few bases away: of 25 such mismatches listed, 17 were refused and 8 were placed 3 bases off.

Now VarShift reads RefSeq's own alignment, its `cDNA_match` rows, and numbers through it. Bases the genome lacks are kept as unknown, so later codons stay in frame. Along whole genes, ClinVar's exonic names now agree on 6,258 of 6,259 in ALMS1, 852 of 852 in SHANK3 and 200 of 200 in SRD5A2. A change that touches the gap itself gets the warning `transcript_gap_here` instead of a name. hg38 uses the same code, but hasn't been measured.

### What the mismatches are

Every mismatch left in the four `forward` tests, sorted by cause:

| Cause | c. SNV | c. indel | p. SNV | p. indel |
| - | -: | -: | -: | -: |
| A transcript with a gap against hg19 | 6 | 0 | 7 | 2 |
| The same change, spelled or placed differently | 0 | 16 | 0 | 28 |
| No p. name, because the transcript has an in-frame stop on hg19 | 0 | 0 | 19 | 0 |
| Other, including transcripts placed differently on hg19 | 6 | 1 | 2 | 2 |
| **Total** | **12** | **17** | **28** | **32** |

- **Gaps, what's left:** two are ClinVar's own SHANK3 intronic names, which disagree with its exonic names on the same exon (`c.2301-2` next to `c.2336`). Three place the gap one base differently inside a repeat, which the alignment leaves open. The rest are transcripts where hg19 lacks a large part of the coding region, so they get a warning instead of a protein name.
- **Same change, spelled differently:** ClinVar's `p.Glu43_Ser44insGlu` is VarShift's `p.Glu43dup`, its `p.Ser290delinsArgTer` is VarShift's `p.Ser290ArgfsTer2`, and its `c.1366-23dup` is VarShift's `c.1366-15dup`, moved to the 3' end of the repeat. Counting these as agreement gives 99.93% for c. indels and 99.60% for p. indels.
- **No p. name:** VarShift refuses to translate a transcript with an in-frame stop on hg19 and flags it `cds_internal_stop`. This covers selenoproteins such as SELENON, and genes such as ACTN3.
- **Results on these transcripts still carry `transcript_differs_from_genome`,** because the genome's bases can differ from the transcript's. Check any change close to the difference.

Names on a different transcript version are scored separately in the report, 53 names here, for the reason given under [lower scores on other versions](#lower-scores-on-other-versions).

## 12-gene test set

- **Genes:** BRAF, KRAS, NRAS, EGFR, TP53, PIK3CA, IDH1, BRCA1, BRCA2, JAK2, KIT, PTEN, with a mix of forward-strand and reverse-strand genes.
- **Sequence:** real hg19 and hg38 windows around each gene, from UCSC.
- **Transcripts:** the real RefSeq annotation files, filtered to these genes.
- **ClinVar:** every record in those windows (ClinVar version 2026-10-25, about 61,000 per build).
- **Names:** ClinVar's own c. and p. names, from the first 30 MB of `variant_summary`, giving 13,724 usable names per build.
- **Bias:** those names are ClinVar's oldest records, in well-studied genes, which is why this set scores higher than the whole-genome sample. It is also the only test so far on hg38 and of mapping between builds.

Date: 1 November 2026. Python 3.14.4 on WSL (Ubuntu 26.04). The whole run was repeated from freshly downloaded sources after the last code change on that date, and gave the same numbers.

## Results on the 12 genes

The full report, with examples from every mismatch group, is in [validation-results/clinvar-12-genes.md](validation-results/clinvar-12-genes.md).

| Test | What it checks | hg19 | hg38 |
| - | - | -: | -: |
| `forward_c_snv` | Genome position gives ClinVar's c. name | 99.98% (9,085 of 9,087) | 99.99% (9,086 of 9,087) |
| `forward_c_indel` | The same, for indels | 99.83% (4,022 of 4,029) | 99.83% (4,022 of 4,029) |
| `forward_p_snv` | Genome position gives ClinVar's p. name | 99.99% (6,945 of 6,946) | 99.99% (6,945 of 6,946) |
| `forward_p_indel` | The same, for indels | 99.45% (3,617 of 3,637) | 99.45% (3,617 of 3,637) |
| `reverse_c_snv` | c. name gives ClinVar's position | 99.99% (9,085 of 9,086) | 99.99% (9,086 of 9,087) |
| `reverse_c_indel` | The same, for indels | 99.93% (4,026 of 4,029) | 99.93% (4,026 of 4,029) |
| `reverse_p_snv` | ClinVar's position is among the candidates for its p. name | 100% (6,948 of 6,948) | 100% (6,948 of 6,948) |
| `reverse_p_indel` | The same, for indels | 100% (3,640 of 3,640) | 100% (3,640 of 3,640) |
| `cross_build_snv` | Lifted position equals ClinVar's position on the other build | 100% (9,653 of 9,653) | 100% (9,653 of 9,653) |
| `cross_build_indel` | The same, for indels | 100% (4,070 of 4,070) | 100% (4,070 of 4,070) |
| `consequence_snv` | Effect agrees with ClinVar's molecular consequence | 99.02% (9,072 of 9,162) | 99.02% (9,073 of 9,163) |
| `consequence_indel` | The same, for indels | 99.55% (4,002 of 4,020) | 99.55% (4,002 of 4,020) |

### How names were compared

To avoid counting spelling differences as errors, these are treated as the same:

- Any frameshift form: `p.Glu23fs`, `p.Glu23Valfs`, `p.Glu23ValfsTer17`.
- Any start-codon change: `p.Met1?`, `p.Met1Val`.
- A stop written as an insertion: `p.Glu4_Ser5insTer` and `p.Ser5Ter`.
- An extension with or without its length: `p.Ter9Gln` and `p.Ter9GlnextTer3`.
- Older names listing deleted bases: `c.548delG` and `c.548del`.
- ClinVar's repeat form, such as `c.3901ACT[1]`, counts as a match if it reaches the same genome position (84 names).

Not scored: 4 names using protein repeat notation, and names on other genes' transcripts that the 12-gene set doesn't include.

### What the mismatches are

- **`forward_p_indel`:** mostly a frameshift ending within a few codons, where ClinVar writes `p.Ser205delinsThrTer` and VarShift writes `p.Ser205ThrfsTer2`. Same protein, different spelling. One case, `c.75_80dup`, gets no protein name from VarShift.
- **`forward_c_indel`:** ClinVar names that weren't moved to the 3' end, `delins` where VarShift writes `inv`, and a deletion ClinVar names across two neighbouring exons (`c.8331_8332del`, which VarShift writes as `c.8330_8331del`).
- **`consequence_snv`:** nearly all are PTEN variants upstream of where the hg19 annotation starts that transcript. ClinVar's term comes from a longer, older version. This is a data difference.
- **One SNV in each test** has an ambiguous base in ClinVar (`c.4965C>R`).

### Lower scores on other versions

ClinVar sometimes names an older transcript version than the one installed. Those groups are scored separately and score much lower (31% to 68%), because UTR numbering shifts between versions. **This is a real limit:** `c.-1060C>G` on `NM_000314.4` is a different base from the same name on `NM_000314.8`. VarShift flags this as `transcript_version_substituted`. Check any result carrying that flag.

## Comparison with DRAGEN

Run on local annotated VCFs from the author's samples. Only counts are recorded.

- 16 variants fell inside the 12 genes, all indels, giving 114 names on RefSeq transcripts.
- 113 of 114 c. names were the same. The other was a 796 bp deletion in a 3' UTR, placed 2 bases further 3' by VarShift.
- This is a very small check, because the installed sample only covers 12 genes.

After a full setup, you can run the same comparison on your own files. It stays on your computer:

```bash
python3 tools/compare_annotated_vcf.py sample.annotated.vcf.gz differences=differences.txt
```

## Unit and integration tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

The suite covers:

- **HGVS naming on both strands:** a hand-written gene where every expected name was worked out by hand. Every case must give the same answer on the forward and reverse strands.
- **Coordinates:** every base of a transcript round-trips between genome and c. numbering.
- **Parsers:** many input spellings, change types and hostile text.
- **Source parsers:** real-format samples, and failure when a format changes.
- **Advanced databases:** samples cut from each real public file, and each provider's documented columns where a file needs an account. Adding, using and removing them against a local server.
- **The command line and setup questions:** every answer to the setup menu, and each command in these docs is parsed by the real parser.
- **The update notice:** when it appears, when it doesn't, and that it never stops annotation.
- **Reports:** the sheets and their order in Excel, sorting, hostile text in the HTML report, and the row limit.
- **House rules:** a test reads every file in the package for double hyphens and long dashes.
- **Downloads:** against a real local HTTP server, including dropped connections, resume, bad checksums, damaged archives, oversized files and blocked redirects. Large files in pieces over several connections, never more at once than a server's allowance, even for two files together; resuming only the missing pieces; servers that ignore or stop answering requests for part of a file; connections that go silent, with and without new data before; and a redirect, where the allowance is the landing server's and each piece goes through the original address. A demo setup from a slow server, timed: the first database builds while later files download, no more than three files come at once, a file two databases share comes once, and too little room for all the files stops setup before any download. A download stopped part way keeps what arrived and is carried on.
- **The data lifecycle:** setup, update, rollback, refused updates, approval and tampering.
- **Security rules:** the source code itself is read, and tests fail if forbidden patterns appear.

## Install and command checks

Run on 1 November 2026, from a copy holding only the files git would commit:

| Check | Result |
| - | - |
| `sh install.sh test=yes` on WSL Ubuntu | Installed, all tests passed, demo finished with 11 of 11 known variants |
| `install.ps1 -Test` in PowerShell | The same on Windows, with 4 tests skipped because they cover POSIX file modes |
| `install.bat` in Command Prompt | Installed. `varshift version` and `varshift demo` work there |
| `pip install .` in a new Windows environment | Installed with no dependencies, and the report template is packaged |
| About 50 command lines through the installed launcher, on both systems | Exit code and text checked for every command, including wrong input. `NM_004333.6:c.1799T>A` keeps its `>` from PowerShell and Command Prompt |
| `workers=2` against `workers=1` | Byte-for-byte the same file |
| `tools/check_sources.py` | All 38 download sources answered, within their size limits |

Testing against the real Cancer Hotspots file found a bug the small sample couldn't show: a wide in-frame indel region hid the single-residue BRAF V600 row. It is fixed, and those two rows are now in the test sample.

Run on 4 November 2026, on the full hg19 data, Python 3.12 on Windows and 3.14 on WSL:

| Check | Result |
| - | - |
| `install.ps1 -BinDir DIR -NoPath -NoSetup`, then `varshift setup build=hg19` | Installed in 1 h 34 min, 5 of 5 known variants passed, no downloads left behind |
| `update check`, `update`, `rollback`, `doctor verify` | Worked. The rebuilt gene tables were byte-identical to the old ones, which showed that ClinGen's file only looked new: fixed, see the changelog |
| Every input form, list, VCF and `.vcf.gz` with `workers=2` | The hotspot variants landed on their published positions, and `workers=2` gave the same file as one process |
| `sh install.sh bin=DIR demo=no setup=no` in WSL, reading the folder PowerShell built | Each command took 1 to 2 s, and the VCF results were byte-identical to the Windows run |
| The full unit tests | 393 passed on Windows (5 skipped) and on WSL (3 skipped) |

## Phase A checks

The first-run and command-line work: the guided start, one answer per description, fixing slips, suggestions, the Links sheet, modes and colour. Run on 9 November 2026, on the full hg19 data, Python 3.12.10 on Windows and 3.14.4 on WSL:

| Check | Result |
| - | - |
| 20 examples from the spec's table of slips, through the installed `varshift annotate`, piped | All 20 read as the spec says, and reach the right variant |
| The 7 rows of the spec's table of suggestions, piped | 6 as the spec says at first. `BRAF A600E` annotated instead, because another BRAF transcript, NM_001378475.1, has Ala at residue 600. Fixed the same day: it now asks at a terminal, and notes it elsewhere ([how](input-output.md#a-typo-that-fits-another-transcript)). Checked through a real terminal both ways: 1 gave the V600E card, and 2 kept A600E on NM_001378475.1 |
| Each kind of suggestion, timed in a fresh process | 0.1 to 158 ms, against a limit of 300 ms. The slowest are a gene symbol with nothing one letter away (`NOTAGENE`, 107 to 158 ms) and the search for which genes have a change (`G12D`, 85 to 141 ms) |
| `varshift annotate "BRAF V600E" build=hg19` at 100 columns | 20 lines, naming the best match and why |
| Through a real terminal, a pseudo-terminal in WSL: a slip, a choice, and the guided start with three queries and `save` | 11 of 11 checks passed: the question, the card with `Read as`, choosing the second allele, colour, `NO_COLOR`, and a workbook with six sheets and 60 clickable links |
| Three links from that workbook's Links sheet, opened in a browser | UniProt P15056, CIViC's BRAF V600E page, and OncoKB's BRAF V600E page. ClinVar, NCBI and UCSC show a bot check to automated browsers, so they weren't opened this way |
| A real Windows console | VarShift saw a person there and switched colour on, and `NO_COLOR=1` turned it off. `varshift` alone opened the guided start |
| Pipes: Command Prompt through `more`, a PowerShell pipeline, and `varshift start` piped | No escape codes, nothing waited for an answer, and `start` said it needs a terminal |
| Existing output | The demo list and VCF outputs were byte-identical before and after each change. Old columns kept their positions, and the seven new ones come after `data_versions` |
| The full unit tests | 604 passed on Windows (6 skipped) and on WSL (3 skipped) |

## Phase S checks

The story people meet first: the `Data` line on every card, the demo's opening, the Why VarShift page, the sample report, the web page and the README. Run on 30 November 2026, Python 3.12.10 on Windows and 3.14.4 on WSL:

| Check | Result |
| - | - |
| `varshift demo` on Windows and in WSL | Both open with the three names, print `All three are one variant: chr7-140453136-A-T (hg19), chr7-140753336-A-T (hg38)`, show the answer once with `(demo data)` on its `Data` line, then pass 11 of 11 known variants |
| `BRAF V600E`, `KRAS G12D` and `BRCA1 c.68_69del` on the full hg19 data | Each `Data` line names the releases `varshift status` reports: ClinVar 2026-11-01, CIViC 2026-11-04 and transcripts 2022-03-12. CIViC is left out for `BRCA1 c.68_69del`, which CIViC has nothing on |
| The guided start, typed through a real terminal in WSL | The answer shows the same `Data` line, without `(demo data)` |
| `python tools/build_sample.py` with no sample there | Wrote the report, workbook and TSV (45 results), and the sample's tests passed |
| The Why VarShift page and the README's problem table, against the November 2026 research | Re-read claim by claim. Three wordings were corrected before release (how VEP picks a transcript, what VariantValidator needs, PCGR's tiers), and one source link was replaced by the study's DOI |
| The web page and the sample report, rendered with Microsoft Edge | Light and dark at desktop width, and at 375 pixels inside a frame of that width (Edge itself won't lay a window out narrower than 496): no sideways scrolling, the variant positions kept whole |
| The full unit tests | 649 passed on Windows (7 skipped) and on WSL (3 skipped) |

## Speed and memory

See [benchmarks](benchmarks.md).

## Not proven yet

| What | Status | How to close it |
| - | - | - |
| Transcripts with a gap against the genome | Fixed on hg19 and measured. hg38 uses the same code but hasn't been measured | `varshift validate` after an hg38 setup |
| Whole-genome accuracy on hg38 | hg19 is measured on a 20,027-name sample, but hg38 only on 12 genes | `varshift validate sample=20000 report=validation.md` after an hg38 setup |
| Full setup | hg19 ran from start to the self-test on 2 November 2026, natively on Windows, and all 5 known variants passed. It ran again on 4 November 2026 with Python 3.12, followed by a real update and rollback. hg38, both builds together, and a full build inside WSL haven't been run | Run `varshift setup` |
| Real setup time and size | [Measured for hg19](benchmarks.md#setup-time). Estimates for hg38 | The report in `reports/` records them |
| Second addresses | Checked by hand on 17 December 2026. `hg19.fa.gz` and `hg38.fa.gz` are the same size at UCSC and on its Amazon copy, and the two `md5sum.txt` lists are byte for byte the same. The copy's dates are when it was copied, so the checksum, not the date, shows it is the same file. UniProt's file is the same size at ftp.uniprot.org and EBI; EBI answered in about a second, ftp.uniprot.org in 36 to 43. Tests cover falling back on a local server, but no real setup has needed it yet | The setup log says when a second address is used |
| Current Pfam positions | Positions come from Pfam 37.0. [What that costs](data-sources.md#core-databases) | A newer human-only file from Pfam |
| GENCODE and the advanced database builders | Tested on samples of real files only. See [how much of this has been tested](data-sources.md#how-much-of-this-has-been-tested) | Run them on full files |
| COSMIC, Census, fusions, OMIM, SpliceAI, PrimateAI | Written from documented columns, without a real file | Add your own file. It stops with a clear message if the columns differ |
| Python 3.10, 3.11 and 3.13 | Not run yet. 3.12 has run the tests and a full hg19 setup on Windows | CI, once on GitHub |
| Excel itself | Checked with a separate reader (openpyxl): five sheets in order, filters, frozen headers, colours and links, with no warnings. The Links sheet, added since, was checked by reading the workbook's XML, and three of its links were opened. Not opened in Microsoft Excel | Open a result in Excel |
| Typing into a Windows console | The prompts were answered through a real terminal in WSL, and a Windows console reached the prompt, but no one has typed answers into one | Try `varshift` in PowerShell |
| The web page on GitHub Pages | Built and checked as files. Not yet served: Pages has to be switched on in the repository's settings first. The README hasn't been seen as GitHub draws it either | Switch Pages on (branch `main`, folder `/docs`), push, then open the page and the README |
| HTML report | Tested in Chromium: filters, search, sort, details panel, keyboard, TSV export, light and dark, phone width. Not tested in Firefox or Safari | Open one there |
| Link formats | See [the table](data-sources.md#reference-links); VarSome, OMIM and UCSC unconfirmed | Click them in a normal browser |
| The weekly Windows task | A dry run reaches the register step in both forms, and the exact commands it launches were run and worked. The task itself has not been registered, since that changes your computer's schedule | Follow [the guide](updates.md) |
