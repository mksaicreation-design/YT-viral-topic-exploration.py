# YouTube Viral Topics Research Tool — Category Edition

## Run
```bash
pip install -r requirements.txt
streamlit run app.py
```

## Deploy from Android tablet
1. Extract this ZIP.
2. In GitHub, create a repository.
3. Upload `app.py`, `requirements.txt`, and `README.md` to the repository root.
4. Open https://share.streamlit.io/ and deploy the repository with main file `app.py`.
5. Enter your YouTube Data API v3 key in the app's password field.

## Category dropdown
The category selector automatically fills the editable keyword area. Changing category loads its suggested keyword set; edit any keywords before searching. Categories include Space & Science, History & Mystery, AI & Technology, Pets & Animals, YouTube Shorts Trends, and Reddit Relationship Stories.

## Safety and limitations
Do not commit your API key to GitHub. The app accepts it in the password field. Results are limited by YouTube Data API quota and search coverage. Viral score is a heuristic, not an official YouTube metric.

## Phase A — modular research engine (29 Dec 2026, branch `work/phase-a`)

The single-file app has been modularised into the `yt_research` package
without changing its behaviour or scoring formulas:

- `yt_research/api.py` — YouTube Data API v3 access (verbatim from the original app)
- `yt_research/scoring.py` — the original scoring formulas, verbatim
- `yt_research/research.py` — the search/enrich/score pipeline; now also parses
  each video's duration and classifies its format
- `yt_research/duration.py` — format classification: Shorts up to 180 seconds
  **and** vertical/square aspect; aspect unavailable -> "unknown"
- `yt_research/profiles.py` + `profiles.yaml` — one research profile per
  channel (locked niches); falls back to the original six categories if the
  profiles file is missing
- `yt_research/db.py` — optional SQLite persistence (`research.db`, gitignored)
- `yt_research/quota.py` — daily quota estimator + guard (cap 9,000 of the
  free 10,000 units/day)

The original single-file application is preserved unchanged as
`app_legacy.py`. Run the offline tests (no API key or network needed) with:

    pip install -r requirements-dev.txt
    python -m pytest tests/
