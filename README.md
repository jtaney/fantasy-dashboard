# Fantasy League Dashboard

One password-locked HTML page covering all your ESPN fantasy football leagues. A **Switch league** button flips between them, and each league has two tabs:

- **This season:** power rankings, playoff odds (Monte Carlo simulation), luck, weekly scores, points left on the bench
- **All-time:** champions, records, all-time standings, a luck chart, a head-to-head matrix, bench efficiency, draft steals and busts

## 1. Try it with sample data
```
python build_dashboard.py --sample --password touchdown
open docs/index.html
```

## 2. Load your real leagues
```
pip install espn-api cryptography
cp leagues.example.json leagues.json   # put in your league IDs (from the URL: ...?leagueId=123456)
cp .env.example .env                   # ESPN_S2 + ESPN_SWID (private leagues) and DASH_PASSWORD
python build_dashboard.py
```
To find the cookies, log in at fantasy.espn.com, open DevTools → Application → Cookies, and copy `espn_s2` and `SWID` (the value with the braces).

Past seasons are cached in `data/` after the first pull. Later runs only refetch the current season.

## Password lock
If `DASH_PASSWORD` is set (or you pass `--password`), the league data is **encrypted** inside the HTML (AES-256, unlocked in the browser). Without the password, View Source shows only scrambled text. Leave it unset to build an unlocked page.
- The page remembers the password until the browser tab is closed.
- Use a real passphrase, not `1234`. A short password can be guessed by brute force against the file.
- Rebuild with a new password at any time to change it.

## 3. Share it
- **Quickest:** send `docs/index.html` itself. Note that the iMessage/Mail preview may not run the page. If the unlock screen doesn't respond, tell friends to open it in Safari or Chrome, or use the GitHub Pages link.
- **A link that stays current:** push this folder to GitHub, then go to Settings → Pages → Deploy from branch → `main` / `/docs`.
- **Weekly auto-refresh:** add `ESPN_S2`, `ESPN_SWID` and `DASH_PASSWORD` as repository secrets. `.github/workflows/refresh.yml` then rebuilds every Tuesday morning after Monday Night Football. You can also run it by hand from the Actions tab.

Privacy notes: with the password set, the published page is unreadable without it. However, the cached season files in `data/` are plain JSON with managers' names, so use a **private** repo, or add `data/` to `.gitignore` (the workflow then refetches every season on each run, which is slower but fine). Your cookies never go into the page or into `data/`, and `.env` is gitignored.

## Caveats
- ESPN's API is unofficial, so a breaking change may need an `espn-api` upgrade.
- ESPN only serves box scores from 2019 onward. That means bench points and draft ROI cover 2019+, while records, luck, and head-to-head go back to your first season.
- "Optimal lineup" is a greedy approximation. Draft ROI counts a player's points only while he was on a roster in your league.
- Managers are tracked by ESPN owner, not team name. If a seat changed hands, it shows up as a different manager.
