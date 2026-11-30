# Design choices

Why VarShift's results look the way they do: the report formats, the terminal, the interactive report and the review priority. For what other tools do, and where VarShift fits among them, see [Why VarShift](why-varshift.md).

## How results should be shown

The brief asked for Excel plus something smarter. These were the options:

| Option | Good | Bad | Decision |
| - | - | - | - |
| Excel workbook | Everyone can open it, filter it and send it | Awkward for browsing one variant in detail | **Always produced.** Sheets: Summary, Priority, All results, Links, Warnings explained, Data versions. The Links sheet gives every result's links as clickable rows, so a workbook can be checked or fed into another system without the report |
| A single HTML file | Interactive. Opens with a double click, works offline, can be emailed or kept with a case | Very large VCFs need a row limit | **Always produced.** Up to 20,000 rows. When there are more, Low results leave first and the page says so |
| TSV | Easy to use from scripts, R or pandas | Not much to look at | **Always produced** |
| A local web server, as OpenCRAVAT does | Handles any size, with rich queries | Something has to keep running, ports and firewalls get in the way, and the result can't be emailed | Not chosen |
| PDF | Good for filing | Can't be filtered, and a VCF gives thousands of pages | Not chosen. The HTML report prints cleanly if one case is needed |
| Web app in the cloud | Nothing to install | Patient data would leave the computer | Ruled out |

Single variants print a readable card in the terminal, because a report folder for one variant would just get in the way. JSON and JSON Lines are available for programs.

### In the terminal

A first look at the command line, in November 2026, found three problems: a typing slip ended the run with an error, `BRAF V600E` printed 64 lines with two equally weighted cards, and `varshift` on its own gave no way to start. So:

- **One answer, and why.** The candidates for a description are sorted into one answer. The best one comes first when it is the only one in ClinVar, or, with none in ClinVar, the only one that changes the fewest bases, and a `Why this` line says which. The others are named on an `Also` line. When nothing decides between them, as for an rs number with several alleles, a numbered table asks. A `Data` line names the release of ClinVar, CIViC and the transcript set behind the answer. The BRAF V600E card fits in 21 lines at 100 columns.
- **Five links, not twenty.** The card shows the five most useful links for the work at hand, `mode=tumour` or `mode=inherited` choosing which, and `links=all` shows every one.
- **Slips are read, guesses are asked.** A slip with only one reading, such as `braf val600glu`, is fixed and shown on a `Read as` line. A guess becomes a numbered question built from the installed data, such as the changes ClinVar knows at a residue, or gene symbols one letter away. Scripts get `Did you mean:` and are never kept waiting.
- **Warnings in words.** Each warning is written as a sentence, and colour marks the priority only in a terminal.
- **A guided start.** `varshift` alone opens a session: type variants, see answers, and save the ones you saw to a workbook with every link.

### What the interactive report has

- Four cards counting High, Medium, Review and Low results. Clicking one filters the table.
- Bars for effect, genes and ClinVar classes. Clicking one filters the table.
- A search box that checks every field, so `BRAF V600E`, an rs number or a chromosome all work.
- A sortable table, with a panel for each result: why it got its priority, both positions, every name with a copy button, ClinVar, protein domain, gene evidence, advanced databases, warnings explained in plain words, other transcripts, and each link labelled as a confirmed ID or a built address.
- A button that saves the filtered rows as TSV.
- Keyboard use throughout, dark mode, phone width, and print styles.

## Why priority works the way it does

Readers need a starting point, but an automatic pathogenic or benign call would go beyond the evidence and could be mistaken for a classification. So:

- It only sorts. It never says a variant is pathogenic or benign.
- Every result states its reasons, so you can disagree with them.
- Score thresholds are the published calibrated ones: REVEL 0.644 ([Pejaver et al., 2022](https://doi.org/10.1016/j.ajhg.2022.10.013)) and SpliceAI 0.2 ([Walker et al., 2023](https://doi.org/10.1016/j.ajhg.2023.06.002)).
- A variant reported as pathogenic stays High even if common. The common frequency is added to its reasons, so that conflict stays visible.

The rule itself is about a hundred lines in [`priority.py`](../src/varshift/priority.py).
