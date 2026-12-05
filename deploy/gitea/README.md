# Gitea (G4)

`docker compose up -d gitea` starts Gitea 1.23.8 on 127.0.0.1:3000 (data in the `gitea-data`
volume). After the first-run install page and an admin token in `.env` (`GITEA_ADMIN_TOKEN`), run:

    python deploy/gitea/setup_gitea.py --seed-job bugsinpy:thefuck-10 --seed-job bugsinpy:tornado-11

It creates org `cifixer`, team `bots`, user `cifixer-bot` (token written to `.env` as
`GITEA_BOT_TOKEN`, never printed), one repo per job (`cifixer/<project>-<bug>`, `main` = the job
image's baseline commit, recorded in the host DB table `gitea_repos`) and the branch protection
rules `main`, `bot/**`, `**`. See the module docstring for what G4 enforces and how it was verified
(`docs/evidence/m4_g4_gitea.log`).
