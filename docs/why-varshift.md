# Why VarShift

**Three tools gave you three names for one variant? VarShift gives one answer, says why, and shows which database release said so, offline, on plain Python.**

This page compares VarShift with other tools honestly: what they do, where they do better, and what we looked for in them and didn't find. It rests on a review of about 90 tools and services in November 2026, from their own documentation, their papers and their public issue trackers. Tools change, so every claim about another tool says when it was checked. If one is out of date, please [open an issue](https://github.com/prabirsh/VarShift/issues).

How VarShift's own results are laid out, and why, is in [Design choices](design-choices.md).

## The problems people report

Ranked by how often each comes up and how much it hurts. The evidence comes from public issue trackers, papers and surveys. Forums such as Reddit could not be read for this review, so people who post on GitHub count for more than they should.

| Rank | Problem | Evidence |
| - | - | - |
| 1 | Annotators that won't install, and database downloads that break | A GitHub search in November 2026 found 47 VEP issues about cache space, 103 SnpEff issues about database downloads and 63 ANNOVAR issues about downloads ([VEP](https://github.com/Ensembl/ensembl-vep/issues), [SnpEff](https://github.com/pcingola/SnpEff/issues), [ANNOVAR](https://github.com/WGLab/doc-ANNOVAR/issues)) |
| 2 | Tools that give different names and consequences for one variant | ANNOVAR, SnpEff and VEP agreed on the c. name for only 58.52% of 164,549 ClinVar variants ([Human Genomics, 2025](https://doi.org/10.1186/s40246-025-00778-x)) |
| 3 | Curation by hand, across many databases | At one cancer centre, new variants needing curation rose from 1.72 to 3.73 per sample over six years ([Doig et al., 2022](https://doi.org/10.1186/s12920-022-01214-y)). In a US survey, 94.6% agreed that clinical genetics professionals are overburdened ([Berkstresser et al., 2025](https://pmc.ncbi.nlm.nih.gov/articles/PMC12060961/)) |
| 4 | Variant names written wrongly | 41% of the names submitted to the Mutalyzer checker had errors ([Lefter et al.](https://www.biorxiv.org/content/10.1101/2020.06.24.168583.full)). Every manuscript submitted to Genetics in Medicine over two years broke the naming rules ([Lansdon et al., 2026](https://doi.org/10.1093/clinchem/hvag010)) |
| 5 | Reclassified variants that nobody follows up | In one laboratory's results for 1.7 million people, 80.2% of the reclassified variants of uncertain significance became benign or likely benign, after 30.7 months on average ([Chen et al., 2023](https://doi.org/10.1001/jamanetworkopen.2023.39571)) |
| 6 | The same input giving a different answer after an upgrade | VEP 110 began writing some duplications as insertions ([ensembl-vep #1633](https://github.com/Ensembl/ensembl-vep/issues/1633)) |
| 7 | Turning a protein name into a genomic position | An Ensembl developer described protein input as a best guess with no guarantee ([ensembl-dev, 2019](https://lists.ensembl.org/pipermail/dev_ensembl.org/2019-January/008164.html)) |
| 8 | Patient data that can't be uploaded to web tools | VarFish's developers say its public site may not suit clinical data, and that running your own needs experienced staff ([VarFish docs](https://varfish-server.readthedocs.io/en/latest/tutorials_kiosk.html)) |
| 9 | Free tiers that run out | Franklin has allowed 10 free cases a month since 15 April 2026 ([Genoox help](http://help.genoox.com/en/articles/14315180-10-case-upload-limit-in-franklin-community)). VarSome allows registered free users 100 queries a day ([VarSome docs](https://docs.varsome.com/en/understanding-varsome-query-limits)) |
| 10 | Too many rows, and Excel changing gene names | 30.9% of 11,117 articles with gene lists in supplementary files had gene names changed by Excel ([Abeysooriya et al., 2021](https://pmc.ncbi.nlm.nih.gov/articles/PMC8357140)) |
| 11 | hg19 and hg38 mixed up | Some positions are unstable when converted between the builds ([Ormond et al., 2021](https://doi.org/10.1093/bib/bbab069)) |

## What other tools do, and where they do better

Each of these is good at what it was built for. Checked in November 2026.

| Tool | Where it does better than VarShift | Where VarShift differs |
| - | - | - |
| VEP (Ensembl) | The standard for pipelines: every consequence, many plugins, and whole genomes at scale | VEP needs Perl and a cache of 22 to 28 GB per build ([Ensembl release 116](https://ftp.ensembl.org/pub/release-116/variation/indexed_vep_cache/)), and its HGVS and rs input don't work in offline mode ([VEP cache docs](https://jun2026.archive.ensembl.org/info/docs/tools/vep/script/vep_cache.html)). VarShift reads both offline, on plain Python |
| VariantValidator, and the LOVD HGVS checker | Strict checking of HGVS names against the naming rules, and ranked corrections of formatting mistakes ([VariantValidator](https://github.com/openvar/variantValidator), [LOVD HGVS checker](https://github.com/LOVDnl/HGVS-syntax-checker)) | VariantValidator run locally needs MySQL, PostgreSQL and SeqRepo, usually set up through Docker. Their corrections are about how a name is written; VarShift's suggestions come from the data, such as the gene symbol you meant or the residue the protein really has |
| TransVar | Turns protein names into genomic changes offline: the closest tool to VarShift's reverse mapping ([TransVar](https://github.com/zwdzwd/transvar)) | One build per run, no reason given for its pick, and no update since April 2023. VarShift lists every DNA change on both builds, and says which one it chose and why |
| PCGR and CPSR | Cancer reports with tiers (PCGR) and germline reports (CPSR), as interactive HTML, with a workbook that records data versions ([PCGR](https://sigven.github.io/pcgr/)) | They need Linux with Conda or Docker, and a data bundle of about 7.1 GB per build ([PCGR installation](https://sigven.github.io/pcgr/articles/installation.html)). VarShift also starts from a single name typed in |
| Golden Helix VarSeq | A full clinical workflow, including a deployment where, in the vendor's words, patient data never crosses the public internet ([Golden Helix deployment](https://www.goldenhelix.com/platform/deployment)) | Commercial, and priced for laboratories. VarShift is free and open source |
| VarSome and Franklin | Curated interpretation, automated ACMG classification and a large community, on the web ([VarSome](https://varsome.com/), [Franklin](https://franklin.genoox.com/about-franklin)) | The variant goes to their servers, and free use is capped (rank 9 above). VarShift runs on your computer with no cap, and never classifies |

## What we found nowhere else

Each was looked for in the documentation of about 90 tools in November 2026. Tools change, and some manuals sit behind logins, so "nowhere else" means "in nothing we could read".

- **One answer from several candidates, with the reason in words.** For a protein change given with only a gene, VEP tries transcripts in a fixed order, and its documentation advises against that input because it can give several genomic variants; TransVar picks the smallest change without saying so. Checked November 2026: [VEP input formats](https://jun2026.archive.ensembl.org/info/docs/tools/vep/vep_formats.html), [TransVar](https://github.com/zwdzwd/transvar).
- **Suggestions built from the data:** `BRFA` to `BRAF` ranked by ClinVar records, the changes known at a residue, the residue the protein really has, and a typo that fits only a non-default transcript. The LOVD checker, the strongest we found, corrects how a name is written, and in a test it did not suggest BRAF for BRFA. Checked November 2026: [LOVD HGVS checker](https://github.com/LOVDnl/HGVS-syntax-checker).
- **Every DNA change behind a protein change, on hg19 and hg38 together, offline.** TransVar works offline but on one build per run, and writes multi-base changes as whole codons; Mutalyzer's back translator returns single-base changes only. Checked November 2026: [TransVar](https://github.com/zwdzwd/transvar), [Mutalyzer back translator](https://mutalyzer-backtranslate.readthedocs.io/en/latest/introduction.html).
- **The genome build read from a VCF's own contig lengths**, with a stop when they contradict the build you gave. Other annotators take the build from an option, one build per run. Checked November 2026: [VEP options](https://jun2026.archive.ensembl.org/info/docs/tools/vep/script/vep_options.html).
- **A review priority that sorts and gives reasons, and never becomes a classification.** InterVar, CancerVar and the commercial platforms add evidence up into a class. Checked November 2026: [InterVar](https://github.com/WGLab/InterVar).

Smaller things we also found in no tool's documentation. They aren't reasons to switch on their own, but they make an answer easier to check: each link labelled as a confirmed ID or as an address built from the variant; `varshift explain`, which shows every database query behind an answer; and a `Data` line on every answer naming the releases it used.

## What isn't new

- **Working offline.** VEP has an offline mode, Exomiser runs offline once installed, and Golden Helix sells a deployment with no internet connection ([VEP cache docs](https://jun2026.archive.ensembl.org/info/docs/tools/vep/script/vep_cache.html), [Golden Helix deployment](https://www.goldenhelix.com/platform/deployment)).
- **Answers from public databases rather than from a model.** VEP, ANNOVAR and SnpEff work that way too. Leaving AI out stands out only against the commercial platforms, most of which market it.
- **An HTML report with an Excel workbook that records data versions.** PCGR has both ([PCGR output](https://sigven.github.io/pcgr/articles/output.html)).
- **The basics:** VCF annotation, HGVS names, MANE transcripts first, and ClinVar, gnomAD and CIViC data. Most annotators have these.

## Where VarShift stops

- It isn't built to annotate whole genomes at scale in a pipeline; VEP is.
- It never classifies a variant. Priority only sorts, and each result says why.
- It needs Python 3.10 or newer, and a data download: about 1.7 GB for hg19.
- Its databases change when you run `varshift update`. Automatic updates are being designed.
- It can't fill gaps in the databases themselves, such as populations that gnomAD under-represents.
- It is research software. Check results against the linked sources, and validate before patient care.
