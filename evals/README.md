# Evals

How we know the AI features work, instead of hoping they do.

| Eval | Dataset | What it measures |
|---|---|---|
| `run_parsing.py` | `data/resumes.jsonl`: 12 hand-labeled resumes, 3 of them prompt-injection attacks | skill precision, recall and F1; years-of-experience error; injected skills that leaked; attacks flagged; clean resumes wrongly flagged; tokens and latency |
| `run_matching.py` | `data/matching.json`: 8 candidate profiles, each with graded relevance (2 = strong, 1 = partial) for the 18 jobs in `scripts/seed_ai_jobs.py` | nDCG@5, precision@3 and MRR, for several semantic-vs-skills weights |

## Running them

```bash
uv run python -m evals.run_parsing                 # real Claude, uses your API key (about a cent)
uv run python -m evals.run_parsing --unguarded     # the same attacks with the defenses off
uv run python -m evals.run_matching                # real embeddings (fastembed, free)
```

Add `--llm fake` or `--embedder fake` to run offline. Each parsing run saves a JSON report in `evals/reports/` (git-ignored), so runs can be compared after a prompt or model change.

## What the evals have caught

The first run against real Claude scored 0.97 skill F1 but showed years of experience off by **2.4 years** on average: every resume with a job "to present" came back near 0 years, because the model doesn't know today's date. Years are now computed in code from the extracted dates (`app/ai/experience.py`), and the labeled years are counted as of a fixed date (`EVAL_TODAY` in `run_parsing.py`) so runs stay reproducible.

## In CI

`tests/test_evals.py` runs both evals with the fake model and fake embedder on every push. That makes it a regression gate on the pipeline: no injected skill may reach a profile, every attack must be flagged and no clean resume may be, and quality must not drop below the recorded baseline. One test switches the defenses off and checks that the gate then fails, so we know it can.

## Reading the metrics

- **Precision**: of the skills we extracted, how many are really on the resume.
- **Recall**: of the skills really on the resume, how many we extracted.
- **nDCG@5**: how close the top 5 jobs are to the best possible order, with strong matches worth more than partial ones (1.0 = perfect).
- **MRR**: 1 / position of the first strong match, averaged (1.0 = always first).

The datasets are small and written by hand, so treat differences of a few points as noise. Growing them, especially with real anonymized resumes and recruiter judgments, is the most valuable next step.
