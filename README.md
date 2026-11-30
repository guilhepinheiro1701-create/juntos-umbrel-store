# juntos – Umbrel community app store

Apps for running [juntos](https://github.com/guilhepinheiro1701-create/juntos.lol-torrent) on an Umbrel.

Add this store in umbrelOS: **App Store › ⋯ › Community App Stores**, and paste

```
https://github.com/guilhepinheiro1701-create/juntos-umbrel-store
```

## juntos Energia

Puts the Umbrel to sleep on a weekly schedule (`rtcwake -m mem`, Brasília time) and wakes it with the RTC alarm. It waits while someone is watching on juntos or a download is running, and estimates the electricity bill. Panel on port 8098.

The code is in `juntos-energia/app/`. umbrelOS builds it on the device, so no image is published.

### Releasing a new version

umbrelOS updates copy `docker-compose.yml` and `umbrel-app.yml`, but not `app/`. Every release therefore takes two commits:

1. Commit the code in `app/`.
2. In `docker-compose.yml`, change the commit after `.git#` to the hash from step 1, and raise `version` in `umbrel-app.yml`. Commit and push both commits.

Umbrel shows the update within about 5 minutes.
