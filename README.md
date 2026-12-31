# Tollbridge Investing — Public Data Repository

Automated, zero-cost data backend for [tollbridgeinvesting.com](https://tollbridgeinvesting.com).
Contains public SEC EDGAR financial series, 13F-HR principal investor holdings, and scored public news headlines.

## Zero-Deploy Architecture
- The static site on Netlify fetches JSON directly from `https://raw.githubusercontent.com/homebasepaperco/tollbridge-data/main/data/...` (with local fallback).
- GitHub Actions updates `data/` on a lean weekday cadence with **zero Netlify deploys** and **zero AI/LLM calls**.

## Schedule Cadence (12:00 UTC / 6:00 AM CT)
- **Financials (`scripts/refresh_financials.py`):** Mondays year-round + weekdays during earnings windows (Jan 20–Mar 5, Apr 20–Jun 5, Jul 20–Aug 31, Sep 20–Oct 5, Oct 20–Nov 30, Dec 10–20).
- **13F-HR (`scripts/refresh_13f.py`):** Mondays year-round + weekdays around the 45-day deadlines (Feb 8–20, May 8–20, Aug 8–20, Nov 8–20).
- **News (`scripts/refresh_news.py`):** Monday, Wednesday, Friday.
