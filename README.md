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

## juntos Contas

The server behind the juntos Android app: accounts, up to six profiles per account, watch progress, "Minha lista" and TV/PC sign-in by code, so something paused on one screen continues on another. It also runs TorrServer, reachable only through the signed-in proxy at `/ts/`, so the phone can stream torrents from the Umbrel or save them for offline viewing. Port 8097, with its own login (not the Umbrel's), so phones can reach it.

The first account created is the admin and gets the invite code the other accounts need. The juntos web can report progress with the SDK at `/sdk.js` (`window.JuntosContas`).

The code is in `juntos-contas/app/` (Python standard library and SQLite, on the official Python image) and travels inside `docker-compose.yml`, released like juntos Energia: change `app/`, run `python juntos-contas/gerar-compose.py`, raise `version`.

The Android app's source is in its own repository.

## ClipForge

Turns long videos into short clips, all on the Umbrel: site, database, files, transcription (whisper.cpp on the CPU) and the language model (the Ollama app, a required dependency). Port 8794, behind the Umbrel login.

Its image is private and is not on any public registry. It comes from a registry on this Umbrel itself, which listens only on `127.0.0.1:5000` (a Portainer stack named `registro`), so this app can only be installed on an Umbrel that has that registry with the image in it. Building and pushing the image are documented in the ClipForge repository, in `umbrel/README.md`.

## juntosVRAM

Joins the Umbrel's GPU with a Windows PC's GPU to run language models that fit in
neither alone (llama.cpp `rpc-server`). The Umbrel coordinates and serves an
OpenAI-compatible (`/v1`) and Ollama-compatible (`/api`) API on port 7850; the panel is on
port 7849 behind the Umbrel login. The PC side is the juntosVRAM Windows app.

The image (`localhost:5000/juntosvram`) comes from the registry on this Umbrel (the
Portainer stack `registro`), like ClipForge. Source: `E:\Juntos.lol\juntosVRAM`.
