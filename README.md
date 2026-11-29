# juntos – Umbrel community app store

Apps for running [juntos](https://github.com/guilhepinheiro1701-create/juntos.lol-torrent) on an Umbrel.

Add this store in umbrelOS: **App Store › ⋯ › Community App Stores**, and paste

```
https://github.com/guilhepinheiro1701-create/juntos-umbrel-store
```

## juntos Energia

Puts the Umbrel to sleep on a weekly schedule (`rtcwake -m mem`, Brasília time) and wakes it with the RTC alarm. It waits while someone is watching on juntos or a download is running, and estimates the electricity bill. Panel on port 8098.

The code is in `juntos-energia/app/` and needs nothing beyond the stock `python:3.12-slim` image.
