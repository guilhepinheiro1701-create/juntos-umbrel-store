# juntos – Umbrel community app store

Apps for running [juntos](https://github.com/guilhepinheiro1701-create/juntos.lol-torrent) on an Umbrel.

Add this store in umbrelOS: **App Store › ⋯ › Community App Stores**, and paste

```
https://github.com/guilhepinheiro1701-create/juntos-umbrel-store
```

## juntos Energia

Puts the Umbrel to sleep on a weekly schedule (`rtcwake -m mem`, Brasília time) and wakes it with the RTC alarm. It waits while someone is watching on juntos or a download is running, and estimates the electricity bill. Panel on port 8098.

The code is in `juntos-energia/app/` and runs on the official Python image, pinned to an exact version. Nothing is built on the device, and no image of ours is published.

### Releasing a new version

umbrelOS updates copy `docker-compose.yml` and `umbrel-app.yml`, but not `app/`. That is why the code travels inside `docker-compose.yml`:

1. Change the files in `app/`.
2. Run `python juntos-energia/gerar-compose.py`.
3. Raise `version` in `umbrel-app.yml`, then commit and push everything.

Umbrel shows the update within about 5 minutes.
